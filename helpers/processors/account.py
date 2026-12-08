"""Short-lived cache of an account's status.

A banned account must lose its live session immediately, but a Mongo lookup on
every request is wasteful. The status is cached in Redis for a few seconds and
the cache is invalidated whenever the status changes, so a ban takes effect on
the next request without a database hit per call.
"""

from helpers.processors.cache import CacheProcessor

PREFIX = "acct_status:"
TTL = 60
BLOCKED = (9, 10)  # disabled, deleted


async def status(uid: str) -> int:
    cached = await CacheProcessor.Get(uid, PREFIX)
    if cached is not None:
        try:
            return int(cached)
        except (TypeError, ValueError):
            pass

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
    await CacheProcessor.Make(uid, str(value), PREFIX, TTL)
    return value


async def invalidate(uid: str) -> None:
    if uid:
        await CacheProcessor.Delete(uid, PREFIX)


def is_blocked(value: int) -> bool:
    return value in BLOCKED
