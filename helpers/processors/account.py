"""Account status cached briefly in Redis and in-process (invalidated on change) so bans propagate across workers."""

import time

from helpers.processors.cache import CacheProcessor

PREFIX = "acct_status:"
TTL = 60
BLOCKED = (9, 10)  # disabled, deleted

# uid -> (value, expiry on time.monotonic()). Cleared on invalidate()
LOCAL_TTL = 3.0
_LOCAL: dict = {}


async def status(uid: str) -> int:
    now = time.monotonic()
    hit = _LOCAL.get(uid)
    if hit is not None and hit[1] > now:
        return hit[0]

    cached = await CacheProcessor.Get(uid, PREFIX)
    if cached is not None:
        try:
            value = int(cached)
        except (TypeError, ValueError):
            value = None
        if value is not None:
            _remember(uid, value, now)
            return value

    from helpers.database.mongo import Database

    db = await Database().init()
    try:
        row = await db.get(table="Users").find_one({"id": uid}, {"status": 1})
    finally:
        db.close()

    try:
        value = int((row or {}).get("status", 0))
    except (TypeError, ValueError):
        value = 0
    _remember(uid, value, now)
    await CacheProcessor.Make(uid, str(value), PREFIX, TTL)
    return value


def _remember(uid: str, value: int, now: float) -> None:
    if len(_LOCAL) >= 20000:
        _LOCAL.clear()
    _LOCAL[uid] = (value, now + LOCAL_TTL)


async def invalidate(uid: str) -> None:
    if uid:
        _LOCAL.pop(uid, None)
        await CacheProcessor.Delete(uid, PREFIX)


def is_blocked(value: int) -> bool:
    return value in BLOCKED
