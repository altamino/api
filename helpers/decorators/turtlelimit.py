from functools import wraps
from json import dumps
from uuid import UUID

from helpers.aquarium import Aether
from helpers.config import Config
from helpers.database.redis import get as get_redis
from helpers.functions import get_ip
from objects import Errors


class TurtleTime:
    second = 1
    minute = 60
    hour = 3600
    day = 86400


# turnstile tokens last 300s; keep captchas solvable that long
CAPTCHA_TTL = TurtleTime.minute * 5


# atomic fixed-window budget; repairs a legacy counter without a TTL
_COUNTER_SCRIPT = """
local v=tonumber(redis.call('GET',KEYS[1]))
local period=tonumber(ARGV[1])
local limit=tonumber(ARGV[2])
local cooldown=tonumber(ARGV[3])
local challenge=ARGV[4]=='1'
if not v then
    redis.call('SET',KEYS[1],1,'EX',period)
    return 1
end
if v<=limit then
    redis.call('INCR',KEYS[1])
    if redis.call('TTL',KEYS[1])<0 then redis.call('EXPIRE',KEYS[1],period) end
    return 1
end
if challenge then
    if v==limit+1 or redis.call('TTL',KEYS[1])<0 then
        redis.call('SET',KEYS[1],limit+2,'EX',cooldown)
    end
elseif redis.call('TTL',KEYS[1])<0 then
    redis.call('EXPIRE',KEYS[1],period)
end
return 0
"""

_counter = None


def _counter_script():
    global _counter
    if _counter is None:
        _counter = get_redis().register_script(_COUNTER_SCRIPT)
    return _counter


def turtlelimiter(
    limit: int = 3,
    period: int = TurtleTime.second,
    cooldown: int = CAPTCHA_TTL,
    tag: str = "default",
    reaction_reads: bool = False,
):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # disabled: skip the limiter
            if not Config.ENABLE_TURTLELIMIT:
                return await func(*args, **kwargs)

            request = kwargs.get("request")

            # no valid session: limit by deviceId + IP
            if not request.state.session.get(
                "validsession"
            ) or not request.state.session.get("uid"):
                uid = "{deviceId}:{ip}".format(
                    deviceId=request.headers.get("NDCDEVICEID", "UNDEFINED"),
                    ip=get_ip(request),
                )
            else:
                # limit by uid; IP limits are easy to bypass via VPN
                uid = request.state.session["uid"]
                uid = UUID(uid).hex

            # hex, not base64: Turnstile cdata allows only alnum, "_" and "-"
            inspector = Aether.encode_hex(
                dumps({"case": tag, "user": uid}, ensure_ascii=False)
            )
            # reaction GETs get a separate read budget; writes keep the normal limit
            reading = (
                reaction_reads
                and request.method == "GET"
                and request.state.session.get("validsession")
                and request.state.session.get("uid")
            )
            if reading:
                inspector = Aether.encode_hex(
                    dumps(
                        {"case": "message-reaction-read", "user": uid},
                        ensure_ascii=False,
                    )
                )
            key = "turtlelimiter:" + inspector
            allowed = await _counter_script()(
                keys=[key],
                args=[
                    period,
                    120 if reading else limit,
                    cooldown,
                    0 if reading else 1,
                ],
            )
            if allowed:
                return await func(*args, **kwargs)
            if reading:
                return Errors.TooManyRequest(lang=request.state.lang)

            return Errors.VerificationRequired(
                Config.API_BASE_URL + "/api/v1/turtle/hello?inspector=" + inspector
            )

        return wrapper

    return decorator
