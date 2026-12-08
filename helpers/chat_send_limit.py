"""Allow one photo-selection burst without relaxing normal text-message limits."""

from functools import wraps
from json import dumps
from uuid import UUID

from helpers.aquarium import Aether
from helpers.chat_media_metadata import validate_extensions
from helpers.config import Config
from helpers.database.redis import get as get_redis
from helpers.decorators.turtlelimit import CAPTCHA_TTL, TurtleTime, turtlelimiter
from helpers.processors.cache import CacheProcessor
from objects import Errors

MEDIA_BURST = 10
MEDIA_PER_SECOND = 3
BUCKET_TTL_SECONDS = 60

# Redis TIME plus a single script makes the budget atomic across workers.
BUCKET_SCRIPT = """
local clock=redis.call('TIME')
local now=tonumber(clock[1])*1000+math.floor(tonumber(clock[2])/1000)
local state=redis.call('HMGET',KEYS[1],'tokens','at')
local tokens=tonumber(state[1]) or tonumber(ARGV[1])
local at=tonumber(state[2]) or now
local capacity=tonumber(ARGV[1])
local rate=tonumber(ARGV[2])
tokens=math.min(capacity,tokens+math.max(0,now-at)*rate/1000)
local allowed=0
if tokens>=1 then tokens=tokens-1;allowed=1 end
redis.call('HSET',KEYS[1],'tokens',tostring(tokens),'at',now)
redis.call('EXPIRE',KEYS[1],tonumber(ARGV[3]))
return allowed
"""


async def consume(uid):
    key = "chat-media-budget:" + UUID(uid).hex
    return bool(
        await get_redis().eval(
            BUCKET_SCRIPT, 1, key, MEDIA_BURST, MEDIA_PER_SECOND, BUCKET_TTL_SECONDS
        )
    )


def photo_request(data):
    if (
        not isinstance(data, dict)
        or type(data.get("type")) is not int
        or data["type"] != 0
    ):
        return False
    if type(data.get("mediaType")) is not int or data["mediaType"] != 100:
        return False
    value = data.get("mediaUploadValue")
    if (
        not isinstance(value, str)
        or not value
        or len(value) > Config.MAX_IMAGE_BASE64_SIZE
    ):
        return False
    try:
        validate_extensions(data.get("extensions"), 0, 100)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def chat_send_limiter(func):
    regular = turtlelimiter(limit=3, period=TurtleTime.second, tag="send-message")(func)

    @wraps(func)
    async def wrapper(*args, **kwargs):
        request = kwargs.get("request")
        if request is None:
            request = next((arg for arg in args if hasattr(arg, "state")), None)
        session = getattr(getattr(request, "state", None), "session", {}) or {}
        if (
            not Config.ENABLE_TURTLELIMIT
            or not session.get("validsession")
            or not session.get("uid")
        ):
            return await regular(*args, **kwargs)
        # Multipart video, text, audio, call control and invalid metadata retain the existing path.
        content_type = (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        )
        data = request.state.json_body if content_type == "application/json" else None
        if not photo_request(data):
            return await regular(*args, **kwargs)
        if await consume(session["uid"]):
            return await func(*args, **kwargs)
        # hex, not base64: this value is sent as Turnstile's cdata, which
        # only accepts alphanumerics, "_" and "-" (base64 adds "=")
        inspector = Aether.encode_hex(
            dumps(
                {"case": "send-message-media", "user": UUID(session["uid"]).hex},
                ensure_ascii=False,
            )
        )
        await CacheProcessor.Make(
            inspector, value=1, prefix="turtlelimiter:", expiring_after=CAPTCHA_TTL
        )
        return Errors.VerificationRequired(
            Config.API_BASE_URL + "/api/v1/turtle/hello?inspector=" + inspector
        )

    return wrapper
