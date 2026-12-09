from math import ceil
from time import time

from fastapi import Request
from fastapi.responses import ORJSONResponse
from orjson import loads

from helpers import media_video
from helpers.chat_video import is_chat_upload, multipart_video
from helpers.config import Config
from objects.errors import Errors

from .device import DeviceProcessor
from .session import SessionProcessor
from .signature import SignatureProcessor
from .useragent import UserAgentProcessor


class RequestProcessor:
    """Validate incoming requests in middleware via four subprocessors."""

    """
        Explanation:
        Some content-types does not send any signatures.
        Because of it we need to ignore requests with
        that content-types somehow.
        We really should make a list of requests that
        doing it to filter them, but for now simple
        content-type check is Ok.

    """

    @staticmethod
    def __is_weird_content_type_request(path: str, headers: dict):
        return any(
            t in headers.get("Content-Type", "")
            for t in [
                "application/x-www-form-urlencoded",
                "application/octet-stream",
            ]
        )

    @staticmethod
    def __is_timestamp_valid(timestamp: int | str):
        """True when the timestamp is within 300 seconds."""
        if isinstance(timestamp, str):
            if timestamp.isdigit():
                timestamp = int(timestamp)
            else:
                return False
        return abs(ceil(time()) - ceil(timestamp / 1000)) <= 300

    @staticmethod
    async def Validate(
        request: Request, *, session_checked: bool = False, session_raw=None
    ) -> list[bool | ORJSONResponse | None]:
        """Validate a request; returns [True, None] or [False, error]."""

        headers = request.headers
        data = await request.body() or b""
        user_agent = headers.get("user-agent", "INVALID")

        if (user_agent == "INVALID") or (not UserAgentProcessor.Validate(user_agent)):
            return [False, Errors.UnsupportedClient()]

        """
        [TODO]: making cool too many requests
        Blocking IPs as Amino does is stupid. So I have two ideas:
        1. We can block an account or IP if it makes too many
        requests. No blocking IP just because "it's probably a
        server". The more requests, the more time in block. Also
        I'm saying account without jokes. We can totally block
        account from doing any requests for a period of time.
        2. We can just start resetting the connection between
        account or IP and servers if account or IP makes too many
        requests. And the more requests, the more often connection
        reset will appear and the more time it will happen.
        I think it will cause damage to scripts because of dumb
        coders or because of time they need to wait.
        """

        if headers.get("Host") not in [
            Config.API_DOMAIN,
            "dev-" + Config.API_DOMAIN,
        ]:
            return [False, Errors.SUS()]

        if not DeviceProcessor.Validate(headers.get("NDCDEVICEID", "")):
            return [False, Errors.UnsupportedClient()]

        if session_checked:
            # the caller already fetched the session in its IP pipeline
            try:
                possible_session = loads(session_raw) if session_raw else None
            except (ValueError, TypeError):
                possible_session = None
        else:
            possible_session = await SessionProcessor.Get(headers.get("NDCAUTH"))
        if possible_session:
            auid = headers.get("AUID")
            if not auid or auid != possible_session["uid"]:
                return [False, Errors.InvalidSession()]

            # banned/disabled accounts lose their session immediately
            from helpers.processors.account import (
                is_blocked,
            )
            from helpers.processors.account import (
                status as account_status,
            )

            if is_blocked(await account_status(possible_session["uid"])):
                return [False, Errors.InvalidSession()]

            # TODO: verify this is secure
            request.state.session = {"validsession": True} | possible_session
        else:
            request.state.session = {"validsession": False}

        request.state.lang = headers.get("NDCLANG", "en").lower()

        # non-get request checks
        if request.method in ["POST", "PUT"]:
            content_type = headers.get(
                "Content-Type", ""
            )  # or "application/octet-stream"
            if content_type.split(";", 1)[0].strip().lower() == "multipart/form-data":
                # only the native video-message route uses multipart
                if media_video.is_video_upload(request):
                    # video+cover go to /media/upload (unsigned); the route validates them
                    if not request.state.session.get(
                        "validsession"
                    ) or not media_video.declared_size_ok(request):
                        return [False, Errors.InvalidRequest()]
                    return [True, None]
                if not is_chat_upload(request) or not request.state.session.get(
                    "validsession"
                ):
                    return [False, Errors.InvalidRequest()]
                try:
                    upload = await multipart_video(request)
                    stamp = upload.data.get("timestamp")
                    if (
                        type(stamp) is not int
                        or not -60_000 <= time() * 1000 - stamp <= 300_000
                        or not SignatureProcessor.Validate(
                            headers.get("NDC-MSG-SIG", ""), upload.signature_body
                        )
                    ):
                        return [False, Errors.InvalidRequest()]
                except (ValueError, TypeError, UnicodeError, KeyError, OverflowError):
                    return [False, Errors.InvalidRequest()]
                return [True, None]
            # legacy composer sends JSON as text/plain; only the one-use grant accepts it
            if content_type.strip().lower() == "text/plain; charset=utf-8":
                from helpers.acm_broadcast_legacy import consume_legacy

                if await consume_legacy(request, data):
                    return [True, None]
                return [False, Errors.InvalidRequest()]
            c_t_white_list = [
                "image/jpg",
                "image/jpeg",
                "image/png",
                "image/webp",
                "image/gif",
                "audio/mpeg",
                "audio/mp3",
                "audio/mp4",
                "audio/ogg",
                "audio/aac",
                "audio/x-aac",
                "audio/ogg; codecs=opusvideo/mp4",
                "application/x-www-form-urlencoded",
                "application/octet-stream",
                "application/zip",
                "application/json",
                "application/json; charset=utf-8",
            ]
            for item in content_type.split(","):
                if item not in c_t_white_list:
                    return [False, Errors.InvalidRequest()]

            content_length = headers.get("Content-Length", "0")
            if not content_length.isdigit():
                return [False, Errors.InvalidRequest()]
            else:
                content_length = int(content_length)

            if ("media/upload" not in request.url.path) and (
                not RequestProcessor.__is_weird_content_type_request(
                    request.url.path, headers
                )
            ):
                if not SignatureProcessor.Validate(
                    headers.get("NDC-MSG-SIG", ""), data
                ):
                    # legacy ACM can't sign JSON; only a fresh one-use grant bypasses
                    from helpers.acm_broadcast_legacy import consume_legacy

                    if await consume_legacy(request, data):
                        return [True, None]
                    return [False, Errors.InvalidRequest()]

            if (
                data
                and ("media/upload" not in request.scope["path"])
                and (
                    not RequestProcessor.__is_weird_content_type_request(
                        request.url.path, headers
                    )
                )
            ):
                try:
                    json = loads(data)

                    if not RequestProcessor.__is_timestamp_valid(
                        json.get("timestamp", 0)
                    ):
                        return [False, Errors.ExpiredRequest()]
                except Exception:
                    return [False, Errors.InvalidRequest()]

        return [True, None]
