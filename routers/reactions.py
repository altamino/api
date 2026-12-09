"""Emoji/sticker reactions; include before routers.chats so its catch-all POST cannot swallow .../reaction."""

from contextlib import asynccontextmanager
from hashlib import sha256
from time import time as timestamp

from fastapi import APIRouter, Request
from redis.exceptions import LockError

from helpers import reaction_cache
from helpers.community_access import is_member, now_iso
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.decorators.validauth import validauth_required
from helpers.fan_access import can_read_fan_content, can_use_fans_chat
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

reactions = APIRouter()
reactions.route_class = CachableRoute
MAX_PER_USER = 12
KINDS = ("emoji", "sticker")


@asynccontextmanager
async def _mutation_lock(ndcId, target, uid):
    """Shared across API workers: serialize the per-user reaction cap and replacements."""
    digest = sha256(f"{ndcId}:{target}:{uid}".encode()).hexdigest()
    async with get_redis().lock(
        "reaction-lock:" + digest, timeout=15, blocking_timeout=3
    ):
        yield


def _reaction_fields(data, uid):
    kind, value = data.get("kind"), data.get("value")
    if kind not in KINDS or not isinstance(value, str) or not value or len(value) > 200:
        return None
    if data.get("uid") not in (None, uid) or any(ord(c) < 32 for c in value):
        return None
    if kind == "emoji" and (len(value) > 64 or not any(ord(c) > 127 for c in value)):
        return None
    return kind, value


async def message_summaries(
    db, ndcId: int, chatId: str, message_ids: list, viewer
) -> dict:
    """reactionSummary for a page of chat messages, keyed by messageId (one query per page)."""
    if not message_ids:
        return {}
    prefix = f"message:{chatId}:"
    out: dict[str, dict] = {}
    seen = set()
    async for row in (
        db.get(f"x{ndcId}", "Reactions")
        .find({"target": {"$in": [prefix + m for m in message_ids]}})
        .sort("createdTime", 1)
    ):
        identity = (row.get("target"), row.get("uid"), row.get("key"))
        if identity in seen:
            continue
        seen.add(identity)
        items = out.setdefault(row["target"][len(prefix) :], {})
        item = items.setdefault(
            row["key"],
            {
                "key": row["key"],
                "kind": row["kind"],
                "value": row["value"],
                "icon": row.get("icon"),
                "count": 0,
                "selected": False,
            },
        )
        item["count"] += 1
        item["selected"] = item["selected"] or row["uid"] == viewer
    return {m: list(v.values()) for m, v in out.items()}


def _chat_access_fields(uid: str) -> dict:
    """Only what the checks below read; uid lists come back holding at most the caller."""
    caller = {"$elemMatch": {"$eq": uid}}
    return {
        "_id": 0,
        "status": 1,
        "chatType": 1,
        "fansOnly": 1,
        "hostId": 1,
        "cohostsIds": 1,
        "memberList": caller,
        "invitedList": caller,
        "bannedUids": caller,
    }


async def _message_chat(db, ndcId: int, chatId: str, uid: str):
    chat = await db.get(f"x{ndcId}", "Chats").find_one(
        {"id": chatId}, _chat_access_fields(uid)
    )
    if not chat or chat.get("status", 0) != 0 or uid in (chat.get("bannedUids") or []):
        return None
    if uid not in (chat.get("memberList") or []):
        invited = uid in (chat.get("invitedList") or [])
        if chat.get("chatType") != 2 and not invited:
            return None
        if ndcId and not await is_member(db, ndcId, uid):
            return None
    if not await can_use_fans_chat(db, ndcId, chat, uid):
        return None
    return chat


async def _message_target(db, ndcId: int, chatId: str, messageId: str, uid: str):
    if await _message_chat(db, ndcId, chatId, uid) is None:
        return None
    message = await db.get(f"x{ndcId}", f"_Chat:{chatId}").find_one(
        {"messageId": messageId}, {"messageType": 1, "isHidden": 1, "status": 1}
    )
    if (
        not message
        or message.get("messageType", 0) >= 100
        or message.get("isHidden")
        or message.get("status", 0) != 0
    ):
        return None
    return f"message:{chatId}:{messageId}"


async def _blog_target(db, ndcId: int, blogId: str, uid: str):
    blog = await db.get(f"x{ndcId}", "Blogs").find_one({"id": blogId, "status": 0})
    if not blog or not await is_member(db, ndcId, uid):
        return None
    if (
        blog.get("fansOnly") or (blog.get("extensions") or {}).get("fansOnly")
    ) and not await can_read_fan_content(db, ndcId, blog.get("authorId"), uid):
        return None
    return f"blog:{blogId}"


async def _handle(
    request: Request,
    ndcId: int,
    resolve,
    result_key: dict,
    reaction_key: str | None = None,
):
    t1 = timestamp()
    uid = request.state.session["uid"]
    db = await Database().init()
    try:
        target = await resolve(db, uid)
        if target is None:
            if request.method == "GET":
                # nothing to show isn't an error; the app queries every message
                return Base.Answer(
                    {
                        **result_key,
                        "reactionList": [],
                        "maxReactionsPerUser": MAX_PER_USER,
                    },
                    spent_time=timestamp() - t1,
                )
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "Reactions")
        if request.method in ("POST", "PUT"):
            try:
                data = request.state.json_body
                fields = _reaction_fields(data, uid)
            except Exception:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            if fields is None:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            kind, value = fields
            key = f"{kind}:{value}"
            icon = None
            if kind == "sticker":
                # any published sticker; reacting needs no ownership of the pack
                pack = await db.get(table="StickerCollections").find_one(
                    {"stickerList.stickerId": value, "status": 0}, {"stickerList.$": 1}
                )
                if not pack:
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )
                icon = pack["stickerList"][0].get("icon")
            async with _mutation_lock(ndcId, target, uid):
                mine = {
                    r["key"]
                    async for r in table.find(
                        {"target": target, "uid": uid}, {"key": 1}
                    )
                }
                if (
                    request.method != "PUT"
                    and key not in mine
                    and len(mine) >= MAX_PER_USER
                ):
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )
                row_id = sha256(f"{target}\0{uid}\0{key}".encode()).hexdigest()
                try:
                    # insert first; a failed insert must not erase the old selection
                    await table.update_one(
                        {"target": target, "uid": uid, "key": key},
                        {
                            "$setOnInsert": {
                                "_id": row_id,
                                "kind": kind,
                                "value": value,
                                "icon": icon,
                                "createdTime": now_iso(),
                            }
                        },
                        upsert=True,
                    )
                    if request.method == "PUT":
                        await table.delete_many(
                            {"target": target, "uid": uid, "key": {"$ne": key}}
                        )
                finally:
                    # before the websocket invalidation, so refetches see the new version
                    version = await reaction_cache.bump(ndcId, target)
        elif request.method == "DELETE":
            async with _mutation_lock(ndcId, target, uid):
                try:
                    await table.delete_many(
                        {"target": target, "uid": uid, "key": reaction_key}
                    )
                finally:
                    version = await reaction_cache.bump(ndcId, target)
        if request.method in ("POST", "PUT", "DELETE") and result_key.get("messageId"):
            from helpers.reaction_updates import invalidate_message

            await invalidate_message(
                ndcId, result_key["threadId"], result_key["messageId"]
            )
        if request.method == "GET":
            reaction_list = await reaction_cache.summary(db, ndcId, target, uid)
        else:
            reaction_list = await reaction_cache.summary_after_write(
                db, ndcId, target, uid, version
            )
        return Base.Answer(
            {
                **result_key,
                "reactionList": reaction_list,
                "maxReactionsPerUser": MAX_PER_USER,
            },
            spent_time=timestamp() - t1,
        )
    except LockError:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@reactions.get("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction")
@reactions.get("/g/s/chat/thread/{chatId}/message/{messageId}/reaction")
@reactions.post("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction")
@reactions.post("/g/s/chat/thread/{chatId}/message/{messageId}/reaction")
@reactions.put("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction")
@reactions.put("/g/s/chat/thread/{chatId}/message/{messageId}/reaction")
@turtlelimiter(limit=60, period=TurtleTime.minute, tag="reaction", reaction_reads=True)
@validauth_required
async def message_reaction(
    request: Request, chatId: str, messageId: str, ndcId: int = 0
):
    return await _handle(
        request,
        ndcId,
        lambda db, uid: _message_target(db, ndcId, chatId, messageId, uid),
        {"messageId": messageId, "threadId": chatId},
    )


@reactions.delete(
    "/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction/{reactionKey}"
)
@reactions.delete(
    "/g/s/chat/thread/{chatId}/message/{messageId}/reaction/{reactionKey}"
)
@turtlelimiter(limit=60, period=TurtleTime.minute, tag="reaction")
@validauth_required
async def delete_message_reaction(
    request: Request, chatId: str, messageId: str, reactionKey: str, ndcId: int = 0
):
    return await _handle(
        request,
        ndcId,
        lambda db, uid: _message_target(db, ndcId, chatId, messageId, uid),
        {"messageId": messageId, "threadId": chatId},
        reactionKey,
    )


@reactions.get("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/reaction-users")
@reactions.get("/g/s/chat/thread/{chatId}/message/{messageId}/reaction-users")
@turtlelimiter(limit=20, period=TurtleTime.minute, tag="reaction-users")
@validauth_required
async def reaction_users(
    request: Request,
    chatId: str,
    messageId: str,
    ndcId: int = 0,
    key: str | None = None,
    start: int = 0,
    size: int = 30,
):
    """Minimal public profiles only; access is identical to reading the target message."""
    t1 = timestamp()
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        target = await _message_target(db, ndcId, chatId, messageId, uid)
        if target is None:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if (
            start < 0
            or start > 10000
            or size < 1
            or size > 50
            or (key is not None and len(key) > 208)
        ):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        query = {"target": target}
        if key:
            query["key"] = key
        # group legacy duplicates before paging; never expose account docs
        pipeline = [
            {"$match": query},
            {"$group": {"_id": "$uid", "keys": {"$addToSet": "$key"}}},
            {"$sort": {"_id": 1}},
            {"$skip": start},
            {"$limit": size + 1},
        ]
        rows = [
            row async for row in db.get(f"x{ndcId}", "Reactions").aggregate(pipeline)
        ]
        fields = {"id": 1, "nickname": 1, "icon": 1, "status": 1}
        ids = [row["_id"] for row in rows[:size]]
        local = {}
        if ids:
            async for profile in db.get(f"x{ndcId}", "Users").find(
                {"id": {"$in": ids}}, fields
            ):
                local.setdefault(profile["id"], profile)
        missing = [uid for uid in ids if uid not in local]
        global_profiles = {}
        if missing:
            async for profile in db.get(table="Users").find(
                {"id": {"$in": missing}}, fields
            ):
                global_profiles.setdefault(profile["id"], profile)
        profiles = []
        for row in rows[:size]:
            profile = local.get(row["_id"]) or global_profiles.get(row["_id"])
            if not profile or profile.get("status", 0) != 0:
                continue
            profiles.append(
                {
                    "uid": row["_id"],
                    "nickname": profile.get("nickname") or "User",
                    "icon": profile.get("icon"),
                    "reactionKeys": sorted(row["keys"]),
                }
            )
        return Base.Answer(
            {
                "userProfileList": profiles,
                "hasMore": len(rows) > size,
                "nextStart": start + min(size, len(rows)),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@reactions.get("/x{ndcId}/s/blog/{blogId}/reaction")
@reactions.post("/x{ndcId}/s/blog/{blogId}/reaction")
@reactions.put("/x{ndcId}/s/blog/{blogId}/reaction")
@turtlelimiter(limit=60, period=TurtleTime.minute, tag="reaction")
@validauth_required
async def blog_reaction(request: Request, ndcId: int, blogId: str):
    return await _handle(
        request,
        ndcId,
        lambda db, uid: _blog_target(db, ndcId, blogId, uid),
        {"blogId": blogId},
    )


@reactions.delete("/x{ndcId}/s/blog/{blogId}/reaction/{reactionKey}")
@turtlelimiter(limit=60, period=TurtleTime.minute, tag="reaction")
@validauth_required
async def delete_blog_reaction(
    request: Request, ndcId: int, blogId: str, reactionKey: str
):
    return await _handle(
        request,
        ndcId,
        lambda db, uid: _blog_target(db, ndcId, blogId, uid),
        {"blogId": blogId},
        reactionKey,
    )


@reactions.get("/x{ndcId}/s/chat/thread/{chatId}/reaction-summary")
@reactions.get("/g/s/chat/thread/{chatId}/reaction-summary")
@turtlelimiter(limit=120, period=TurtleTime.minute, tag="reaction-batch")
@validauth_required
async def reaction_batch(
    request: Request, chatId: str, messageIds: str = "", ndcId: int = 0
):
    """Up to 100 visible-message summaries, same access checks as GET /reaction; missing/unreadable targets map to empty."""
    t1 = timestamp()
    ids = list(dict.fromkeys(messageIds.split(",")))
    if (
        len(messageIds) > 20000
        or not 1 <= len(ids) <= 100
        or any(
            not mid or len(mid) > 160 or any(ord(ch) < 32 for ch in mid) for mid in ids
        )
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        summaries = {mid: [] for mid in ids}
        if await _message_chat(db, ndcId, chatId, uid) is not None:
            rows = db.get(f"x{ndcId}", f"_Chat:{chatId}").find(
                {"messageId": {"$in": ids}},
                {"messageId": 1, "messageType": 1, "isHidden": 1, "status": 1},
            )
            allowed = []
            seen = set()
            async for row in rows:
                mid = row.get("messageId")
                if mid in seen:
                    continue
                seen.add(
                    mid
                )  # Match legacy find_one behavior for duplicate message IDs.
                if (
                    row.get("messageType", 0) < 100
                    and not row.get("isHidden")
                    and row.get("status", 0) == 0
                ):
                    allowed.append(mid)
            if allowed:
                summaries.update(
                    await message_summaries(db, ndcId, chatId, allowed, uid)
                )
        return Base.Answer(
            {
                "threadId": chatId,
                "reactionSummary": summaries,
                "reactionBatchVersion": 1,
                "maxReactionsPerUser": MAX_PER_USER,
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()
