"""Native external content: bounded source management and imported read-only posts."""

import asyncio
import logging
from hashlib import sha256
from time import time as timestamp
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, Request
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from helpers.acm_feed_fetch import FeedError, load, normalize
from helpers.community_access import is_member, now_iso, page
from helpers.database.mongo import Database
from helpers.database.redis import get as redis
from helpers.functions import str2b85
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

router = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)
SOURCES = "ExternalSources"
ENTRIES = "ExternalFeedEntries"
MAX_SOURCES = 20
MAX_TOTAL = 1000
MAX_ENTRIES = 100
INTERVAL = 1800
RELEASE = """if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0"""


def uid_of(r):
    return r.state.session.get("uid") if r.state.session.get("validsession") else None


async def manager(db, ndc, uid):
    from routers.communities import _kindred_source

    return await _kindred_source(db, ndc, uid, write=True)


async def read_allowed(db, ndc, uid):
    if not uid or ndc <= 0:
        return None
    acc = await db.get(table="Users").find_one({"id": uid}, {"status": 1})
    if not acc or acc.get("status", 0) in (5, 9, 10, 11):
        return None
    com = await db.get(table="Communities").find_one({"id": ndc, "status": 0})
    if not com:
        return None
    local = await db.get(f"x{ndc}", "Users").find_one(
        {"id": uid}, {"status": 1, "banned": 1}
    )
    if local and (local.get("status") in (5, 9, 10, 11) or local.get("banned")):
        return None
    if await is_member(db, ndc, uid):
        return com
    from helpers.community_ranking import public_filter

    return (
        com
        if await db.get(table="Communities").find_one(
            public_filter() | {"id": ndc}, {"id": 1}
        )
        else None
    )


def source_dto(row):
    return {
        k: row.get(k)
        for k in (
            "sourceId",
            "title",
            "type",
            "url",
            "urlAlias",
            "status",
            "createdTime",
            "lastUpdatedTIme",
            "postsCount",
            "primaryLanguage",
        )
    } | {
        "icon": None,
        "tagList": [],
        "innerRefCount": "0",
        "outerRefCount": "0",
        "extensions": {},
    }


def post_dto(row, source, ndc):
    title = row["title"]
    summary = row.get("summary") or ""
    url = row["link"]
    # Source identity is not an account; don't manufacture a global user.
    author = {
        "uid": source["sourceId"],
        "nickname": source["title"],
        "icon": None,
        "role": 0,
        "status": 0,
        "ndcId": ndc,
        "isBot": True,
        "level": 0,
        "reputation": 0,
    }
    return {
        "blogId": row["id"],
        "type": 8,
        "ndcId": ndc,
        "status": 0,
        "title": title,
        "content": summary,
        "author": author,
        "externalSource": source_dto(source),
        "createdTime": row["createdTime"],
        "modifiedTime": row["modifiedTime"],
        "mediaList": [],
        "votesCount": 0,
        "votedValue": 0,
        "globalVotesCount": 0,
        "globalVotedValue": 0,
        "commentsCount": 0,
        "globalCommentsCount": 0,
        "viewCount": 0,
        "needHidden": False,
        "tipInfo": {"tippable": False},
        "extensions": {
            "pageSnippet": {
                "title": title,
                "body": summary,
                "link": url,
                "source": source["title"],
                "mediaList": [],
            },
            "privilegeOfCommentOnPost": 0,
            "featuredType": 0,
        },
    }


def pagination(start, size, more):
    return {
        "nextPageToken": str2b85(str(start + size)) if more else None,
        "prevPageToken": str2b85(str(max(0, start - size))) if start else None,
    }


def source_error(request):
    lang = (request.state.lang or "en").split("-")[0]
    messages = {
        "pt": "Não foi possível ler o feed. Verifique se a URL é pública e válida.",
        "es": "No se pudo leer el feed. Comprueba que la URL sea pública y válida.",
        "en": "Could not read the feed. Check that the URL is public and valid.",
        "ru": "Не удалось прочитать ленту. Проверьте URL.",
        "ar": "تعذر قراءة الخلاصة. تحقق من صحة الرابط العام.",
        "fr": "Impossible de lire le flux. Vérifiez que l'URL est publique et valide.",
    }
    return Base.Answer(
        api_status_code=103,
        html_status_code=400,
        api_message=messages.get(lang, messages["en"]),
    )


async def store_entries(db, row, feed):
    source = row["sourceId"]
    ndc = row["ndcId"]
    table = db.get(f"x{ndc}", ENTRIES)
    sources = db.get(table=SOURCES)
    if not await sources.find_one(
        {"sourceId": source, "ndcId": ndc, "deleted": {"$ne": True}}
    ):
        return
    now = now_iso()
    for item in feed["items"]:
        ident = str(uuid5(NAMESPACE_URL, source + "|" + item["link"]))
        data = {
            "id": ident,
            "sourceId": source,
            "link": item["link"],
            "title": item["title"],
            "summary": item["summary"],
            "modifiedTime": now,
        }
        try:
            await table.update_one(
                {"_id": ident},
                {
                    "$set": data,
                    "$setOnInsert": {"createdTime": item["publishedTime"] or now},
                },
                upsert=True,
            )
        except DuplicateKeyError:
            pass
    excess = (
        await table.find({"sourceId": source}, {"_id": 1})
        .sort([("createdTime", -1), ("_id", 1)])
        .skip(MAX_ENTRIES)
        .limit(1000)
        .to_list(1000)
    )
    if excess:
        await table.delete_many({"_id": {"$in": [e["_id"] for e in excess]}})
    total = await table.count_documents({"sourceId": source})
    updated = await sources.update_one(
        {"sourceId": source, "ndcId": ndc, "deleted": {"$ne": True}},
        {
            "$set": {
                "title": feed["title"],
                "primaryLanguage": feed["language"],
                "postsCount": total,
                "status": 0,
                "lastUpdatedTIme": now,
                "nextFetch": int(timestamp()) + INTERVAL,
                "failures": 0,
            }
        },
    )
    if not updated.matched_count:
        await table.delete_many({"sourceId": source})


@router.post("/x{ndcId}/s/external-source")
@router.post("/g/s-x{ndcId}/external-source")
async def add_source(request: Request, ndcId: int):
    t = timestamp()
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    try:
        body = request.state.json_body
        if not isinstance(body, dict):
            raise FeedError("invalid payload")
        kind = body.get("type")
        url = body.get("url")
        norm = normalize(kind, url)
    except (ValueError, TypeError):
        return source_error(request)
    db = await Database().init()
    token = None
    key = f"acm:external:add:{ndcId}"
    try:
        if not await manager(db, ndcId, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        # Limit manual outbound requests even when the caller is a leader.
        rate = "acm:external:add-limit:" + sha256(uid.encode()).hexdigest()
        count = await redis().eval(
            "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],600) end; return n",
            1,
            rate,
        )
        if count > 20:
            return Errors.InvalidRequest(lang=request.state.lang)
        token = str(uuid4())
        if not await redis().set(key, token, nx=True, ex=45):
            return Errors.InvalidRequest(lang=request.state.lang)
        table = db.get(table=SOURCES)
        active = {"ndcId": ndcId, "deleted": {"$ne": True}}
        row = await table.find_one(active | {"type": kind, "url": norm})
        if row:
            return Base.Answer(
                {"externalSource": source_dto(row)}, spent_time=timestamp() - t
            )
        if (
            await table.count_documents(active) >= MAX_SOURCES
            or await table.count_documents({"deleted": {"$ne": True}}, limit=MAX_TOTAL)
            >= MAX_TOTAL
        ):
            return Errors.InvalidRequest(lang=request.state.lang)
        try:
            canonical, feed = await load(kind, url)
        except (FeedError, ValueError, OSError):
            return source_error(request)
        if not await manager(db, ndcId, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        row = await table.find_one(active | {"type": kind, "url": canonical})
        if row:
            return Base.Answer(
                {"externalSource": source_dto(row)}, spent_time=timestamp() - t
            )
        sid = str(uuid4())
        now = now_iso()
        row = {
            "_id": sid,
            "sourceId": sid,
            "ndcId": ndcId,
            "type": kind,
            "url": canonical,
            "urlAlias": url.strip()[:2048],
            "title": feed["title"],
            "createdTime": now,
            "lastUpdatedTIme": now,
            "primaryLanguage": feed["language"],
            "postsCount": 0,
            "status": 0,
            "createdBy": uid,
            "nextFetch": int(timestamp()) + INTERVAL,
            "failures": 0,
        }
        await table.insert_one(row)
        await store_entries(db, row, feed)
        row = await table.find_one({"_id": sid})
        return Base.Answer(
            {"externalSource": source_dto(row)}, spent_time=timestamp() - t
        )
    finally:
        try:
            if token:
                await redis().eval(RELEASE, 1, key, token)
        finally:
            db.close()


@router.get("/x{ndcId}/s/external-source")
@router.get("/g/s-x{ndcId}/external-source")
async def list_sources(
    request: Request,
    ndcId: int,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        if not await read_allowed(db, ndcId, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        rows = (
            await db.get(table=SOURCES)
            .find({"ndcId": ndcId, "deleted": {"$ne": True}})
            .sort([("createdTime", -1), ("sourceId", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(size + 1)
        )
        return Base.Answer(
            {
                "externalSourceList": [source_dto(r) for r in rows[:size]],
                "paging": pagination(start, size, len(rows) > size),
            }
        )
    finally:
        db.close()


@router.get("/x{ndcId}/s/external-source/{sourceId}")
@router.get("/g/s-x{ndcId}/external-source/{sourceId}")
async def get_source(request: Request, ndcId: int, sourceId: str):
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    db = await Database().init()
    try:
        if not await read_allowed(db, ndcId, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        row = await db.get(table=SOURCES).find_one(
            {"ndcId": ndcId, "sourceId": sourceId, "deleted": {"$ne": True}}
        )
        if not row:
            return Errors.DataNotExist(lang=request.state.lang)
        return Base.Answer({"externalSource": source_dto(row)})
    finally:
        db.close()


@router.delete("/x{ndcId}/s/external-source/{sourceId}")
@router.delete("/g/s-x{ndcId}/external-source/{sourceId}")
async def remove_source(request: Request, ndcId: int, sourceId: str):
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    db = await Database().init()
    try:
        if not await manager(db, ndcId, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        result = await db.get(table=SOURCES).update_one(
            {"ndcId": ndcId, "sourceId": sourceId, "deleted": {"$ne": True}},
            {"$set": {"deleted": True, "status": 9}},
        )
        if not result.matched_count:
            return Errors.DataNotExist(lang=request.state.lang)
        await db.get(f"x{ndcId}", ENTRIES).delete_many({"sourceId": sourceId})
        return Base.Answer()
    finally:
        db.close()


async def external_posts(request, ndc, q, start, size, pageToken):
    uid = uid_of(request)
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        if not await read_allowed(db, ndc, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        query = {"ndcId": ndc, "deleted": {"$ne": True}}
        if q and q != "all":
            query["sourceId"] = q
        rows = (
            await db.get(table=SOURCES)
            .find(query)
            .limit(MAX_SOURCES)
            .to_list(MAX_SOURCES)
        )
        sources = {r["sourceId"]: r for r in rows}
        posts = (
            await db.get(f"x{ndc}", ENTRIES)
            .find({"sourceId": {"$in": list(sources)}})
            .sort([("createdTime", -1), ("id", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(size + 1)
        )
        return Base.Answer(
            {
                "blogList": [
                    post_dto(p, sources[p["sourceId"]], ndc) for p in posts[:size]
                ],
                "paging": pagination(start, size, len(posts) > size),
            }
        )
    finally:
        db.close()


async def external_detail(db, request, ndc, blogId):
    if not await read_allowed(db, ndc, uid_of(request)):
        return None
    row = await db.get(f"x{ndc}", ENTRIES).find_one({"id": blogId})
    if not row:
        return None
    source = await db.get(table=SOURCES).find_one(
        {"ndcId": ndc, "sourceId": row["sourceId"], "deleted": {"$ne": True}}
    )
    return post_dto(row, source, ndc) if source else None


async def refresh_one(db, row):
    table = db.get(table=SOURCES)
    sid = row["sourceId"]
    if not await db.get(table="Communities").find_one(
        {"id": row["ndcId"], "status": 0}, {"id": 1}
    ):
        await table.update_one(
            {"_id": sid}, {"$set": {"nextFetch": int(timestamp()) + 86400}}
        )
        return
    try:
        _, feed = await load(row["type"], row["url"])
        await store_entries(db, row, feed)
    except (FeedError, ValueError, OSError):
        n = row.get("failures", 0) + 1
        await table.update_one(
            {"_id": sid, "deleted": {"$ne": True}},
            {
                "$set": {
                    "failures": n,
                    "status": 9 if n >= 3 else row.get("status", 0),
                    "nextFetch": int(timestamp()) + min(86400, INTERVAL * max(1, n)),
                }
            },
        )


async def external_loop():
    while True:
        try:
            db = await Database().init()
            try:
                table = db.get(table=SOURCES)
                for _ in range(3):
                    row = await table.find_one_and_update(
                        {
                            "deleted": {"$ne": True},
                            "nextFetch": {"$lte": int(timestamp())},
                        },
                        {"$set": {"nextFetch": int(timestamp()) + INTERVAL}},
                        sort=[("nextFetch", 1)],
                        return_document=ReturnDocument.AFTER,
                    )
                    if not row:
                        break
                    await refresh_one(db, row)
            finally:
                db.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("External feed refresh failed")
        await asyncio.sleep(30)


@router.get("/g/s/external-source/{sourceId}")
async def get_global_source(request: Request, sourceId: str):
    """External sources are community-scoped; the global form has nothing to return."""
    t1 = timestamp()
    return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
