"""Native community sticker sharing. Request state and publication are atomic on the pack."""

from uuid import uuid4

from fastapi import Request

from helpers.community_access import is_member, now_iso, page, staff_level
from helpers.concurrency import gather_map
from helpers.database.mongo import Database
from helpers.functions import calculate_page_tokens
from objects import Base, Errors
from objects.types.store import StoreItemType

TYPE = StoreItemType.StickerCollection


def scope(n):
    return {"ndcId": n, "collectionType": 3, "status": 0}


def shared(n):
    return scope(n) | {"isShared": True}


def request_query(n, status=1):
    return scope(n) | {"shareRequest.status": status}


def uid_of(req):
    return (
        req.state.session.get("uid") if req.state.session.get("validsession") else None
    )


async def active_account(db, uid):
    return bool(
        uid
        and await db.get(table="Users").find_one(
            {"id": uid, "status": {"$nin": [5, 9, 10, 11]}, "banned": {"$ne": True}},
            {"id": 1},
        )
    )


async def active_community(db, n):
    return n > 0 and bool(
        await db.get(table="Communities").find_one({"id": n, "status": 0}, {"id": 1})
    )


async def member(db, n, uid):
    return (
        await active_account(db, uid)
        and await active_community(db, n)
        and await is_member(db, n, uid)
        and bool(
            await db.get(f"x{n}", "Users").find_one(
                {
                    "id": uid,
                    "status": {"$nin": [5, 9, 10, 11]},
                    "banned": {"$ne": True},
                },
                {"id": 1},
            )
        )
    )


async def manager(db, n, uid):
    if not await active_account(db, uid) or not await active_community(db, n):
        return False
    level = await staff_level(db, n, uid)
    return level >= 3 or (level >= 2 and await member(db, n, uid))


def usable(doc):
    return bool(
        doc
        and any(
            s.get("status", 0) == 0
            and s.get("stickerId")
            and (s.get("icon") or s.get("iconV2"))
            for s in doc.get("stickerList") or []
        )
    )


async def submit(db, n, uid, cid):
    if not await member(db, n, uid):
        return None
    t = db.get(table="StickerCollections")
    q = scope(n) | {"collectionId": cid, "creatorId": uid}
    d = await t.find_one(q)
    if not usable(d):
        return None
    if d.get("isShared") or (d.get("shareRequest") or {}).get("status") == 1:
        return d
    stamp = now_iso()
    r = {
        "requestId": str(uuid4()),
        "uid": uid,
        "status": 1,
        "createdTime": stamp,
        "modifiedTime": stamp,
    }
    out = await t.update_one(
        q
        | {
            "isShared": {"$ne": True},
            "shareRequest.status": {"$ne": 1},
            "shareRevision": d.get("shareRevision"),
        },
        {"$set": {"shareRequest": r}},
    )
    return await t.find_one(q) if out.matched_count else None


async def review(db, n, uid, rid, approve):
    if not await manager(db, n, uid):
        return None
    t = db.get(table="StickerCollections")
    q = scope(n) | {"shareRequest.requestId": rid}
    d = await t.find_one(q)
    if not d:
        return None
    wanted = 2 if approve else 3
    if (d.get("shareRequest") or {}).get("status") == wanted:
        return d
    if (d.get("shareRequest") or {}).get("status") != 1:
        return None
    if approve and (not usable(d) or not await member(db, n, d.get("creatorId"))):
        return None
    stamp = now_iso()
    fields = {
        "shareRequest.status": wanted,
        "shareRequest.modifiedTime": stamp,
        "shareRequest.reviewerUid": uid,
        "isShared": approve,
    }
    if approve:
        fields.update(
            availableNdcIds=[n], restrictType=3, price=0, sharedOrder=2147483647
        )
    result = await t.update_one(
        q | {"shareRequest.status": 1, "shareRevision": d.get("shareRevision")},
        {"$set": fields},
    )
    if not result.matched_count:
        return None
    return await t.find_one(q)


async def ref(db, d, n, viewer, include=True):
    from routers.communities import _shape_collection

    out = await _shape_collection(db, d, n, include, reader_uid=viewer)
    # Native isShared() recognizes role 254 only on the projected pack author.
    # Creator identity/permissions remain the original creator in storage.
    if d.get("isShared") and d.get("ndcId") == n and out.get("author"):
        out["author"] = {**out["author"], "role": 254}
    out.pop("shareRequest", None)
    return out


async def request_dto(db, d, n, viewer):
    r = d["shareRequest"]
    return {
        "requestId": r["requestId"],
        "uid": r["uid"],
        "status": r["status"],
        "createdTime": r["createdTime"],
        "refObjectId": d["collectionId"],
        "refObjectType": TYPE,
        "refObject": await ref(db, d, n, viewer),
    }


def section(n):
    return {
        "storeSectionId": "community-shared",
        "sectionGroupId": "sticker",
        "storeGroupId": "community-shared",
        "name": "Community stickers",
    }


async def store_items(db, n, viewer, start, size):
    if not await member(db, n, viewer) and not await manager(db, n, viewer):
        return None
    t = db.get(table="StickerCollections")
    q = shared(n)
    items = []
    async for d in (
        t.find(q)
        .sort([("sharedOrder", 1), ("createdTime", -1), ("collectionId", 1)])
        .skip(start)
        .limit(size)
    ):
        obj = await ref(db, d, n, viewer)
        restriction = obj["restrictionInfo"]
        items.append(
            {
                "refObjectId": d["collectionId"],
                "refObjectType": TYPE,
                "createdTime": d.get("createdTime"),
                "itemBasicInfo": {"name": d.get("name"), "icon": d.get("icon")},
                "itemRestrictionInfo": restriction,
                "refObject": obj,
            }
        )
    return {
        "storeItemList": items,
        "storeSection": section(n),
        "allItemsCount": await t.count_documents(q),
        "paging": calculate_page_tokens(start, size, items),
    }


async def purchase_shared(db, n, viewer, cid):
    if not await member(db, n, viewer):
        return None
    t = db.get(table="StickerCollections")
    d = await t.find_one(shared(n) | {"collectionId": cid})
    if not usable(d):
        return None
    from routers.communities import _grant_ownership

    await _grant_ownership(db, viewer, cid, isActivated=True)
    obj = await ref(db, d, n, viewer)
    return {
        "refObjectId": cid,
        "refObjectType": TYPE,
        "createdTime": d.get("createdTime"),
        "itemBasicInfo": {"name": d.get("name"), "icon": d.get("icon")},
        "itemRestrictionInfo": obj["restrictionInfo"],
        "refObject": obj,
    }


def attach(router):
    @router.get("/x{ndcId}/s/store/share-requests/pending-check")
    @router.get("/g/s/store/share-requests/pending-check")
    async def pending_check(request: Request, objectType: int = TYPE, ndcId: int = 0):
        uid = uid_of(request)
        if not uid:
            return Errors.InvalidSession()
        db = await Database().init()
        try:
            if objectType != TYPE or not await manager(db, ndcId, uid):
                return Base.Answer({"pendingShareRequestCount": 0})
            count = await db.get(table="StickerCollections").count_documents(
                request_query(ndcId)
            )
            return Base.Answer({"pendingShareRequestCount": count})
        finally:
            db.close()

    @router.post("/x{ndcId}/s/store/share-requests")
    @router.post("/g/s/store/share-requests")
    async def share_request(request: Request, ndcId: int = 0):
        uid = uid_of(request)
        if not uid:
            return Errors.InvalidSession()
        try:
            body = request.state.json_body
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            body = {}
        cid = body.get("objectId", request.query_params.get("objectId"))
        try:
            typ = int(body.get("objectType", request.query_params.get("objectType", 0)))
        except (ValueError, TypeError):
            return Errors.InvalidRequest()
        if typ != TYPE or not isinstance(cid, str) or not cid or len(cid) > 100:
            return Errors.InvalidRequest()
        db = await Database().init()
        try:
            if not await member(db, ndcId, uid):
                return Errors.NotEnoughRights()
            d = await submit(db, ndcId, uid, cid)
            if not d:
                return Errors.InvalidRequest()
            return Base.Answer(
                {"shareRequest": await request_dto(db, d, ndcId, uid)}
                if d.get("shareRequest")
                else {}
            )
        finally:
            db.close()

    @router.get("/x{ndcId}/s/store/share-requests")
    async def list_requests(
        request: Request,
        ndcId: int,
        objectType: int = TYPE,
        status: int = 1,
        start: int = 0,
        size: int = 25,
        pageToken: str | None = None,
    ):
        uid = uid_of(request)
        if not uid:
            return Errors.InvalidSession()
        if objectType != TYPE or status not in (1, 2, 3):
            return Errors.InvalidRequest()
        db = await Database().init()
        try:
            if not await manager(db, ndcId, uid):
                return Errors.NotEnoughRights()
            start, size = page(start, size, pageToken)
            t = db.get(table="StickerCollections")
            q = request_query(ndcId, status)
            docs = [
                d
                async for d in (
                    t.find(q)
                    .sort([("shareRequest.createdTime", -1), ("collectionId", 1)])
                    .skip(start)
                    .limit(size)
                )
            ]
            rows = await gather_map(lambda d: request_dto(db, d, ndcId, uid), docs)
            return Base.Answer(
                {
                    "shareRequestList": rows,
                    "shareRequestCount": await t.count_documents(q),
                    "paging": calculate_page_tokens(start, size, rows),
                }
            )
        finally:
            db.close()

    @router.post("/x{ndcId}/s/store/share-requests/{requestId}/{action}")
    async def review_request(request: Request, ndcId: int, requestId: str, action: str):
        uid = uid_of(request)
        if not uid:
            return Errors.InvalidSession()
        if action not in ("approve", "reject"):
            return Errors.InvalidRequest()
        db = await Database().init()
        try:
            if not await manager(db, ndcId, uid):
                return Errors.NotEnoughRights()
            d = await review(db, ndcId, uid, requestId, action == "approve")
            if not d:
                return Errors.InvalidRequest()
            return Base.Answer({"shareRequest": await request_dto(db, d, ndcId, uid)})
        finally:
            db.close()
