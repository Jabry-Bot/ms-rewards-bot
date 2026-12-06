"""
Orquestador del bot de Microsoft Rewards.

Uso:
  py run.py                 # daily set + búsquedas (todo)
  py run.py --searches      # solo búsquedas
  py run.py --daily         # solo daily set
  py run.py --setup         # arranca Chrome para login manual y sale
  py run.py --force         # ignora el check de idempotencia diaria
  py run.py --no-update     # salta el auto-update por git pull
  py run.py --kill          # mata cualquier Chrome del bot colgado

Flujo automático (ejecución normal):
  0. bajo pythonw (Scheduled Task) se relanza como python.exe con consola
     invisible (quiet.respawn_hidden) → git/node/taskkill no abren ventanas
  1. runstate.completed_today()  → si ya se completó hoy, sale (sin git ni navegador)
  2. corrida automática + juego/app a pantalla completa → se pospone; la tarea
     lo reintenta cada 30 min (quiet.user_busy)
  3. updater.update_if_needed()  → git pull si VERSION remoto != local
  4. launch() + verificar sesión activa; si caducó, intentar login auto
  5. daily set + búsquedas
  6. healer.heal(...) por cada selector roto (solo si MAINTAINER)
  7. runstate.mark_completed(...)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
import sys
from datetime import datetime

import config
import credentials
import daily as daily_mod
import login as login_mod
import quiet
import rewards_info
import runstate
import updater
import verify
from humanize import sleep_jitter
from launcher import launch, shutdown_chrome
from searches import run_searches
from visual_search import run_visual_search
from edge_usage import run_edge_minutes
from daily import run_daily, claim_ready_points


class _SingleInstance:
    """
    Lock de instancia única por perfil (USER_ID), vía named mutex de Windows.

    Evita que dos corridas se ejecuten a la vez sobre el mismo perfil — el
    caso típico es que los dos triggers de la Scheduled Task (logon + diario)
    disparen casi simultáneamente y choquen en el user-data-dir de Chrome.
    El SO libera el mutex solo cuando el proceso muere, así que no quedan
    locks stale aunque la corrida se mate a la fuerza.

    Si pywin32 no está disponible, degrada a no-op (mejor seguir corriendo
    sin lock que abortar). El launcher ya limpia locks de Chrome como red de
    seguridad de segundo nivel.
    """

    def __init__(self) -> None:
        self._handle = None
        self._held = False

    def acquire(self) -> bool:
        log = logging.getLogger("run")
        try:
            import win32api  # type: ignore  (GetLastError vive aquí, NO en win32event)
            import win32event  # type: ignore
            import winerror  # type: ignore
        except Exception:
            log.info("pywin32 no disponible — sin lock de instancia única")
            return True
        # Cualquier fallo del lock NO debe tumbar la corrida: el lock es solo
        # una optimización para no solapar dos triggers. Si algo va mal aquí,
        # degradamos a no-op y seguimos (el launcher limpia locks como red de
        # seguridad de segundo nivel).
        try:
            safe = "".join(c if c.isalnum() else "_" for c in config.USER_ID)
            name = f"MsRewardsBot_{safe}"
            self._handle = win32event.CreateMutex(None, True, name)
            if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
                return False
            self._held = True
            return True
        except Exception as exc:
            log.warning("lock de instancia única falló (%s) — continuando sin lock", exc)
            return True

    def release(self) -> None:
        if self._handle is not None:
            try:
                import win32api  # type: ignore
                win32api.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


def _setup_logging() -> None:
    # Forzar UTF-8 en stdout/stderr — Windows por defecto usa cp1252 y revienta
    # con cualquier carácter no-Latin1 (símbolos como →, tildes en títulos de
    # cards, etc.). reconfigure() existe desde Python 3.7.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass

    logfile = config.LOG_DIR / f"{datetime.now():%Y%m%d}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.FileHandler(logfile, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logging.getLogger("patchright").setLevel(logging.WARNING)


async def _ensure_session(context) -> bool:
    """
    Verifica que la sesión esté activa. Si no, intenta login no-interactivo
    con las credenciales guardadas. Devuelve True si finalmente hay sesión.
    """
    log = logging.getLogger("run")
    if await login_mod.is_session_alive(context):
        return True
    # Segunda opinión antes de rendirse: el botón de "Iniciar sesión" puede verse
    # un instante mientras la página refresca el SSO, y entonces el autologin
    # buscaba un campo de email que no existe (la sesión SÍ estaba viva) y se
    # perdía la corrida. La API interna solo devuelve puntos con sesión válida.
    if await login_mod.session_alive_via_api(context):
        log.info("falsa alarma: la API confirma que la sesión sigue activa")
        return True
    log.warning("sesión caducada o no iniciada — intentando autologin")
    creds = credentials.load()
    if not creds:
        log.error("sesión caducada y sin credenciales guardadas: inicia sesión con «Login manual» en el panel")
        return False
    email, password = creds
    ok = await login_mod.perform_login(context, email, password, interactive=False)
    if not ok:
        log.error("autologin no-interactivo falló (probablemente 2FA)")
    return ok


def _is_automatic_run(scheduled_flag: bool) -> bool:
    """
    True si la corrida es la AUTOMÁTICA programada (Chrome debe ir oculto).

    Se considera automática si:
      - se pasó --scheduled (lo añade la Scheduled Task en instalaciones nuevas), o
      - el proceso corre bajo pythonw.exe (la Scheduled Task usa pythonw para no
        abrir consola) — esto cubre las tareas YA instaladas sin re-registrar.

    Las corridas manuales (setup.bat, switch_account.bat, ejecutar.bat) usan
    python.exe con consola, así que salen visibles.
    """
    if scheduled_flag:
        return True
    exe = os.path.basename(sys.executable).lower()
    return exe.startswith("pythonw")


async def _run(do_daily: bool, do_searches: bool, visible: bool = True) -> tuple[int, int, bool, dict]:
    log = logging.getLogger("run")
    searches_done = 0
    searches_used = 0  # consultas de hoy ya usadas (offset para las extra)
    visual_search_done = False
    daily_done = 0
    info: dict = {"level": None, "points_before": None, "points_after": None,
                  "redeemed": 0}
    async with launch(visible=visible) as context:
        # Pequeña pausa inicial humanizada
        await sleep_jitter(3.0, 7.0)

        # Verificar sesión antes de hacer nada
        if not await _ensure_session(context):
            runstate.mark_needs_relogin()
            log.error("sesión no disponible — abortando. Usa «Login manual» en el panel")
            info["session_failed"] = True
            return 0, 0, False, info
        runstate.clear_relogin_failures()

        # Detectar nivel + puntos iniciales
        try:
            ui = await rewards_info.get_user_info(context)
            info["level"] = ui.get("level")
            info["points_before"] = ui.get("points")
            info["pc_search"] = ui.get("pc_search")
            log.info(
                "estado cuenta: nivel=%s puntos=%s fuente=%s",
                ui.get("level"), ui.get("points"), ui.get("source"),
            )
        except Exception as exc:
            log.warning("no se pudo leer info de cuenta: %s", exc)

        app_task: asyncio.Task | None = None
        if do_daily:
            log.info("=== DAILY SET ===")
            try:
                daily_done = await run_daily(context)
                log.info("daily set: %d cards", daily_done)
            except Exception as exc:
                log.exception("daily set falló: %s", exc)

            # --- App de Bing (check-in + Leer para ganar), opcional: va EN
            #     PARALELO con las búsquedas. Solo habla con la API de la app
            #     (no usa el navegador), así que no alarga la corrida. ---
            if config.APP_ACTIVITIES:
                app_task = await _start_app_task(context, log)

            if do_searches:
                gap = random.uniform(30.0, 90.0)
                log.info("pausa entre daily y búsquedas: %.1fs", gap)
                await asyncio.sleep(gap)

        if do_searches:
            log.info("=== BÚSQUEDAS BING ===")
            # Cuántas búsquedas: lo que diga el contador de la API (lo que falta
            # hasta el tope real de hoy, +2 de margen por si alguna no cuenta).
            # Si no viene, la tabla por nivel. MSR_SEARCH_COUNT manda siempre.
            count = config.SEARCH_COUNT
            pc = info.get("pc_search")
            if "MSR_SEARCH_COUNT" in os.environ:
                pass
            elif pc is not None:
                count = verify.searches_needed(pc, margin=2) or 0
                log.info("contador de búsquedas de PC: %d/%d → %d búsqueda(s)",
                         pc[0], pc[1], count)
            elif info["level"] in config.SEARCH_COUNT_BY_LEVEL:
                count = config.SEARCH_COUNT_BY_LEVEL[info["level"]]
                log.info(
                    "nivel %d → objetivo de búsquedas: %d", info["level"], count
                )
            searches_used = count
            if count > 0:
                try:
                    searches_done = await run_searches(context, count=count)
                    log.info("búsquedas: %d", searches_done)
                except Exception as exc:
                    log.exception("búsquedas fallaron: %s", exc)
            else:
                log.info("búsquedas de PC ya completas hoy — se omiten")

            # --- Búsqueda diaria por imagen (racha Visual Search) ---
            # Una sola búsqueda por imagen al día mantiene la racha nueva de
            # Microsoft Rewards. Se hace tras las búsquedas desktop, en el mismo
            # navegador logueado (exige sesión + página en primer plano, como el
            # daily set; el navegador ya cumple ambas).
            log.info("=== BÚSQUEDA POR IMAGEN ===")
            try:
                visual_search_done = await run_visual_search(context)
                log.info("búsqueda por imagen: %s", "ok" if visual_search_done else "no")
            except Exception as exc:
                log.exception("búsqueda por imagen falló: %s", exc)

        # --- Racha de uso de Edge (30 min) — solo si el navegador es Edge ---
        try:
            await run_edge_minutes(context)
        except Exception as exc:
            log.exception("racha de Edge falló: %s", exc)

        # --- App de Bing: esperar a que acaben las lecturas (normalmente ya
        #     terminaron durante las búsquedas) ---
        if app_task is not None:
            try:
                info["app"] = await app_task
            except Exception as exc:
                log.exception("actividades de la app de Bing fallaron: %s", exc)

        # --- Verificación final: comprobar en Rewards que todo se acreditó y
        #     repetir lo que falte antes de terminar ---
        try:
            ver = await verify.verify_and_fix(
                context, do_daily=do_daily, do_searches=do_searches,
                searches_used=searches_used, app=info.get("app"))
            info["verification"] = ver
            searches_done += int(ver.get("extra_searches") or 0)
        except Exception as exc:
            log.exception("verificación final falló: %s", exc)

        # --- Reclamar puntos pendientes antes de cerrar la sesión del día ---
        try:
            claimed = await claim_ready_points(context)
            if claimed:
                log.info("reclamados %d lote(s) de puntos pendientes", claimed)
        except Exception as exc:
            log.exception("reclamación de pendientes falló: %s", exc)

        # Puntos al final (para diff)
        try:
            ui2 = await rewards_info.get_user_info(context)
            info["points_after"] = ui2.get("points")
            # Un canje hecho a mano a mitad de la corrida baja el saldo: no es
            # que se hayan perdido puntos, se suma aparte (rewards_info lo apuntó).
            if ui2.get("redeemed"):
                info["redeemed"] = int(ui2["redeemed"]["price"])
            if info["points_before"] is not None and info["points_after"] is not None:
                gain = info["points_after"] - info["points_before"] + info["redeemed"]
                log.info(
                    "puntos: %s → %s (ganados hoy en esta sesión: %+d%s)",
                    info["points_before"], info["points_after"], gain,
                    f"; canje de {info['redeemed']}" if info["redeemed"] else "",
                )
        except Exception:
            pass

        await sleep_jitter(4.0, 9.0)

    return searches_done, visual_search_done, daily_done, info


async def _start_app_task(context, log) -> asyncio.Task | None:
    """
    Lanza las actividades de la app de Bing como tarea en segundo plano.

    Lo único que usa el navegador (mirar en /earn si el check-in de hoy ya
    consta) se hace aquí, ANTES de las búsquedas; la tarea va sin contexto para
    no abrir pestañas ni navegar mientras se busca.
    """
    try:
        import app_rewards  # noqa: PLC0415
        done = await app_rewards.checkin_done_on_web(context)
        return asyncio.create_task(app_rewards.run_app_activities(done_today=done))
    except Exception as exc:
        log.exception("no se pudieron lanzar las actividades de la app de Bing: %s", exc)
        return None


def app_pending_today(last_run: dict, today: str | None = None) -> bool:
    """¿Falta hoy la app de Bing? (según su resumen en last_run.json)."""
    app = last_run.get("app") or {}
    if app.get("date") != (today or datetime.now().date().isoformat()):
        return True
    if app.get("linked") is False:
        return False            # sin vincular: no hay nada que hacer
    return not (app.get("checkin") in ("ok", "done")
                and app.get("read_status") in ("ok", "done", "unavailable"))


def _app_without_session(log) -> None:
    """
    Sin sesión en el navegador, la app de Bing se hace igual: va con su propio
    permiso, no con las cookies del navegador (antes se perdía también su +30).
    Una vez al día aunque la tarea reintente; el estado sigue «sin sesión».
    """
    if not config.APP_ACTIVITIES or not app_pending_today(runstate.read()):
        return
    try:
        import app_rewards  # noqa: PLC0415
        result = asyncio.run(app_rewards.run_app_activities(context=None, done_today=False))
    except Exception as exc:
        log.exception("actividades de la app de Bing fallaron: %s", exc)
        return
    runstate.write(app=app_rewards.summarize(result))


async def _post_run_heal() -> list[str]:
    """
    Si hay selectores rotos y estamos en modo maintainer, dispara healer.heal
    por cada uno. Devuelve la lista de claves que se REPARARON (vacía si esta
    máquina no es maintainer: antes devolvía las rotas y el log decía
    «healer reparó» sin haber reparado nada).
    """
    log = logging.getLogger("run")
    broken = list(daily_mod.broken_selectors)
    if not broken:
        return []
    if not config.MAINTAINER:
        log.warning(
            "selectores rotos detectados: %s — pero esta máquina no es "
            "maintainer; espera la publicación del fix",
            [b["key"] for b in broken],
        )
        return []

    import healer  # import diferido — sólo el maintainer carga httpx/Ollama
    fixed = []
    for entry in broken:
        # El healer repara selectores CSS; el fallo de la API interna
        # (dashboard.api) no tiene selector que arreglar — se avisa y se salta.
        if entry["key"].startswith("dashboard.api"):
            log.error("la API /api/getuserinfo no respondió — revísalo a mano "
                      "(no es un selector CSS auto-reparable)")
            continue
        try:
            result = await healer.heal(entry["key"], entry["html"], entry["url"])
            if result:
                fixed.append(entry["key"])
        except Exception as exc:
            log.exception("healer falló para %s: %s", entry["key"], exc)
    return fixed


def _setup_mode() -> None:
    """Abre Chrome para que el usuario haga login a mano y luego sale."""
    from launcher import _spawn_chrome  # noqa: PLC0415
    log = logging.getLogger("run")
    # Login manual: las corridas automáticas vuelven a intentarlo aunque hoy
    # ya hubieran agotado los intentos sin sesión.
    runstate.clear_relogin_failures()
    proc = _spawn_chrome()
    log.info(
        "Chrome lanzado en :%d con perfil %s.\n"
        "→ Inicia sesión en https://rewards.bing.com\n"
        "→ Si Microsoft pregunta «¿Mantener la sesión iniciada?», pulsa «Sí»: si no,\n"
        "  la sesión se pierde al cerrar el navegador y el bot no puede entrar\n"
        "→ Cuando termines, cierra esta consola (Chrome puede seguir abierto)\n",
        config.CDP_PORT,
        config.USER_DATA_DIR,
    )
    if proc:
        try:
            proc.wait()
        except KeyboardInterrupt:
            pass


def access_granted(log) -> bool:
    """True si este equipo está activado (common/access.py, en la raíz del repo)."""
    from pathlib import Path  # noqa: PLC0415
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.append(root)     # al final: ms_rewards/selectors.py no tapa la stdlib
    try:
        from common import access  # noqa: PLC0415
        if access.is_activated(config.STATE_DIR):
            return True
    except Exception as exc:
        log.warning("no se pudo comprobar la activación: %s", exc)
    log.warning("este equipo no está activado: abre el panel e introduce el código "
                "de acceso. El bot no se ejecuta hasta entonces.")
    return False


def _ensure_panel_shortcuts(log) -> None:
    """
    Una sola vez por instalación: accesos directos al panel en el Escritorio y
    en el menú Inicio. Lo dispara el panel al abrirse (--update-only), así les
    llega también a quienes instalaron antes y no van a repetir el setup.
    """
    from pathlib import Path  # noqa: PLC0415
    # v2: la app pasó a llamarse Jab-rewards; se rehacen una vez con el nombre nuevo.
    flag = config.STATE_DIR / "shortcuts-v2.done"
    panel = Path(__file__).resolve().parent.parent / "MsRewardsPanel.exe"
    if flag.exists() or not panel.exists():
        return
    try:
        import winutil  # noqa: PLC0415
        made = winutil.create_panel_shortcuts(str(panel), str(panel.parent))
        if made:
            flag.write_text("\n".join(made), encoding="utf-8")
            log.info("accesos directos del panel creados: %s", ", ".join(made))
    except Exception as exc:
        log.warning("no se pudieron crear los accesos directos del panel: %s", exc)


def _app_mode(log, *, link: bool) -> int:
    """--link-app (vincular, ventana para iniciar sesión) / --app-only (ejecutar)."""
    import app_rewards  # noqa: PLC0415
    if link:
        log.info("vinculando la app de Bing: inicia sesión en la ventana que se abre "
                 "(se cierra sola al terminar)")
        try:
            ok = asyncio.run(app_rewards.link_in_new_window())
        except Exception as exc:
            log.error("la vinculación de la app de Bing falló: %s", exc)
            return 1
        log.info("app de Bing vinculada ✓" if ok else
                 "no se completó la vinculación (ventana cerrada o tiempo agotado)")
        return 0 if ok else 1
    result = asyncio.run(app_rewards.run_app_activities())
    runstate.write(app=app_rewards.summarize(result))   # para el panel
    return 0 if result.get("linked") else 1


# Corridas automáticas seguidas sin sesión antes de dejar de intentarlo ese día
# (hace falta login manual desde el panel; no tiene sentido abrir el navegador
# cada 30 min para nada).
_MAX_RELOGIN_TRIES = 3

# Corridas al día que pueden acabar con la verificación incompleta antes de
# dar el día por terminado igualmente.
_MAX_INCOMPLETE_RUNS = 3


def main() -> int:
    # 0) Bajo pythonw (Scheduled Task) nos relanzamos con consola invisible:
    #    así ningún programa de consola que lancemos (git, el driver de
    #    patchright...) puede abrir una ventana encima del juego del usuario.
    code = quiet.respawn_hidden(os.path.abspath(__file__), sys.argv[1:])
    if code is not None:
        return code

    parser = argparse.ArgumentParser()
    parser.add_argument("--daily", action="store_true", help="solo daily set")
    parser.add_argument("--searches", action="store_true", help="solo búsquedas")
    parser.add_argument("--setup", action="store_true",
                        help="abre Chrome para login manual y espera")
    parser.add_argument("--kill", action="store_true",
                        help="mata cualquier Chrome del bot que quede colgado")
    parser.add_argument("--force", action="store_true",
                        help="ignora el check de idempotencia diaria")
    parser.add_argument("--no-update", action="store_true",
                        help="salta el auto-update (git pull)")
    parser.add_argument("--scheduled", action="store_true",
                        help="marca la corrida como automática (oculta la ventana de Chrome)")
    parser.add_argument("--hidden", action="store_true",
                        help="fuerza el navegador oculto en una corrida manual "
                             "(segundo plano, para que no moleste)")
    parser.add_argument("--update-only", action="store_true",
                        help="solo comprueba/aplica el auto-update (git pull) y sale")
    parser.add_argument("--link-app", action="store_true",
                        help="vincula la app de Bing (check-in + Leer para ganar): abre "
                             "una ventana para iniciar sesión una vez")
    parser.add_argument("--app-only", action="store_true",
                        help="solo las actividades de la app de Bing (no usa el navegador)")
    args = parser.parse_args()

    _setup_logging()
    log = logging.getLogger("run")
    log.info("user=%s perfil=%s", config.USER_ID, config.USER_DATA_DIR)

    if args.update_only:
        # Usado por el panel al abrirse: comprobar y aplicar actualizaciones
        # sin ejecutar el bot. updater ya degrada con gracia si no hay red,
        # no es un repo git, o no hay versión nueva.
        try:
            if updater.update_if_needed():
                log.info("actualización aplicada — ahora en VERSION=%s",
                         updater.current_version())
            else:
                log.info("sin actualizaciones (VERSION=%s)", updater.current_version())
        except Exception as exc:
            log.warning("auto-update falló: %s", exc)
        _ensure_panel_shortcuts(log)
        return 0

    if args.kill:
        shutdown_chrome()
        return 0

    # Solo corre en equipos activados con un código de acceso (se mete en el
    # panel o en el instalador). --update-only y --kill quedan fuera a propósito.
    if not access_granted(log):
        return 0

    if args.setup:
        _setup_mode()
        return 0

    # La app de Bing no usa el perfil del navegador del bot: va antes del lock
    # y puede convivir con una corrida en marcha.
    if args.link_app or args.app_only:
        return _app_mode(log, link=args.link_app)

    # Lock de instancia única: si ya hay otra corrida sobre este perfil
    # (típicamente los dos triggers de la Scheduled Task solapándose), salimos
    # limpiamente en vez de pelearnos por el perfil de Chrome.
    instance = _SingleInstance()
    if not instance.acquire():
        log.info("ya hay otra corrida en marcha para este perfil — saliendo")
        return 0

    try:
        return _main_locked(args, log)
    except updater.RelaunchRequested:
        pass
    finally:
        instance.release()
    # Entró código nuevo: relanzar ya sin el lock (el hijo lo toma).
    return updater.relaunch()


def _main_locked(args, log) -> int:
    automatic = _is_automatic_run(args.scheduled)

    # Migración de la tarea programada (añade los reintentos cada 30 min). Solo
    # desde la propia tarea: rápido, y no hace nada si ya está al día.
    if automatic:
        try:
            import winutil  # noqa: PLC0415
            if winutil.ensure_task_current():
                log.info("tarea programada actualizada (reintentos cada 30 min)")
        except Exception as exc:
            log.warning("no se pudo revisar la tarea programada: %s", exc)

    # 1) Idempotencia diaria — lo primero: si ya está hecho no se lanza nada
    #    (antes el auto-update corría git 7 veces incluso para salir sin hacer nada).
    if not args.force and runstate.completed_today():
        log.info("ya completado hoy (%s) — saliendo. Usa --force para forzar.",
                 runstate.read().get("updated_at"))
        return 0

    if automatic:
        # Sesión caída de verdad: tras varios intentos hoy, esperar al login
        # manual en vez de abrir el navegador cada 30 min.
        fails = runstate.relogin_failures_today()
        if fails >= _MAX_RELOGIN_TRIES:
            log.info("sin sesión en %d intentos hoy — se espera a que hagas login "
                     "desde el panel", fails)
            return 0
        # 2) No molestar: juego / app a pantalla completa → posponer.
        reason = quiet.user_busy()
        if quiet.should_postpone(reason):
            log.info("%s detectado — corrida pospuesta; la tarea lo reintentará "
                     "en ~30 min (a partir de las %d:00 ya no se pospone)",
                     reason, quiet.game_deadline_hour())
            return 0
        if reason:
            log.info("%s detectado, pero ya es tarde — se corre igualmente "
                     "(en segundo plano, sin ventanas)", reason)

    # 3) Auto-update (si entra código nuevo, main() relanza el proceso)
    if not args.no_update and not updater.already_relaunched():
        updated = False
        try:
            updated = updater.update_if_needed()
        except Exception as exc:
            log.warning("auto-update falló: %s (continuando con la versión local)", exc)
        if updated:
            raise updater.RelaunchRequested()

    do_daily = args.daily or (not args.daily and not args.searches)
    do_searches = args.searches or (not args.daily and not args.searches)

    # Ventana visible salvo en la corrida automática programada o si el usuario
    # pidió explícitamente segundo plano (--hidden) en una corrida manual.
    visible = not (automatic or args.hidden)

    try:
        searches_done, visual_search_done, daily_done, info = asyncio.run(
            _run(do_daily=do_daily, do_searches=do_searches, visible=visible)
        )
    except KeyboardInterrupt:
        log.info("interrumpido por usuario")
        return 130
    except Exception as exc:
        log.exception("ejecución abortada: %s", exc)
        runstate.write(status="error", error=str(exc)[:200])
        return 1

    # 3) Heal post-ejecución (si maintainer y hay selectores rotos)
    try:
        fixed = asyncio.run(_post_run_heal())
        if fixed:
            log.info("healer reparó: %s", fixed)
    except Exception as exc:
        log.exception("post-run heal falló: %s", exc)

    # Sin sesión: mark_needs_relogin ya dejó el estado; no pisarlo con "empty".
    if info.get("session_failed"):
        _app_without_session(log)
        return 0

    # 4) Estado final (incluye nivel y puntos para visibilidad del usuario)
    if daily_mod.broken_selectors:
        runstate.mark_selectors_broken([b["key"] for b in daily_mod.broken_selectors])
    ver = info.get("verification")
    extra = {}
    if "app" in info:
        import app_rewards  # noqa: PLC0415
        extra["app"] = app_rewards.summarize(info["app"])
    runstate.write(
        level=info.get("level"),
        points_before=info.get("points_before"),
        points_after=info.get("points_after"),
        redeemed=info.get("redeemed") or 0,     # canje a mitad de la sesión
        visual_search_done=visual_search_done,
        verification=ver,
        **extra,
    )
    if ver is not None:
        # La verificación manda: el día solo se da por completado si lo
        # importante está acreditado. Si no, la tarea lo reintenta en ~30 min
        # (hasta _MAX_INCOMPLETE_RUNS corridas al día, para no entrar en bucle).
        retry = ver.get("retry") or []
        prev = runstate.incomplete_runs_today()
        if retry and prev + 1 < _MAX_INCOMPLETE_RUNS:
            runstate.mark_incomplete(searches_done, daily_done)
            log.warning("día sin completar (%s) — la tarea lo reintentará en ~30 min "
                        "(intento %d/%d)", ", ".join(retry), prev + 1, _MAX_INCOMPLETE_RUNS)
        else:
            if retry:
                log.warning("sigue sin completar tras %d corridas hoy (%s) — se da el "
                            "día por terminado", prev + 1, ", ".join(retry))
            runstate.mark_completed(searches_done, daily_done,
                                    status="incomplete" if retry else "ok")
    elif searches_done == 0 and daily_done == 0 and not visual_search_done:
        runstate.write(status="empty", searches_done=0, daily_done=0)
    else:
        runstate.mark_completed(searches_done, daily_done, status="ok")

    return 0


if __name__ == "__main__":
    sys.exit(main())
