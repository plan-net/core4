"""Haertung der Anmeldung: Geheimnisse duerfen nicht ins Log, fremde Felder in sys.role."""
import pytest
import core4.api.v1.request.role.model
from tests.api.test_test import setup, core4api, mongodb

_ = setup
_ = core4api
_ = mongodb


async def test_reset_token_nicht_im_log(core4api, mongodb):
    await core4api.login()
    rv = await core4api.post("/core4/api/v1/roles", json=dict(
        name="resetuser", realname="r", passwd="pw-reset-1",
        email="reset@example.com", perm=["api://core4.api.v1"]))
    assert rv.code == 200
    core4api.token = None
    mongodb["sys.log"].delete_many({})          # nur Zeilen aus dem Reset betrachten
    rv = await core4api.put("/core4/api/v1/login?email=reset@example.com")
    assert rv.code == 200
    alle = [d.get("message", "") for d in mongodb["sys.log"].find({})]
    assert any("reset" in m for m in alle), "keine Reset-Zeile im Log, Test greift nicht"
    # Kein JWT (beginnt mit "eyJ") in irgendeiner Logzeile
    mit_token = [m for m in alle if "eyJ" in m]
    assert not mit_token, "Reset-Token steht im Log: %d Zeile(n)" % len(mit_token)


def test_fremdes_feld_in_sys_role_bricht_das_laden():
    """Belegt, warum MFA-Daten NICHT in sys.role stehen duerfen:
    CoreRole wirft bei unbekannten Feldern einen KeyError."""
    with pytest.raises(KeyError):
        core4.api.v1.request.role.model.CoreRole(
            name="x", email="x@example.com", password="p", mfa_required=True)


async def test_fremdes_feld_im_dokument_sperrt_die_anmeldung(core4api, mongodb):
    """Echter Ladeweg: ein zusaetzliches Feld im sys.role-Dokument (wie es eine
    neuere Version schreiben wuerde) laesst die Anmeldung dieses Kontos scheitern.
    Darum liegen MFA-Daten in eigenen Sammlungen (sys.mfa, sys.passkey)."""
    await core4api.login()
    rv = await core4api.post("/core4/api/v1/roles", json=dict(
        name="feldtest", realname="f", passwd="pw-feld-1",
        email="feld@example.com", perm=["api://core4.api.v1"]))
    assert rv.code == 200
    core4api.token = None
    rv = await core4api.get("/core4/api/v1/login?username=feldtest&password=pw-feld-1")
    assert rv.code == 200
    mongodb["sys.role"].update_one({"name": "feldtest"}, {"$set": {"mfa_required": True}})
    core4api.token = None
    rv = await core4api.get("/core4/api/v1/login?username=feldtest&password=pw-feld-1")
    assert rv.code != 200
