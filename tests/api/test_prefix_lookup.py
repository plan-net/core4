"""Konto-Suche per Praefix: Ein Token oder Login fuer "max" darf nie das Konto "maxim" laden."""
from tests.api.test_test import setup, core4api

_ = setup
_ = core4api


async def _anlegen(api, name, pw):
    rv = await api.post("/core4/api/v1/roles", json=dict(
        name=name, realname=name, passwd=pw, email=name + "@example.com",
        perm=["api://core4.api.v1"]))
    assert rv.code == 200, rv.body


async def test_token_laedt_exakt_das_konto(core4api):
    await core4api.login()
    # "maxim" zuerst anlegen, damit es bei einer Praefix-Suche zuerst gefunden wird
    await _anlegen(core4api, "maxim", "pw-maxim")
    await _anlegen(core4api, "max", "pw-max")
    await core4api.login("max", "pw-max")
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 200
    assert rv.json()["data"]["name"] == "max"


async def test_login_mit_praefix_namen_scheitert(core4api):
    await core4api.login()
    await _anlegen(core4api, "maxim", "pw-maxim")
    # "max" existiert nicht; mit dem Passwort von "maxim" darf keine Anmeldung gelingen
    core4api.token = None   # sonst schickt der Test-Client das Admin-Token mit
    rv = await core4api.get("/core4/api/v1/login?username=max&password=pw-maxim")
    assert rv.code == 401
