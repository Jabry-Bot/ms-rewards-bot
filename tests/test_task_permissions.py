"""Tarea programada creada por el instalador (que corre como administrador): el
panel, sin permisos de administrador, recibía E_ACCESSDENIED al registrarla o
quitarla."""
from __future__ import annotations

import sys
from pathlib import Path

_BOT = Path(__file__).resolve().parent.parent / "ms_rewards"
if str(_BOT) not in sys.path:
    sys.path.append(str(_BOT))  # al final: ms_rewards/selectors.py no tapa la stdlib

import pytest  # noqa: E402

import winutil  # noqa: E402


class _ComError(Exception):
    """Misma forma que pywintypes.com_error."""


# Tal cual sale en la captura: DISP_E_EXCEPTION con E_ACCESSDENIED dentro.
DENIED = _ComError(-2147352567, "Ocurrió una excepción.",
                   (0, None, None, None, 0, -2147024891), None)
NOT_FOUND = _ComError(-2147352567, "Ocurrió una excepción.",
                      (0, None, None, None, 0, -2147024894), None)


def test_reconoce_acceso_denegado():
    assert winutil.is_access_denied(DENIED)
    assert winutil.is_access_denied(_ComError(winutil.E_ACCESSDENIED, "x", None, None))
    assert winutil.is_access_denied(PermissionError())
    assert not winutil.is_access_denied(NOT_FOUND)
    assert not winutil.is_access_denied(ValueError("x"))


def test_sddl_da_control_al_usuario():
    sddl = winutil.task_sddl("S-1-5-21-1-2-3-1001")
    assert "(A;;FA;;;S-1-5-21-1-2-3-1001)" in sddl
    assert "(A;;FA;;;BA)" in sddl and "(A;;FA;;;SY)" in sddl


def test_tarea_al_dia():
    kw = dict(user="EQUIPO\\Ana", exes=("C:/b/.venv/Scripts/pythonw.exe",),
              run_py="C:/b/run.py")
    desc = f"Jab-rewards [{winutil.TASK_SCHEMA}]"
    args = '"C:/b/run.py" --scheduled'
    assert winutil.task_matches(desc, "ana", "C:/B/.venv/Scripts/pythonw.exe", args, **kw)
    assert not winutil.task_matches("Jab-rewards [v1]", "ana",
                                    "C:/b/.venv/Scripts/pythonw.exe", args, **kw)
    assert not winutil.task_matches(desc, "otro", "C:/b/.venv/Scripts/pythonw.exe", args, **kw)
    assert not winutil.task_matches(desc, "ana", "C:/vieja/pythonw.exe", args, **kw)


@pytest.fixture
def fake(monkeypatch):
    calls = {"install": 0, "elevated": []}

    def install(name=winutil.TASK_NAME, **_k):
        calls["install"] += 1
        raise DENIED

    def elevated(args, timeout_s=300):
        calls["elevated"].append(args)
        return 0
    monkeypatch.setattr(winutil, "install_task", install)
    monkeypatch.setattr(winutil, "run_elevated", elevated)
    return calls


def test_registrar_no_pide_admin_si_la_tarea_ya_esta_bien(fake, monkeypatch):
    monkeypatch.setattr(winutil, "task_is_current", lambda *a, **k: True)
    assert winutil.run_task_cmd("task-install", "EQUIPO\\ana") == 0
    assert fake["elevated"] == []


def test_registrar_pide_admin_si_hay_que_cambiarla(fake, monkeypatch):
    monkeypatch.setattr(winutil, "task_is_current", lambda *a, **k: False)
    assert winutil.run_task_cmd("task-install", "EQUIPO\\ana") == 0
    assert fake["elevated"] == [["task-install", "--user", "EQUIPO\\ana",
                                 "--name", winutil.TASK_NAME]]


def test_el_proceso_elevado_no_vuelve_a_elevarse(fake, monkeypatch):
    monkeypatch.setattr(winutil, "task_is_current", lambda *a, **k: False)
    with pytest.raises(_ComError):
        winutil.run_task_cmd("task-install", "EQUIPO\\ana", elevated_child=True)
    assert fake["elevated"] == []


def test_quitar_tarea_denegada_no_dice_que_no_existia(monkeypatch):
    class _Root:
        def DeleteTask(self, *_a):
            raise DENIED

    class _Svc:
        def GetFolder(self, _p):
            return _Root()
    monkeypatch.setattr(winutil, "_scheduler", lambda: _Svc())
    with pytest.raises(_ComError):
        winutil.uninstall_task()
    _Root.DeleteTask = lambda self, *_a: (_ for _ in ()).throw(NOT_FOUND)
    assert winutil.uninstall_task() is False


def test_cli_pasa_usuario_y_nombre(monkeypatch):
    seen = {}
    monkeypatch.setattr(winutil, "run_task_cmd",
                        lambda cmd, user, **k: seen.update(cmd=cmd, user=user, **k) or 0)
    rc = winutil.main(["task-install", "--user", "EQUIPO\\ana", "--name", "X", "--elevated"])
    assert rc == 0 and seen == {"cmd": "task-install", "user": "EQUIPO\\ana",
                                "task_name": "X", "elevated_child": True}
