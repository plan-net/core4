"""Zweiter Faktor (TOTP) in der Core4-Anmeldung.

Der Ablauf, beide Stufen auf der Login-Seite:

* Admin schaltet an einem Konto ``enroll_required``.
* Naechster Login: Passwort richtig -> der Server liefert statt eines vollen
  Tokens QR-Daten und ein ``enroll_token``. Ein Code an /mfa/enroll/verify
  schliesst die Einrichtung ab und schaltet ``mfa_required`` an.
* Danach: Passwort richtig -> ``mfa_token`` (kein Vollzugriff). Ein Code an
  /mfa/verify tauscht es gegen ein volles Zugangs-Token mit ``amr``.

Belegt wird:
* Einrichtung auf der Login-Seite und voller zweistufiger Login,
* Passwort allein oeffnet KEINEN geschuetzten Endpunkt,
* ein altes Passwort-Token (amr nur "pwd") wird nach mfa_required abgelehnt,
* falscher Code -> 401, derselbe Code nicht zweimal (Replay),
* Sperre nach zu vielen Fehlversuchen,
* Maschinenkonto (service) ohne zweiten Faktor,
* normaler Login ohne MFA bleibt unveraendert.
"""
import datetime
import os

import jwt
import pyotp
import pytest
from bson.objectid import ObjectId

import core4.base.main
from tests.api.test_test import setup, core4api, mongodb

_ = setup
_ = core4api
_ = mongodb


@pytest.fixture(autouse=True)
def mfa_key():
    # Ohne Schluessel ist die Einrichtung gesperrt (gewollt, Repo ist public).
    os.environ["CORE4_OPTION_api__mfa__secret_key"] = "test-mfa-key-0123456789"
    yield
    os.environ.pop("CORE4_OPTION_api__mfa__secret_key", None)


def _secret_alg():
    c = core4.base.main.CoreBase().config
    return c.api.token.secret, c.api.token.algorithm


def _mint(name, purpose="access", amr=None, secs=60):
    """Baut ein Token wie der Server, fuer die Negativ-Tests."""
    secret, alg = _secret_alg()
    payload = {
        "name": name,
        "purpose": purpose,
        "timestamp": datetime.datetime.utcnow().timestamp(),
        "exp": datetime.datetime.utcnow() + datetime.timedelta(seconds=secs),
    }
    if amr is not None:
        payload["amr"] = amr
    t = jwt.encode(payload, secret, alg)
    return t.decode() if isinstance(t, bytes) else t


async def _make_user(core4api, name="mfauser", pw="password"):
    await core4api.login()
    rv = await core4api.post("/core4/api/v1/roles", json=dict(
        name=name, realname="mfa test", passwd=pw,
        email="%s@user.com" % name, perm=["api://core4.api.v1"]))
    assert rv.code == 200
    return rv.json()["data"]["_id"]


async def _enroll(core4api, mongodb, name="mfauser", pw="password"):
    """Legt den Nutzer an, schaltet enroll_required und richtet TOTP ueber den
    Login-Seiten-Flow ein. Gibt (user_id, secret) zurueck. mfa_required ist
    danach an."""
    user_id = await _make_user(core4api, name, pw)
    mongodb["sys.mfa"].update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"enroll_required": True}}, upsert=True)
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/login?username=%s&password=%s" % (name, pw))
    assert rv.code == 200
    data = rv.json()["data"]
    assert data.get("enroll_required") is True
    assert data.get("token") is None, "Einrichtung gab schon ein volles Token"
    secret = data["secret"]
    etoken = data["enroll_token"]
    code = pyotp.TOTP(secret).now()
    rv = await core4api.post("/core4/api/v1/mfa/enroll/verify",
                             json={"enroll_token": etoken, "code": code})
    assert rv.code == 200, "enroll/verify fehlgeschlagen: %s" % rv.json()
    assert rv.json()["data"]["token"]
    core4api.token = None
    return user_id, secret


async def test_einrichtung_auf_login_seite(core4api, mongodb):
    """Erst-Einrichtung liefert direkt ein nutzbares Vollzugriff-Token."""
    _, secret = await _enroll(core4api, mongodb, "mfauser", "password")
    # das Token aus enroll/verify ist bereits voll -> gegenprobe per neuem Login
    rv = await core4api.get(
        "/core4/api/v1/login?username=mfauser&password=password")
    assert rv.json()["data"].get("mfa_required") is True


async def test_voller_zweistufiger_login(core4api, mongodb):
    _, secret = await _enroll(core4api, mongodb, "mfauser", "password")
    # Passwort allein -> Zwischen-Token, KEIN volles Token
    rv = await core4api.get(
        "/core4/api/v1/login?username=mfauser&password=password")
    assert rv.code == 200
    data = rv.json()["data"]
    assert data.get("mfa_required") is True
    assert data.get("token") is None, "Passwort allein gab ein volles Token"
    mfa_token = data["mfa_token"]
    # Zweiter Faktor -> volles Token
    code = pyotp.TOTP(secret).now()
    rv = await core4api.post("/core4/api/v1/mfa/verify",
                             json={"mfa_token": mfa_token, "code": code})
    assert rv.code == 200, "mfa verify schlug fehl (%s)" % rv.code
    token = rv.json()["data"]["token"]
    assert token
    core4api.token = token
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 200
    assert rv.json()["data"]["name"] == "mfauser"


async def test_passwort_allein_kein_zugriff(core4api, mongodb):
    """Ein reines Passwort (Parameter) darf an einem geschuetzten Endpunkt
    keinen Zugriff geben, sobald MFA an ist."""
    await _enroll(core4api, mongodb, "mfauser", "password")
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/profile?username=mfauser&password=password")
    assert rv.code == 401


async def test_altes_passwort_token_abgelehnt(core4api, mongodb):
    """Ein Zugangs-Token ohne zweiten Faktor (amr nur 'pwd') wird nach dem
    Einschalten von mfa_required abgelehnt."""
    await _enroll(core4api, mongodb, "mfauser", "password")
    core4api.token = _mint("mfauser", purpose="access", amr=["pwd"])
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 401


async def test_falscher_code_und_replay(core4api, mongodb):
    _, secret = await _enroll(core4api, mongodb, "mfauser", "password")

    async def _mfa_token():
        rv = await core4api.get(
            "/core4/api/v1/login?username=mfauser&password=password")
        return rv.json()["data"]["mfa_token"]

    # falscher Code -> 401
    rv = await core4api.post("/core4/api/v1/mfa/verify",
                             json={"mfa_token": await _mfa_token(),
                                   "code": "000000"})
    assert rv.code == 401
    # richtiger Code -> 200
    code = pyotp.TOTP(secret).now()
    rv = await core4api.post("/core4/api/v1/mfa/verify",
                             json={"mfa_token": await _mfa_token(),
                                   "code": code})
    assert rv.code == 200
    # derselbe Code noch einmal -> 401 (Replay-Schutz)
    rv = await core4api.post("/core4/api/v1/mfa/verify",
                             json={"mfa_token": await _mfa_token(),
                                   "code": code})
    assert rv.code == 401, "derselbe Code wurde zweimal akzeptiert"


async def test_sperre_nach_fehlversuchen(core4api, mongodb):
    _, secret = await _enroll(core4api, mongodb, "mfauser", "password")

    async def _mfa_token():
        rv = await core4api.get(
            "/core4/api/v1/login?username=mfauser&password=password")
        return rv.json()["data"]["mfa_token"]

    for _ in range(5):
        rv = await core4api.post("/core4/api/v1/mfa/verify",
                                 json={"mfa_token": await _mfa_token(),
                                       "code": "000000"})
        assert rv.code == 401
    # jetzt gesperrt: auch ein richtiger Code wird abgelehnt
    code = pyotp.TOTP(secret).now()
    rv = await core4api.post("/core4/api/v1/mfa/verify",
                             json={"mfa_token": await _mfa_token(),
                                   "code": code})
    assert rv.code == 401, "Konto war trotz Fehlversuchen nicht gesperrt"


async def test_service_konto_ohne_zweiten_faktor(core4api, mongodb):
    """Ein Maschinenkonto (service) meldet sich mit Passwort/Token ohne
    zweiten Faktor an, auch wenn mfa_required gesetzt ist."""
    user_id = await _make_user(core4api, "svc", "password")
    mongodb["sys.mfa"].insert_one({
        "_id": ObjectId(user_id),
        "mfa_required": True,
        "enrolled": True,
        "service": True,
        "last_step": 0,
        "attempts": 0,
        "locked_until": None,
    })
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/login?username=svc&password=password")
    assert rv.code == 200
    assert rv.json()["data"]["token"], "service-Konto bekam kein volles Token"


async def test_admin_require_enroll(core4api):
    """Admin schaltet enroll_required per API; der naechste Login des Kontos
    startet dann die Einrichtung."""
    await _make_user(core4api, "flipuser", "password")  # admin bleibt angemeldet
    rv = await core4api.post("/core4/api/v1/mfa/admin",
                             json={"user": "flipuser",
                                   "action": "require_enroll"})
    assert rv.code == 200
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/login?username=flipuser&password=password")
    assert rv.json()["data"].get("enroll_required") is True


async def test_admin_reset_erzwingt_neueinrichtung(core4api, mongodb):
    """Admin-Reset loescht das alte Geheimnis und erzwingt eine neue
    Einrichtung -- das Konto faellt NICHT auf Passwort-only zurueck."""
    await _enroll(core4api, mongodb, "resetuser", "password")
    await core4api.login()  # admin
    rv = await core4api.post("/core4/api/v1/mfa/admin",
                             json={"user": "resetuser", "action": "reset"})
    assert rv.code == 200
    core4api.token = None
    rv = await core4api.get(
        "/core4/api/v1/login?username=resetuser&password=password")
    assert rv.code == 200
    data = rv.json()["data"]
    assert data.get("enroll_required") is True, \
        "Reset liess Passwort-only zu statt Neu-Einrichtung zu erzwingen"
    assert data.get("token") is None


async def test_admin_zwangsabmelden(core4api):
    """Admin-Logout macht bestehende Tokens des Kontos ungueltig; ein neuer
    Login geht wieder."""
    await _make_user(core4api, "kickuser", "password")  # admin bleibt
    await core4api.login("kickuser", "password")
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 200
    old_token = core4api.token
    # admin meldet das Konto zwangsab
    await core4api.login()
    rv = await core4api.post("/core4/api/v1/mfa/admin",
                             json={"user": "kickuser", "action": "logout"})
    assert rv.code == 200
    # altes Token gilt nicht mehr
    core4api.token = old_token
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code != 200, "altes Token nach Zwangsabmelden noch gueltig"
    # neuer Login funktioniert wieder
    await core4api.login("kickuser", "password")
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 200


async def test_admin_nur_fuer_admin(core4api):
    """Ein normales Konto darf MFA nicht administrieren."""
    await _make_user(core4api, "plainuser", "password")
    await core4api.login("plainuser", "password")
    rv = await core4api.post("/core4/api/v1/mfa/admin",
                             json={"user": "plainuser", "action": "status"})
    assert rv.code == 403


async def test_manage_liste_admin(core4api):
    """Die MFA-Admin-Seite liefert Admins die Personenliste."""
    await core4api.login()  # admin (cop)
    rv = await core4api.get("/core4/api/v1/mfa/manage?data=1")
    assert rv.code == 200
    names = [u["name"] for u in rv.json()["data"]["users"]]
    assert "admin" in names


async def test_manage_seite_rendert(core4api):
    """Die HTML-Seite selbst rendert (fange Template-Pfad-Fehler)."""
    await core4api.login()  # admin (cop)
    rv = await core4api.get("/core4/api/v1/mfa/manage")
    assert rv.code == 200


async def test_manage_nur_admin(core4api):
    """Ein normales Konto darf die MFA-Admin-Seite nicht sehen."""
    await _make_user(core4api, "plainuser3", "password")
    await core4api.login("plainuser3", "password")
    rv = await core4api.get("/core4/api/v1/mfa/manage?data=1")
    assert rv.code == 403


async def test_auth_audit_methode(core4api, mongodb):
    """Nach einer Anmeldung haelt sys.auth_audit fest, mit welchem Verfahren."""
    import core4.util.authaudit
    core4.util.authaudit._last.clear()  # Throttle-Cache fuer den Test leeren
    await core4api.login()                      # Passwort per Parameter (args)
    await core4api.get("/core4/api/v1/profile")  # Folgeanfrage per Token
    doc = mongodb["sys.auth_audit"].find_one({"_id": "admin"})
    assert doc is not None, "kein auth_audit-Eintrag"
    methods = set((doc.get("methods") or {}).keys())
    assert "args" in methods, \
        "Passwort-Login (args) nicht erfasst: %s" % methods


async def test_neuer_nutzer_default_2fa(core4api):
    """Mit api.mfa.require_new_users muss ein neu angelegtes Konto beim
    ersten Login 2FA einrichten - sonst umgeht jede Neuanlage die Pflicht."""
    os.environ["CORE4_OPTION_api__mfa__require_new_users"] = "!!bool True"
    try:
        await core4api.login()  # admin
        rv = await core4api.post("/core4/api/v1/roles", json=dict(
            name="newu", realname="neu", passwd="pw-newu-1",
            email="newu@example.com", perm=["api://core4.api.v1"]))
        assert rv.code == 200
        core4api.token = None
        rv = await core4api.get(
            "/core4/api/v1/login?username=newu&password=pw-newu-1")
        assert rv.code == 200
        assert rv.json()["data"].get("enroll_required") is True, \
            "neuer Nutzer wurde nicht auf 2FA-Einrichtung gesetzt"
    finally:
        os.environ.pop("CORE4_OPTION_api__mfa__require_new_users", None)


async def test_normaler_login_unveraendert(core4api):
    """Regression: ein Konto ohne MFA meldet sich wie bisher an und bekommt
    sofort ein volles Token."""
    await core4api.login()
    rv = await core4api.get("/core4/api/v1/profile")
    assert rv.code == 200
    rv = await core4api.get("/core4/api/v1/login?username=admin&password=hans")
    assert rv.code == 200
    assert rv.json()["data"]["token"]
