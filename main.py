# import

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

import orjson
from brotli_asgi import BrotliMiddleware
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, ORJSONResponse, RedirectResponse

from helpers.billing_audit import billing_audit_loop
from helpers.billing_rtdn import rtdn_loop
from helpers.community_purge import community_purge_loop
from helpers.community_ranking import lifespan as renewals_lifespan
from helpers.config import Config
from helpers.decorators.bbnonsfw import ModerationUnavailable
from helpers.i18n import i18n
from objects import Base, Errors
from routers.acm_agent import router as acm_agent
from routers.acm_agent import transfer_loop
from routers.acm_broadcast import broadcast, broadcast_loop
from routers.acm_external import external_loop
from routers.acm_external import router as acm_external
from routers.acm_invitations import router as acm_invitations
from routers.acm_link_login import acm_link_login
from routers.acm_permalink import router as permalink_preview
from routers.acm_recovery import router as acm_recovery

# routes
from routers.altacm import altacm
from routers.altteam import altteam
from routers.amino_plus import amino_plus
from routers.avatar_review import avatar_review_loop
from routers.avatar_review import router as avatar_review_router
from routers.blog_categories import blog_categories
from routers.blogs import blog_methods
from routers.bookmarks import bookmarks
from routers.bulk_checkin import bulk_checkin
from routers.catalog import catalog
from routers.chat_persona import chat_persona
from routers.chats import chats
from routers.comments import comments_router
from routers.communities import communities
from routers.configurations import configurations
from routers.cosmetics import cosmetics_router
from routers.effects_admin import effects_admin
from routers.fan_clubs import fan_clubs
from routers.flag_center import flag_center
from routers.global_broadcast import global_broadcast_loop
from routers.global_broadcast import router as global_broadcast
from routers.links import links
from routers.live_detail import router as live_detail_router
from routers.logregin import logregin
from routers.mock import mock
from routers.moderation_tools import moderation_tools
from routers.notification import notification_methods
from routers.personal_stickers import personal_stickers, sticker_assets
from routers.plus_switches import plus_switches
from routers.profile import profile_methods
from routers.profile_badges import profile_badges
from routers.reactions import reactions
from routers.shared_folder import shared_folder
from routers.static_things import static_things
from routers.store import store
from routers.stories import stories_router
from routers.turtle import turtle
from routers.upload_media import upload_media
from routers.view_once import view_once
from routers.wallet_history import wallet_history
from routers.youtube import youtube_router, ytdl_worker

# app things
_BG_LOCK = None


def _background_owner() -> bool:
    """With several uvicorn workers only one runs the background loops (broadcasts, renewals, ranking, Play RTDN...):
    the first worker that takes this lock. The lock goes away with the process, so a restarted worker can take it."""
    global _BG_LOCK
    try:
        import fcntl

        _BG_LOCK = open("/tmp/altamino-background.lock", "w")
        fcntl.flock(_BG_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


class _BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Reject request bodies above a hard ceiling before the app buffers them.

    Checks both the declared Content-Length and the bytes actually received, so
    a missing or lying header does not help. Raw ASGI so nothing is buffered
    twice.
    """

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_bytes:
            return await self._too_large(send)

        seen = 0

        async def limited_receive():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_bytes:
                    raise _BodyTooLarge()
            return message

        try:
            return await self.app(scope, limited_receive, send)
        except _BodyTooLarge:
            return await self._too_large(send)

    async def _too_large(self, send):
        body = b'{"api:statuscode": 400, "api:message": "Request body too large"}'
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        except Exception:
            pass


# /x123/... and /g/s-x123/... (both forms carry a community id in the path)
_NDC_PATH = re.compile(r"/(?:s-x|x)(\d+)(?:/|$)")


def _ndc_id_from_scope(scope):
    """Community id from the path, else from the `ndcId` query parameter."""
    path = scope.get("path") or ""
    match = _NDC_PATH.search(path)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    query = scope.get("query_string") or b""
    if query:
        try:
            values = parse_qs(query.decode("latin-1")).get("ndcId")
        except Exception:
            values = None
        if values:
            try:
                return int(values[0])
            except (TypeError, ValueError):
                return None
    return None


class CommunityGuardMiddleware:
    """Reject writes that name a community that does not exist.

    Only write methods are checked: MongoDB creates a database on the first
    write, not on reads, so reads need no guard. The existence check is an O(1)
    Redis lookup (see helpers.community_registry), not a Mongo query.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") in (
            "GET",
            "HEAD",
            "OPTIONS",
        ):
            return await self.app(scope, receive, send)
        ndc = _ndc_id_from_scope(scope)
        if ndc and ndc > 0:
            from helpers.community_registry import is_valid
            from helpers.database.mongo import Database

            db = await Database().init()
            try:
                valid = await is_valid(db, ndc)
            finally:
                db.close()
            if not valid:
                response = Errors.DataNotExist(lang="en")
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)


@asynccontextmanager
async def acm_lifespan(app):
    Config.validate()
    if not _background_owner():
        logging.getLogger(__name__).info(
            "worker %s: serving requests only (background loops run in another worker)",
            os.getpid(),
        )
        yield
        return
    logging.getLogger(__name__).info("worker %s: running background loops", os.getpid())
    i18n.report()
    from helpers.community_registry import seed as seed_communities
    from helpers.database.mongo import Database

    try:
        db = await Database().init()
        try:
            await seed_communities(db)
        finally:
            db.close()
    except Exception:
        logging.getLogger(__name__).exception("Community registry seed failed")
    async with renewals_lifespan(app):
        workers = [
            asyncio.create_task(broadcast_loop()),
            asyncio.create_task(transfer_loop()),
            asyncio.create_task(external_loop()),
            asyncio.create_task(global_broadcast_loop()),
            asyncio.create_task(billing_audit_loop()),
            asyncio.create_task(rtdn_loop()),
            asyncio.create_task(avatar_review_loop()),
            asyncio.create_task(community_purge_loop()),
        ]
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


app = FastAPI(
    title="AltAmino",
    version="1",
    docs_url=None,
    redoc_url=None,
    lifespan=acm_lifespan,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("altamino")


_COMMUNITY_PATH = re.compile(r"^/api/v1/x\d+/s/(blog|item)/")
_GLOBAL_SEGMENT = re.compile(r"/g-(vote|comment)(?=/|$)")


_CLIENT_VERSION = re.compile(r"(?:Main/|com\.[\w.]+/)([\d.]+)")


def _client_version(ua):
    """Short client tag for the request log: 3.29.0 = iOS Amino, 3.20.0 = AltAmino Android, 3.22.0 = AltTeam,
    3.7.x = ACM. No other part of the user agent is logged."""
    m = _CLIENT_VERSION.search(ua or "")
    return m.group(1)[:12] if m else "-"


_ACM_UA = re.compile(r"(?:Main/|com\.[\w.]+/)3\.7\.")
DEFAULT_THEME_PACK = "https://media.altamino.top/ndc-themes/default-rev1.ndthemepack"


def _fill_theme_packs(node):
    """ACM's theme editor waits for the community theme pack download forever when there is none (127 communities
    never got one). Give it the neutral default pack (#1B1C43, plain background) so the editor opens."""
    changed = False
    if isinstance(node, dict):
        tp = node.get("themePack")
        if isinstance(tp, dict) and not tp.get("themePackUrl"):
            tp["themePackUrl"] = DEFAULT_THEME_PACK
            tp["themePackRevision"] = tp.get("themePackRevision") or 1
            tp["themePackHash"] = "altamino-default-rev1"
            changed = True
        for v in node.values():
            changed = _fill_theme_packs(v) or changed
    elif isinstance(node, list):
        for v in node:
            changed = _fill_theme_packs(v) or changed
    return changed


@app.middleware("http")
async def acm_default_theme_pack(request, call_next):
    response = await call_next(request)
    if (
        not _ACM_UA.search(request.headers.get("User-Agent", ""))
        or "community" not in request.url.path
    ):
        return response
    if "application/json" not in (response.headers.get("content-type") or ""):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    try:
        data = orjson.loads(body)
        if _fill_theme_packs(data):
            body = orjson.dumps(data, option=orjson.OPT_NON_STR_KEYS)
    except Exception:
        pass
    headers = {
        k: v for k, v in response.headers.items() if k.lower() != "content-length"
    }
    from starlette.responses import Response as _Resp

    return _Resp(
        content=body,
        status_code=response.status_code,
        headers=headers,
        media_type=response.media_type,
    )


@app.middleware("http")
async def log_requests(request, call_next):
    path = request.scope.get("path", "")
    if _COMMUNITY_PATH.match(path) and ("/g-vote" in path or "/g-comment" in path):
        # global-scope votes/comments sent with a community id (stories in Discover): same post, same pool
        path = _GLOBAL_SEGMENT.sub(lambda m: "/" + m.group(1), path)
        request.scope["path"] = path
        request.scope["raw_path"] = path.encode()
    # Access log is opt-in (DEBUG): skip the header/UA/session work entirely otherwise.
    if not log.isEnabledFor(logging.DEBUG):
        return await call_next(request)
    start = time.perf_counter()
    ip = (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        or (request.client.host if request.client else "-")
    )
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    try:
        uid = request.state.session.get("uid")
    except Exception:
        uid = None
    log.debug(
        "%s | %s %s | %s | %.1fms | uid=%s | cv=%s",
        ip,
        request.method,
        request.url.path,
        response.status_code,
        ms,
        uid,
        _client_version(request.headers.get("User-Agent", "")),
    )
    return response


@app.get("/")
@app.get("/api")
@app.get("/api/v1")
async def redirect():
    return RedirectResponse("https://altamino.top")


@app.get("/health")
async def health():
    return {"alive": True}


# specific routers first so their routes win over the older generic stubs
app.include_router(avatar_review_router, prefix="/api/v1")
app.include_router(broadcast, prefix="/api/v1")
app.include_router(acm_invitations, prefix="/api/v1")
app.include_router(acm_agent, prefix="/api/v1")
app.include_router(acm_recovery, prefix="/api/v1")
app.include_router(acm_external, prefix="/api/v1")
app.include_router(global_broadcast, prefix="/api/v1")
app.include_router(
    stories_router, prefix="/api/v1"
)  # first: story requests on shared blog/feed paths
app.include_router(youtube_router, prefix="/api/v1")
app.include_router(ytdl_worker, prefix="/api/v1")
app.include_router(effects_admin, prefix="/api/v1")
app.include_router(mock, prefix="/api/v1")
app.include_router(
    reactions, prefix="/api/v1"
)  # before chats, see routers/reactions.py
app.include_router(catalog, prefix="/api/v1")  # before blogs, see routers/catalog.py
app.include_router(
    blog_categories, prefix="/api/v1"
)  # before blogs, see routers/blog_categories.py
app.include_router(cosmetics_router, prefix="/api/v1")
app.include_router(chat_persona, prefix="/api/v1")
app.include_router(view_once, prefix="/api/v1")
app.include_router(profile_badges, prefix="/api/v1")
app.include_router(chats, prefix="/api/v1")
app.include_router(turtle, prefix="/api/v1")
app.include_router(acm_link_login, prefix="/api/v1")
app.include_router(plus_switches, prefix="/api/v1")
app.include_router(links, prefix="/api/v1")
app.include_router(logregin, prefix="/api/v1")
app.include_router(upload_media, prefix="/api/v1")
app.include_router(configurations, prefix="/api/v1")
app.include_router(bulk_checkin, prefix="/api/v1")
app.include_router(profile_methods, prefix="/api/v1")
app.include_router(communities, prefix="/api/v1")
app.include_router(blog_methods, prefix="/api/v1")
app.include_router(comments_router, prefix="/api/v1")
app.include_router(moderation_tools, prefix="/api/v1")
app.include_router(altacm, prefix="/api/v1")
app.include_router(altteam, prefix="/api/v1")
app.include_router(store, prefix="/api/v1")
app.include_router(notification_methods, prefix="/api/v1")
app.include_router(amino_plus, prefix="/api/v1")
app.include_router(bookmarks, prefix="/api/v1")
app.include_router(fan_clubs, prefix="/api/v1")
app.include_router(flag_center, prefix="/api/v1")
app.include_router(shared_folder, prefix="/api/v1")
app.include_router(wallet_history, prefix="/api/v1")
app.include_router(personal_stickers, prefix="/api/v1")
app.include_router(sticker_assets)
app.include_router(permalink_preview)
app.include_router(static_things)
app.include_router(live_detail_router, prefix="/api/v1")

# brotli can break amino libraries, but it's easy to fix
# either enable support for brotli, or just remove "brotli" from headers
app.add_middleware(BrotliMiddleware, quality=2, minimum_size=1024, gzip_fallback=True)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # dont be like us, configure it, im lazy to do it rn
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Outermost: reject oversized request bodies before anything buffers them.
app.add_middleware(BodyLimitMiddleware, max_bytes=Config.MAX_REQUEST_BODY)
# Also outermost: reject writes that name a non-existent community (x{N} db spam).
app.add_middleware(CommunityGuardMiddleware)


@app.exception_handler(403)
async def custom_403_handler(_, __):
    return Errors.Forbidden(lang=_.headers.get("NDCLANG", "en"))


@app.exception_handler(404)
@app.exception_handler(405)
async def custom_404_handler(request, __):
    # Never read or print the body here: it may hold a password sent to a
    # mistyped path.
    print("No path like:", request.url.path)
    return Errors.InvalidPath(lang=request.headers.get("NDCLANG", "en"))


@app.exception_handler(422)
@app.exception_handler(RequestValidationError)
async def custom_422_handler(request, exc: RequestValidationError):
    # Log which fields failed, never their values (a password can be a value).
    fields = sorted({str(err.get("loc", ())[-1]) for err in exc.errors()})
    print("Validation error on", request.url.path, "fields:", fields)
    return Errors.CantProcessData(lang=request.headers.get("NDCLANG", "en"))


@app.exception_handler(ModerationUnavailable)
async def media_analysis_unavailable(request, error):
    lang = request.headers.get("NDCLANG", "en").lower().split("-")[0]
    messages = {
        "en": "Image analysis is temporarily unavailable. Please try again in a moment.",
        "pt": "A análise da imagem está temporariamente indisponível. Tente novamente em instantes.",
        "es": "El análisis de la imagen no está disponible temporalmente. Inténtalo de nuevo en un momento.",
        "ru": "Проверка изображения временно недоступна. Повторите попытку через некоторое время.",
        "fr": "L'analyse de l'image est temporairement indisponible. Réessayez dans un instant.",
    }
    response = Base.Answer(
        api_status_code=500,
        html_status_code=503,
        api_message=messages.get(lang, messages["en"]),
    )
    response.headers["Retry-After"] = "2"
    return response


@app.exception_handler(500)
async def custom_500_handler(_, __):
    try:
        if isinstance(__.args[0], ORJSONResponse) or isinstance(
            __.args[0], JSONResponse
        ):
            return __.args[0]
    except Exception:
        print("Not a status code that we returned!")

    try:
        print("What happened:", _, "//", __)
    except Exception:
        print("WE CAN'T EVEN FUCKING PRINT WHAT HAPPENED. COOL")

    return Errors.InternalServerError(lang=_.headers.get("NDCLANG", "en"))


# Audit aggregates are bounded and contain no routes, tokens or user contents.
from helpers.runtime_probe import Probe, RequestTimingMiddleware

_performance_probe = Probe("api")
_original_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _measured_lifespan(application):
    _performance_probe.start()
    try:
        async with _original_lifespan(application):
            yield
    finally:
        await _performance_probe.stop()


app.router.lifespan_context = _measured_lifespan
app.add_middleware(RequestTimingMiddleware, probe=_performance_probe)
