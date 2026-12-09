"""Redis-backed set of known communities; a write to an unknown /x{N}/ would create a Mongo database, so guard it."""

import logging

from helpers.database.redis import get as get_redis

log = logging.getLogger(__name__)

KEY = "communities:valid"
SEEDED = "communities:valid:seeded"


async def seed(db, redis=None) -> int:
    redis = redis or get_redis()
    ids = [
        row["id"]
        async for row in db.get(table="Communities").find(
            {"deletedAt": {"$exists": False}}, {"id": 1}
        )
        if type(row.get("id")) is int
    ]
    pipe = redis.pipeline()
    pipe.delete(KEY)
    if ids:
        pipe.sadd(KEY, *ids)
    pipe.set(SEEDED, "1")
    await pipe.execute()
    log.info("Community registry seeded with %s ids", len(ids))
    return len(ids)


async def _ensure_seeded(db, redis) -> None:
    if not await redis.get(SEEDED):
        await seed(db, redis)


async def is_valid(db, ndc: int, redis=None) -> bool:
    """Does community `ndc` exist? Falls back to Mongo if Redis is unavailable."""
    redis = redis or get_redis()
    try:
        await _ensure_seeded(db, redis)
        return bool(await redis.sismember(KEY, ndc))
    except Exception:
        log.exception("Community registry unavailable; checking Mongo directly")
        row = await db.get(table="Communities").find_one({"id": ndc}, {"_id": 1})
        return row is not None


async def add(ndc: int, redis=None) -> None:
    redis = redis or get_redis()
    try:
        await redis.sadd(KEY, ndc)
    except Exception:
        log.exception("Community registry add failed for x%s", ndc)


async def discard(ndc: int, redis=None) -> None:
    redis = redis or get_redis()
    try:
        await redis.srem(KEY, ndc)
    except Exception:
        log.exception("Community registry discard failed for x%s", ndc)
