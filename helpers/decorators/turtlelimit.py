from functools import wraps
from json import dumps
from uuid import UUID

from helpers.aquarium import Aether
from helpers.config import Config
from helpers.functions import get_ip
from helpers.processors.cache import CacheProcessor
from objects import Errors


class TurtleTime:
    second = 1
    minute = 60
    hour = 3600
    day = 86400


# Turnstile tokens are valid for 300s, so an issued captcha has to stay solvable
# at least that long. Anything shorter and a slow visitor solves the captcha just
# to be told the inspector is no longer known.
CAPTCHA_TTL = TurtleTime.minute * 5


def turtlelimiter(
    limit: int = 3,
    period: int = TurtleTime.second,
    cooldown: int = CAPTCHA_TTL,
    tag: str = "default",
):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # if turtlelimiter is disabled, just simply walk around it
            if not Config.ENABLE_TURTLELIMIT:
                return await func(*args, **kwargs)

            request = kwargs.get("request")

            # if there is no valid session,
            # we can limit user using deviceid + ip
            if not request.state.session.get(
                "validsession"
            ) or not request.state.session.get("uid"):
                uid = "{deviceId}:{ip}".format(
                    deviceId=request.headers.get("NDCDEVICEID", "UNDEFINED"),
                    ip=get_ip(request),
                )
                # [warn]: bypass for testing
                # return await func(*args, **kwargs)
            else:
                # we are rate limiting by user id since ip-based rate limiting
                # is easily can be bypassed using a VPN or proxy
                uid = request.state.session["uid"]
                uid = UUID(uid).hex

            # for multi rate limiting
            # hex, not base64: this value is sent as Turnstile's cdata, which
            # only accepts alphanumerics, "_" and "-" (base64 adds "=")
            inspector = Aether.encode_hex(
                dumps({"case": tag, "user": uid}, ensure_ascii=False)
            )
            turtle = await CacheProcessor.Get(inspector, prefix="turtlelimiter:")
            try:
                count = int(turtle)
            except (TypeError, ValueError):
                # either there is no counter yet, or the key holds a value written
                # by another flow (e.g. the "X"/"OK" e-mail markers). Incrementing
                # a non-numeric value would blow up, so start the window over.
                count = None

            if count is None:
                await CacheProcessor.Make(
                    inspector,
                    prefix="turtlelimiter:",
                    value=1,
                    expiring_after=period,
                )
                return await func(*args, **kwargs)

            # if user has not exceeded the limit, increment the turtle counter
            if count <= limit:
                await CacheProcessor.Update(
                    inspector, prefix="turtlelimiter:", increment=True
                )
                return await func(*args, **kwargs)

            # if user has exceeded the limit - well, solve the captcha
            # the counter has to outlive the captcha: SET (not EXPIRE), because the
            # key may have expired between GET and here, and EXPIRE on a missing key
            # is a silent no-op that would hand out a dead inspector
            await CacheProcessor.Make(
                inspector,
                prefix="turtlelimiter:",
                value=count,
                expiring_after=cooldown,
            )

            # [warn]: bypass for testing
            # return await func(*args, **kwargs)

            return Errors.VerificationRequired(
                Config.API_BASE_URL + "/api/v1/turtle/hello?inspector=" + inspector
            )

        return wrapper

    return decorator
