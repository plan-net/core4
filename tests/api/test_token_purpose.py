"""Zweck (purpose) im Token.

Alle Tokens werden mit demselben Schluessel signiert. Ohne Zweck wuerde ein
Zwischen-Token (z. B. "Passwort stimmt, zweiter Faktor fehlt noch") an mehreren
Stellen zum Vollzugriff: an einem geschuetzten Endpunkt, bei der Token-Erneuerung
und beim Abschluss des Passwort-Resets. Diese Tests belegen die Grenze:

* ein Token mit Zweck != "access" authentifiziert KEINEN geschuetzten Endpunkt,
* der Reset-Abschluss akzeptiert NUR ein Token mit Zweck "reset",
* die normale Anmeldung bleibt unveraendert (Regression),
* der volle Reset-Weg funktioniert weiter.
"""
import datetime
import jwt
import pytest
import core4.base.main
from tests.api.test_test import setup, core4api, mongodb

_ = setup
_ = core4api
_ = mongodb


def _secret_alg():
    c = core4.base.main.CoreBase().config
    return c.api.token.secret, c.api.token.algorithm


def _mint(name, purpose=None, secs=60):
    """Baut ein Token wie der Server, optional mit Zweck."""
    secret, alg = _secret_alg()
    payload = {
        "name": name,
        "timestamp": datetime.datetime.utcnow().timestamp(),
        "exp": datetime.datetime.utcnow() + datetime.timedelta(seconds=secs),
    }
    if purpose is not None:
        payload["purpose"] = purpose
    t = jwt.encode(payload, secret, alg)
    return t.decode() if isinstance(t, bytes) else t


async def test_mfa_token_kein_vollzugriff(core4api):
    """Ein Token mit Zweck 'mfa' darf keinen geschuetzten Endpunkt oeffnen."""
    await core4api.login()                      # legt admin an / sichert Betrieb
    core4api.token = _mint("admin", purpose="mfa")
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 401, \
        "mfa-Token wurde als Vollzugriff akzeptiert (code %s)" % rv.code


async def test_enroll_token_kein_vollzugriff(core4api):
    await core4api.login()
    core4api.token = _mint("admin", purpose="enroll")
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 401


async def test_access_token_schliesst_keinen_reset_ab(core4api, mongodb):
    """Der Reset-Abschluss darf nur ein Token mit Zweck 'reset' annehmen,
    nicht ein volles Zugangs-Token. Sonst koennte jeder Angemeldete mit
    seinem eigenen Token ein fremdes (oder eigenes) Passwort neu setzen."""
    await core4api.login()
    # ein volles Zugangs-Token fuer admin
    acc = _mint("admin", purpose="access")
    rv = await core4api.put(
        "/core4/api/v1/login?token=%s&password=neu-via-access" % acc)
    assert rv.code != 200, \
        "Reset-Abschluss akzeptierte ein Zugangs-Token (code %s)" % rv.code
    # admin-Passwort darf unveraendert sein: alte Anmeldung geht noch
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/login?username=admin&password=hans")
    assert rv.code == 200, "admin-Passwort wurde durch ein Zugangs-Token geaendert"


async def test_normaler_login_unveraendert(core4api):
    """Regression: die uebliche Anmeldung liefert ein Token, das geschuetzte
    Endpunkte oeffnet (Zweck 'access' oder gar keiner bei Altbestand)."""
    await core4api.login()
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 200


async def test_voller_reset_weg_funktioniert(core4api, mongodb):
    """Der komplette Reset-Weg mit korrektem Zweck bleibt moeglich."""
    await core4api.login()
    rv = await core4api.post("/core4/api/v1/roles", json=dict(
        name="zweckuser", realname="z", passwd="pw-zweck-1",
        email="zweck@example.com", perm=["api://core4.api.v1"]))
    assert rv.code == 200
    core4api.token = None
    # Reset anstossen
    rv = await core4api.put("/core4/api/v1/login?email=zweck@example.com")
    assert rv.code == 200
    # Token aus dem eingereihten Mail-Job holen
    job = mongodb["sys.queue"].find_one(
        {"name": {"$regex": "Email|Mail"}}, sort=[("_id", -1)])
    assert job is not None, "kein Mail-Job eingereiht"
    args = job.get("args") or {}
    token = args.get("token")
    assert token, "kein Reset-Token im Job-Argument"
    # Zweck des Reset-Tokens muss 'reset' sein
    secret, alg = _secret_alg()
    payload = jwt.decode(token, key=secret, algorithms=[alg])
    assert payload.get("purpose") == "reset", \
        "Reset-Token traegt nicht Zweck 'reset': %r" % payload.get("purpose")
    # Abschluss mit diesem Token setzt das Passwort
    rv = await core4api.put(
        "/core4/api/v1/login?token=%s&password=pw-zweck-2" % token)
    assert rv.code == 200
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/login?username=zweckuser&password=pw-zweck-2")
    assert rv.code == 200
