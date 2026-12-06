"""Sin sesión, la web nueva de Rewards redirige al inicio de sesión de Microsoft
(login.live.com/oauth20_authorize…). Antes eso contaba como «sesión activa» y el
bot hacía la corrida entera sin cuenta."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

_BOT = Path(__file__).resolve().parent.parent / "ms_rewards"
if str(_BOT) not in sys.path:
    sys.path.append(str(_BOT))  # al final: ms_rewards/selectors.py no tapa la stdlib

import dashboard_api  # noqa: E402
import login  # noqa: E402
import run  # noqa: E402

OAUTH = ("https://login.live.com/oauth20_authorize.srf?client_id=x"
         "&redirect_uri=https%3a%2f%2frewards.bing.com%2fauth%2fcallback")


def test_reconoce_la_pagina_de_inicio_de_sesion():
    assert login.on_login_page(OAUTH)
    assert login.on_login_page("https://login.microsoftonline.com/common/oauth2")
    assert not login.on_login_page("https://rewards.bing.com/dashboard")
    # El parámetro redirect_uri no engaña: cuenta el host.
    assert not login.on_login_page("https://rewards.bing.com/?r=https://login.live.com/")
    assert not login.on_login_page("")


class _Page:
    def __init__(self, url):
        self.url = url

    async def query_selector(self, _sel):
        return None     # ni botón de «Iniciar sesión» de Rewards ni UI de cuenta


def test_en_login_live_no_hay_sesion():
    assert asyncio.run(login._is_signed_in(_Page(OAUTH))) is False
    # En Rewards, sin botón de login visible, se sigue asumiendo sesión.
    assert asyncio.run(login._is_signed_in(_Page("https://rewards.bing.com/"))) is True


def test_comprobacion_de_sesion_falla_en_login_live(monkeypatch):
    async def goto(page, url, **_k):
        page.url = OAUTH     # Rewards redirige solo al inicio de sesión
        return True

    async def nap(*_a, **_k):
        return None
    monkeypatch.setattr(login, "safe_goto", goto)
    monkeypatch.setattr(login, "sleep_jitter", nap)

    class _Ctx:
        pages = [_Page("about:blank")]
    assert asyncio.run(login.is_session_alive(_Ctx())) is False


# --- «Cambiar cuenta»: detectar el login aunque la API no responda --------
class _Resp:
    def __init__(self, url, ok=True, body="", data=None):
        self.url, self.ok, self._body, self._data = url, ok, body, data

    async def text(self):
        return self._body

    async def json(self):
        if self._data is None:
            raise ValueError("no es JSON")
        return self._data


def _earn_html(balance):
    row = "1:" + json.dumps(["$", "$L1", None, {"balance": balance, "level": 1}]) + "\n"
    return f"<script>self.__next_f.push([1,{json.dumps(row)}])</script>"


class _Ctx:
    def __init__(self, api, earn):
        self.request = self
        self._r = {login.REWARDS_API: api, dashboard_api.EARN_URL: earn}

    async def get(self, url, **_k):
        return self._r[url]


def test_cambiar_cuenta_detecta_sesion_por_earn_si_la_api_falla():
    api_caida = _Resp(login.REWARDS_API, ok=False)
    con_sesion = _Ctx(api_caida, _Resp(dashboard_api.EARN_URL, body=_earn_html(4321)))
    assert asyncio.run(login._api_signed_in(con_sesion)) is True
    sin_sesion = _Ctx(api_caida, _Resp(OAUTH, body="<html>Iniciar sesión</html>"))
    assert asyncio.run(login._api_signed_in(sin_sesion)) is False
    api_ok = _Resp(login.REWARDS_API, data={"dashboard": {"userStatus": {"availablePoints": 7}}})
    assert asyncio.run(login._api_signed_in(_Ctx(api_ok, None))) is True


# --- Sin sesión en el PC, la app de Bing se hace igual ---------------------
def test_app_pendiente_hoy():
    today = "2026-12-06"
    assert run.app_pending_today({}, today)
    assert run.app_pending_today({"app": {"date": "2026-12-05", "checkin": "ok",
                                          "read_status": "ok"}}, today)
    hecha = {"date": today, "linked": True, "checkin": "done", "read_status": "ok"}
    assert not run.app_pending_today({"app": hecha}, today)
    assert run.app_pending_today({"app": {**hecha, "read_status": "incomplete"}}, today)
    assert not run.app_pending_today({"app": {"date": today, "linked": False}}, today)


def test_sin_sesion_hace_la_app_una_vez(monkeypatch):
    import logging

    import app_rewards
    import config
    import runstate
    state, calls = {}, []

    async def app(context=None, *, done_today=None):
        calls.append((context, done_today))
        return {"linked": True, "checkin": {"status": "ok"},
                "read": {"status": "ok", "progress": [30, 30]}}
    monkeypatch.setattr(config, "APP_ACTIVITIES", True)
    monkeypatch.setattr(app_rewards, "run_app_activities", app)
    monkeypatch.setattr(runstate, "read", lambda: dict(state))
    monkeypatch.setattr(runstate, "write", lambda **f: state.update(f))
    log = logging.getLogger("t")
    run._app_without_session(log)
    run._app_without_session(log)       # reintento de la tarea: ya está hecha
    assert calls == [(None, False)]
    assert state["app"]["checkin"] == "ok" and state["app"]["read"] == [30, 30]
