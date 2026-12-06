"""
Autologin a cuenta Microsoft.

Estrategia:
  1. Comprobar si la sesión ya está activa cargando rewards.bing.com y
     mirando que no aparezca el botón "Iniciar sesión".
  2. Si no, navegar a login.live.com y autorrellenar email + contraseña con
     tipeo humanizado (delays realistas).
  3. Si Microsoft pide 2FA / captcha / "actividad inusual" e `interactive`
     está activo, pausar y pedir al usuario que complete la verificación
     manualmente en la ventana de Chrome.
  4. Tras el submit, validar éxito intentando cargar rewards.bing.com de
     nuevo y comprobando ausencia de botón de login.

En ejecuciones programadas (no interactivas), si llega el 2FA, devolvemos
False y dejamos que run.py marque needs_relogin en el state.
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

from patchright.async_api import BrowserContext, Page

import selectors
from humanize import human_type, safe_goto, sleep_jitter

log = logging.getLogger("login")

REWARDS_HOME = "https://rewards.bing.com/"
LOGIN_URL = "https://login.live.com/"


# Páginas de inicio de sesión de Microsoft. La web nueva de Rewards, sin sesión,
# redirige sola a login.live.com/oauth20_authorize… y ahí no hay botón
# «Iniciar sesión» de Rewards: antes eso se tomaba por sesión activa y el bot
# hacía toda la corrida sin cuenta (búsquedas y diario sin puntos).
_LOGIN_HOSTS = ("login.live.com", "login.microsoftonline.com", "login.microsoft.com",
                "account.live.com")


def on_login_page(url: str) -> bool:
    """True si la URL es de la página de inicio de sesión de Microsoft."""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in _LOGIN_HOSTS


async def _is_signed_in(page: Page) -> bool:
    """
    True si la página actual indica que el usuario está logueado.
    Heurística doble: ausencia del botón de login + presencia de UI de cuenta.
    """
    if on_login_page(page.url):
        return False
    try:
        sign_in = await page.query_selector(selectors.get("rewards.signin_button"))
        if sign_in:
            visible = False
            try:
                visible = await sign_in.is_visible()
            except Exception:
                visible = True
            if visible:
                return False
        acc = await page.query_selector(selectors.get("bing.signed_in_indicator", ""))
        if acc:
            return True
    except Exception as exc:
        log.debug("comprobación de sesión falló: %s", exc)
    # Si no hay botón de login visible, asumimos sesión activa
    return True


async def is_session_alive(context: BrowserContext) -> bool:
    """
    Carga rewards.bing.com y comprueba que no haya botón de login.

    Si a la primera parece no haber sesión, espera y recarga una vez: al abrir
    el navegador el SSO de Microsoft a veces tarda unos segundos en refrescar la
    cookie y el botón de "Iniciar sesión" se ve un instante aunque la sesión
    esté viva (en los logs: falla y 7 min después entra sin login).
    """
    page = context.pages[0] if context.pages else await context.new_page()
    if not await safe_goto(page, REWARDS_HOME, attempts=4, timeout=20_000):
        return False
    await sleep_jitter(2.0, 4.0)
    if await _is_signed_in(page):
        return True
    log.info("parece que no hay sesión — reintentando en unos segundos")
    await sleep_jitter(5.0, 8.0)
    if not await safe_goto(page, REWARDS_HOME, attempts=2, timeout=20_000):
        return False
    await sleep_jitter(2.0, 4.0)
    return await _is_signed_in(page)


async def session_alive_via_api(context: BrowserContext) -> bool:
    """
    Comprobación independiente del DOM: /api/getuserinfo solo devuelve los
    puntos de la cuenta si la sesión es válida.
    """
    try:
        import dashboard_api  # noqa: PLC0415
        dash = await dashboard_api.fetch_dashboard(context, navigate=True)
        return dashboard_api.parse_points(dash) is not None
    except Exception as exc:
        log.debug("comprobación de sesión por API falló: %s", exc)
        return False


async def _detect_twofa(page: Page) -> bool:
    try:
        el = await page.query_selector(selectors.get("login.twofa_indicator"))
        return el is not None
    except Exception:
        return False


async def perform_login(
    context: BrowserContext,
    email: str,
    password: str,
    *,
    interactive: bool = True,
) -> bool:
    """
    Realiza el login. Devuelve True si la sesión queda activa.
    """
    page = context.pages[0] if context.pages else await context.new_page()

    if not await safe_goto(page, LOGIN_URL, attempts=5, timeout=25_000):
        log.error("no se pudo cargar login.live.com")
        return False
    await sleep_jitter(1.5, 3.0)

    # --- email ---
    try:
        await human_type(page, selectors.get("login.email_input"), email)
    except Exception as exc:
        # Sin campo de email suele significar que login.live.com nos reconoció
        # (sesión ya iniciada → redirige a la cuenta). Confirmarlo antes de
        # dar la corrida por perdida.
        if await session_alive_via_api(context):
            log.info("login.live.com no pidió email: la sesión ya estaba activa")
            return True
        log.error("no se pudo escribir el email: %s", exc)
        return False
    await sleep_jitter(0.5, 1.4)
    try:
        await page.click(selectors.get("login.email_next"))
    except Exception:
        # Algunos flows submitean con Enter
        try:
            await page.keyboard.press("Enter")
        except Exception:
            pass
    await sleep_jitter(2.0, 4.0)

    # --- password ---
    try:
        await human_type(page, selectors.get("login.password_input"), password)
    except Exception as exc:
        # Puede haber saltado a 2FA antes incluso de pedir contraseña en
        # cuentas con passkeys u otros métodos.
        if interactive and await _detect_twofa(page):
            return await _interactive_wait(context)
        log.error("no se pudo escribir la contraseña: %s", exc)
        return False
    await sleep_jitter(0.5, 1.4)
    try:
        await page.click(selectors.get("login.password_submit"))
    except Exception:
        try:
            await page.keyboard.press("Enter")
        except Exception:
            pass
    await sleep_jitter(3.0, 6.0)

    # --- 2FA / captcha ---
    if await _detect_twofa(page):
        if interactive:
            return await _interactive_wait(context)
        log.warning("2FA requerido y modo no-interactivo: abortando login")
        return False

    # --- "¿Mantener sesión iniciada?" ---
    try:
        kmsi = await page.query_selector(selectors.get("login.stay_signed_in_yes"))
        if kmsi and await kmsi.is_visible():
            await sleep_jitter(1.0, 2.0)
            await kmsi.click()
            await sleep_jitter(2.0, 4.0)
    except Exception:
        pass

    return await is_session_alive(context)


async def _interactive_wait(context: BrowserContext) -> bool:
    print(
        "\n"
        "============================================================\n"
        " Microsoft pide verificación adicional (2FA / captcha).\n"
        " Por favor, completa la verificación en la ventana de Chrome.\n"
        " Cuando hayas terminado y veas el dashboard de rewards, pulsa\n"
        " ENTER aquí para continuar...\n"
        "============================================================\n"
    )
    # input() bloquea el loop de asyncio; lo metemos en un executor.
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, input)
    return await is_session_alive(context)


# --- Login a mano en el navegador (sin contraseña guardada) ---------------
REWARDS_API = "https://rewards.bing.com/api/getuserinfo?type=1"


async def _api_signed_in(context: BrowserContext) -> bool:
    """¿Hay sesión de Rewards? Pregunta a la API con las cookies del contexto,
    sin tocar la pestaña en la que el usuario está escribiendo."""
    try:
        r = await context.request.get(REWARDS_API, timeout=15_000)
        data = await r.json() if r.ok else None
        dash = data.get("dashboard") if isinstance(data, dict) else None
        status = dash.get("userStatus") if isinstance(dash, dict) else None
        if isinstance(status, dict) and isinstance(status.get("availablePoints"), int):
            return True
    except Exception:
        pass
    # Cuentas en las que la API ya no responde: /earn trae el saldo si hay
    # sesión (sin ella redirige al inicio de sesión de Microsoft).
    try:
        import dashboard_api  # noqa: PLC0415
        r = await context.request.get(dashboard_api.EARN_URL, timeout=20_000)
        if r.ok and not on_login_page(r.url):
            dash = dashboard_api.dashboard_from_rsc(await r.text())
            return dashboard_api.parse_points(dash) is not None
    except Exception:
        pass
    return False


async def browser_login(context: BrowserContext, *, timeout_s: float = 900,
                        poll_s: float = 4.0) -> bool:
    """
    Abre Rewards en la ventana del bot y espera a que el USUARIO inicie sesión
    él mismo (email, contraseña y 2FA en la propia ventana). El bot no escribe
    nada: solo detecta cuándo hay sesión. True si se completa a tiempo.
    """
    page = context.pages[0] if context.pages else await context.new_page()
    await safe_goto(page, REWARDS_HOME, attempts=3, timeout=25_000)
    if await _api_signed_in(context):
        print(">> Ya había una sesión iniciada.", flush=True)
        return True
    # Atajo: pulsar «Iniciar sesión» para dejar al usuario en el formulario.
    try:
        btn = await page.query_selector(selectors.get("rewards.signin_button"))
        if btn and await btn.is_visible():
            await btn.click()
    except Exception:
        pass
    print(">> Inicia sesión con tu cuenta Microsoft en la ventana del navegador "
          "(incluido el 2FA si te lo pide). Se detecta sola al terminar.", flush=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        await asyncio.sleep(poll_s)
        if await _api_signed_in(context):
            return True
        # Si el login acabó en la página de la cuenta Microsoft, la sesión ya
        # existe pero Rewards aún no tiene sus cookies: llevarle allí.
        try:
            if "account.microsoft.com" in (page.url or ""):
                await safe_goto(page, REWARDS_HOME, attempts=2, timeout=20_000)
        except Exception:
            pass
    return False
