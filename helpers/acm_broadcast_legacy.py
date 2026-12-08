"""One-use authenticated legacy ACM broadcast authorization."""

import re
import logging
from helpers.processors.device import DeviceProcessor
from hashlib import sha256
from helpers.database.redis import get as redis
from orjson import loads
from redis.exceptions import RedisError

TTL = 900
log = logging.getLogger(__name__)


def grant_key(request, ndc):
    h = request.headers
    auth = h.get("NDCAUTH", "")
    dev = h.get("NDCDEVICEID", "").upper()
    session = request.state.session
    if (
        not session.get("validsession")
        or not auth.startswith("sid=")
        or not 8 < len(auth) <= 4096
        or not re.fullmatch(r"[0-9A-F]{82}", dev)
    ):
        return None
    # The native Amino composer has the same string-body transport as ACM.
    # Only devices accepted by the normal device validator can get a grant.
    try:
        if not DeviceProcessor.Validate(dev):
            return None
    except (ValueError, TypeError):
        return None
    # Both the device and bearer session have already been validated by RequestProcessor.
    if not session.get("uid") or h.get("AUID") != session["uid"]:
        return None
    return (
        "acm:broadcast:grant:"
        + sha256(
            (auth + "|" + dev + "|" + str(ndc) + "|" + session["uid"]).encode()
        ).hexdigest()
    )


async def grant(request, ndc):
    key = grant_key(request, ndc)
    if key is None:
        log.info("broadcast grant refused x%s: device/session not eligible", ndc)
        return False
    try:
        return bool(await redis().set(key, "1", ex=TTL))
    except RedisError:
        log.warning("broadcast grant refused x%s: authorization store unavailable", ndc)
        return False


async def consume_legacy(request, data):
    if request.method != "POST":
        return False
    m = re.fullmatch(r"/api/v1/x([1-9][0-9]{0,9})/s/push", request.scope["path"])
    if not m:
        return False
    ndc = int(m.group(1))

    def reject(reason):
        log.info("broadcast transport refused x%s: %s", ndc, reason)
        return False

    if request.headers.get("NDC-MSG-SIG") or len(data) > 8192:
        return reject("signature present or body too large")
    content_type = request.headers.get("content-type", "").strip().lower()
    if content_type not in (
        "application/json",
        "application/json; charset=utf-8",
        "text/plain; charset=utf-8",
    ):
        return reject("unsupported content type")
    key = grant_key(request, ndc)
    if key is None:
        return reject("device/session not eligible")
    try:
        body = loads(data)
        if (
            not isinstance(body, dict)
            or set(body) - {"payload", "scheduledTime"}
            or "payload" not in body
        ):
            return reject("invalid envelope")
        p = body["payload"]
        if not isinstance(p, dict) or set(p) - {"aps", "u"}:
            return reject("invalid payload")
        a = p.get("aps")
        if (
            not isinstance(a, dict)
            or set(a) != {"alert"}
            or not isinstance(a["alert"], str)
        ):
            return reject("invalid alert")
        if not await redis().getdel(key):
            return reject("missing or expired push/check grant")
        return True
    except RedisError:
        return reject("authorization store unavailable")
    except (ValueError, TypeError):
        return reject("invalid JSON")
