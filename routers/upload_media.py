import asyncio
from io import BytesIO
from random import choice
from string import ascii_letters, digits
from time import time as timestamp
from uuid import uuid4
from zipfile import ZipFile

from boto3 import resource
from fastapi import APIRouter, Request
from orjson import loads

from helpers import media_video
from helpers.audio import detect_audio
from helpers.chat_video import cover_image, video_info
from helpers.config import Config
from helpers.database.mongo import Database
from helpers.decorators.bbnonsfw import bbnonsfw, bbnonsfw_manual_check
from helpers.decorators.validauth import validauth_required
from helpers.functions import detect_file_ext
from helpers.imageTools import image_for_upload
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from objects.types.users import UserRole as RoleTypes

_IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".heic": "image/heic",
}

upload_media = APIRouter()
upload_media.route_class = CachableRoute

# Heavy image work runs off the event loop, at most a few at a time.
_image_slots = asyncio.Semaphore(2)
THEME_MAX_ENTRIES = 500
THEME_MAX_TOTAL = 50 * 1024 * 1024
THEME_INFO_MAX = 64 * 1024


def _zip_limits(zip_ref) -> None:
    """Reject zip bombs and unsafe entry names before decompressing anything."""
    infos = zip_ref.infolist()
    if len(infos) > THEME_MAX_ENTRIES:
        raise ValueError("too many entries")
    if sum(i.file_size for i in infos) > THEME_MAX_TOTAL:
        raise ValueError("archive too large")
    for i in infos:
        if i.filename.startswith("/") or ".." in i.filename.split("/"):
            raise ValueError("bad entry name")


MAX_AUDIO = 15 * 1024 * 1024


def _audio_ext(head):
    return detect_audio(head)


async def upload_music(request: Request):
    """Raw audio body (mp3/m4a/ogg/wav, up to 15 MB) -> {"mediaValue": url}."""
    t1 = timestamp()
    uid = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    body = await request.body()
    if not body or len(body) > MAX_AUDIO:
        return Errors.BigMediaContent(timestamp() - t1, lang=request.state.lang)
    kind = _audio_ext(body[:16])
    if not kind:
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    ext, content_type = kind
    key = (
        "user-uploads/audio/"
        + "".join(choice(ascii_letters + digits) for _ in range(64))
        + ext
    )
    s3 = resource(
        service_name=Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    )
    await asyncio.to_thread(
        s3.Bucket(Config.S3_BUCKET_NAME).put_object,
        Key=key,
        Body=body,
        ContentType=content_type,
    )
    return Base.Answer(
        {"mediaValue": Config.MEDIA_BASE_URL + key}, spent_time=timestamp() - t1
    )


def _upload_body_limit(request, body, target=""):
    """Match the actual upload limits before image moderation or encoding."""
    if target == "profile-music" or (
        request.headers.get("Content-Type") or ""
    ).lower().startswith("audio/"):
        return MAX_AUDIO
    if media_video.is_video_upload(request):
        return media_video.MAX_UPLOAD_BYTES
    if target == "profile-effect":
        return EFFECT_ART_MAX
    file_ext = detect_file_ext(body)
    limit = (
        Config.MAX_IMAGE_FILE_SIZE
        if (file_ext or "").lower() in _IMAGE_TYPES
        else Config.MAX_FILE_SIZE
    )
    if target == "avatar-frame" and body.startswith(b"PK\x03\x04"):
        limit = max(limit, 20 * 1024 * 1024)
    return limit


@upload_media.post("/g/s/media/upload")
@upload_media.post("/x{ndcId}/s/media/upload")
@upload_media.post("/g/s/media/upload/target/{target}")
@upload_media.post("/x{ndcId}/s/media/upload/target/{target}")
@validauth_required
@bbnonsfw(target="body", body_limit=_upload_body_limit)
async def upload(request: Request, ndcId: int = 0, target: str = ""):
    t1 = timestamp()
    uid = request.state.session.get("uid")

    # profile music (audio) and the 3.4 theme-pack alias are handled here; the app's signed uploader
    # always posts /g/s/media/upload, and audio bodies must not be treated as images.
    if target == "community-theme-pack":
        target = "theme"
    if target == "profile-music" or (
        request.headers.get("Content-Type") or ""
    ).lower().startswith("audio/"):
        return await upload_music(request)

    if media_video.is_video_upload(request):
        return await _upload_video(request, target, t1)
    if target == "profile-effect":
        return await _upload_effect_art(request, t1)

    # this is getting data
    body = await request.body()

    # Validate the type first so images can use their own (larger) limit.
    file_ext = detect_file_ext(body)
    is_zip = body.startswith(b"PK\x03\x04")
    limit = _upload_body_limit(request, body, target)
    if len(body) > limit:
        return Errors.BigMediaContent(timestamp() - t1, lang=request.state.lang)

    # init s3 class
    s3 = resource(
        service_name=Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    )

    # validating imagw and getting its type
    # [note]: its still not safe,
    # but better and still fast then content-type
    if file_ext is None and not is_zip:
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    if is_zip:
        # themes are basically zips
        if target == "theme":
            # ain't trust anyone! better check if it's leader/agent/astral
            db = await Database().init()
            try:
                g = db.get(table="Users")
                global_user_info = await g.find_one({"id": uid})
                if not global_user_info or not RoleTypes.is_global_staff(
                    global_user_info.get("role", 0)
                ):
                    table = db.get(f"x{ndcId}", table="Users")
                    user_info = await table.find_one({"id": uid})
                    if not user_info or not RoleTypes.is_local_admin(
                        user_info.get("role", 0)
                    ):
                        return Errors.NotEnoughRights()
            finally:
                db.close()

            # if its valid zip we can get theme config and revision here
            # so that way we both checking theme and its config
            try:
                with BytesIO(body) as buffer:
                    with ZipFile(buffer) as zip_ref:
                        _zip_limits(zip_ref)
                        try:
                            info = zip_ref.getinfo("theme_info.json")
                        except KeyError:
                            raise ValueError("no theme_info.json")
                        if info.file_size > THEME_INFO_MAX:
                            raise ValueError("theme_info.json too large")
                        with zip_ref.open("theme_info.json") as f:
                            theme_config = loads(f.read())
                rev = theme_config["revision"]
                if type(rev) is not int or not 0 <= rev <= 1_000_000:
                    raise ValueError("bad revision")
            except Exception:
                return Errors.InvalidMediaContent(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

            filename = Config.S3_NDCTHEMES_FOLDER + f"x{ndcId}-rev{rev}.ndthemepack"
        elif target in ("avatar-frame", "chat-bubble", "sticker"):
            db = await Database().init()
            try:
                g = db.get(table="Users")
                user_info = await g.find_one({"id": uid})
                if not user_info or not RoleTypes.is_global_staff(
                    user_info.get("role", 0)
                ):
                    return Errors.NotEnoughRights(
                        timestamp() - t1, lang=request.state.lang
                    )
            finally:
                db.close()

            try:
                with BytesIO(body) as buffer:
                    with ZipFile(buffer) as zip_ref:
                        _zip_limits(zip_ref)
                        if zip_ref.testzip() is not None:
                            raise ValueError("bad zip")
            except Exception:
                return Errors.InvalidMediaContent(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

            filename = (
                Config.S3_STORE_FOLDER
                + "".join(choice(ascii_letters + digits) for _ in range(64))
                + ".zip"
            )

        else:
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

    else:
        # generating filename
        filename = (
            Config.S3_IMAGES_FOLDER
            + "".join([choice(ascii_letters + digits) for _ in range(64)])
            + file_ext
        )

        # compress + resize if needed (off the event loop, bounded concurrency)
        try:
            async with _image_slots:
                body = await image_for_upload(body, file_ext[1:], uid)
        except (ValueError, TypeError):
            return Errors.InvalidMediaContent(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

    # upload file
    # a type on every object: iOS refuses to show images served as binary/octet-stream
    content_type = (
        "application/zip"
        if is_zip
        else _IMAGE_TYPES.get((file_ext or "").lower(), "application/octet-stream")
    )
    await asyncio.to_thread(
        s3.Bucket(Config.S3_BUCKET_NAME).put_object,
        Key=filename,
        Body=body,
        ContentType=content_type,
    )
    return Base.Answer(
        {"mediaValue": Config.MEDIA_BASE_URL + filename}, timestamp() - t1
    )


async def _upload_video(request, target, t1):
    """video.mp4 (+ cover.jpg) -> {mediaValue, media}; story scenes use the interactive-video type."""
    try:
        video, cover = await media_video.parts(request)
        details = video_info(video)
        cover = cover_image(cover)
    except (ValueError, TypeError, UnicodeError):
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    if cover is not None and await bbnonsfw_manual_check(cover):
        return Errors.NSFWContent()
    bucket = resource(
        service_name=Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    ).Bucket(Config.S3_BUCKET_NAME)
    video_key = Config.S3_UPLOADS_FOLDER + "videos/" + str(uuid4()) + ".mp4"
    keys = []
    db = None
    try:
        await asyncio.to_thread(
            bucket.put_object, Key=video_key, Body=video, ContentType="video/mp4"
        )
        keys.append(video_key)
        cover_url = None
        if cover is not None:
            cover_key = Config.S3_IMAGES_FOLDER + str(uuid4()) + ".jpg"
            await asyncio.to_thread(
                bucket.put_object, Key=cover_key, Body=cover, ContentType="image/jpeg"
            )
            keys.append(cover_key)
            cover_url = Config.MEDIA_BASE_URL + cover_key
        url = Config.MEDIA_BASE_URL + video_key
        details = dict(details, coverImage=cover_url)
        db = await Database().init()
        await media_video.remember(db, request.state.session["uid"], url, details)
        kind = 123 if target == "story" else 102
        return Base.Answer(
            {"mediaValue": url, "media": [kind, url, None, None, None, details]},
            timestamp() - t1,
        )
    except Exception:
        for key in keys:
            try:
                await asyncio.to_thread(bucket.Object(key).delete)
            except Exception:
                pass
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    finally:
        if db:
            db.close()


EFFECT_ART_MAX = 6 * 1024 * 1024


async def _upload_effect_art(request, t1):
    """Store profile effect art (AltTeam, global staff): animated WebP/GIF (or a PNG preview), stored byte for byte."""
    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        user = await db.get(table="Users").find_one({"id": uid}, {"role": 1})
    finally:
        db.close()
    if not user or not RoleTypes.is_global_staff(user.get("role", 0)):
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    body = await request.body()
    if not body or len(body) > EFFECT_ART_MAX:
        return Errors.BigMediaContent(timestamp() - t1, lang=request.state.lang)
    kind = detect_file_ext(body)
    if kind not in (".webp", ".gif", ".png"):
        return Errors.InvalidMediaContent(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    key = "store-resources/effects/" + str(uuid4()) + kind
    resource(
        service_name=Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    ).Bucket(Config.S3_BUCKET_NAME).put_object(
        Key=key,
        Body=body,
        ContentType="image/" + kind[1:],
        CacheControl="public, max-age=31536000, immutable",
    )
    return Base.Answer({"mediaValue": Config.MEDIA_BASE_URL + key}, timestamp() - t1)


@upload_media.post("/x{ndcId}/s/screenshot/upload")
@upload_media.post("/g/s/screenshot/upload")
async def screenshot_upload(request: Request, ndcId: int = 0):
    """Screening-room thumbnails: not kept (the app retries on a timer and only logs a failure)."""
    t1 = timestamp()
    await request.body()
    return Base.Answer(spent_time=timestamp() - t1)
