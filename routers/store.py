import asyncio
import hashlib
import io
import json
import re
import time
import urllib.request
import zipfile
from datetime import UTC, datetime
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request

from helpers.community_access import page
from helpers.config import Config
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.routers.cachable import CachableRoute
from helpers.store import build_store_items_response
from objects import Base, Errors
from objects.types.store import StoreItemType
from routers import community_sticker_share as sticker_share
from services.store import StoreService

store = APIRouter()
store.route_class = CachableRoute

CHAT_BUBBLE = 116
HIDDEN = 1
MAX_ZIP = 2 * 1024 * 1024
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
DEFAULT_BUBBLE_ID = "85045ed8-b05b-40de-907e-ec886889d086"  # the defaultBubbleId every profile advertises
_config_cache: dict = {}  # resourceUrl -> (fetched_at, config)


def _builtin_bubble(bubble_id, ndcId):
    """The bubble the app draws itself; the default and removed bubbles answer as this one."""
    return {
        "chatBubble": {
            "bubbleId": bubble_id,
            "name": "Default",
            "bubbleType": 0,
            "version": 1,
            "status": 0,
            "resourceUrl": None,
            "coverImage": None,
            "backgroundImage": None,
            "bannerImage": None,
            "md5": None,
            "templateId": None,
            "uid": None,
            "createdTime": "2020-01-01T00:00:00Z",
            "modifiedTime": "2020-01-01T00:00:00Z",
            "isNew": False,
            "deletable": False,
            "isActivated": True,
            "ownershipStatus": 1,
            "restrictionInfo": {
                "restrictType": 1,
                "restrictValue": 0,
                "availableDuration": None,
                "discountStatus": 0,
                "discountValue": 0,
            },
            "extensions": {},
            "config": {},
            "ndcId": ndcId,
        }
    }


def _bubble_iso():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _s3_put(key: str, body: bytes, content_type: str):
    from boto3 import resource

    s3 = resource(
        service_name=Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    )
    s3.Bucket(Config.S3_BUCKET_NAME).put_object(
        Key=key, Body=body, ContentType=content_type
    )
    return Config.MEDIA_BASE_URL + key


def _fetch_config(url: str):
    hit = _config_cache.get(url)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    req = urllib.request.Request(
        url, headers={"User-Agent": "AltAmino bubble templates"}
    )
    raw = urllib.request.urlopen(req, timeout=10).read(MAX_ZIP + 1)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        config = json.loads(zf.read("config.json"))
    _config_cache[url] = (time.time(), config)
    return config


async def _bubble_dto(uid, ndcId, bubble_id):
    async with await StoreService.create(uid, ndcId) as svc:
        dto = await svc.get_chat_bubble(bubble_id)
    return dto.get("chatBubble", dto) if isinstance(dto, dict) else dto


@store.get("/x{ndcId}/s/chat/chat-bubble/templates")
@store.get("/g/s/chat/chat-bubble/templates")
async def bubble_templates(
    request: Request, ndcId: int = 0, start: int = 0, size: int = 25
):
    """Every store bubble is a template (config.json of its zip + its background image)."""
    t1 = timestamp()
    if not _uid(request):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        rows = [
            r
            async for r in db.get(table="ChatBubbles")
            .find(
                {
                    "status": 0,
                    "isPersonal": {"$ne": True},
                    "resourceUrl": {"$regex": "^https://"},
                },
                {"_id": 0},
            )
            .sort("createdTime", 1)
            .skip(max(start, 0))
            .limit(min(max(size, 1), 50))
        ]
    finally:
        db.close()
    out = []
    for row in rows:
        try:
            config = await asyncio.to_thread(_fetch_config, row["resourceUrl"])
        except Exception as e:
            print("bubble template skipped:", row.get("bubbleId"), type(e).__name__)
            continue
        background = row.get("backgroundImage") or row.get("coverImage")
        config = dict(
            config,
            id=None,
            templateId=row["bubbleId"],
            backgroundPath=background,
            previewBackgroundUrl=background,
        )
        out.append(
            {
                "templateId": row["bubbleId"],
                "name": row.get("name") or "",
                "description": "",
                "config": config,
                "materialUrl": background,
                "backgroundMedia": [[100, background, None]] if background else [],
                "color": config.get("color", "#ffffff"),
                "ndcId": ndcId,
                "status": 0,
                "createdTime": row.get("createdTime"),
                "modifiedTime": row.get("modifiedTime"),
            }
        )
    return Base.Answer({"templateList": out, "paging": {}}, spent_time=timestamp() - t1)


def _read_package(raw: bytes):
    """-> (config, background bytes, background ext). Raises ValueError on anything malformed."""
    if not raw or len(raw) > MAX_ZIP or not raw.startswith(b"PK\x03\x04"):
        raise ValueError("not a bubble package")
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if zf.testzip() is not None or len(zf.infolist()) > 40:
            raise ValueError("bad zip")
        for info in zf.infolist():
            name = info.filename
            if (
                name.startswith("/")
                or ".." in name.split("/")
                or info.file_size > MAX_ZIP
            ):
                raise ValueError("bad entry")
            if not (
                name == "config.json"
                or name.lower().endswith(IMAGE_EXT)
                or name.endswith("/")
            ):
                raise ValueError("unexpected file")
        config = json.loads(zf.read("config.json"))
        if not isinstance(config, dict):
            raise ValueError("config")
        bg_name = config.get("backgroundPath") or "background.png"
        bg_name = bg_name.rsplit("/", 1)[-1]
        names = {i.filename.rsplit("/", 1)[-1]: i.filename for i in zf.infolist()}
        if bg_name not in names:
            raise ValueError("background missing")
        background = zf.read(names[bg_name])
    return config, background, "." + bg_name.rsplit(".", 1)[-1].lower()


async def _store_package(bubble_id, raw, background, ext, version):
    folder = f"{Config.S3_IMAGES_FOLDER}custom-bubble/{bubble_id}/"
    zip_url = await asyncio.to_thread(
        _s3_put, f"{folder}bubble-v{version}.zip", raw, "application/zip"
    )
    cover_url = await asyncio.to_thread(
        _s3_put,
        f"{folder}cover-v{version}{ext}",
        background,
        "image/png" if ext == ".png" else "image/" + ext[1:].replace("jpg", "jpeg"),
    )
    return zip_url, cover_url


@store.post("/x{ndcId}/s/chat/chat-bubble/templates/{templateId}/generate")
@store.post("/g/s/chat/chat-bubble/templates/{templateId}/generate")
async def generate_bubble(request: Request, templateId: str, ndcId: int = 0):
    """body = publish.zip (config.json + images) -> a personal bubble owned by the author."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    raw = await request.body()
    try:
        config, background, ext = _read_package(raw)
    except (
        ValueError,
        KeyError,
        zipfile.BadZipFile,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    db = await Database().init()
    try:
        bubbles = db.get(table="ChatBubbles")
        if not await bubbles.find_one(
            {"bubbleId": templateId, "status": 0, "isPersonal": {"$ne": True}},
            {"_id": 1},
        ):
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if await bubbles.count_documents({"uid": uid, "isPersonal": True}) >= 50:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        bubble_id = str(uuid4())
        zip_url, cover_url = await _store_package(bubble_id, raw, background, ext, 1)
        now = _bubble_iso()
        await bubbles.insert_one(
            {
                "bubbleId": bubble_id,
                "name": str(config.get("name") or "")[:60] or "Custom",
                "version": 1,
                "bubbleType": config.get("bubbleType", 1),
                "templateId": templateId,
                "coverImage": cover_url,
                "resourceUrl": zip_url,
                "md5": hashlib.md5(raw).hexdigest(),
                "backgroundImage": cover_url,
                "bannerImage": None,
                "price": 0,
                "restrictType": 1,
                "discountStatus": 0,
                "discountValue": 0,
                "availableDuration": 0,
                "status": HIDDEN,
                "isPersonal": True,
                "deletable": True,
                "uid": uid,
                "createdTime": now,
                "modifiedTime": now,
                "extensions": {},
                "availableNdcIds": [],
            }
        )
        await db.get(table="UserStoreItems").insert_one(
            {
                "uid": uid,
                "objectId": bubble_id,
                "objectType": CHAT_BUBBLE,
                "isActivated": False,
                "ownershipInfo": {
                    "createdTime": now,
                    "expiredTime": None,
                    "isAutoRenew": False,
                    "ownershipStatus": 1,
                },
                "createdTime": now,
            }
        )
        return Base.Answer(
            {"chatBubble": await _bubble_dto(uid, ndcId, bubble_id)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@store.post("/x{ndcId}/s/chat/chat-bubble/{bubbleId}")
@store.post("/g/s/chat/chat-bubble/{bubbleId}")
async def edit_custom_bubble(request: Request, bubbleId: str, ndcId: int = 0):
    """body = publish.zip -> edits your own personal bubble."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    raw = await request.body()
    try:
        config, background, ext = _read_package(raw)
    except (
        ValueError,
        KeyError,
        zipfile.BadZipFile,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    db = await Database().init()
    try:
        bubbles = db.get(table="ChatBubbles")
        row = await bubbles.find_one(
            {"bubbleId": bubbleId, "uid": uid, "isPersonal": True}
        )
        if not row:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        version = int(row.get("version") or 1) + 1
        zip_url, cover_url = await _store_package(
            bubbleId, raw, background, ext, version
        )
        await bubbles.update_one(
            {"bubbleId": bubbleId},
            {
                "$set": {
                    "resourceUrl": zip_url,
                    "md5": hashlib.md5(raw).hexdigest(),
                    "version": version,
                    "coverImage": cover_url,
                    "backgroundImage": cover_url,
                    "modifiedTime": _bubble_iso(),
                    "name": str(config.get("name") or row.get("name") or "")[:60]
                    or "Custom",
                }
            },
        )
        return Base.Answer(
            {"chatBubble": await _bubble_dto(uid, ndcId, bubbleId)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


async def _bubble_active(request, bubble_id, active):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if bubble_id == DEFAULT_BUBBLE_ID:
        return Base.Answer(spent_time=timestamp() - t1)
    db = await Database().init()
    try:
        result = await db.get(table="UserStoreItems").update_many(
            {"uid": uid, "objectId": bubble_id, "objectType": CHAT_BUBBLE},
            {"$set": {"isActivated": active}},
        )
        if not result.matched_count:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@store.post("/x{ndcId}/s/chat/chat-bubble/{bubbleId}/activate")
@store.post("/g/s/chat/chat-bubble/{bubbleId}/activate")
async def activate_bubble(request: Request, bubbleId: str, ndcId: int = 0):
    return await _bubble_active(request, bubbleId, True)


@store.post("/x{ndcId}/s/chat/chat-bubble/{bubbleId}/deactivate")
@store.post("/g/s/chat/chat-bubble/{bubbleId}/deactivate")
async def deactivate_bubble(request: Request, bubbleId: str, ndcId: int = 0):
    return await _bubble_active(request, bubbleId, False)


@store.get("/g/s/store/subscription/config")
async def subscription_config(request: Request):
    t1 = timestamp()
    return Base.Answer(
        {"config": {}, "subscriptionConfig": {}}, spent_time=timestamp() - t1
    )


def _uid(request: Request) -> str:
    return request.state.session.get("uid")


def _paging(request: Request, default_size: int = 25) -> tuple[int, int]:
    start = int(request.query_params.get("start", 0))
    size = int(request.query_params.get("size", default_size))
    return start, size


@store.get("/x{ndcId}/s/store/items")
@store.get("/g/s/store/items")
async def get_store_items(request: Request, ndcId: int = 0):
    t1 = timestamp()
    group_id = request.query_params.get("sectionGroupId", "avatar-frame")
    start, size = _paging(request)
    if (
        group_id == "sticker"
        and request.query_params.get("storeGroupId") == "community-shared"
    ):
        uid = sticker_share.uid_of(request)
        if not uid:
            return Errors.InvalidSession()
        start, size = page(start, size, request.query_params.get("pageToken"))
        db = await Database().init()
        try:
            result = await sticker_share.store_items(db, ndcId, uid, start, size)
            return (
                Base.Answer(result) if result is not None else Errors.NotEnoughRights()
            )
        finally:
            db.close()

    async with await StoreService.create(_uid(request), ndcId) as svc:
        items = await svc.list_items(group_id, start, size)
        storeSection = StoreItemType.SECTION_META.get("group_id", {}).get("objectType")

    return Base.Answer(
        build_store_items_response(items, storeSection), spent_time=timestamp() - t1
    )


"""

{
  "frameId": "d7360ef5-fcb5-478d-abbe-ea321411c024",
  "applyToAll": 1,
  "timestamp": 1785092732365
}
"""


@store.post("/g/s/avatar-frame/apply")
@store.post("/x{ndcId}/s/avatar-frame/apply")
@validauth_required
async def apply_avatar_frame(request: Request, ndcId: int = 0):
    t1 = timestamp()
    try:
        data = request.state.json_body
        frame_id = data.get("frameId")
        if frame_id is not None and not isinstance(frame_id, str):
            raise ValueError
        apply_to_all = int(data.get("applyToAll", 0)) == 1
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    # [note] in case of default frame w/ None id

    async with await StoreService.create(_uid(request), ndcId) as svc:
        ok = await svc.apply_avatar_frame(frame_id, apply_to_all)

    if not ok:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(spent_time=timestamp() - t1)


@store.get("/x{ndcId}/s/avatar-frame/{frameId}")
@store.get("/g/s/avatar-frame/{frameId}")
async def get_avatar_frame(request: Request, frameId: str, ndcId: int = 0):
    t1 = timestamp()
    async with await StoreService.create(_uid(request), ndcId) as svc:
        payload = await svc.get_avatar_frame(frameId)

    if payload is None:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(payload, spent_time=timestamp() - t1)


@store.post("/x{ndcId}/s/store/purchase")
@store.post("/g/s/store/purchase")
@validauth_required
async def store_purchase(request: Request, ndcId: int = 0):
    t1 = timestamp()
    try:
        data = request.state.json_body
        object_id = data["objectId"]
        if not isinstance(object_id, str):
            raise ValueError
        object_type = int(data["objectType"])
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if object_type == StoreItemType.StickerCollection:
        db = await Database().init()
        try:
            pack = await db.get(table="StickerCollections").find_one(
                {"collectionId": object_id}, {"collectionType": 1, "ndcId": 1}
            )
            if pack and pack.get("collectionType") == 3 and pack.get("ndcId", 0) > 0:
                result = await sticker_share.purchase_shared(
                    db, ndcId, _uid(request), object_id
                )
                return (
                    Base.Answer({"storeItem": result})
                    if result
                    else Errors.NotEnoughRights()
                )
        finally:
            db.close()
    async with await StoreService.create(_uid(request), ndcId) as svc:
        result = await svc.purchase(object_id, object_type)

    if not result.ok:
        if result.error_code == "invalid":
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        return Errors.Custom(
            result.error_code,
            result.error_message,
            spent_time=timestamp() - t1,
            lang=request.state.lang,
        )

    return Base.Answer({"storeItem": result.store_item}, spent_time=timestamp() - t1)


@store.get("/g/s/store/sections")
@store.get("/x{ndcId}/s/store/sections")
async def storesections(request: Request, ndcId: int = 0):
    t1 = timestamp()
    raw = request.query_params.get("storeSectionGroupIds", "")
    wanted = [x.strip() for x in raw.split(",") if x.strip()] or list(
        StoreItemType.SECTION_META
    )

    async with await StoreService.create(_uid(request), ndcId) as svc:
        section_list = await svc.sections(wanted)

    return Base.Answer({"storeSectionList": section_list}, spent_time=timestamp() - t1)


@store.get("/x{ndcId}/s/chat/chat-bubble/{bubbleId}")
@store.get("/g/s/chat/chat-bubble/{bubbleId}")
async def get_chat_bubble(request: Request, bubbleId: str, ndcId: int = 0):
    """The default bubble and bubbles removed from the store answer as the built-in bubble so the app
    caches the answer instead of asking again for every message (a 400 is not cached)."""
    t1 = timestamp()
    if bubbleId == DEFAULT_BUBBLE_ID:
        return Base.Answer(
            _builtin_bubble(bubbleId, ndcId), spent_time=timestamp() - t1
        )
    async with await StoreService.create(_uid(request), ndcId) as svc:
        payload = await svc.get_chat_bubble(bubbleId)

    if payload is not None:
        return Base.Answer(payload, spent_time=timestamp() - t1)
    if not re.fullmatch(r"[0-9a-f-]{36}", bubbleId):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(_builtin_bubble(bubbleId, ndcId), spent_time=timestamp() - t1)


@store.get("/x{ndcId}/s/store/recommend-items")
@store.get("/g/s/store/recommend-items")
async def recommend_items(request: Request, ndcId: int = 0):
    t1 = timestamp()
    group_id = request.query_params.get("sectionGroupId", "avatar-frame")
    object_id = request.query_params.get("objectId")
    size = int(request.query_params.get("size", 25))

    async with await StoreService.create(_uid(request), ndcId) as svc:
        items = await svc.recommend_items(group_id, object_id, size)
        storeSection = StoreItemType.SECTION_META.get("group_id", {}).get("objectType")

    return Base.Answer(
        build_store_items_response(items, storeSection), spent_time=timestamp() - t1
    )


@store.get("/x{ndcId}/s/avatar-frame")
@store.get("/g/s/avatar-frame")
@validauth_required
async def list_my_avatar_frames(request: Request, ndcId: int = 0):
    t1 = timestamp()
    start, size = _paging(request, default_size=20)

    async with await StoreService.create(_uid(request), ndcId) as svc:
        result = await svc.list_my_avatar_frames(start, size)

    return Base.Answer({"avatarFrameList": result}, spent_time=timestamp() - t1)


@store.get("/x{ndcId}/s/chat/chat-bubble")
@store.get("/g/s/chat/chat-bubble")
@validauth_required
async def list_my_bubbles(request: Request, ndcId: int = 0):
    t1 = timestamp()
    start, size = _paging(request, default_size=20)
    chat_id = request.query_params.get("threadId")

    async with await StoreService.create(_uid(request), ndcId) as svc:
        payload = await svc.list_my_bubbles(chat_id, start, size)

    return Base.Answer(payload, spent_time=timestamp() - t1)


@store.get("/g/s/store/subscription")
@validauth_required
async def get_store_subscription(request: Request):
    t1 = timestamp()
    return Base.Answer({"storeSubscriptionItemList": []}, spent_time=timestamp() - t1)


@store.get("/x{ndcId}/s/store/recommend-store-by-product")
@store.get("/g/s/store/recommend-store-by-product")
async def recommend_store_by_product(request: Request, ndcId: int = 0):
    t1 = timestamp()
    return Base.Answer(
        {"communityList": [], "storeItemCommunityCheckList": []},
        spent_time=timestamp() - t1,
    )


from routers.community_sticker_share import attach as attach_sticker_sharing

attach_sticker_sharing(store)
