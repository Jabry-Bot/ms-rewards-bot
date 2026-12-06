"""
Operaciones de Windows en Python puro (sin PowerShell ni cmd).

Reemplaza los scripts .ps1 y las llamadas a powershell/setx/reg que antes
gestionaban la Scheduled Task, el acceso directo del Escritorio, las variables
de entorno persistentes y el conteo de procesos del navegador. Todo vía pywin32
(COM del Task Scheduler / WScript.Shell / WMI) y winreg, que ya son dependencias.

Se usa de dos formas:
  - Importado desde otros módulos del bot (uninstall.py, switch_account.py,
    setup_cli.py), que corren en el venv (con pywin32).
  - Como CLI, para que las GUI empaquetadas (panel/instalador) lo invoquen con
    el python del venv:
        python winutil.py task-install
        python winutil.py task-uninstall
        python winutil.py task-status            # imprime JSON
        python winutil.py shortcut <target> <lnk> <workdir>
        python winutil.py env-set MSR_BROWSER edge   # persiste variable de usuario
        python winutil.py env-get MSR_BROWSER        # imprime su valor ('' si no existe)
"""
from __future__ import annotations

import json
import os
import logging
import random
import sys
import winreg
from pathlib import Path

log = logging.getLogger("winutil")

TASK_NAME = "MsRewardsBot"

_HERE = Path(__file__).resolve().parent
_VENV_PYW = _HERE / ".venv" / "Scripts" / "pythonw.exe"
_VENV_PY = _HERE / ".venv" / "Scripts" / "python.exe"
_RUN_PY = _HERE / "run.py"

# Variables de entorno persistentes que crea/borra el bot (HKCU\Environment).
ENV_VARS = [
    "MSR_USER_ID", "MSR_BROWSER", "MSR_MAINTAINER", "MSR_OLLAMA_URL",
    "MSR_OLLAMA_MODEL", "MSR_USER_DATA_DIR", "MSR_SEARCH_COUNT",
    "MSR_SEARCH_COUNT_L1", "MSR_SEARCH_COUNT_L2", "MSR_LOCALE",
    "MSR_CDP_PORT", "MSR_CHROME_PATH",
]


# --- Usuario actual ------------------------------------------------------
def current_user() -> str:
    """DOMINIO\\usuario del usuario actual (formato SAM)."""
    try:
        import win32api  # type: ignore
        return win32api.GetUserNameEx(2)  # NameSamCompatible
    except Exception:
        import os
        dom = os.environ.get("USERDOMAIN", "")
        usr = os.environ.get("USERNAME", "")
        return f"{dom}\\{usr}" if dom else usr


# --- Scheduled Task (Task Scheduler COM) ---------------------------------
# Estados de tarea → texto.
_TASK_STATE = {0: "Unknown", 1: "Disabled", 2: "Queued", 3: "Ready", 4: "Running"}


def _scheduler():
    import win32com.client  # type: ignore
    svc = win32com.client.Dispatch("Schedule.Service")
    svc.Connect()
    return svc


# Versión de la DEFINICIÓN de la tarea (triggers/settings). Va en la
# descripción; ensure_task_current() re-registra las tareas de versiones
# anteriores. Súbela cuando cambie algo de install_task().
#   v2: repetición cada 30 min en ambos triggers (reintentos si se pospuso por
#       juego a pantalla completa o falló la sesión).
TASK_SCHEMA = "v2"
_TASK_DESC = f"Jab-rewards: bot de Microsoft Rewards (auto-run diario) [{TASK_SCHEMA}]"

# Reintentos: tras cada disparo, la tarea se repite cada RETRY_INTERVAL durante
# un rato. Si el día ya está hecho, run.py sale en ~1 s sin abrir nada; si hay
# una corrida en marcha, el Task Scheduler ignora la repetición (IgnoreNew).
RETRY_INTERVAL = "PT30M"
LOGON_RETRY_FOR = "PT12H"
DAILY_RETRY_FOR = "PT10H"


# --- Permisos de la tarea ----------------------------------------------------
# El instalador corre como administrador (--uac-admin) y registra la tarea desde
# ahí: Windows la deja entonces a nombre de «Administradores» y el usuario solo
# puede LEERLA, así que «Registrar tarea»/«Quitar tarea» del panel (que no es
# administrador) fallaban con E_ACCESSDENIED. Ahora el registro elevado le da
# al usuario control total, y para las tareas ya creadas así se pide permiso
# (aviso de Windows) solo cuando de verdad hay que cambiarlas.
E_ACCESSDENIED = -2147024891   # 0x80070005
ERROR_CANCELLED = 1223         # el usuario dijo «No» en el aviso de Windows


def is_access_denied(exc: BaseException) -> bool:
    """¿Windows negó el acceso? com_error trae E_ACCESSDENIED en el hresult o,
    desde RegisterTaskDefinition, dentro de excepinfo (último campo)."""
    if isinstance(exc, PermissionError):
        return True
    args = getattr(exc, "args", None) or ()
    codes = [args[0]] if args else []
    if len(args) > 2 and isinstance(args[2], tuple) and len(args[2]) > 5:
        codes.append(args[2][5])
    return E_ACCESSDENIED in codes


def task_sddl(user_sid: str) -> str:
    """Permisos con los que se registra la tarea desde un proceso elevado:
    Administradores y SYSTEM como siempre, y el usuario con control total."""
    return f"D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;FA;;;{user_sid})"


def _is_elevated() -> bool:
    try:
        from win32com.shell import shell  # type: ignore
        return bool(shell.IsUserAnAdmin())
    except Exception:
        return False


def _user_sid(user: str) -> str | None:
    try:
        import win32security  # type: ignore
        sid = win32security.LookupAccountName(None, user)[0]
        return win32security.ConvertSidToStringSid(sid)
    except Exception as exc:
        log.warning("no se pudo resolver el SID de %s: %s", user, exc)
        return None


def _same_user(a: str, b: str) -> bool:
    """'EQUIPO\\ana' == 'ana' (el Task Scheduler no siempre guarda el dominio)."""
    return a.rsplit("\\", 1)[-1].strip().lower() == b.rsplit("\\", 1)[-1].strip().lower()


def task_matches(desc: str, principal: str, action_path: str, action_args: str, *,
                 user: str, exes: tuple[str, ...], run_py: str) -> bool:
    """¿La tarea registrada ya es la que registraría install_task()? (versión
    de la definición, usuario y comando del bot de ESTA instalación)."""
    norm = os.path.normcase
    return (f"[{TASK_SCHEMA}]" in (desc or "")
            and _same_user(principal or "", user)
            and norm(action_path or "") in {norm(e) for e in exes}
            and norm(run_py) in norm(action_args or ""))


def task_is_current(task_name: str = TASK_NAME, user: str | None = None) -> bool:
    """True si la tarea existe y no hace falta volver a registrarla."""
    try:
        td = _scheduler().GetFolder("\\").GetTask(task_name).Definition
        action = td.Actions.Item(1)
        return task_matches(td.RegistrationInfo.Description, td.Principal.UserId,
                            action.Path, action.Arguments, user=user or current_user(),
                            exes=(str(_VENV_PYW), str(_VENV_PY)), run_py=str(_RUN_PY))
    except Exception:
        return False


def run_elevated(cmd_args: list[str], timeout_s: float = 300) -> int:
    """
    Repite este comando de winutil como administrador (aviso de Windows) y
    devuelve su código de salida; ERROR_CANCELLED si el usuario no acepta.
    Lo que registra el proceso elevado se vuelca en este log al terminar.
    """
    import tempfile
    import subprocess
    import win32con  # type: ignore
    import win32event  # type: ignore
    import win32process  # type: ignore
    import pywintypes  # type: ignore
    from win32com.shell import shell, shellcon  # type: ignore

    fd, log_file = tempfile.mkstemp(prefix="jab-rewards-", suffix=".log")
    os.close(fd)
    exe = str(_VENV_PYW if _VENV_PYW.exists() else sys.executable)
    params = subprocess.list2cmdline(
        [str(Path(__file__).resolve()), *cmd_args, "--elevated", "--log", log_file])
    try:
        try:
            info = shell.ShellExecuteEx(
                fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb="runas",
                lpFile=exe, lpParameters=params, nShow=win32con.SW_HIDE)
        except pywintypes.error as exc:
            if exc.winerror == ERROR_CANCELLED:
                log.error("no se aceptó el aviso de Windows: no se cambió nada")
                return ERROR_CANCELLED
            raise
        proc = info["hProcess"]
        if win32event.WaitForSingleObject(proc, int(timeout_s * 1000)) != win32event.WAIT_OBJECT_0:
            log.error("el proceso como administrador no terminó a tiempo")
            return 1
        code = int(win32process.GetExitCodeProcess(proc))
        try:
            for line in Path(log_file).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    log.info("[admin] %s", line)
        except OSError:
            pass
        return code
    finally:
        try:
            os.unlink(log_file)
        except OSError:
            pass


def run_task_cmd(cmd: str, user: str | None = None, *, task_name: str = TASK_NAME,
                 elevated_child: bool = False) -> int:
    """
    task-install / task-uninstall con la vuelta para tareas que creó el
    instalador como administrador. 0 si la tarea queda como se pidió.
    """
    user = user or current_user()
    try:
        if cmd == "task-install":
            install_task(task_name, user=user)
        else:
            uninstall_task(task_name)
        return 0
    except Exception as exc:
        if elevated_child or not is_access_denied(exc):
            raise
    if cmd == "task-install" and task_is_current(task_name, user=user):
        log.info("la tarea ya estaba registrada y al día (la creó el instalador "
                 "como administrador): no hace falta cambiarla")
        return 0
    log.warning("la tarea la creó el instalador como administrador y Windows pide "
                "permiso para cambiarla: acepta el aviso de Windows")
    code = run_elevated([cmd, "--user", user, "--name", task_name])
    if code == 0:
        log.info("hecho con permiso de administrador")
    return code


def _set_repetition(trigger, duration: str) -> None:
    rep = trigger.Repetition
    rep.Interval = RETRY_INTERVAL
    rep.Duration = duration
    rep.StopAtDurationEnd = False


def install_task(task_name: str = TASK_NAME, *, daily_time: str | None = None,
                 logon_delay: str | None = None, user: str | None = None) -> None:
    """
    Registra la Scheduled Task del bot: arranca al iniciar sesión (con un
    retardo aleatorio) y a diario a una hora aleatoria entre las 10:00 y 14:00,
    y en ambos casos se reintenta cada 30 min durante unas horas.
    Idempotente (CREATE_OR_UPDATE). Equivalente al antiguo install_task.ps1.

    daily_time ("HH:MM") y logon_delay ("PT5M") permiten conservar los valores
    de una tarea ya registrada al migrarla; si faltan se eligen al azar.
    `user` lo pasa el proceso elevado (puede ser otra cuenta de administrador).
    """
    svc = _scheduler()
    root = svc.GetFolder("\\")
    td = svc.NewTask(0)

    td.RegistrationInfo.Description = _TASK_DESC

    user = user or current_user()
    exe = str(_VENV_PYW if _VENV_PYW.exists() else _VENV_PY)

    # --- Triggers ---
    # Logon (tipo 9) con retardo PT2-10M.
    logon = td.Triggers.Create(9)
    logon.UserId = user
    logon.Delay = logon_delay or f"PT{random.randint(2, 10)}M"
    _set_repetition(logon, LOGON_RETRY_FOR)

    # Daily (tipo 2) a hora aleatoria 10:00-13:59. La fecha del StartBoundary
    # solo fija la HORA de disparo; el día es indiferente para -Daily.
    daily = td.Triggers.Create(2)
    hh, mm = random.randint(10, 13), random.randint(0, 59)
    if daily_time:
        try:
            hh, mm = (int(x) for x in daily_time.split(":")[:2])
        except ValueError:
            pass
    daily.StartBoundary = f"2020-01-01T{hh:02d}:{mm:02d}:00"
    daily.DaysInterval = 1
    _set_repetition(daily, DAILY_RETRY_FOR)

    # --- Action: pythonw run.py --scheduled ---
    action = td.Actions.Create(0)  # TASK_ACTION_EXEC
    action.Path = exe
    action.Arguments = f'"{_RUN_PY}" --scheduled'
    action.WorkingDirectory = str(_HERE)

    # --- Settings ---
    s = td.Settings
    s.StartWhenAvailable = True
    s.DisallowStartIfOnBatteries = False
    s.StopIfGoingOnBatteries = False
    s.ExecutionTimeLimit = "PT2H"
    s.MultipleInstances = 2  # IgnoreNew
    s.IdleSettings.StopOnIdleEnd = False

    # --- Principal: interactivo, sin privilegios elevados ---
    p = td.Principal
    p.UserId = user
    p.LogonType = 3   # TASK_LOGON_INTERACTIVE_TOKEN
    p.RunLevel = 0    # TASK_RUNLEVEL_LUA (limited)

    # CREATE_OR_UPDATE=6, logonType interactive token=3. Desde un proceso
    # elevado (el instalador) se dan permisos al usuario: si no, la tarea queda
    # a nombre de «Administradores» y el panel no puede cambiarla ni quitarla.
    sid = _user_sid(user) if _is_elevated() else None
    if sid:
        root.RegisterTaskDefinition(task_name, td, 6, user, None, 3, task_sddl(sid))
    else:
        root.RegisterTaskDefinition(task_name, td, 6, user, None, 3)
    log.info("Scheduled Task '%s' registrada (logon + diaria %02d:%02d, "
             "reintentos cada %s)", task_name, hh, mm, RETRY_INTERVAL)


def ensure_task_current(task_name: str = TASK_NAME) -> bool:
    """
    Si la tarea registrada es de una versión anterior (sin `[TASK_SCHEMA]` en la
    descripción), la re-registra conservando su hora diaria y su retardo de
    logon. No crea la tarea si no existe (eso es decisión del usuario/panel).
    Devuelve True si la actualizó. Nunca lanza.
    """
    try:
        root = _scheduler().GetFolder("\\")
        task = root.GetTask(task_name)
    except Exception:
        return False
    try:
        td = task.Definition
        if f"[{TASK_SCHEMA}]" in (td.RegistrationInfo.Description or ""):
            return False
        daily_time = logon_delay = None
        for i in range(1, td.Triggers.Count + 1):
            trg = td.Triggers.Item(i)
            if trg.Type == 2:     # TASK_TRIGGER_DAILY
                daily_time = (trg.StartBoundary or "")[11:16] or None
            elif trg.Type == 9:   # TASK_TRIGGER_LOGON
                logon_delay = trg.Delay or None
        install_task(task_name, daily_time=daily_time, logon_delay=logon_delay)
        log.info("Scheduled Task '%s' migrada a %s", task_name, TASK_SCHEMA)
        return True
    except Exception as exc:
        log.warning("no se pudo actualizar la Scheduled Task: %s", exc)
        return False


def uninstall_task(task_name: str = TASK_NAME) -> bool:
    """Elimina la Scheduled Task. True si existía y se borró."""
    svc = _scheduler()
    root = svc.GetFolder("\\")
    try:
        root.DeleteTask(task_name, 0)
        log.info("Scheduled Task '%s' eliminada", task_name)
        return True
    except Exception as exc:
        if is_access_denied(exc):   # existe, pero la creó el instalador elevado
            raise
        log.info("Scheduled Task '%s' no existía", task_name)
        return False


def task_status(task_name: str = TASK_NAME) -> dict:
    """
    Estado de la tarea como dict (vacío si no está registrada). Mismas claves
    que esperaba el panel: state, last_run, last_result, next_run.
    """
    try:
        svc = _scheduler()
        root = svc.GetFolder("\\")
    except Exception as exc:
        log.warning("no se pudo conectar al Task Scheduler: %s", exc)
        return {}
    try:
        task = root.GetTask(task_name)
    except Exception:
        return {}
    try:
        return {
            "state": _TASK_STATE.get(int(task.State), str(task.State)),
            "last_run": str(task.LastRunTime),
            "last_result": int(task.LastTaskResult),
            "next_run": str(task.NextRunTime),
        }
    except Exception as exc:
        log.warning("no se pudo leer el estado de la tarea: %s", exc)
        return {"state": "Registrada"}


# --- Acceso directo (WScript.Shell) --------------------------------------
def create_shortcut(target: str, shortcut: str, workdir: str) -> None:
    """Crea un .lnk apuntando a `target`. Equivalente al PS WScript.Shell."""
    import win32com.client  # type: ignore
    shell = win32com.client.Dispatch("WScript.Shell")
    sc = shell.CreateShortcut(str(shortcut))
    sc.TargetPath = str(target)
    sc.WorkingDirectory = str(workdir)
    sc.IconLocation = f"{target},0"
    sc.Description = "Panel de control de Jab-rewards"
    sc.Save()
    log.info("acceso directo creado: %s", shortcut)


PANEL_SHORTCUT_NAME = "Jab-rewards.lnk"
# Nombre anterior (hasta v3.0.0): se borra al crear los nuevos.
OLD_PANEL_SHORTCUT_NAMES = ("ms_rewards Panel.lnk",)


def special_folder(name: str) -> str:
    """Carpeta especial real del usuario ("Desktop", "Programs"…). Respeta el
    Escritorio redirigido a OneDrive, a diferencia de ~/Desktop."""
    import win32com.client  # type: ignore
    return str(win32com.client.Dispatch("WScript.Shell").SpecialFolders(name))


def create_panel_shortcuts(target: str, workdir: str) -> list[str]:
    """Accesos directos al panel en el Escritorio y en el menú Inicio."""
    made: list[str] = []
    for folder in ("Desktop", "Programs"):
        try:
            base = special_folder(folder)
            if not base:
                continue
            lnk = os.path.join(base, PANEL_SHORTCUT_NAME)
            create_shortcut(target, lnk, workdir)
            made.append(lnk)
            for old_name in OLD_PANEL_SHORTCUT_NAMES:     # renombrado: quitar el viejo
                old = os.path.join(base, old_name)
                if os.path.exists(old):
                    os.remove(old)
                    log.info("acceso directo antiguo eliminado: %s", old)
        except Exception as exc:
            log.warning("no se pudo crear el acceso directo en %s: %s", folder, exc)
    return made


# --- Variables de entorno persistentes (winreg HKCU\Environment) ---------
def _broadcast_env_change() -> None:
    """Avisa a Windows de que cambió el entorno (para nuevas sesiones)."""
    try:
        import win32con  # type: ignore
        import win32gui  # type: ignore
        win32gui.SendMessageTimeout(
            win32con.HWND_BROADCAST, win32con.WM_SETTINGCHANGE, 0,
            "Environment", win32con.SMTO_ABORTIFHUNG, 5000,
        )
    except Exception:
        pass


def set_env_var(name: str, value: str) -> None:
    """Persiste una variable de usuario (equivalente a `setx`)."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    _broadcast_env_change()


def get_env_var(name: str) -> str:
    r"""Lee una variable de usuario persistente (HKCU\Environment). '' si no existe."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_QUERY_VALUE) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value)
    except (FileNotFoundError, OSError):
        return ""


def delete_env_vars(names: list[str] | None = None) -> int:
    """Borra variables de usuario persistentes. Devuelve cuántas borró."""
    names = names or ENV_VARS
    removed = 0
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_SET_VALUE) as key:
        for name in names:
            try:
                winreg.DeleteValue(key, name)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                pass
    if removed:
        _broadcast_env_change()
    return removed


# --- Conteo de procesos del navegador (WMI) ------------------------------
def count_browser_processes(proc_name: str, cmdline_substr: str) -> int:
    """Cuántos procesos `proc_name` tienen `cmdline_substr` en su línea de comando."""
    try:
        import win32com.client  # type: ignore
        wmi = win32com.client.GetObject("winmgmts:")
        q = f"SELECT CommandLine FROM Win32_Process WHERE Name='{proc_name}'"
        n = 0
        for p in wmi.ExecQuery(q):
            cl = p.CommandLine or ""
            if cmdline_substr in cl:
                n += 1
        return n
    except Exception as exc:
        log.warning("no se pudo contar procesos: %s", exc)
        return 0


def kill_browser_processes(proc_name: str, cmdline_substr: str) -> int:
    """
    Mata los procesos `proc_name` cuya línea de comando contenga `cmdline_substr`
    (el navegador del bot, identificado por su --user-data-dir). Python puro vía
    WMI; matar el padre arrastra a los hijos, así que los PID ya muertos se
    ignoran en silencio. Devuelve cuántos se intentaron matar.
    """
    try:
        import win32com.client  # type: ignore
        wmi = win32com.client.GetObject("winmgmts:")
        q = (f"SELECT ProcessId, CommandLine FROM Win32_Process "
             f"WHERE Name='{proc_name}'")
        killed = 0
        for p in wmi.ExecQuery(q):
            cl = p.CommandLine or ""
            if cmdline_substr in cl:
                try:
                    p.Terminate()
                    killed += 1
                except Exception:
                    pass  # ya había muerto (hijo del que matamos antes)
        return killed
    except Exception as exc:
        log.warning("no se pudieron matar procesos: %s", exc)
        return 0


# --- CLI -----------------------------------------------------------------
def _opt(args: list[str], name: str) -> str | None:
    """Valor de una opción «--nombre valor» (None si no está)."""
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return None


def _file_handler(path: str) -> logging.Handler:
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    return h


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    # El log va a stderr: en task-status el stdout debe llevar SOLO el JSON
    # (el panel lo parsea), y aún así los mensajes se ven en el log en vivo.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s",
                        handlers=[logging.StreamHandler(sys.stderr)])

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("uso: winutil.py task-install|task-uninstall|task-status|shortcut|env-set|env-get ...")
        return 2

    cmd = args[0]
    log_file = _opt(args, "--log")
    if log_file:   # proceso elevado: sin consola, el log va a un fichero
        logging.getLogger().addHandler(_file_handler(log_file))
    try:
        if cmd in ("task-install", "task-uninstall"):
            return run_task_cmd(cmd, _opt(args, "--user"),
                                task_name=_opt(args, "--name") or TASK_NAME,
                                elevated_child="--elevated" in args)
        if cmd == "task-status":
            print(json.dumps(task_status(), ensure_ascii=False))
            return 0
        if cmd == "shortcut":
            if len(args) < 4:
                print("uso: winutil.py shortcut <target> <lnk> <workdir>")
                return 2
            create_shortcut(args[1], args[2], args[3])
            return 0
        if cmd == "panel-shortcuts":
            if len(args) < 3:
                print("uso: winutil.py panel-shortcuts <target> <workdir>")
                return 2
            made = create_panel_shortcuts(args[1], args[2])
            for lnk in made:
                print(f"acceso directo: {lnk}")
            return 0 if made else 1
        if cmd == "env-set":
            if len(args) < 3:
                print("uso: winutil.py env-set <NOMBRE> <valor>")
                return 2
            set_env_var(args[1], args[2])
            log.info("variable de usuario %s = %s", args[1], args[2])
            return 0
        if cmd == "env-get":
            if len(args) < 2:
                print("uso: winutil.py env-get <NOMBRE>")
                return 2
            print(get_env_var(args[1]))
            return 0
        print(f"comando desconocido: {cmd}")
        return 2
    except Exception as exc:
        log.exception("winutil falló: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
