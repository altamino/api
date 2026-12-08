"""Sign in with Google (secret "30 <Google ID token>" on /g/s/auth/login).

The token must be issued by Google for one of WEB_CLIENT_IDS (the Web OAuth client the app passes to
GoogleSignIn.requestIdToken). The account is found by googleId (the token's `sub`); if none has it yet, a
verified Google e-mail that already has an account gets linked; otherwise a new account is created with the
Google name (no usable password: the app logs back in with the 31/54 secrets this login returns).
"""

import re
from asyncio import to_thread
from secrets import token_urlsafe
from uuid import uuid4

from helpers import amino_ids
from helpers.aquarium import Blake
from helpers.config import Config
from helpers.database.models import Community, Global, ModelFabric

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
    """Google-signed claims for this app, or None (bad/expired token, other app, unverified e-mail)."""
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
    """(global Users row, created?) for these claims; links by verified e-mail when needed."""
    users = db.get(table="Users")
    sub = str(claims["sub"])
    row = await users.find_one({"googleId": sub})
    if row is not None:
        return row, False
    email = str(claims.get("email") or "").strip()
    verified = claims.get("email_verified") in (True, "true")
    if email and verified:
        row = await users.find_one_and_update(
            # an account whose e-mail was never verified may belong to whoever typed that address:
            # never hand it to the Google owner of the e-mail (the check below refuses instead)
            {
                "email": {"$regex": "^" + re.escape(email) + "$", "$options": "i"},
                "googleId": {"$in": [None, ""]},
                "emailVerified": {"$ne": False},
            },
            {"$set": {"googleId": sub}},
            return_document=True,
        )
        if row is not None:
            return row, False
    if not email or not verified:
        raise LookupError("no verified e-mail")
    # the address already has an account (linked to another Google account, or created by
    # skipping e-mail verification): never take it over and never duplicate it; that account
    # keeps logging in with its password
    if await users.find_one(
        {"email": {"$regex": "^" + re.escape(email) + "$", "$options": "i"}}, {"_id": 1}
    ):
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
    await users.insert_one(user)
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
    """Sets googleId on uid; False when that Google account already belongs to someone else."""
    users = db.get(table="Users")
    sub = str(claims["sub"])
    owner = await users.find_one({"googleId": sub}, {"id": 1})
    if owner is not None and owner["id"] != uid:
        return False
    await users.update_one({"id": uid}, {"$set": {"googleId": sub}})
    return True


async def unlink(db, uid: str):
    await db.get(table="Users").update_one({"id": uid}, {"$set": {"googleId": None}})
