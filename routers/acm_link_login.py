"""ACM login through the installed AltAmino (works with the Play Store build, whatever its signature).

1. ACM  POST /g/s/acm/link-login            -> {code, pollToken, url, expiresIn}   (no session needed)
2. ACM opens AltAmino's ForwardActivity with url = https://altamino.top/p/acm-<code>; AltAmino asks
   GET /g/s/link-resolution?q=acm-<code> with the user's own session -> approve() binds the code to that uid
   and answers a link to the user's own profile.
3. ACM  POST /g/s/acm/link-login/poll {code, pollToken} -> {status: pending} or the normal login answer
   (auid, account, userProfile, secondSecret, sid) with a NEW session of its own.

Safety: code + separate poll secret, 2 minutes, single use, the AltAmino request must come from the same IP
as the ACM request, banned accounts refused, and the account gets a system notice.
"""

import hashlib
import secrets
from datetime import datetime
from json import dumps
from math import ceil
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request

from helpers.aquarium import Ferret
from helpers.database.mongo import Database
from helpers.functions import get_ip
from helpers.processors.session import SessionProcessor
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors, Links, User

acm_link_login = APIRouter()
acm_link_login.route_class = CachableRoute

TABLE = "AcmLinkLogins"
TTL = 120
PREFIX = "acm-"

_TEXT = {
    "pt": (
        "ACM conectado",
        "Sua conta foi conectada ao ACM AltAmino. Se não foi você, saia da conta no ACM e troque sua senha.",
    ),
    "es": (
        "ACM conectado",
        "Tu cuenta se conectó a ACM AltAmino. Si no fuiste tú, cierra sesión en ACM y cambia tu contraseña.",
    ),
    "ru": (
        "ACM подключён",
        "Ваш аккаунт подключён к ACM AltAmino. Если это были не вы, выйдите из ACM и смените пароль.",
    ),
    "en": (
        "ACM connected",
        "Your account was connected to ACM AltAmino. If this wasn't you, log out of ACM and change your password.",
    ),
    "fr": (
        "ACM connecté",
        "Votre compte a été connecté à ACM AltAmino. Si ce n'était pas vous, déconnectez-vous d'ACM et changez votre mot de passe.",
    ),
}


def _h(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


def _ip(request: Request) -> str:
    return (get_ip(request) or "").split(",")[0].strip()


@acm_link_login.post("/g/s/acm/link-login")
async def start(request: Request):
    t1 = timestamp()
    code = secrets.token_hex(12)
    poll = secrets.token_urlsafe(32)
    try:
        body = request.state.json_body
    except Exception:
        body = {}
    db = await Database().init()
    try:
        table = db.get(table=TABLE)
        await table.delete_many({"expires": {"$lt": timestamp() - 600}})
        await table.insert_one(
            {
                "code": code,
                "pollHash": _h(poll),
                "ip": _ip(request),
                "status": "pending",
                "uid": None,
                "clientType": body.get("clientType", 100)
                if isinstance(body, dict)
                else 100,
                "created": timestamp(),
                "expires": timestamp() + TTL,
            }
        )
    finally:
        db.close()
    return Base.Answer(
        {
            "code": code,
            "pollToken": poll,
            "url": f"https://altamino.top/p/{PREFIX}{code}",
            "expiresIn": TTL,
        },
        spent_time=timestamp() - t1,
    )


async def approve(request: Request, query: str, t1: float):
    """link-resolution hook: q = acm-<code>, asked by the logged-in AltAmino."""
    session = getattr(request.state, "session", None) or {}
    if not session.get("validsession") or not session.get("uid"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = session["uid"]
    code = query[len(PREFIX) :]
    db = await Database().init()
    try:
        row = await db.get(table=TABLE).find_one({"code": code})
        if row is None or row["status"] != "pending" or row["expires"] < timestamp():
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if row["ip"] != _ip(request):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        user = await db.get(table="Users").find_one({"id": uid}, {"status": 1})
        if user is None or user.get("status", 0) == 9:
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)
        res = await db.get(table=TABLE).update_one(
            {"code": code, "status": "pending"},
            {"$set": {"status": "approved", "uid": uid, "approved": timestamp()}},
        )
        if res.modified_count != 1:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        lang = (request.state.lang or "en")[:2]
        title, content = _TEXT.get(lang, _TEXT["en"])
        await db.get("x0", "Notices").insert_one(
            {
                "id": str(uuid4()),
                "uid": uid,
                "triggerId": uid,
                "title": title,
                "content": content,
                "attachedObject": {"objectType": 0, "objectId": uid, "ndcId": 0},
                "penaltyType": 0,
                "penaltyValue": 0,
                "noticeType": 7,
                "ndcId": 0,
                "createdTime": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    finally:
        db.close()
    return Base.Answer(
        Links.User({"objectType": 0, "ndcId": 0, "code": query, "objectId": uid}),
        spent_time=timestamp() - t1,
    )


@acm_link_login.post("/g/s/acm/link-login/poll")
async def poll(request: Request):
    t1 = timestamp()
    try:
        data = request.state.json_body
        code, token = str(data["code"]), str(data["pollToken"])
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(table=TABLE)
        row = await table.find_one({"code": code})
        if (
            row is None
            or not secrets.compare_digest(row["pollHash"], _h(token))
            or row["status"] == "used"
        ):
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if row["status"] == "pending":
            if row["expires"] < timestamp():
                return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
            return Base.Answer({"status": "pending"}, spent_time=timestamp() - t1)
        res = await table.update_one(
            {"code": code, "status": "approved"},
            {"$set": {"status": "used", "used": timestamp()}},
        )
        if res.modified_count != 1:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        uid = row["uid"]
        user = await db.get(table="Users").find_one({"id": uid})
        if user is None or user.get("status", 0) == 9:
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)
        extra = await db.get("x0", "Users").find_one({"id": uid}) or {}
    finally:
        db.close()
    ip = _ip(request)
    tmstmp = ceil(timestamp())
    answer = {
        "status": "approved",
        "auid": uid,
        "account": User.OwnSensetiveProfile(user),
        "userProfile": User.OwnNonSensetiveProfile(extra | user),
        "sid": await SessionProcessor.Make(uid, ip, row.get("clientType", 100)),
    }
    if user.get("passwordHash"):
        # ACM keeps {email, secondSecret} as its keychain and logs in again with POST /auth/login (prefix 54),
        # which reads clientType from the decrypted secret
        answer["email"] = user.get("email") or ""
        answer["secondSecret"] = (
            f"54 {Ferret.encrypt(dumps({'p': ip, 't': tmstmp, 'i': uid, 'h': user['passwordHash'], 'clientType': row.get('clientType', 100)})).decode()}"
        )
    return Base.Answer(answer, spent_time=timestamp() - t1)
