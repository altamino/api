"""YouTube playback (DM messages, screening rooms): the app asks for a video id, the ytdl worker fills the cache.

App:    GET /g/s/media/youtube/{videoId} -> {"youtube": {status: pending|ready|failed, url, resolution, duration}}
Worker: /internal/ytdl/... with the X-Ytdl-Key header (claim a job, upload the mp4 in parts, finish or fail)
"""

import asyncio
from time import time as timestamp

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from helpers import youtube_cache as yt
from helpers.database.mongo import Database
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

youtube_router = APIRouter()
youtube_router.route_class = CachableRoute
ytdl_worker = (
    APIRouter()
)  # plain routes: the worker is not an app client (no device id / request signature)


@youtube_router.get("/g/s/media/youtube/{videoId}")
@youtube_router.get("/x{ndcId}/s/media/youtube/{videoId}")
async def youtube_video(
    request: Request, videoId: str, ndcId: int = 0, nocache: int = 0
):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if not yt.valid_id(videoId):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        answer = await yt.request_video(db, videoId)
    finally:
        db.close()
    response = Base.Answer({"youtube": answer}, spent_time=timestamp() - t1)
    response.headers["cache-control"] = "no-store"
    return response


def _denied():
    return JSONResponse({"ok": False}, status_code=403)


def _bad(message="bad request", status=400):
    return JSONResponse({"ok": False, "error": message}, status_code=status)


@ytdl_worker.post("/internal/ytdl/claim")
async def worker_claim(request: Request, wait: int = 20):
    """Long poll: the next queued video id, or null after `wait` seconds."""
    if not yt.worker_ok(request):
        return _denied()
    wait = max(0, min(wait, 25))
    db = await Database().init()
    try:
        await yt.cleanup(db)
        deadline = timestamp() + wait
        while True:
            video_id = await yt.claim(db)
            if video_id or timestamp() >= deadline:
                return JSONResponse({"ok": True, "videoId": video_id})
            await asyncio.sleep(1)
    finally:
        db.close()


@ytdl_worker.post("/internal/ytdl/{videoId}/start")
async def worker_start(request: Request, videoId: str, height: int = 360):
    if not yt.worker_ok(request):
        return _denied()
    if not yt.valid_id(videoId) or height not in (144, 240, 360, 480, 720):
        return _bad()
    db = await Database().init()
    try:
        await yt.start_upload(db, videoId, height)
        return JSONResponse({"ok": True})
    except LookupError:
        return _bad("not claimed", 409)
    finally:
        db.close()


@ytdl_worker.put("/internal/ytdl/{videoId}/part/{number}")
async def worker_part(request: Request, videoId: str, number: int):
    if not yt.worker_ok(request):
        return _denied()
    length = request.headers.get("content-length", "")
    if (
        not yt.valid_id(videoId)
        or not length.isdigit()
        or not 0 < int(length) <= yt.MAX_PART
    ):
        return _bad()
    body = await request.body()
    db = await Database().init()
    try:
        await yt.upload_part(db, videoId, number, body)
        return JSONResponse({"ok": True})
    except LookupError:
        return _bad("not claimed", 409)
    except ValueError as error:
        return _bad(str(error))
    finally:
        db.close()


@ytdl_worker.post("/internal/ytdl/{videoId}/finish")
async def worker_finish(request: Request, videoId: str, duration: int = 0):
    if not yt.worker_ok(request):
        return _denied()
    if not yt.valid_id(videoId) or not 0 <= duration <= 6 * 3600:
        return _bad()
    db = await Database().init()
    try:
        await yt.finish_upload(db, videoId, duration)
        return JSONResponse({"ok": True})
    except LookupError:
        return _bad("not claimed", 409)
    except ValueError as error:
        return _bad(str(error))
    finally:
        db.close()


@ytdl_worker.post("/internal/ytdl/{videoId}/fail")
async def worker_fail(request: Request, videoId: str):
    if not yt.worker_ok(request):
        return _denied()
    if not yt.valid_id(videoId):
        return _bad()
    try:
        message = (request.state.json_body).get("message")
    except Exception:
        message = None
    db = await Database().init()
    try:
        await yt.fail(db, videoId, message)
        return JSONResponse({"ok": True})
    finally:
        db.close()
