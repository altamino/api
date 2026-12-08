"""Short recent-action activity only after a successful authenticated mutation."""

import json, logging, re
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.native_access import NativeAccess, NativeError, native_id

log = logging.getLogger(__name__)
LEASE_SECONDS = 15
PATH = re.compile(
    r"^/api/v1/x(\d+)/s/blog/([0-9a-f-]{36})/(comment(?:/[0-9a-f-]{36})?|g-comment(?:/[0-9a-f-]{36})?|vote|g-vote|poll/option/[0-9a-f-]{36}/(?:g-vote|vote))$"
)


async def record_success(request, response):
    if request.method not in ("POST", "DELETE"):
        return
    match = PATH.fullmatch(request.url.path)
    if not match:
        return
    session = getattr(request.state, "session", {})
    if not session.get("validsession") or not session.get("uid"):
        return
    if not 200 <= response.status_code < 300:
        return
    try:
        payload = json.loads(response.body)
        if payload.get("api:statuscode") != 0:
            return
        ndc, target, operation = int(match[1]), match[2], match[3]
        if ndc <= 0:
            return
        native_id(target)
        action = (
            "Polling"
            if operation.startswith("poll/")
            else "Voting"
            if operation in ("vote", "g-vote")
            else "Commenting"
        )
        if request.method == "DELETE" and action != "Voting":
            return
        redis = get_redis()
        key = f"x{ndc}:activity:{session['uid']}:api:{action}:{target}"
        data = request.state.json_body
        if request.method == "DELETE" or (
            action == "Polling"
            and isinstance(data.get("value"), int)
            and data["value"] <= 0
        ):
            await redis.delete(key)
            return
        db = await Database().init()
        try:
            access = NativeAccess()
            access.db = db
            if not await access.visible(
                session["uid"], ndc
            ) or not await access.foreground(session["uid"], ndc):
                return
            row = await db.get(f"x{ndc}", "Blogs").find_one(
                {"id": target, "status": {"$nin": [5, 9, 10]}}, {"id": 1}
            )
            if not row:
                return
            await redis.set(
                key,
                json.dumps(
                    {
                        "uid": session["uid"],
                        "path": "blog/" + target,
                        "actions": [action],
                        "visible": True,
                        "requiresForeground": True,
                    }
                ),
                ex=LEASE_SECONDS,
            )
        finally:
            db.close()
    except NativeError:
        return
    except Exception as error:
        # A completed comment/vote must never become HTTP 500 due to ancillary presence.
        log.warning("Recent live activity unavailable (%s)", type(error).__name__)
