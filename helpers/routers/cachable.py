# from re import findall
from collections.abc import Callable

from fastapi import Request, Response
from fastapi.routing import APIRoute
from orjson import dumps, loads

from helpers.badge_response import project_response
from helpers.functions import get_hashed_ip, make_hash
from helpers.processors.cache import CacheProcessor
from helpers.processors.request import RequestProcessor
from objects.errors import Errors


def _contains_nosql_operators(obj) -> bool:
    """Detect basic NoSQL operator keys or dangerous characters in payload."""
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
        """Cache key from the method, path, query and a few meaningful headers.

        Not every header: otherwise each request with a fresh header (e.g. a
        Cloudflare ``CF-Ray``) creates its own Redis entry and the cache never
        hits. The body is included when present, and the query string is always
        part of the key.
        """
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
            # Exact route, not a substring: a path that merely contains this
            # text must still be validated.
            if request.scope["path"].startswith("/api/v1/verification-code/"):
                return await original_route_handler(request)

            request.state.json_body = {}

            # Stateful private streams must authenticate and read current storage.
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

            # if ip blocked; for cacheable requests the response cache is read in
            # the same Redis round trip as the ip flag.
            hashed_ip = get_hashed_ip(request)
            cache_key = await self.make_key_for_cache(request) if cacheable else None
            if cacheable:
                ip_info, cached = await CacheProcessor.GetMany(
                    ((hashed_ip, "ip:"), (cache_key, "creq:"))
                )
            else:
                ip_info, cached = await CacheProcessor.Get(hashed_ip, "ip:"), None
            if ip_info:
                await CacheProcessor.Make(hashed_ip, 5, "ip:", 300)
                return Errors.IpFrozen()

            # Early NoSQL injection guard for json data.
            # The parsed body is kept on the request state so routes can reuse it
            # instead of parsing the payload a second time.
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
                        # Binary uploads (multipart, octet-stream) are not json;
                        # a broken json payload is rejected right away.
                        if content_type in ("", "application/json", "text/json"):
                            return Errors.InvalidRequest()
                    else:
                        if _contains_nosql_operators(json_body):
                            return Errors.InvalidRequest()
                        request.state.json_body = json_body

            if not cacheable:
                valid, error = await RequestProcessor.Validate(request)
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

            # if request cached: serve the stored (already projected) body as-is.
            # No second projection, no extra Mongo/Redis and no JSON re-parse per hit.
            if cached:
                result = loads(cached)
                return Response(
                    content=result["response"],
                    status_code=result["status_code"],
                    headers=dict(self.main_headers),
                    media_type=result["media_type"],
                )

            # validating request
            valid, error = await RequestProcessor.Validate(request)
            if not valid:
                return error

            # processing request and caching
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
