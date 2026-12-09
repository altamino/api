import re
from asyncio import to_thread as asyncio_thread
from json import dumps, loads
from math import ceil
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pymongo.errors import DuplicateKeyError
from pyotp import TOTP

from helpers import amino_ids, google_login
from helpers.aquarium import Blake, Ferret
from helpers.config import Config
from helpers.database.models import Community, Global, ModelFabric
from helpers.database.mongo import Database
from helpers.decorators.turtlelimit import (
    CAPTCHA_TTL,
    TurtleTime,
    make_inspector,
    turtlelimiter,
)
from helpers.functions import get_ip
from helpers.identity import email_filter, find_users_by_email
from helpers.imageTools import ImageTools
from helpers.processors.cache import CacheProcessor
from helpers.processors.device import DeviceProcessor
from helpers.processors.email import EmailProcessor
from helpers.processors.push import PushProcessor
from helpers.processors.session import SessionProcessor
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors, User

logregin = APIRouter()
logregin.route_class = CachableRoute


def _password_ok(secret) -> bool:
    """Client sends "0 <password>"; require 8..128 printable chars."""
    if not isinstance(secret, str) or not secret.startswith("0 "):
        return False
    password = secret[2:]
    return (
        8 <= len(password) <= 128
        and bool(password.strip())
        and not any(ord(c) < 32 or ord(c) == 127 for c in password)
    )


def _make_secret31(uid: str, ip: str, password_hash: str, issued_at: int) -> str:
    """Legacy "31" token: uid, hash and issue time encrypted together."""
    payload = dumps({"i": uid, "h": password_hash, "t": issued_at})
    return (
        f"31 {uid} {ip} {Ferret.encrypt(payload).decode()} {issued_at} {31 * issued_at}"
    )


def _nickname_ok(value) -> bool:
    """Nickname must be 1..64 chars after trimming."""
    return isinstance(value, str) and 1 <= len(value.strip()) <= 64


@logregin.get("/verification-code/{code}")
async def seeVerificationCode(code):
    db = await Database().init()
    table = db.get(table="VerificationCodes")
    row = await table.find_one({"uniqueCode": code})
    db.close()
    if row is None:
        return Errors.InvalidVerificationCode()
    img, _, __ = ImageTools.generate_captcha(row["captchaAnswer"])
    return StreamingResponse(img)


@logregin.post("/g/s/auth/verify-password")
@turtlelimiter(limit=10, period=TurtleTime.minute, tag="verify-pwd")
async def verifyPassword(request: Request):
    t1 = timestamp()
    uid = request.state.session.get("uid")
    try:
        data = request.state.json_body
        secret = Blake(
            data=data["secret"],
            key=Config.PASSWORD_SALT,
            digest_size=64,
        ).hash
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()

    table = db.get(table="Users")
    row = await table.find_one({"id": uid, "passwordHash": secret})
    if row is None:
        return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)

    return Base.Answer(
        {},
        spent_time=timestamp() - t1,
    )


@logregin.post("/g/s/auth/change-password")
@turtlelimiter(limit=5, period=TurtleTime.minute, tag="change-pwd")
async def changePassword(request: Request):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session.get("uid")
    try:
        data = request.state.json_body
        oldSecret = Blake(
            data=data["secret"],
            key=Config.PASSWORD_SALT,
            digest_size=64,
        ).hash
        validationContext = data["validationContext"]
        updateSecret = Blake(
            data=data["updateSecret"],
            key=Config.PASSWORD_SALT,
            digest_size=64,
        ).hash
        code = validationContext["data"]["code"]
        email = validationContext["identity"]
        deviceId = data["deviceID"]

        if not all(
            isinstance(v, str) for v in [code, email, deviceId, oldSecret, updateSecret]
        ):
            raise Exception("Somebody tried to attack NOSQL!")
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    codes = db.get(table="VerificationCodes")
    # mark the code used only after success; e-mail match ignores case
    email_query = {"$regex": "^" + re.escape(email) + "$", "$options": "i"}
    codes_row = await codes.find_one(
        {"deviceId": deviceId, "email": email_query, "used": {"$ne": True}}
    )
    if codes_row is None:
        db.close()
        return Errors.UnverifiedEmail(timestamp() - t1, lang=request.state.lang)

    now_ts = ceil(timestamp())
    if (
        now_ts - int(codes_row.get("timestamp", 0)) > 900
        or int(codes_row.get("attempts", 0)) >= 5
    ):
        db.close()
        return Errors.InvalidVerificationCode(timestamp() - t1, lang=request.state.lang)

    if str(code) != str(codes_row["captchaAnswer"]) and not codes_row.get(
        "codeVerified"
    ):
        await codes.update_one({"_id": codes_row["_id"]}, {"$inc": {"attempts": 1}})
        db.close()
        return Errors.InvalidVerificationCode(timestamp() - t1, lang=request.state.lang)

    table = db.get(table="Users")
    # match the address case-insensitively like registration/login
    row = await table.find_one({"email": email_query})
    if row is None:
        db.close()
        return Errors.UserUnavailable(timestamp() - t1, lang=request.state.lang)

    if row.get("id") != uid or row.get("passwordHash") != oldSecret:
        db.close()
        return Errors.SUS(timestamp() - t1, lang=request.state.lang)

    result = await table.update_one(
        {"id": uid, "passwordHash": oldSecret},
        {"$set": {"passwordHash": updateSecret}},
    )
    if result.modified_count != 1:
        db.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    await codes.delete_one({"deviceId": deviceId, "email": email_query})
    await SessionProcessor.EndAllByUser(uid)

    db.close()
    return Base.Answer(
        {},
        spent_time=timestamp() - t1,
    )


"""
    if resetPassword is True:
        data["level"] = 2
        data["purpose"] = "reset-password"
"""


@logregin.post("/g/s/auth/request-security-validation")
async def requestCode(request: Request):
    t1 = timestamp()
    try:
        data = request.state.json_body
        reciever = data["identity"]
        if (
            (not DeviceProcessor.Validate(data["deviceID"]))
            or (data["deviceID"] != request.headers["NDCDEVICEID"])
            or (data["type"] != 1)
        ):
            raise Exception()
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if not await EmailProcessor.Validate(reciever):
        return Errors.InvalidEmail(timestamp() - t1, lang=request.state.lang)

    # short keyed digest (not AES-hex): Turnstile cdata allows only alnum,
    # "_" and "-" and rejects values longer than 255 chars
    inspector = make_inspector("email:" + reciever)
    turtle = await CacheProcessor.Get(inspector, prefix="turtlelimiter:")
    if turtle is None:
        await CacheProcessor.Make(
            inspector, "X", prefix="turtlelimiter:", expiring_after=CAPTCHA_TTL
        )
        turtle = "X"

    if turtle == "X":
        return Errors.VerificationRequired(
            Config.API_BASE_URL + "/api/v1/turtle/hello/email?inspector=" + inspector,
            timestamp() - t1,
            lang=request.state.lang,
        )

    from routers.acm_recovery import is_native_recovery, issue

    if is_native_recovery(request, data):
        if turtle != "OK":
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        return await issue(request, data)

    if not Config.ENABLE_EMAIL:
        return Base.Answer(
            {
                "api:warning": "Emails are disabled. Maybe it's a development environment (if not, this warning should matter server owners'!). Enter any code to continue."
            },
            spent_time=timestamp() - t1,
        )

    db = await Database().init()
    table = db.get(table="VerificationCodes")
    email = reciever.strip().lower()
    now = int(timestamp())
    # code is tied to a (device, e-mail) pair; don't look up by one alone
    row = await table.find_one({"deviceId": data["deviceID"], "email": email})
    if row is not None and now - int(row.get("timestamp", 0)) <= 60:
        db.close()
        return Errors.WaitMinuteForAnotherCode(
            timestamp() - t1, lang=request.state.lang
        )

    # always mint a new code; never replay the old one
    uniqueCode = Blake(
        data=data["deviceID"],
        key=Config.PASSWORD_SALT,
        salt=str(ceil(timestamp())),
        digest_size=32,
    ).hash
    c_img, c_answer, _ = ImageTools.generate_captcha(None)

    await table.update_one(
        {"deviceId": data["deviceID"], "email": email},
        {
            "$set": {
                "uniqueCode": uniqueCode,
                "captchaAnswer": c_answer,
                "timestamp": now,
                "codeVerified": False,
                "attempts": 0,
            }
        },
        upsert=True,
    )
    db.close()

    html = """<h3>You have requested a confirmation code for AltAmino. Please enter this code.</h3>{{ IMAGE }}<p>Can't see the code? Please click on the link below to see the code.</p>[LINK]<br><p>If this is not your AltAmino account, don't worry. Someone may have misspelled their email address.</p><p>If you have any difficulties or questions, please contact us.</p><br><p>Thanks,<br>Team AltAmino</p>"""
    text = "You have requested a confirmation code for AltAmino. Please visit the link to see the code: [LINK]"
    verification_link = f"{Config.API_BASE_URL}/verify?code={uniqueCode}"
    html = html.replace("[LINK]", verification_link)
    text = text.replace("[LINK]", verification_link)
    subject = "Confirmation code for AltAmino"

    try:
        await asyncio_thread(
            EmailProcessor.SendEmail,
            receiver=reciever,
            subject=subject,
            html=html,
            text=text,
            body_images={"IMAGE": c_img},
        )
    except Exception as e:
        print(e)
        return Errors.MailError(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(spent_time=timestamp() - t1)


"""
    "secret": f"0 {password}",
    "deviceID": deviceId,
    "email": email,
    "clientType": 100,
    "nickname": nickname,
    "clientCallbackURL": "narviiapp://relogin",
    "validationContext": {
        "data": {
            "code": verificationCode
        },
        "type": 1,
        "identity": email
    },
    "type": 1,
    "identity": email,
    "timestamp": int(timestamp() * 1000)
"""


@logregin.post("/g/s/auth/check-security-validation")
@turtlelimiter(limit=5, period=TurtleTime.minute, tag="check-code")
async def check_code(request: Request):
    data = request.state.json_body
    t1 = timestamp()

    try:
        if (
            (not DeviceProcessor.Validate(data["deviceID"]))
            or (data["deviceID"] != request.headers["NDCDEVICEID"])
            or (
                not await EmailProcessor.Validate(data["validationContext"]["identity"])
            )
            or (
                data["validationContext"]["type"] != 1
                or len(data["validationContext"]["data"]["code"]) != 6
            )
        ):
            raise Exception()
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    email = data["validationContext"]["identity"]

    if not Config.ENABLE_EMAIL:
        return Base.Answer(
            {
                "api:warning": "Emails are disabled. Maybe it's a development environment (if not, this warning should matter server owners'!)."
            },
            spent_time=timestamp() - t1,
        )

    db = await Database().init()
    table = db.get(table="VerificationCodes")
    email = email.strip().lower()
    row = await table.find_one({"deviceId": data["deviceID"], "email": email})
    if row is None:
        db.close()
        return Errors.UnverifiedEmail(timestamp() - t1, lang=request.state.lang)

    # codes expire and allow a limited number of guesses
    now = ceil(timestamp())
    if now - int(row.get("timestamp", 0)) > 900 or int(row.get("attempts", 0)) >= 5:
        db.close()
        return Errors.InvalidVerificationCode(timestamp() - t1, lang=request.state.lang)

    if str(data["validationContext"]["data"]["code"]) != str(row["captchaAnswer"]):
        await table.update_one({"_id": row["_id"]}, {"$inc": {"attempts": 1}})
        db.close()
        return Errors.InvalidVerificationCode(timestamp() - t1, lang=request.state.lang)

    await table.update_many(
        {"deviceId": data["deviceID"], "email": email},
        {"$set": {"codeVerified": True}},
    )

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@logregin.post("/g/s/auth/otp/confirm")
@turtlelimiter(limit=10, period=TurtleTime.minute, tag="otp")
async def confirmOtp(request: Request):
    data = request.state.json_body
    uid, code, otp_type = data.get("uid"), data.get("code"), data.get("type")
    if (
        not isinstance(uid, str)
        or not isinstance(code, str)
        or type(otp_type) is not int
    ):
        return Errors.InvalidRequest(lang=request.state.lang)

    if otp_type == 1:
        db = await Database().init()
        table = db.get(table="Users")
        row = await table.find_one({"id": uid}, {"otpSecret": 1})
        db.close()

        if row is None or row.get("otpSecret") is None:
            return Errors.DataNotExist(lang=request.state.lang)

        totp = TOTP(row["otpSecret"])
        if not totp.verify(str(code)):
            return Errors.InvalidVerificationCode(lang=request.state.lang)

        return Base.Answer()
    elif otp_type == 2:
        # email 2fa
        return Errors.PathNotImplemented(lang=request.state.lang)


@logregin.post("/g/s/auth/register")
@turtlelimiter(limit=5, period=TurtleTime.minute, tag="register")
async def register(request: Request):
    data = request.state.json_body
    t1 = timestamp()

    try:
        email = EmailProcessor.Normalize(data.get("email") or data.get("identity"))
        if (
            (not DeviceProcessor.Validate(data["deviceID"]))
            or (data["deviceID"] != request.headers["NDCDEVICEID"])
            or (not await EmailProcessor.Validate(email))
            or (not _password_ok(data.get("secret")))
            or (not _nickname_ok(data.get("nickname")))
        ):
            raise Exception()

        if data.get("validationContext"):
            context = data["validationContext"]
            if (
                email != EmailProcessor.Normalize(context.get("identity"))
                or context["type"] != 1
            ):
                raise Exception()
    except Exception as e:
        print(e)
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()

    codes = db.get(table="VerificationCodes")
    email_verified = not Config.ENABLE_EMAIL
    if Config.ENABLE_EMAIL:
        # code checked here, removed after account creation so retries work
        codes_row = await codes.find_one(
            {
                "deviceId": data["deviceID"],
                "email": email,
                "used": {"$ne": True},
            }
        )
        context = data.get("validationContext")
        if context:
            code_ok = (
                codes_row is not None
                and ceil(timestamp()) - int(codes_row.get("timestamp", 0)) <= 900
                and (
                    codes_row.get("codeVerified")
                    or str(context.get("data", {}).get("code"))
                    == str(codes_row.get("captchaAnswer"))
                )
            )
            if not code_ok:
                db.close()
                return Errors.InvalidVerificationCode(
                    timestamp() - t1, lang=request.state.lang
                )
            email_verified = True
        else:
            # "Skip": create unverified account; earlier verified code counts
            email_verified = bool(codes_row and codes_row.get("codeVerified"))

    users = db.get(table="Users")
    if await find_users_by_email(users, email):
        db.close()
        return Errors.EmailWasTaken(timestamp() - t1, lang=request.state.lang)

    uid = str(uuid4())

    passwordHash = Blake(
        data=data["secret"],
        key=Config.PASSWORD_SALT,
        digest_size=64,
    ).hash
    user = ModelFabric.Construct(
        Global.Users,
        id=uid,
        nickname=data["nickname"],
        email=email,
        passwordHash=passwordHash,
        aminoId=await amino_ids.for_nickname(users, data["nickname"]),
    )
    user["emailVerified"] = email_verified
    user["emailKey"] = EmailProcessor.Canonical(email)
    try:
        await users.insert_one(user)
    except DuplicateKeyError:
        if await find_users_by_email(users, email):
            db.close()
            return Errors.EmailWasTaken(timestamp() - t1, lang=request.state.lang)
        raise
    row1 = await users.find_one({"id": uid})
    table = db.get(database="x0", table="Users")
    await table.insert_one(
        ModelFabric.Construct(Community.Users, id=uid, nickname=data["nickname"])
    )
    row2 = await table.find_one({"id": uid})
    await codes.delete_one({"deviceId": data["deviceID"], "email": email})
    db.close()

    return Base.Answer(
        {
            "newAccount": True,
            "auid": uid,
            "sid": await SessionProcessor.Make(
                uid, get_ip(request), data["clientType"]
            ),
            "account": User.OwnSensetiveProfile(row1),
            "userProfile": User.OwnNonSensetiveProfile(row1 | row2),
            "secret": data["secret"],
        },
        spent_time=timestamp() - t1,
    )


@logregin.post("/g/s/auth/register-check")
async def register_check(request: Request):
    data = request.state.json_body
    t1 = timestamp()

    try:
        if (not DeviceProcessor.Validate(data["deviceID"])) or (
            data["deviceID"] != request.headers["NDCDEVICEID"]
        ):
            raise Exception()

        email = data.get("email") or data.get("identity")
        if email:
            if not await EmailProcessor.Validate(email):
                raise Exception("Invalid email")

            db = await Database().init()
            gl_users = db.get(table="Users")
            if await find_users_by_email(gl_users, email):
                return Errors.EmailWasTaken(timestamp() - t1, lang=request.state.lang)
        elif "secret" in data:
            if data["secret"][:2] != "0 ":
                raise Exception("Invalid secret")
        else:
            raise Exception("What to do?")
    except Exception as e:
        print(e)
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(spent_time=timestamp() - t1)


async def _google_login(request: Request, data: dict, t1: float):
    """Login, link by verified e-mail, or create an account with a Google token."""
    claims = await google_login.verify(data["secret"])
    if claims is None:
        return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        try:
            row, created = await google_login.account(db, claims)
        except LookupError:
            return Errors.EmailWasTaken(timestamp() - t1, lang=request.state.lang)
        if row.get("status", 0) == 9:
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)
        additionalRow = await db.get("x0", "Users").find_one({"id": row["id"]}) or {}
    finally:
        db.close()
    ip = get_ip(request)
    tmstmp = ceil(timestamp())
    passwordHash = row["passwordHash"]
    await SessionProcessor.End(request.headers.get("NDCAUTH"))
    ferrets_meal = dumps({"p": ip, "t": tmstmp, "i": row["id"], "h": passwordHash})
    answer = {
        "auid": row["id"],
        "account": User.OwnSensetiveProfile(row),
        "userProfile": User.OwnNonSensetiveProfile(additionalRow | row),
        "secondSecret": f"54 {Ferret.encrypt(ferrets_meal).decode()}",
        "secret": _make_secret31(row["id"], ip, passwordHash, tmstmp),
        "sid": await SessionProcessor.Make(row["id"], ip, data.get("clientType", 100)),
    }
    if created:
        answer["newAccount"] = True
    return Base.Answer(answer, spent_time=timestamp() - t1)


@logregin.post("/g/s/auth/login")
@turtlelimiter(limit=10, period=TurtleTime.minute, tag="login")
async def login(request: Request):
    t1 = timestamp()
    data = request.state.json_body

    if google_login.is_google(data.get("secret")):
        return await _google_login(request, data, t1)

    if data.get("email") is None or data.get("secret") is None:
        return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)

    if not await EmailProcessor.Validate(data["email"]):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    secretSplitted = data["secret"].split()
    prefix = secretSplitted[0]
    if prefix == "0":
        passwordHash = Blake(
            data=data["secret"], key=Config.PASSWORD_SALT, digest_size=64
        ).hash

        db = await Database().init()
        table = db.get(table="Users")
        row = await table.find_one(
            {
                "passwordHash": passwordHash,
                **email_filter(data["email"]),
            }
        )

        if row is None:
            db.close()
            return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)
        elif row.get("status", 0) == 9:
            db.close()
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)
        else:
            table = db.get("x0", "Users")
            additionalRow = await table.find_one({"id": row["id"]})

            ip = get_ip(request)
            tmstmp = ceil(timestamp())

            await SessionProcessor.End(request.headers.get("NDCAUTH"))
            db.close()

            ferrets_meal = dumps(
                {
                    "p": ip,
                    "t": tmstmp,
                    "i": row["id"],
                    "h": passwordHash,
                }
            )
            return Base.Answer(
                {
                    "auid": row["id"],
                    "account": User.OwnSensetiveProfile(row),
                    "userProfile": User.OwnNonSensetiveProfile(additionalRow | row),
                    "secondSecret": f"54 {Ferret.encrypt(ferrets_meal).decode()}",
                    "secret": _make_secret31(row["id"], ip, passwordHash, tmstmp),
                    "sid": await SessionProcessor.Make(
                        row["id"], ip, data["clientType"]
                    ),
                },
                spent_time=timestamp() - t1,
            )
    # [NOTE]: future login system
    elif prefix == "54":
        junk = secretSplitted[1]
        data = Ferret.decrypt(junk.encode() if isinstance(junk, str) else junk)
        if isinstance(
            data, (bytes, str)
        ):  # Ferret returns JSON text (ACM link login keychains)
            import json as _json

            data = _json.loads(data)
        data.setdefault("clientType", 100)

        db = await Database().init()
        table = db.get(table="Users")
        row = await table.find_one({"id": data["i"]})
        if row is None or row["passwordHash"] != data["h"]:
            db.close()
            return Errors.InvalidLogin(
                spent_time=timestamp() - t1, lang=request.state.lang
            )
        if row.get("status", 0) == 9:
            db.close()
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)

        table = db.get(database="x0", table="Users")
        additionalRow = await table.find_one({"id": row["id"]})
        db.close()

        ip = get_ip(request)
        tmstmp = ceil(timestamp())
        await SessionProcessor.End(request.headers.get("NDCAUTH"))
        return Base.Answer(
            {
                "auid": row["id"],
                "account": User.OwnSensetiveProfile(row),
                "userProfile": User.OwnNonSensetiveProfile(additionalRow | row),
                "sid": await SessionProcessor.Make(row["id"], ip, data["clientType"]),
            },
            spent_time=timestamp() - t1,
        )
    # [DEPRECATED] Legacy 31 tokens, kept for compatibility
    elif prefix == "31":
        try:
            if len(secretSplitted) != 6:
                raise ValueError
            issued = int(secretSplitted[4])
            if int(secretSplitted[0]) * issued != int(secretSplitted[5]):
                raise ValueError
            raw = Ferret.decrypt(secretSplitted[3].encode())
            if isinstance(raw, bytes):
                raw = raw.decode()
        except Exception:
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        # new tokens embed {uid, hash, issuedAt}; old ones store just the hash
        try:
            token = loads(raw)
            if not isinstance(token, dict):
                raise ValueError
        except Exception:
            token = {"i": secretSplitted[1], "h": raw, "t": issued}

        token_uid = token.get("i")
        token_hash = token.get("h")
        token_time = token.get("t")

        # encrypted uid must match cleartext one to prevent account swap
        if (
            not isinstance(token_uid, str)
            or token_uid != secretSplitted[1]
            or not isinstance(token_hash, str)
            or type(token_time) is not int
        ):
            return Errors.InvalidLogin(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        now = ceil(timestamp())
        max_age = Config.SECRET_TTL_DAYS * 86400
        if token_time > now + 300 or now - token_time > max_age:
            return Errors.InvalidLogin(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        db = await Database().init()
        table = db.get(table="Users")
        row = await table.find_one({"id": token_uid})
        if row is None or row["passwordHash"] != token_hash:
            db.close()
            return Errors.InvalidLogin(
                spent_time=timestamp() - t1, lang=request.state.lang
            )
        if row.get("status", 0) == 9:
            db.close()
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)

        table = db.get(database="x0", table="Users")
        additionalRow = await table.find_one({"id": row["id"]})
        db.close()

        ip = get_ip(request)
        tmstmp = ceil(timestamp())
        await SessionProcessor.End(request.headers.get("NDCAUTH"))
        return Base.Answer(
            {
                "auid": row["id"],
                "account": User.OwnSensetiveProfile(row),
                "userProfile": User.OwnNonSensetiveProfile(additionalRow | row),
                # mint a fresh token so clients migrate to the bound format
                "secret": _make_secret31(row["id"], ip, row["passwordHash"], tmstmp),
                "sid": await SessionProcessor.Make(
                    row["id"], ip, data.get("clientType", 100)
                ),
            },
            spent_time=timestamp() - t1,
        )
    else:
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )


async def _password_owner(request: Request, data: dict, db):
    """Session user row if data["secret"] is its password, else None."""
    uid = request.state.session.get("uid")
    secret = data.get("secret")
    if not uid or not isinstance(secret, str) or not secret.startswith("0 "):
        return None
    passwordHash = Blake(data=secret, key=Config.PASSWORD_SALT, digest_size=64).hash
    return await db.get(table="Users").find_one(
        {"id": uid, "passwordHash": passwordHash}
    )


async def _account_answer(db, uid: str, t1: float):
    row = await db.get(table="Users").find_one({"id": uid})
    additionalRow = await db.get("x0", "Users").find_one({"id": uid}) or {}
    return Base.Answer(
        {
            "auid": uid,
            "account": User.OwnSensetiveProfile(row),
            "userProfile": User.OwnNonSensetiveProfile(additionalRow | row),
        },
        spent_time=timestamp() - t1,
    )


@logregin.post("/g/s/auth/connect")
async def connect_third_party(request: Request):
    """Settings -> link Google: password + "30 <Google ID token>"."""
    t1 = timestamp()
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    if not google_login.is_google(data.get("secret2")):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        row = await _password_owner(request, data, db)
        if row is None:
            return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)
        claims = await google_login.verify(data["secret2"])
        if claims is None:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        if not await google_login.link(db, row["id"], claims):
            lang = (
                request.state.lang
                if request.state.lang in google_login.LINKED_ELSEWHERE
                else "en"
            )
            return Base.Answer(
                api_status_code=2602,
                html_status_code=403,
                api_message=google_login.LINKED_ELSEWHERE[lang],
                spent_time=timestamp() - t1,
            )
        return await _account_answer(db, row["id"], t1)
    finally:
        db.close()


@logregin.post("/g/s/auth/disconnect")
async def disconnect_third_party(request: Request):
    """Settings -> unlink Google (type 30): password required."""
    t1 = timestamp()
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    if str(data.get("type")) != "30":
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        row = await _password_owner(request, data, db)
        if row is None:
            return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)
        await google_login.unlink(db, row["id"])
        return await _account_answer(db, row["id"], t1)
    finally:
        db.close()


@logregin.post("/g/s/auth/logout")
async def logout(request: Request):
    t1 = timestamp()

    uid = request.state.session.get("uid")
    await SessionProcessor.End(request.headers.get("NDCAUTH"))
    # unbind this account's push devices on the logging-out device
    try:
        await PushProcessor.RemoveDeviceForUser(uid, request.headers.get("NDCDEVICEID"))
    except Exception:
        pass

    return Base.Answer(
        {"auid": uid or str(uuid4())},
        spent_time=timestamp() - t1,
    )


@logregin.get("/g/s/device/dev-options")
async def dev_device(request: Request):
    t1 = timestamp()

    uid = request.state.session.get("uid")

    if uid:
        db = await Database().init()
        table = db.get(table="Users")
        row = await table.find_one({"id": uid})
        db.close()
        if row.get("status", 0) == 9:
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)

    return Base.Answer({"devOptions": None}, timestamp() - t1)


@logregin.post("/g/s/device")
@logregin.post("/x{ndcId}/s/device")
async def device(request: Request, ndcId: int = 0):
    t1 = timestamp()

    uid = request.state.session.get("uid")
    if uid:
        db = await Database().init()
        table = db.get(f"x{ndcId}", "Users")
        row = await table.find_one({"id": uid})
        db.close()
        if row is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
        if row.get("status", 0) == 9:
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)

    try:
        await PushProcessor.Register(uid, request.state.json_body)
    except Exception as e:
        print("/device register fail:", e)

    return Base.Answer({"devOptions": None}, timestamp() - t1)


# auth account existence / e-mail verification

_AUTH_UUID_RE = None


def _auth_uid(request):
    session = request.state.session
    return session.get("uid") if session.get("validsession") else None


def _auth_lang(request):
    return request.state.lang


async def _auth_body(request):
    try:
        data = request.state.json_body
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _email_query(email):
    return {"email": {"$regex": "^" + re.escape(email.strip()) + "$", "$options": "i"}}


async def _code_ok(db, device_id, email, code):
    """The code mailed to this email for this device is valid."""
    if not Config.ENABLE_EMAIL:
        return True
    if not device_id or not code:
        return False
    row = await db.get(table="VerificationCodes").find_one(
        {"deviceId": device_id, "email": email}
    )
    return bool(row) and str(code) == str(row.get("captchaAnswer"))


@logregin.post("/g/s/auth/account_exist_check")
async def account_exist_check(request: Request):
    """0 if the account exists, 216 (AccountNotExist) otherwise."""
    t1 = timestamp()
    data = await _auth_body(request)
    email = data.get("email") or (
        data.get("identity") if "@" in str(data.get("identity") or "") else None
    )
    if not isinstance(email, str) or "@" not in email or len(email) > 254:
        return Errors.InvalidRequest(timestamp() - t1, lang=_auth_lang(request))
    db = await Database().init()
    try:
        row = await db.get(table="Users").find_one(
            {**_email_query(email), "status": {"$nin": [9, 10]}}, {"_id": 1}
        )
        if not row:
            return Errors.AccountNotExist(timestamp() - t1, lang=_auth_lang(request))
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@logregin.post("/g/s/auth/activate-email")
async def activate_email(request: Request):
    """Verify e-mail for an account created with 'skip verification'."""
    t1 = timestamp()
    uid = _auth_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_auth_lang(request))
    data = await _auth_body(request)
    email = data.get("identity") or data.get("email")
    code = (
        (data.get("data") or {}).get("code")
        if isinstance(data.get("data"), dict)
        else None
    )
    if not isinstance(email, str):
        return Errors.InvalidRequest(timestamp() - t1, lang=_auth_lang(request))
    db = await Database().init()
    try:
        users = db.get(table="Users")
        row = await users.find_one({"id": uid}, {"email": 1})
        if not row or (row.get("email") or "").lower() != email.strip().lower():
            return Errors.InvalidRequest(timestamp() - t1, lang=_auth_lang(request))
        if not await _code_ok(db, data.get("deviceID"), row["email"], code):
            return Errors.InvalidVerificationCode(
                timestamp() - t1, lang=_auth_lang(request)
            )
        await users.update_one({"id": uid}, {"$set": {"emailVerified": True}})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@logregin.post("/g/s/auth/update-email")
async def update_email(request: Request):
    """Change the account e-mail: current password + code sent to the new address."""
    t1 = timestamp()
    uid = _auth_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_auth_lang(request))
    data = await _auth_body(request)
    ctx = (
        data.get("newValidationContext")
        if isinstance(data.get("newValidationContext"), dict)
        else {}
    )
    email = ctx.get("identity")
    code = (
        (ctx.get("data") or {}).get("code")
        if isinstance(ctx.get("data"), dict)
        else None
    )
    secret = data.get("secret")
    if (
        not isinstance(email, str)
        or not isinstance(secret, str)
        or not await EmailProcessor.Validate(email)
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=_auth_lang(request))
    db = await Database().init()
    try:
        users = db.get(table="Users")
        row = await users.find_one({"id": uid}, {"passwordHash": 1})
        if not row or Blake(
            data=secret, key=Config.PASSWORD_SALT, digest_size=64
        ).hash != row.get("passwordHash"):
            return Errors.InvalidLogin(timestamp() - t1, lang=_auth_lang(request))
        if await users.find_one(
            {**_email_query(email), "id": {"$ne": uid}}, {"_id": 1}
        ):
            return Errors.InvalidRequest(timestamp() - t1, lang=_auth_lang(request))
        if not await _code_ok(
            db, ctx.get("deviceID") or data.get("deviceID"), email, code
        ):
            return Errors.InvalidVerificationCode(
                timestamp() - t1, lang=_auth_lang(request)
            )
        await users.update_one(
            {"id": uid}, {"$set": {"email": email.strip(), "emailVerified": True}}
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


# account restore, device diagnostics, dev options


@logregin.post("/g/s/account/delete-request/cancel")
async def cancel_delete_request(request: Request):
    """Restore screen: password proves ownership; clears deletion mark."""
    t1 = timestamp()
    data = await _auth_body(request)
    secret = data.get("secret")
    if not isinstance(secret, str) or not secret.startswith("0 "):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    password_hash = Blake(data=secret, key=Config.PASSWORD_SALT, digest_size=64).hash
    query = {"passwordHash": password_hash}
    uid = _auth_uid(request)
    if uid:
        query["id"] = uid
    elif isinstance(data.get("email"), str):
        query["email"] = {
            "$regex": "^" + re.escape(data["email"]) + "$",
            "$options": "i",
        }
    else:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        row = await db.get(table="Users").find_one(query, {"id": 1, "status": 1})
        if row is None:
            return Errors.InvalidLogin(timestamp() - t1, lang=request.state.lang)
        if row.get("status", 0) == 9:
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)
        await db.get(table="Users").update_one(
            {"id": row["id"]},
            {
                "$unset": {
                    "deleteRequest": "",
                    "deleteRequestedTime": "",
                    "deletionScheduledAt": "",
                }
            },
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@logregin.post("/g/s/device/log")
@logregin.post("/x{ndcId}/s/device/log")
async def device_log(request: Request, ndcId: int = 0):
    """Client diagnostics upload; accepted and dropped, nothing stored."""
    t1 = timestamp()
    await request.body()
    return Base.Answer(spent_time=timestamp() - t1)


@logregin.get("/x{ndcId}/s/device/dev-options")
async def community_dev_options(request: Request, ndcId: int):
    """Community-scoped variant of /g/s/device/dev-options."""
    return await dev_device(request=request)
