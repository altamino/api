"""Native ACM password recovery, isolated from legacy verification codes."""

import asyncio, json, re, secrets, hmac, logging
from time import time as timestamp
from fastapi import APIRouter, Request
from helpers.database.mongo import Database
from helpers.database.redis import get as redis
from helpers.config import Config
from helpers.aquarium import Blake
from helpers.processors.email import EmailProcessor
from helpers.processors.session import SessionProcessor
from helpers.functions import get_hashed_ip
from routers.static_things import digest, LIMIT, EMAIL
from objects import Base, Errors
from helpers.routers.cachable import CachableRoute

router = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)
TTL = 600
VERIFY = """local v=redis.call('GET',KEYS[1])
if not v then return nil end
local obj=cjson.decode(v)
local ttl=redis.call('PTTL',KEYS[1])
if ttl<=0 then return nil end
if obj.digest~=ARGV[1] then
 obj.attempts=obj.attempts+1
 if obj.attempts>=5 then redis.call('DEL',KEYS[1])
 else redis.call('PSETEX',KEYS[1],ttl,cjson.encode(obj)) end
 return nil
end
if ARGV[2]=='finish' then
 if not obj.verified then return nil end
 redis.call('DEL',KEYS[1]);return v
end
obj.verified=true
redis.call('PSETEX',KEYS[1],ttl,cjson.encode(obj))
return v"""


def device(request, data):
    d = data.get("deviceID")
    if (
        not isinstance(d, str)
        or d != request.headers.get("NDCDEVICEID")
        or not re.fullmatch(r"A7[0-9A-Fa-f]{80}", d)
    ):
        raise ValueError
    return d.upper()


def email_value(value):
    if not isinstance(value, str):
        raise ValueError
    e = value.strip().lower()
    if len(e) > 254 or not EMAIL.fullmatch(e):
        raise ValueError
    return e


def challenge_key(dev, email):
    return "acm:recovery:challenge:" + digest("acm-recovery", dev, email)


async def limit(key, period, count):
    return bool(
        await redis().eval(LIMIT, 1, "acm:recovery:limit:" + key, period, count)
    )


def invalid(request):
    return Errors.InvalidVerificationCode(lang=request.state.lang)


def is_native_recovery(request, data):
    return request.headers.get("NDCDEVICEID", "").upper().startswith("A7") and (
        not request.state.session.get("validsession")
        or data.get("purpose") == "reset-password"
    )


async def issue(request, data):
    # Called only after existing Turnstile gate; never use legacy codes.
    if not Config.ENABLE_EMAIL:
        return Errors.MailError(lang=request.state.lang)
    try:
        dev = device(request, data)
        email = email_value(data.get("identity"))
        if data.get("type") != 1:
            raise ValueError
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    try:
        ip = digest("ip", get_hashed_ip(request))
        ek = digest("email", email)
        dk = digest("device", dev)
        if (
            not await limit("ip:" + ip, 3600, 20)
            or not await limit("device:" + dk, 3600, 10)
            or not await limit("email:" + ek, 3600, 5)
        ):
            return Errors.WaitMinuteForAnotherCode(lang=request.state.lang)
        if not await redis().set("acm:recovery:cooldown:" + ek, "1", nx=True, ex=60):
            return Errors.WaitMinuteForAnotherCode(lang=request.state.lang)
        db = await Database().init()
        try:
            rows = (
                await db.get(table="Users")
                .find(
                    {
                        "email": {
                            "$regex": "^" + re.escape(email) + "$",
                            "$options": "i",
                        }
                    },
                    {
                        "id": 1,
                        "email": 1,
                        "status": 1,
                        "passwordHash": 1,
                        "otpSecret": 1,
                    },
                )
                .limit(2)
                .to_list(2)
            )
        finally:
            db.close()
        # Do not bypass separately configured account second factors.
        if (
            len(rows) == 1
            and rows[0].get("status", 0) not in (5, 9, 10, 11)
            and not rows[0].get("otpSecret")
            and isinstance(rows[0].get("passwordHash"), str)
        ):
            row = rows[0]
            code = f"{secrets.randbelow(1000000):06d}"
            rec = {
                "uid": row["id"],
                "email": row["email"],
                "version": digest("password", row["passwordHash"]),
                "digest": digest("acm-code", dev, email, code),
                "attempts": 0,
                "verified": False,
            }
            k = challenge_key(dev, email)
            await redis().set(k, json.dumps(rec), ex=TTL)
            sent = await asyncio.to_thread(
                EmailProcessor.SendEmail,
                receiver=row["email"],
                subject="AltAmino - Password recovery",
                html=f"<h2>AltAmino</h2><p>Your password recovery code:</p><h1>{code}</h1><p>Valid for 10 minutes. Never share it. If you did not request this, ignore this email.</p>",
                text=f"AltAmino password recovery code: {code}. Valid for 10 minutes. Never share it.",
            )
            if not sent:
                await redis().delete(k)
                log.warning("Native recovery email delivery failed")
        return Base.Answer()
    except Exception:
        log.warning("Native recovery unavailable")
        return Errors.MailError(lang=request.state.lang)


def context(value):
    if not isinstance(value, dict) or value.get("type") != 1:
        raise ValueError
    email = email_value(value.get("identity"))
    code = (value.get("data") or {}).get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError
    return email, code


@router.post("/g/s/auth/check-reset-password")
async def check(request: Request):
    try:
        data = request.state.json_body
        dev = device(request, data)
        email, code = context(data)
        if not Config.ENABLE_EMAIL:
            return invalid(request)
        if not await limit("verify:" + digest("device", dev), 600, 30):
            return invalid(request)
        raw = await redis().eval(
            VERIFY,
            1,
            challenge_key(dev, email),
            digest("acm-code", dev, email, code),
            "check",
        )
        return Base.Answer() if raw else invalid(request)
    except Exception:
        return invalid(request)


@router.post("/g/s/auth/reset-password")
async def reset(request: Request):
    try:
        data = request.state.json_body
        dev = device(request, data)
        email, code = context(data.get("emailValidationContext"))
        secret = data.get("updateSecret")
        if not isinstance(secret, str) or not secret.startswith("0 "):
            raise ValueError
        password = secret[2:]
        if (
            not 8 <= len(password) <= 128
            or not password.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in password)
        ):
            raise ValueError
        if not Config.ENABLE_EMAIL:
            return invalid(request)
        if not await limit("finish:" + digest("device", dev), 600, 20):
            return invalid(request)
        raw = await redis().eval(
            VERIFY,
            1,
            challenge_key(dev, email),
            digest("acm-code", dev, email, code),
            "finish",
        )
        if not raw:
            return invalid(request)
        rec = json.loads(raw)
        db = await Database().init()
        try:
            users = db.get(table="Users")
            q = {
                "id": rec["uid"],
                "email": rec["email"],
                "status": {"$nin": [5, 9, 10, 11]},
                "$or": [
                    {"otpSecret": {"$exists": False}},
                    {"otpSecret": None},
                    {"otpSecret": ""},
                ],
            }
            row = await users.find_one(q, {"passwordHash": 1})
            if (
                not row
                or not isinstance(row.get("passwordHash"), str)
                or not hmac.compare_digest(
                    rec["version"], digest("password", row["passwordHash"])
                )
            ):
                return invalid(request)
            q["passwordHash"] = row["passwordHash"]
            result = await users.update_one(
                q,
                {
                    "$set": {
                        "passwordHash": Blake(
                            data=secret, key=Config.PASSWORD_SALT, digest_size=64
                        ).hash
                    }
                },
            )
            if result.matched_count != 1:
                return invalid(request)
        finally:
            db.close()
        await SessionProcessor.EndAllByUser(rec["uid"])
        return Base.Answer()
    except Exception:
        log.warning("Native recovery completion rejected")
        return invalid(request)
