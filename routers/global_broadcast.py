"""Admin-only global push queue, using the existing AltAmino FCM transport."""

import asyncio, logging, re
from time import time
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4
from fastapi import APIRouter, Request
from httpx import AsyncClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from helpers.database.mongo import Database
from helpers.community_access import now_iso
from helpers.processors.push import ACCOUNT, PushProcessor
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from objects.push import Push
from routers.altacm import _platform_admin

router = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)
COLLECTION = "GlobalBroadcastTasks"
OPT = {
    "status": {"$nin": [5, 9, 10, 11]},
    "banned": {"$ne": True},
    "pushSettings.pushEnabled": {"$ne": False},
    "pushSettings.pushExtensions.communityBroadcastsEnabled": {"$ne": False},
    "pushSettings.pushExtensions.globalBroadcastsEnabled": {"$ne": False},
}


async def authorized(db, uid):
    return bool(
        uid
        and _platform_admin(
            await db.get(table="Users").find_one(
                {"id": uid}, {"role": 1, "status": 1, "banned": 1}
            )
        )
    )


def parse(body):
    if not isinstance(body, dict):
        raise ValueError
    msg = body.get("message")
    if (
        not isinstance(msg, str)
        or not 1 <= len(msg.strip()) <= 200
        or any(ord(c) < 32 and c not in "\n\t" for c in msg)
    ):
        raise ValueError
    link = body.get("link") or ""
    if not isinstance(link, str) or len(link) > 1024:
        raise ValueError
    link = link.strip()
    if link:
        if any(ord(c) <= 32 or ord(c) == 127 for c in link):
            raise ValueError
        u = urlsplit(link)
        if u.scheme in ("http", "https"):
            if not u.hostname or u.username is not None or u.password is not None:
                raise ValueError
            _ = u.port
        elif u.scheme in ("ndc", "narviiapp", "aminoapp"):
            if not u.netloc or u.username is not None or u.password is not None:
                raise ValueError
            link = urlunsplit(("ndc", u.netloc, u.path, u.query, u.fragment))
        else:
            raise ValueError
    ident = body.get("requestId")
    if not isinstance(ident, str) or str(UUID(ident)) != ident.lower():
        raise ValueError
    return msg.strip(), link, ident.lower()


def dto(row):
    return {
        k: row.get(k)
        for k in (
            "id",
            "message",
            "link",
            "status",
            "createdTime",
            "modifiedTime",
            "totalMatched",
            "totalSend",
        )
    }


@router.post("/altteam/s/broadcast")
async def create(request: Request):
    uid = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    db = await Database().init()
    try:
        if not await authorized(db, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        try:
            if len(await request.body()) > 8192:
                raise ValueError
            msg, link, ident = parse(request.state.json_body)
        except (ValueError, TypeError, AttributeError):
            return Errors.InvalidRequest(lang=request.state.lang)
        table = db.get(table=COLLECTION)
        prev = await table.find_one({"_id": ident})
        if prev:
            if (
                prev.get("senderUid") == uid
                and prev.get("message") == msg
                and prev.get("link") == link
            ):
                return Base.Answer({"broadcast": dto(prev)})
            return Errors.InvalidRequest(lang=request.state.lang)
        if ACCOUNT is None:
            return Errors.InvalidRequest(lang=request.state.lang)
        # Global one-per-minute slot, atomically unique even across workers.
        now = int(time())
        row = {
            "_id": ident,
            "id": ident,
            "senderUid": uid,
            "message": msg,
            "link": link,
            "status": "queued",
            "slot": now // 60,
            "queuedAt": now,
            "createdTime": now_iso(),
            "modifiedTime": now_iso(),
            "totalMatched": 0,
            "totalSend": 0,
        }
        try:
            await table.insert_one(row)
        except DuplicateKeyError:
            prev = await table.find_one({"_id": ident})
            if (
                prev
                and prev.get("senderUid") == uid
                and prev.get("message") == msg
                and prev.get("link") == link
            ):
                return Base.Answer({"broadcast": dto(prev)})
            return Errors.InvalidRequest(lang=request.state.lang)
        return Base.Answer({"broadcast": dto(row)})
    finally:
        db.close()


@router.get("/altteam/s/broadcast/{taskId}")
async def detail(request: Request, taskId: str):
    uid = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    db = await Database().init()
    try:
        if not await authorized(db, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        row = await db.get(table=COLLECTION).find_one({"_id": taskId})
        return (
            Base.Answer({"broadcast": dto(row)})
            if row
            else Errors.DataNotExist(lang=request.state.lang)
        )
    finally:
        db.close()


async def eligible(db):
    # Stream active accounts and batches of device tokens, without loading the entire userbase.
    batch = []
    seen = set()
    async for user in db.get(table="Users").find(OPT, {"id": 1}).batch_size(200):
        if not isinstance(user.get("id"), str):
            continue
        batch.append(user["id"])
        if len(batch) < 200:
            continue
        async for tokens in devices(db, batch, seen):
            yield tokens
        batch = []
    if batch:
        async for tokens in devices(db, batch, seen):
            yield tokens


async def devices(db, batch, seen):
    tokens = []
    async for device in db.get(table="Devices").find(
        {"uid": {"$in": batch}, "systemPushEnabled": True}, {"deviceToken": 1}
    ):
        token = device.get("deviceToken")
        if isinstance(token, str) and token and token not in seen:
            seen.add(token)
            tokens.append(token)
            if len(tokens) == 200:
                yield tokens
                tokens = []
    if tokens:
        yield tokens


async def deliver(db, row):
    table = db.get(table=COLLECTION)
    guard = {"_id": row["_id"], "status": "sending", "claim": row["claim"]}
    if not await authorized(db, row["senderUid"]) or ACCOUNT is None:
        await table.update_one(
            guard, {"$set": {"status": "failed", "modifiedTime": now_iso()}}
        )
        return
    link = row["link"] or "ndc://home"
    # Resolve first-party short links before sending; external URLs remain unchanged.
    from routers.acm_permalink import resolve_target

    target = await resolve_target(db, link)
    if target:
        link = target[4]
    payload = Push.Payload(
        0, row["id"], "AltAmino", row["message"], ndcId=0, u=link, picType=2
    )
    payload["android"]["ttl"] = "86400s"
    auth = None
    matched = sent = 0
    async with AsyncClient(timeout=10) as client:
        async for tokens in eligible(db):
            if auth is None:
                auth = await PushProcessor.Token()
                if not auth:
                    raise RuntimeError("FCM authorization unavailable")
            for offset in range(0, len(tokens), 16):
                group = tokens[offset : offset + 16]
                result = await asyncio.gather(
                    *(PushProcessor.Send(client, auth, t, payload) for t in group),
                    return_exceptions=True,
                )
                matched += len(group)
                sent += sum(x is True for x in result)
            await table.update_one(
                guard,
                {
                    "$set": {
                        "totalMatched": matched,
                        "totalSend": sent,
                        "modifiedTime": now_iso(),
                        "leaseUntil": int(time()) + 1800,
                    }
                },
            )
    await table.update_one(
        guard,
        {
            "$set": {
                "status": "completed"
                if sent == matched
                else ("partial" if sent else "failed"),
                "totalMatched": matched,
                "totalSend": sent,
                "modifiedTime": now_iso(),
            }
        },
    )


async def run_once(db):
    table = db.get(table=COLLECTION)
    now = int(time())
    await table.update_many(
        {"status": "sending", "leaseUntil": {"$lt": now}},
        {"$set": {"status": "interrupted", "modifiedTime": now_iso()}},
    )
    await table.update_many(
        {"status": "queued", "queuedAt": {"$lt": now - 3600}},
        {"$set": {"status": "failed", "modifiedTime": now_iso()}},
    )
    if ACCOUNT is None:
        return False
    row = await table.find_one_and_update(
        {"status": "queued"},
        {
            "$set": {
                "status": "sending",
                "claim": uuid4().hex,
                "leaseUntil": now + 1800,
                "modifiedTime": now_iso(),
            }
        },
        sort=[("queuedAt", 1)],
        return_document=ReturnDocument.AFTER,
    )
    if not row:
        return False
    try:
        await deliver(db, row)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Global broadcast failed")
        await table.update_one(
            {"_id": row["_id"], "status": "sending", "claim": row["claim"]},
            {"$set": {"status": "interrupted", "modifiedTime": now_iso()}},
        )
    return True


async def global_broadcast_loop():
    db = await Database().init()
    try:
        table = db.get(table=COLLECTION)
        await table.create_index("slot", unique=True, name="global_broadcast_slot")
        await table.create_index(
            [("status", 1), ("queuedAt", 1)], name="global_broadcast_due"
        )
        while True:
            try:
                await run_once(db)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Global broadcast worker failed")
            await asyncio.sleep(2)
    finally:
        db.close()
