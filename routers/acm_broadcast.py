"""Native ACM community broadcasts. Durable queue; no replay of interrupted sends."""

import asyncio
import logging
from datetime import UTC, datetime
from time import time as timestamp
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Request
from httpx import AsyncClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from helpers.community_access import now_iso, page
from helpers.concurrency import gather_map
from helpers.database.mongo import Database
from helpers.functions import str2b85
from helpers.processors.push import ACCOUNT, PushProcessor
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors, User
from objects.push import Push

broadcast = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)
COLLECTION = "CommunityBroadcastTasks"
MAX_SCHEDULE = 7 * 86400
MAX_PER_DAY = 24
MAX_RECIPIENTS = 20000
# error codes the app knows (SendBroadcastHelper): it shows a clear message for each
LIMIT_COUNT, LINK_NOT_IN_COMMUNITY, BAD_TIME = 2502, 2503, 2504


class PushRefused(ValueError):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.reason = reason


def refused(t1, code, reason, ndcId):
    log.info("broadcast refused x%s: %s", ndcId, reason)
    return Base.Answer(
        api_status_code=code,
        html_status_code=400,
        api_message=reason,
        spent_time=timestamp() - t1,
    )


BATCH = 200


def current_time():
    return datetime.now(UTC)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def uid_of(request):
    return (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )


async def source_for(db, ndcId, uid):
    from routers.communities import _kindred_source

    return await _kindred_source(db, ndcId, uid, write=True)


def parse_payload(body, ndcId, now):
    if not isinstance(body, dict):
        raise ValueError
    payload = body.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("aps"), dict):
        raise ValueError
    alert = payload["aps"].get("alert")
    if not isinstance(alert, str) or not 1 <= len(alert.strip()) <= 200:
        raise ValueError
    alert = alert.strip()
    link = payload.get("u")
    if not link:
        link = f"ndc://x{ndcId}"
    if not isinstance(link, str) or len(link) > 1024:
        raise ValueError
    u = urlsplit(link)
    if u.scheme == "ndc":
        if u.netloc != f"x{ndcId}":
            raise PushRefused(
                LINK_NOT_IN_COMMUNITY, "The link must point to this community."
            )
    elif u.scheme in ("http", "https"):
        if u.netloc not in ("altamino.top", "www.altamino.top", "service.altamino.top"):
            raise PushRefused(
                LINK_NOT_IN_COMMUNITY, "The link must point to this community."
            )
    else:
        raise PushRefused(
            LINK_NOT_IN_COMMUNITY, "The link must point to this community."
        )
    scheduled = body.get("scheduledTime", 0)
    if type(scheduled) is not int:
        raise ValueError
    if scheduled == 0:
        scheduled = int(now.timestamp())
    if (
        scheduled < int(now.timestamp()) - 120
        or scheduled > int(now.timestamp()) + MAX_SCHEDULE
    ):
        raise PushRefused(BAD_TIME, "Pick a delivery time within the next 7 days.")
    scheduled = max(scheduled, int(now.timestamp()))
    return {"aps": {"alert": alert}, "u": link}, scheduled


async def task_dto(db, row, viewer):
    ndc = row["ndcId"]
    person = await db.get(f"x{ndc}", "Users").find_one({"id": row["senderUid"]})
    sender = (
        User.GetUserInfo(person, ndcId=ndc, triggerUserId=viewer) if person else None
    )
    data = {
        k: row.get(k)
        for k in (
            "pushTaskId",
            "ndcId",
            "createdTime",
            "modifiedTime",
            "scheduledTime",
            "status",
            "message",
            "payload",
            "timeToLive",
            "totalMatched",
            "totalSend",
            "totalReceived",
            "totalOpened",
            "influencedOpensCount",
        )
    }
    data["sender"] = sender
    data["extensions"] = {}
    return data


@broadcast.get("/x{ndcId}/s/push/check")
async def broadcast_check(request: Request, ndcId: int):
    t1 = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        source = await source_for(db, ndcId, uid)
        if not source:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if ACCOUNT is None:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        if len(source.get("memberList") or []) > MAX_RECIPIENTS:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        from helpers.acm_broadcast_legacy import grant

        await grant(request, ndcId)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@broadcast.post("/x{ndcId}/s/push")
async def broadcast_create(request: Request, ndcId: int):
    t1 = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    now = current_time()
    try:
        payload, scheduled = parse_payload(request.state.json_body, ndcId, now)
    except PushRefused as e:
        return refused(t1, e.code, e.reason, ndcId)
    except (TypeError, ValueError, AttributeError):
        log.info("broadcast refused x%s: malformed body", ndcId)
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        source = await source_for(db, ndcId, uid)
        if not source:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if ACCOUNT is None or len(source.get("memberList") or []) > MAX_RECIPIENTS:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        from routers.acm_permalink import same_community_link

        canonical = await same_community_link(db, payload["u"], ndcId)
        if not canonical:
            return refused(
                t1,
                LINK_NOT_IN_COMMUNITY,
                "The link must point to something in this community.",
                ndcId,
            )
        payload["u"] = canonical
        # 24 slots per community per UTC delivery date, including canceled tasks.
        delivery = datetime.fromtimestamp(scheduled, UTC)
        day_key = f"{ndcId}:{delivery.date().isoformat()}"
        row = {
            "pushTaskId": str(uuid4()),
            "ndcId": ndcId,
            "senderUid": uid,
            "createdTime": iso(now),
            "modifiedTime": iso(now),
            "scheduledTime": iso(delivery),
            "scheduledEpoch": scheduled,
            "status": 1,
            "message": payload["aps"]["alert"],
            "payload": payload,
            "timeToLive": 86400,
            "totalMatched": 0,
            "totalSend": 0,
            "totalReceived": 0,
            "totalOpened": 0,
            "influencedOpensCount": 0,
        }
        table = db.get(table=COLLECTION)
        # The legacy daily key is slot zero. Unique IDs enforce the cap atomically.
        for slot in range(MAX_PER_DAY):
            key = day_key if slot == 0 else f"{day_key}:{slot}"
            row["_id"] = key
            try:
                await table.insert_one(row)
                break
            except DuplicateKeyError:
                prev = await table.find_one({"_id": key})
                if (
                    prev
                    and prev.get("senderUid") == uid
                    and prev.get("payload") == payload
                    and abs(prev.get("scheduledEpoch", 0) - scheduled) <= 120
                ):
                    return Base.Answer(
                        {"pushTask": await task_dto(db, prev, uid)},
                        spent_time=timestamp() - t1,
                    )
        else:
            return refused(
                t1,
                LIMIT_COUNT,
                "This community has reached its limit of 24 broadcasts per day (UTC).",
                ndcId,
            )
        return Base.Answer(
            {"pushTask": await task_dto(db, row, uid)}, spent_time=timestamp() - t1
        )
    finally:
        db.close()


@broadcast.get("/x{ndcId}/s/push")
async def broadcast_list(
    request: Request,
    ndcId: int,
    status: str | None = None,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t1 = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    start, size = page(start, size, pageToken)
    query = {"ndcId": ndcId}
    if status:
        try:
            states = [int(x) for x in status.split(",")]
            if any(x not in (1, 2, 3, 4, 5, 8, 9) for x in states):
                raise ValueError
        except ValueError:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        query["status"] = {"$in": states}
    db = await Database().init()
    try:
        if not await source_for(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table=COLLECTION)
        total = await table.count_documents(query)
        rows = (
            await table.find(query)
            .sort([("createdTime", -1), ("pushTaskId", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(length=size + 1)
        )
        more = len(rows) > size
        items = await gather_map(lambda row: task_dto(db, row, uid), rows[:size])
        return Base.Answer(
            {
                "pushTaskList": items,
                "pushTaskCount": total,
                "paging": {
                    "nextPageToken": str2b85(str(start + size)) if more else None,
                    "prevPageToken": str2b85(str(max(0, start - size)))
                    if start
                    else None,
                },
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@broadcast.get("/x{ndcId}/s/push/{taskId}")
async def broadcast_detail(request: Request, ndcId: int, taskId: str):
    t1 = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        if not await source_for(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        row = await db.get(table=COLLECTION).find_one(
            {"ndcId": ndcId, "pushTaskId": taskId}
        )
        if not row:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            {"pushTask": await task_dto(db, row, uid)}, spent_time=timestamp() - t1
        )
    finally:
        db.close()


@broadcast.post("/x{ndcId}/s/push/{taskId}/status")
async def broadcast_status(request: Request, ndcId: int, taskId: str):
    t1 = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
        if type(data.get("status")) is not int or data["status"] != 5:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        if not await source_for(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table=COLLECTION)
        row = await table.find_one_and_update(
            {"ndcId": ndcId, "pushTaskId": taskId, "status": 1},
            {"$set": {"status": 5, "modifiedTime": now_iso()}},
            return_document=ReturnDocument.AFTER,
        )
        if not row:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            {"pushTask": await task_dto(db, row, uid)}, spent_time=timestamp() - t1
        )
    finally:
        db.close()


async def eligible_devices(db, ndcId, members):
    # Respect both community/global account preferences and device-level opt-out.
    opt = {
        "status": {"$nin": [5, 9, 10, 11]},
        "pushSettings.pushEnabled": {"$ne": False},
        "pushSettings.pushExtensions.communityBroadcastsEnabled": {"$ne": False},
    }
    seen = set()
    for offset in range(0, len(members), BATCH):
        group = members[offset : offset + BATCH]
        active = [
            r["id"]
            async for r in db.get(f"x{ndcId}", "Users").find(
                {"id": {"$in": group}, "banned": {"$ne": True}} | opt, {"id": 1}
            )
        ]
        allowed = [
            r["id"]
            async for r in db.get(table="Users").find(
                {"id": {"$in": active}} | opt, {"id": 1}
            )
        ]
        tokens = []
        async for row in db.get(table="Devices").find(
            {"uid": {"$in": allowed}, "systemPushEnabled": True}, {"deviceToken": 1}
        ):
            token = row.get("deviceToken")
            if isinstance(token, str) and token and token not in seen:
                seen.add(token)
                tokens.append(token)
        yield tokens


async def deliver(db, row):
    table = db.get(table=COLLECTION)
    key = {"_id": row["_id"], "status": 4, "claim": row["claim"]}
    source = await source_for(db, row["ndcId"], row["senderUid"])
    if not source or ACCOUNT is None:
        await table.update_one(key, {"$set": {"status": 9, "modifiedTime": now_iso()}})
        return
    members = list(
        dict.fromkeys(i for i in (source.get("memberList") or []) if isinstance(i, str))
    )
    if len(members) > MAX_RECIPIENTS:
        await table.update_one(key, {"$set": {"status": 9, "modifiedTime": now_iso()}})
        return
    from routers.acm_permalink import same_community_link

    canonical = await same_community_link(db, row["payload"]["u"], row["ndcId"])
    if not canonical:
        await table.update_one(key, {"$set": {"status": 9, "modifiedTime": now_iso()}})
        return
    message = Push.Payload(
        0,
        row["pushTaskId"],
        source.get("name") or "AltAmino",
        row["message"],
        ndcId=row["ndcId"],
        u=canonical,
        picType=2,
    )
    message["android"]["ttl"] = "86400s"
    sent = matched = 0
    auth = None
    async with AsyncClient(timeout=10) as client:
        async for tokens in eligible_devices(db, row["ndcId"], members):
            if not tokens:
                continue
            if auth is None:
                auth = await PushProcessor.Token()
                if not auth:
                    raise RuntimeError("FCM authorization unavailable")
            matched += len(tokens)
            for offset in range(0, len(tokens), 16):
                result = await asyncio.gather(
                    *(
                        PushProcessor.Send(client, auth, t, message)
                        for t in tokens[offset : offset + 16]
                    ),
                    return_exceptions=True,
                )
                sent += sum(x is True for x in result)
            await table.update_one(
                key,
                {
                    "$set": {
                        "totalMatched": matched,
                        "totalSend": sent,
                        "modifiedTime": now_iso(),
                        "leaseUntil": int(timestamp()) + 1800,
                    }
                },
            )
    # FCM acceptance is not confirmation of delivery or opens.
    await table.update_one(
        key,
        {
            "$set": {
                "status": 8 if sent or not matched else 9,
                "totalMatched": matched,
                "totalSend": sent,
                "modifiedTime": now_iso(),
            }
        },
    )


async def run_once(db):
    table = db.get(table=COLLECTION)
    now = int(timestamp())
    # A worker interruption could have partially delivered. Do not resend.
    await table.update_many(
        {"status": 4, "leaseUntil": {"$lt": now}},
        {"$set": {"status": 9, "modifiedTime": now_iso()}},
    )
    await table.update_many(
        {"status": 1, "scheduledEpoch": {"$lt": now - 86400}},
        {"$set": {"status": 9, "modifiedTime": now_iso()}},
    )
    if ACCOUNT is None:
        return False
    row = await table.find_one_and_update(
        {"status": 1, "scheduledEpoch": {"$lte": now}},
        {
            "$set": {
                "status": 4,
                "claim": uuid4().hex,
                "leaseUntil": now + 1800,
                "modifiedTime": now_iso(),
            }
        },
        sort=[("scheduledEpoch", 1)],
        return_document=ReturnDocument.AFTER,
    )
    if not row:
        return False
    try:
        await deliver(db, row)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Community broadcast failed")
        await table.update_one(
            {"_id": row["_id"], "claim": row["claim"], "status": 4},
            {"$set": {"status": 9, "modifiedTime": now_iso()}},
        )
    return True


async def broadcast_loop():
    db = await Database().init()
    try:
        table = db.get(table=COLLECTION)
        await table.create_index(
            [("status", 1), ("scheduledEpoch", 1)], name="broadcast_due"
        )
        await table.create_index(
            [("ndcId", 1), ("createdTime", -1)], name="broadcast_history"
        )
        while True:
            try:
                worked = await run_once(db)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Broadcast worker failed")
                worked = False
            await asyncio.sleep(2 if worked else 15)
    finally:
        db.close()
