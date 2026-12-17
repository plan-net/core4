#
# Copyright 2018 Plan.Net Business Intelligence GmbH & Co. KG
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Second-factor (TOTP) endpoints for the core4 login.

* ``POST /core4/api/v1/mfa/verify`` exchanges the short-lived ``mfa``
  intermediate token (issued by :class:`.LoginHandler` after a correct
  password) plus a TOTP code for a full access token.
* ``POST /core4/api/v1/mfa/enroll/verify`` finishes the first-time setup: it
  takes the short-lived ``enroll`` token (also issued by the login after a
  correct password when the account has ``enroll_required``) plus a TOTP code,
  switches ``mfa_required`` on and returns a full access token.

Both run without a prior session (``protected = False``); they authenticate
with their own single-purpose token and check its ``purpose`` themselves.

The per-account state lives in ``sys.mfa`` (see :mod:`core4.util.mfa`).
"""
import re

from tornado.web import HTTPError

import core4.util.mfa
import core4.util.node
from core4.api.v1.request.main import CoreRequestHandler
from core4.api.v1.request.role.model import CoreRole


async def _load_user(handler, token, want_purpose):
    """
    Shared front door for both endpoints: parse a single-purpose token, check
    its purpose and load the account.

    :return: ``(user, mfa_doc, coll)``
    :raises HTTPError: 401 on a wrong/expired token or unknown account
    """
    payload = handler.parse_token(token)  # {} on expired; 500 on forged
    if payload.get("purpose") != want_purpose:
        handler.logger.warning("mfa rejected: purpose [%s] != [%s]",
                               payload.get("purpose"), want_purpose)
        raise HTTPError(401)
    name = payload.get("name")
    if not name:
        raise HTTPError(401)
    username = re.compile("^" + re.escape(name) + "$", re.IGNORECASE)
    user = await CoreRole.find_one(name=username)
    if user is None:
        handler.logger.warning("mfa: user [%s] not found", name)
        raise HTTPError(401)
    coll = handler.config.sys.mfa.connect_async()
    mfa_doc = await core4.util.mfa.load(coll, user._id)
    return user, mfa_doc, coll


class MfaVerifyHandler(CoreRequestHandler):
    """
    Second step of the login: exchange the ``mfa`` intermediate token and a
    TOTP code for a full access token.
    """
    title = "MFA Verify Handler"
    author = "mra"
    protected = False

    async def post(self):
        """
        Methods:
            POST /core4/api/v1/mfa/verify

        Parameters:
            - mfa_token (str): the intermediate token from ``/login``
            - code (str): a TOTP code

        Returns:
            data element with the full access ``token``

        Raises:
            401: Unauthorized (wrong/expired token or code, or account locked)
        """
        mfa_token = self.get_argument("mfa_token", default=None)
        code = self.get_argument("code", default=None)
        if not mfa_token or not code:
            raise HTTPError(400)
        user, mfa_doc, coll = await _load_user(self, mfa_token, "mfa")
        if not core4.util.mfa.requires_mfa(mfa_doc):
            self.logger.warning("mfa verify: account [%s] has no mfa",
                                user.name)
            raise HTTPError(401)
        if core4.util.mfa.is_locked(mfa_doc):
            self.logger.warning("mfa verify: account [%s] is locked",
                                user.name)
            raise HTTPError(401)

        secret = core4.util.mfa.decrypt_secret(
            self.config.api.mfa.secret_key, mfa_doc["totp_secret"])
        step = core4.util.mfa.verify_totp(
            secret, code, window=self.config.api.mfa.window)
        if step is None or not await core4.util.mfa.record_success(
                coll, user._id, step):
            locked = await core4.util.mfa.record_failure(
                coll, user._id,
                self.config.api.mfa.max_attempts,
                self.config.api.mfa.lockout)
            self.logger.warning("mfa verify failed for [%s]%s", user.name,
                                " (now locked)" if locked else "")
            raise HTTPError(401)

        token = self.create_token(user.name, amr=["pwd", "otp"])
        self.current_user = user.name
        await user.login()
        self.logger.info("mfa verify ok for [%s]", user.name)
        return self.reply({"token": token})


class MfaEnrollVerifyHandler(CoreRequestHandler):
    """
    Finish first-time TOTP setup from the login page: take the ``enroll`` token
    and a TOTP code, switch ``mfa_required`` on and return a full access token.
    """
    title = "MFA Enroll Verify Handler"
    author = "mra"
    protected = False

    async def post(self):
        """
        Methods:
            POST /core4/api/v1/mfa/enroll/verify

        Parameters:
            - enroll_token (str): the setup token from ``/login``
            - code (str): a TOTP code from the authenticator app

        Returns:
            data element with the full access ``token``

        Raises:
            401: Unauthorized (wrong/expired token or code)
        """
        enroll_token = self.get_argument("enroll_token", default=None)
        code = self.get_argument("code", default=None)
        if not enroll_token or not code:
            raise HTTPError(400)
        user, mfa_doc, coll = await _load_user(self, enroll_token, "enroll")
        if not mfa_doc or not mfa_doc.get("totp_secret"):
            self.logger.warning("enroll verify: no pending secret for [%s]",
                                user.name)
            raise HTTPError(401)

        secret = core4.util.mfa.decrypt_secret(
            self.config.api.mfa.secret_key, mfa_doc["totp_secret"])
        step = core4.util.mfa.verify_totp(
            secret, code, window=self.config.api.mfa.window)
        if step is None:
            self.logger.warning("enroll verify: wrong code for [%s]",
                                user.name)
            raise HTTPError(401)
        # mfa_required an, enroll_required aus, enrolled gesetzt. last_step
        # bewusst NICHT auf den Bestaetigungs-Schritt (sonst blockiert der
        # Replay-Schutz den ersten Login im selben 30-s-Fenster).
        await coll.update_one(
            {"_id": user._id},
            {"$set": {"enrolled": True, "mfa_required": True,
                      "enroll_required": False,
                      "updated": core4.util.node.mongo_now()}})
        token = self.create_token(user.name, amr=["pwd", "otp"])
        self.current_user = user.name
        await user.login()
        self.logger.info("mfa enrollment finished for [%s], mfa_required on",
                         user.name)
        return self.reply({"token": token})


class MfaAdminHandler(CoreRequestHandler):
    """
    Admin management of an account's MFA (second factor). Admin only.

    This drives what the roles widget will later offer per account. The secret
    and the account's role document are never touched here (MFA state lives in
    ``sys.mfa``).
    """
    title = "MFA Admin Handler"
    author = "mra"

    async def post(self):
        """
        Methods:
            POST /core4/api/v1/mfa/admin

        Parameters:
            - user (str): the account name
            - action (str): ``require_enroll`` (force TOTP setup at next
              login), ``reset`` (remove MFA, back to password only) or
              ``status``

        Raises:
            403: not an administrator
            400/404: bad action or unknown account
        """
        if not self.user or not await self.user.is_admin():
            raise HTTPError(403)
        name = self.get_argument("user", default=None)
        action = self.get_argument("action", default=None)
        if not name or action not in (
                "require_enroll", "reset", "status", "logout"):
            raise HTTPError(400)
        username = re.compile("^" + re.escape(name) + "$", re.IGNORECASE)
        target = await CoreRole.find_one(name=username)
        if target is None:
            raise HTTPError(404)
        coll = self.config.sys.mfa.connect_async()
        now = core4.util.node.mongo_now()

        if action == "status":
            doc = await core4.util.mfa.load(coll, target._id) or {}
            return self.reply({
                "user": target.name,
                "enroll_required": bool(doc.get("enroll_required")),
                "enrolled": bool(doc.get("enrolled")),
                "mfa_required": bool(doc.get("mfa_required")),
                "service": bool(doc.get("service")),
                "locked_until": doc.get("locked_until"),
            })
        if action in ("require_enroll", "reset"):
            # Beides setzt das Konto auf Neu-Einrichtung: altes TOTP-Geheimnis
            # weg, enroll_required an. "reset" (Geraet verloren) laesst das
            # Konto NICHT auf Passwort-only fallen, sondern erzwingt einen
            # neuen QR beim naechsten Login.
            await coll.update_one(
                {"_id": target._id},
                {"$set": {"enroll_required": True, "enrolled": False,
                          "mfa_required": False, "attempts": 0,
                          "locked_until": None, "updated": now},
                 "$unset": {"totp_secret": "", "last_step": ""},
                 "$setOnInsert": {"created": now}},
                upsert=True)
            self.logger.info("admin [%s] %s for [%s]",
                             self.user.name, action, target.name)
            return self.reply("OK")
        if action == "logout":
            # Zwangsabmelden: Sperrmarke setzen. Jedes Token, das vor jetzt
            # ausgestellt wurde, wird ab sofort abgelehnt (siehe
            # core4.util.mfa.revoked in verify_user).
            await coll.update_one(
                {"_id": target._id},
                {"$set": {"token_epoch": core4.util.node.now().timestamp(),
                          "updated": now},
                 "$setOnInsert": {"created": now}},
                upsert=True)
            self.logger.info("admin [%s] forced logout for [%s]",
                             self.user.name, target.name)
            return self.reply("OK")
        # unerreichbar: alle Aktionen oben behandelt
        raise HTTPError(400)


class MfaManageHandler(CoreRequestHandler):
    """
    Admin page to manage accounts' second factor (cop only).

    ``GET`` renders the HTML page; ``GET ?data=1`` returns the account list as
    JSON. The page's buttons call :class:`.MfaAdminHandler` (``/mfa/admin``).
    """
    title = "MFA Management"
    author = "mra"

    async def get(self):
        if not self.user or not await self.user.is_admin():
            raise HTTPError(403)
        if self.get_argument("data", default=None):
            return self.reply(await self._list())
        return self.render("template/mfa_manage.html")

    async def _list(self):
        role_coll = self.config.sys.role.connect_async()
        mfa_coll = self.config.sys.mfa.connect_async()
        audit_coll = self.config.sys.auth_audit.connect_async()
        rows = []
        cursor = role_coll.find({}, projection={
            "name": 1, "realname": 1, "email": 1, "password": 1,
            "is_active": 1, "perm": 1})
        async for r in cursor:
            # nur Personen (E-Mail+Passwort, aktiv); reine Rollen loggen sich
            # nicht ein und sind nicht betroffen.
            if not (r.get("email") and r.get("password")
                    and r.get("is_active")):
                continue
            m = await mfa_coll.find_one({"_id": r["_id"]}) or {}
            a = await audit_coll.find_one({"_id": r["name"]}) or {}
            if m.get("service"):
                state = "service"
            elif m.get("enrolled"):
                state = "enrolled"
            elif m.get("enroll_required"):
                state = "enroll_required"
            elif m:
                state = "angelegt"
            else:
                state = "kein MFA"
            rows.append({
                "name": r["name"],
                "realname": r.get("realname", ""),
                "cop": "cop" in (r.get("perm") or []),
                "state": state,
                "last_method": a.get("last_method") or "",
            })
        rows.sort(key=lambda x: x["name"])
        return {"users": rows}
