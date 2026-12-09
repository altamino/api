"""Sign in with Google: secret "30 <Google ID token>" on /g/s/auth/login."""

from asyncio import to_thread
from secrets import token_urlsafe
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from helpers import amino_ids
from helpers.aquarium import Blake
from helpers.config import Config
from helpers.database.models import Community, Global, ModelFabric
from helpers.identity import find_users_by_email
from helpers.processors.email import EmailProcessor

WEB_CLIENT_IDS: set[str] = {
    "1006754587259-jl9v3mpob6teflllpjnlcbfjrnpdnljs.apps.googleusercontent.com"
}  # filled at deploy time with the AltAmino Web OAuth client id
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
PREFIX = "30 "


def is_google(secret) -> bool:
    return isinstance(secret, str) and secret.startswith(PREFIX)


def _verify_sync(token: str) -> dict:
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(token, Request(), audience=None)


async def verify(secret: str) -> dict | None:
    """Google-signed claims for this app, or None if invalid/unverified."""
    token = secret[len(PREFIX) :].strip()
    if not token or len(token) > 4096 or not WEB_CLIENT_IDS:
        return None
    try:
        claims = await to_thread(_verify_sync, token)
    except Exception as e:  # signature, expiry, malformed, network
        print("google login: token rejected:", type(e).__name__)
        return None
    if (
        claims.get("aud") not in WEB_CLIENT_IDS
        or claims.get("iss") not in ISSUERS
        or not claims.get("sub")
    ):
        return None
    return claims


def _nickname(claims: dict) -> str:
    name = " ".join(str(claims.get("name") or "").split())
    if not name:
        name = str(claims.get("email") or "").split("@")[0]
    return (name or "AltAmino")[:24]


async def account(db, claims: dict) -> tuple[dict, bool]:
    """Global Users row and created flag; links by verified e-mail if needed."""
    users = db.get(table="Users")
    sub = str(claims["sub"])
    row = await users.find_one({"googleId": sub})
    if row is not None:
        return row, False
    email = EmailProcessor.Normalize(claims.get("email"))
    verified = claims.get("email_verified") in (True, "true")
    if not email or not verified:
        raise LookupError("no verified e-mail")
    matches = await find_users_by_email(users, email)
    if len(matches) > 1:
        # Legacy Gmail aliases collapsed onto two accounts: do not pick one.
        raise LookupError("e-mail has several accounts")
    if matches:
        row = matches[0]
        if row.get("googleId") not in (None, "") or row.get("emailVerified") is False:
            raise LookupError("e-mail already has an account")
        linked = await users.find_one_and_update(
            {"id": row["id"], "googleId": {"$in": [None, ""]}},
            {"$set": {"googleId": sub}},
            return_document=True,
        )
        if linked is not None:
            return linked, False
        # Another request linked this Google account first.
        again = await users.find_one({"googleId": sub})
        if again is not None:
            return again, False
        raise LookupError("e-mail already has an account")
    uid = str(uuid4())
    nickname = _nickname(claims)
    password_hash = Blake(
        data="0 " + token_urlsafe(32), key=Config.PASSWORD_SALT, digest_size=64
    ).hash
    user = ModelFabric.Construct(
        Global.Users,
        id=uid,
        nickname=nickname,
        email=email,
        passwordHash=password_hash,
        aminoId=await amino_ids.for_nickname(users, nickname),
    )
    user["emailVerified"] = True
    user["googleId"] = sub
    user["emailKey"] = EmailProcessor.Canonical(email)
    try:
        await users.insert_one(user)
    except DuplicateKeyError:
        # A concurrent login created this Google account or this mailbox first.
        again = await users.find_one({"googleId": sub})
        if again is not None:
            return again, False
        if await find_users_by_email(users, email):
            raise LookupError("e-mail already has an account") from None
        raise
    await db.get(database="x0", table="Users").insert_one(
        ModelFabric.Construct(Community.Users, id=uid, nickname=nickname)
    )
    return await users.find_one({"id": uid}), True


LINKED_ELSEWHERE = {
    "pt": "Essa conta Google já está ligada a outra conta do AltAmino.",
    "es": "Esta cuenta de Google ya está vinculada a otra cuenta de AltAmino.",
    "ru": "Этот аккаунт Google уже привязан к другому аккаунту AltAmino.",
    "fr": "Ce compte Google est déjà lié à un autre compte AltAmino.",
    "en": "This Google account is already linked to another AltAmino account.",
}


async def link(db, uid: str, claims: dict) -> bool:
    """Set googleId on uid; False if another account owns it."""
    users = db.get(table="Users")
    sub = str(claims["sub"])
    owner = await users.find_one({"googleId": sub}, {"id": 1})
    if owner is not None and owner["id"] != uid:
        return False
    try:
        await users.update_one({"id": uid}, {"$set": {"googleId": sub}})
    except DuplicateKeyError:
        return False
    return True


async def unlink(db, uid: str):
    await db.get(table="Users").update_one({"id": uid}, {"$set": {"googleId": None}})
