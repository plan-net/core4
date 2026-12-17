#
# Copyright 2018 Plan.Net Business Intelligence GmbH & Co. KG
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Multi-factor authentication (TOTP) support for the core4 login.

The per-account MFA state lives in its own collection ``sys.mfa`` keyed by the
role ``_id``. It is kept out of ``sys.role`` on purpose: :class:`.CoreRole`
raises ``KeyError`` on any unknown field, so an extra field in the role
document would lock the account out on every process still running the old
code (see ``docs/PLAN-PASSKEY-CORE4.md``). An account without an ``sys.mfa``
document requires no second factor, so nothing changes for existing accounts
until ``mfa_required`` is switched on per account.

The TOTP secret is encrypted at rest with a key derived from the config value
``api.mfa.secret_key``. There is deliberately no default for that key in
``core4.yaml`` (the repository is public). Enrollment refuses to run while the
key is unset.
"""
import base64
import hashlib
import secrets

import pyotp
from cryptography.fernet import Fernet, InvalidToken

import core4.util.crypt
import core4.util.node

#: ``amr`` values that count as a proven second factor in an access token
SECOND_FACTOR_AMR = {"otp", "recovery", "passkey"}

#: number of recovery (one-time) codes handed out at enrollment
RECOVERY_CODE_COUNT = 10
#: characters used for a recovery code (no easily confused glyphs)
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RECOVERY_CODE_LEN = 10


class MfaError(Exception):
    """Raised for an MFA misconfiguration, e.g. a missing encryption key."""


def _fernet(secret_key):
    """
    Build a :class:`Fernet` from the configured ``api.mfa.secret_key``.

    The configured value may be any non-empty string; it is stretched into a
    valid 32-byte Fernet key with SHA-256.
    """
    if not secret_key:
        raise MfaError(
            "api.mfa.secret_key is not set; MFA enrollment is disabled")
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(secret_key, totp_secret):
    """Encrypt a base32 TOTP secret for storage. Returns a str."""
    return _fernet(secret_key).encrypt(totp_secret.encode("utf-8")).decode(
        "utf-8")


def decrypt_secret(secret_key, blob):
    """
    Decrypt a stored TOTP secret. Raises :class:`MfaError` if the key does not
    fit the stored value (e.g. the key was rotated).
    """
    try:
        return _fernet(secret_key).decrypt(blob.encode("utf-8")).decode(
            "utf-8")
    except InvalidToken:
        raise MfaError("stored TOTP secret cannot be decrypted with the "
                       "configured key")


def new_totp_secret():
    """Return a fresh random base32 TOTP secret."""
    return pyotp.random_base32()


def provisioning_uri(totp_secret, account_name, issuer):
    """
    Return the ``otpauth://`` URI an authenticator app reads (e.g. as a QR
    code).
    """
    return pyotp.TOTP(totp_secret).provisioning_uri(
        name=account_name, issuer_name=issuer)


def current_step(for_time=None):
    """Return the current 30-second TOTP time step as an integer."""
    import time
    return int((for_time or time.time()) // 30)


def generate_recovery_codes():
    """
    Return ``(clear, hashed)``: a list of human-readable one-time codes to show
    the user once, and their :mod:`passlib` hashes to store.
    """
    clear = []
    for _ in range(RECOVERY_CODE_COUNT):
        code = "".join(secrets.choice(RECOVERY_ALPHABET)
                       for _ in range(RECOVERY_CODE_LEN))
        clear.append(code)
    hashed = [core4.util.crypt.pwd_context.hash(c) for c in clear]
    return clear, hashed


def verify_totp(totp_secret, code, window=1):
    """
    Verify a TOTP ``code`` against the secret.

    :param window: number of 30-second steps of clock drift tolerated on each
        side (``1`` means the previous, current and next code are accepted).
    :return: the matched time step (int) on success, else ``None``.
    """
    if not code or not code.strip().isdigit():
        return None
    code = code.strip()
    totp = pyotp.TOTP(totp_secret)
    now = current_step()
    for offset in range(-window, window + 1):
        step = now + offset
        if secrets.compare_digest(totp.at(step * 30), code):
            return step
    return None


# --- state in sys.mfa (async, atomic) --------------------------------------
#
# Every write that must not race between the eight Core4 processes (replay
# guard, attempt counter, recovery-code use) is a single atomic MongoDB
# update, never read-modify-write in Python.


async def load(coll, role_id):
    """Return the ``sys.mfa`` document for a role ``_id`` or ``None``."""
    return await coll.find_one({"_id": role_id})


def requires_mfa(doc):
    """
    ``True`` if this account must present a second factor. A ``service``
    account (machine, bearer token only) never does.
    """
    if not doc:
        return False
    if doc.get("service"):
        return False
    return bool(doc.get("mfa_required") and doc.get("enrolled"))


def enroll_pending(doc):
    """
    ``True`` if this account must set up its second factor at the next login
    (admin switched ``enroll_required`` on and it is not enrolled yet). A
    ``service`` account never enrolls.
    """
    if not doc:
        return False
    if doc.get("service"):
        return False
    return bool(doc.get("enroll_required") and not doc.get("enrolled"))


def mfa_satisfied(doc, amr):
    """
    ``True`` if a token is good enough for this account's MFA setting (no MFA
    required, or the token carries a second factor in ``amr``).
    """
    if not requires_mfa(doc):
        return True
    return bool(amr) and bool(set(amr) & SECOND_FACTOR_AMR)


def revoked(doc, token_timestamp):
    """
    ``True`` if the token was issued before this account's revocation point
    (``token_epoch``), i.e. an admin forced a logout afterwards. Tokens are
    stateless, so this epoch is how a session is cut.
    """
    if not doc:
        return False
    epoch = doc.get("token_epoch")
    if epoch is None:
        return False
    return (token_timestamp or 0) < epoch


def is_locked(doc):
    """``True`` while the account is in its failed-attempt lockout window."""
    if not doc:
        return False
    until = doc.get("locked_until")
    if until is None:
        return False
    return until > core4.util.node.mongo_now()


async def record_success(coll, role_id, step):
    """
    Mark a correct TOTP step as consumed (replay guard) and clear the attempt
    counter, atomically.

    The update only matches when the stored ``last_step`` is below ``step``, so
    the same code cannot be accepted twice, even from two processes at once.

    :return: ``True`` if this call consumed the step, ``False`` on replay.
    """
    ret = await coll.update_one(
        {"_id": role_id, "last_step": {"$lt": step}},
        {"$set": {"last_step": step, "attempts": 0, "locked_until": None,
                  "updated": core4.util.node.mongo_now()}})
    return ret.modified_count == 1


async def record_failure(coll, role_id, max_attempts, lockout_secs):
    """
    Count a failed second-factor attempt and lock the account once the limit is
    reached, atomically.

    :return: ``True`` if the account is now locked.
    """
    import datetime
    doc = await coll.find_one_and_update(
        {"_id": role_id},
        {"$inc": {"attempts": 1},
         "$set": {"updated": core4.util.node.mongo_now()}},
        return_document=True)
    attempts = (doc or {}).get("attempts", 0)
    if attempts >= max_attempts:
        locked_until = core4.util.node.mongo_now() + datetime.timedelta(
            seconds=lockout_secs)
        await coll.update_one(
            {"_id": role_id},
            {"$set": {"locked_until": locked_until, "attempts": 0}})
        return True
    return False


async def consume_recovery(coll, role_id, code):
    """
    Spend a recovery code: verify it against the stored hashes and remove the
    matching hash atomically, so each code works only once.

    :return: ``True`` if a code was spent.
    """
    if not code:
        return False
    code = code.strip().upper()
    doc = await coll.find_one({"_id": role_id})
    if not doc:
        return False
    for hashed in doc.get("recovery_codes", []):
        if core4.util.crypt.pwd_context.verify(code, hashed):
            ret = await coll.update_one(
                {"_id": role_id, "recovery_codes": hashed},
                {"$pull": {"recovery_codes": hashed},
                 "$set": {"attempts": 0, "locked_until": None,
                          "updated": core4.util.node.mongo_now()}})
            return ret.modified_count == 1
    return False
