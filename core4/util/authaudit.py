#
# Copyright 2018 Plan.Net Business Intelligence GmbH & Co. KG
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Lightweight authentication audit.

core4 does not write its application log to MongoDB by default
(``logging.mongodb`` is off), and the authentication method sits in a DEBUG
line, so there is no record of *who authenticated how*. This module keeps a
tiny per-account summary in ``sys.auth_audit`` instead, independent of the
logging configuration. It serves the audit requirement (A-AUDIT) and lets the
rollout see which accounts still use Basic Auth or a password in the URL.

``verify_user`` runs on every request, so writes are throttled per process:
each ``(account, method)`` pair is written at most once per
``THROTTLE_SECONDS``. The document is keyed by the account name and records the
last time each method was seen.
"""
import time

import core4.util.node

#: do not write the same (account, method) more often than this (per process)
THROTTLE_SECONDS = 300

#: per-process throttle cache, {(name, method): monotonic_ts}
_last = {}


def method_of(source_label):
    """
    Map the ``verify_user`` source label ("Auth Basic", "Auth Bearer", "args",
    "cookie") to a short method name.
    """
    s = (source_label or "").lower()
    if "basic" in s:
        return "basic"
    if "bearer" in s:
        return "bearer"
    if s == "args":
        return "args"
    return "cookie"


async def record(coll, name, method, amr=None, throttle=THROTTLE_SECONDS):
    """
    Note that ``name`` authenticated with ``method``. Throttled per process.

    :param coll: async ``sys.auth_audit`` collection
    :param name: account name
    :param method: one of basic/bearer/args/cookie
    :param amr: the token's ``amr`` claim, if any
    """
    key = (name, method)
    now = time.monotonic()
    if now - _last.get(key, 0.0) < throttle:
        return
    _last[key] = now
    ts = core4.util.node.mongo_now()
    await coll.update_one(
        {"_id": name},
        {"$set": {"methods.%s" % method: ts,
                  "last_method": method,
                  "last_amr": amr,
                  "last_seen": ts},
         "$setOnInsert": {"created": ts}},
        upsert=True)
