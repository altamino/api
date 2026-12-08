"""Community invitations for the native AltAmino and ACM clients."""

import re
from hashlib import sha256
from secrets import token_urlsafe
from time import time as timestamp
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from pymongo.errors import DuplicateKeyError

from helpers.community_access import now_iso, page, profile
from helpers.concurrency import gather_map
from helpers.database.mongo import Database
from helpers.functions import str2b85
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

router = APIRouter(route_class=CachableRoute)
COLLECTION = "CommunityInvitations"
LOGS = "CommunityInvitationUses"
DURATIONS = {0, 1800, 3600, 43200, 86400, 259200}
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,64}")


def uid_of(r):
    return r.state.session.get("uid") if r.state.session.get("validsession") else None


def active(row):
    return bool(
        row
        and row.get("status") == 0
        and (not row.get("expiresEpoch") or row["expiresEpoch"] > timestamp())
    )


async def issuer(db, ndc, uid):
    from routers.communities import _kindred_source

    return await _kindred_source(db, ndc, uid, write=True)


def token_from(q):
    if not isinstance(q, str) or len(q) > 512:
        return None
    q = q.strip()
    if TOKEN.fullmatch(q):
        return q
    try:
        u = urlsplit(q)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or u.netloc not in (
        "altamino.top",
        "www.altamino.top",
        "service.altamino.top",
    ):
        return None
    if u.query or u.fragment:
        return None
    m = re.fullmatch(r"/invite/([A-Za-z0-9_-]{20,64})/?", u.path)
    return m[1] if m else None


async def valid_invitation(db, value, ndc=None):
    token = token_from(value)
    if not token:
        return None
    row = await db.get(table=COLLECTION).find_one({"invitationId": token})
    if not active(row) or (ndc is not None and row["ndcId"] != ndc):
        return None
    if not await issuer(db, row["ndcId"], row["authorUid"]):
        return None
    return row


async def dto(db, row, viewer, used=None):
    author = await profile(db, row["ndcId"], row["authorUid"], viewer)
    result = {
        k: row[k]
        for k in (
            "invitationId",
            "inviteCode",
            "link",
            "ndcId",
            "createdTime",
            "modifiedTime",
            "duration",
            "status",
            "type",
        )
    }
    if not active(row) and result["status"] == 0:
        result["status"] = 9
    result.update(
        author=author,
        usedUid=used,
        usedAccount=await profile(db, row["ndcId"], used, viewer) if used else None,
    )
    return result


@router.post("/g/s-x{ndcId}/community/invitation")
@router.post("/x{ndcId}/s/community/invitation")
async def create(
    request: Request, ndcId: int, duration: int | None = None, force: bool = False
):
    t = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(t - t, lang=request.state.lang)
    try:
        body = request.state.json_body
        if not isinstance(body, dict):
            raise ValueError
        duration = body.get("duration", duration if duration is not None else 86400)
        force = body.get("force", force)
        if (
            type(duration) is not int
            or duration not in DURATIONS
            or type(force) is not bool
        ):
            raise ValueError
    except (ValueError, TypeError):
        return Errors.InvalidRequest(timestamp() - t, lang=request.state.lang)
    db = await Database().init()
    try:
        if not await issuer(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t, lang=request.state.lang)
        table = db.get(table=COLLECTION)
        key = {"_id": str(ndcId) + ":" + uid}
        for _ in range(4):
            old = await table.find_one(key)
            if active(old) and not force:
                return Base.Answer(
                    {"communityInvitation": await dto(db, old, uid)},
                    spent_time=timestamp() - t,
                )
            # Prevent regeneration spam; keep one active link per issuer.
            if old and timestamp() - old.get("createdEpoch", 0) < 2:
                return Errors.InvalidRequest(timestamp() - t, lang=request.state.lang)
            now = now_iso()
            token = token_urlsafe(24)
            row = {
                "invitationId": token,
                "inviteCode": token,
                "link": "https://altamino.top/invite/" + token,
                "ndcId": ndcId,
                "authorUid": uid,
                "createdTime": now,
                "modifiedTime": now,
                "createdEpoch": int(timestamp()),
                "expiresEpoch": int(timestamp()) + duration if duration else 0,
                "duration": duration,
                "status": 0,
                "type": 0,
            }
            if old:
                result = await table.replace_one(
                    key
                    | {"invitationId": old["invitationId"], "status": old["status"]},
                    key | row,
                )
                if not result.matched_count:
                    continue
            else:
                try:
                    await table.insert_one(key | row)
                except DuplicateKeyError:
                    continue
            return Base.Answer(
                {"communityInvitation": await dto(db, row, uid)},
                spent_time=timestamp() - t,
            )
        return Errors.InvalidRequest(timestamp() - t, lang=request.state.lang)
    finally:
        db.close()


@router.get("/g/s-x{ndcId}/community/invitation")
@router.get("/x{ndcId}/s/community/invitation")
async def list_invites(
    request: Request,
    ndcId: int,
    status: str = "normal",
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t, lang=request.state.lang)
    if status != "normal":
        return Errors.InvalidRequest(timestamp() - t, lang=request.state.lang)
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        if not await issuer(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t, lang=request.state.lang)
        query = {
            "ndcId": ndcId,
            "status": 0,
            "$or": [{"expiresEpoch": 0}, {"expiresEpoch": {"$gt": int(timestamp())}}],
        }
        rows = (
            await db.get(table=COLLECTION)
            .find(query)
            .sort([("createdTime", -1), ("invitationId", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(length=size + 1)
        )
        items = await gather_map(lambda row: dto(db, row, uid), rows[:size])
        return Base.Answer(
            {
                "communityInvitationList": items,
                "paging": {
                    "nextPageToken": str2b85(str(start + size))
                    if len(rows) > size
                    else None,
                    "prevPageToken": str2b85(str(max(0, start - size)))
                    if start
                    else None,
                },
            },
            spent_time=timestamp() - t,
        )
    finally:
        db.close()


@router.get("/g/s-x{ndcId}/community/invitation/logs")
@router.get("/x{ndcId}/s/community/invitation/logs")
async def history(
    request: Request,
    ndcId: int,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t, lang=request.state.lang)
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        if not await issuer(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t, lang=request.state.lang)
        rows = (
            await db.get(table=LOGS)
            .find({"ndcId": ndcId})
            .sort([("modifiedTime", -1), ("_id", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(length=size + 1)
        )
        items = []
        for row in rows[:size]:
            item = await dto(db, row, uid, row["usedUid"])
            item["status"] = 1
            items.append(item)
        return Base.Answer(
            {
                "communityInvitationList": items,
                "paging": {
                    "nextPageToken": str2b85(str(start + size))
                    if len(rows) > size
                    else None,
                    "prevPageToken": str2b85(str(max(0, start - size)))
                    if start
                    else None,
                },
            },
            spent_time=timestamp() - t,
        )
    finally:
        db.close()


@router.delete("/g/s-x{ndcId}/community/invitation/{invitationId}")
@router.delete("/x{ndcId}/s/community/invitation/{invitationId}")
async def revoke(request: Request, ndcId: int, invitationId: str):
    from pymongo import ReturnDocument

    t = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t, lang=request.state.lang)
    db = await Database().init()
    try:
        if not await issuer(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t, lang=request.state.lang)
        row = await db.get(table=COLLECTION).find_one_and_update(
            {"ndcId": ndcId, "invitationId": invitationId, "status": 0},
            {"$set": {"status": 9, "modifiedTime": now_iso()}},
            return_document=ReturnDocument.AFTER,
        )
        if not row:
            return Errors.DataNotExist(timestamp() - t, lang=request.state.lang)
        return Base.Answer(
            {"communityInvitation": await dto(db, row, uid)}, spent_time=timestamp() - t
        )
    finally:
        db.close()


async def log_use(db, row, uid):
    key = sha256((row["invitationId"] + "|" + uid).encode()).hexdigest()
    data = {
        k: row[k]
        for k in (
            "invitationId",
            "inviteCode",
            "link",
            "ndcId",
            "authorUid",
            "createdTime",
            "duration",
            "status",
            "type",
            "expiresEpoch",
        )
    }
    data.update(usedUid=uid, modifiedTime=now_iso())
    try:
        await db.get(table=LOGS).update_one(
            {"_id": key}, {"$setOnInsert": data}, upsert=True
        )
    except DuplicateKeyError:
        pass
