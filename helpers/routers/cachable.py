from collections.abc import Callable

from fastapi import Request, Response
from fastapi.routing import APIRoute
from orjson import dumps, loads

from helpers.badge_response import project_response
from helpers.functions import get_hashed_ip, make_hash
from helpers.processors.cache import CacheProcessor
from helpers.processors.request import RequestProcessor
from helpers.processors.session import SessionProcessor
from objects.errors import Errors


def _contains_nosql_operators(obj) -> bool:
    """Detect NoSQL operator keys or dangerous payload characters."""
    stack = [obj]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if isinstance(key, str) and (
                    key.startswith("$") or "." in key or "\x00" in key
                ):
                    return True
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)
        elif isinstance(current, str) and "\x00" in current:
            return True
    return False


class CachableRoute(APIRoute):
    main_headers = {
        "content-type": "application/json; charset=utf-8",
        "server": "AltAmino Open Server",
    }

    async def make_key_for_cache(self, request: Request) -> str:
        """Cache key from method, path, query, body and a few stable headers."""
        body = await request.body() or b""
        return make_hash(
            request.scope["method"],
            request.scope["raw_path"],
            request.scope["query_string"],
            request.headers.get("NDCLANG", ""),
            request.headers.get("NDCDEVICEID", ""),
            body,
        )

    def get_route_handler(self) -> Callable:
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            # exact route: a path that merely contains this text is still validated
            if request.scope["path"].startswith("/api/v1/verification-code/"):
                return await original_route_handler(request)

            request.state.json_body = {}

            # stateful private streams must authenticate and read current storage
            path = request.scope["path"]
            live = any(
                part in path
                for part in (
                    "/live-layer",
                    "/chat/",
                    "/notification",
                    "/notice",
                    "/reminder",
                    "/community/search",
                    "/community/trending",
                    "/community/suggested",
                    "/community/popular",
                    "/community/emerging",
                    "/search/amino-id-and-link",
                    "/topic/0/feed/community",
                    "/topic/0/feed/topic",
                    "/topic/0/feed/banner-ads",
                    "/announcement",
                    "/home/discover/content-modules",
                    "/client-config/content-language-settings",
                    "/eventlog/profile",
                )
            )
            cacheable = (
                not live
                and not request.headers.get("NDCAUTH")
                and request.method in ("GET", "HEAD")
            )

            # cacheable requests read the response cache and IP flag in one trip
            hashed_ip = get_hashed_ip(request)
            cache_key = await self.make_key_for_cache(request) if cacheable else None
            session_raw = None
            session_checked = False
            if cacheable:
                ip_info, cached = await CacheProcessor.GetMany(
                    ((hashed_ip, "ip:"), (cache_key, "creq:"))
                )
            else:
                # one pipeline for the IP flag and the session (when present)
                auth = request.headers.get("NDCAUTH")
                pairs = [(hashed_ip, "ip:")]
                if auth:
                    pairs.append(
                        (SessionProcessor.token(auth), SessionProcessor.PREFIX)
                    )
                    session_checked = True
                values = await CacheProcessor.GetMany(pairs)
                ip_info, cached = values[0], None
                session_raw = values[1] if auth else None
            if ip_info:
                await CacheProcessor.Make(hashed_ip, 5, "ip:", 300)
                return Errors.IpFrozen()

            # early NoSQL guard; keep the parsed body so routes don't reparse it
            if request.method not in ("GET", "HEAD"):
                body_bytes = await request.body()
                if body_bytes:
                    content_type = (
                        request.headers.get("content-type", "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                    )
                    try:
                        json_body = loads(body_bytes)
                    except Exception:
                        # binary uploads aren't JSON; broken JSON payloads are rejected
                        if content_type in ("", "application/json", "text/json"):
                            return Errors.InvalidRequest()
                    else:
                        if _contains_nosql_operators(json_body):
                            return Errors.InvalidRequest()
                        request.state.json_body = json_body

            if not cacheable:
                valid, error = await RequestProcessor.Validate(
                    request,
                    session_checked=session_checked,
                    session_raw=session_raw,
                )
                if not valid:
                    return error
                response = await original_route_handler(request)
                from helpers.live_mutations import record_success

                await record_success(request, response)
                response = await project_response(
                    response,
                    request.state.lang,
                    request.scope.get("path"),
                    viewer_uid=request.state.session.get("uid")
                    if request.state.session.get("validsession")
                    else None,
                    user_agent=request.headers.get("user-agent"),
                )
                response.headers.update(
                    {
                        k: v
                        for k, v in self.main_headers.items()
                        if k != "content-type" or k not in response.headers
                    }
                )
                response.headers["cache-control"] = "no-store"
                return response

            # serve the cached projected body as-is; no re-projection
            if cached:
                result = loads(cached)
                return Response(
                    content=result["response"],
                    status_code=result["status_code"],
                    headers=dict(self.main_headers),
                    media_type=result["media_type"],
                )

            valid, error = await RequestProcessor.Validate(request)
            if not valid:
                return error

            response = await original_route_handler(request)
            response = await project_response(
                response,
                request.state.lang,
                request.scope.get("path"),
                viewer_uid=request.state.session.get("uid")
                if request.state.session.get("validsession")
                else None,
                user_agent=request.headers.get("user-agent"),
            )
            response.headers.update(
                {
                    k: v
                    for k, v in self.main_headers.items()
                    if k != "content-type" or k not in response.headers
                }
            )

            raw_path = request.scope["raw_path"]
            await CacheProcessor.Make(
                cache_key,
                dumps(
                    {
                        "response": response.body.decode(),
                        "status_code": response.status_code,
                        "media_type": response.media_type,
                    }
                ),
                "creq:",
                (2 if (b"chat" in raw_path or b"thread" in raw_path) else 60),
            )

            return response

        return custom_route_handler
