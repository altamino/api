"""Delayed, guarded purge of communities that were explicitly destroyed.

A community is dropped only when ALL of these hold:
- it is soft-deleted (`status == 9`),
- it carries a `deletedAt` timestamp that is older than the retention window,
- it carries a `deletedBy` (set only by the destroy endpoint).

A community that was merely disabled by a moderator (`status == 9` without
`deletedAt`/`deletedBy`) is never touched here.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from helpers.database.mongo import Database

log = logging.getLogger(__name__)

PURGE_AFTER_DAYS = 30
INTERVAL_SECONDS = 24 * 3600


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


async def purge_once(db, older_than_days: int = PURGE_AFTER_DAYS) -> int:
    cutoff = _iso(datetime.now(UTC) - timedelta(days=older_than_days))
    table = db.get(table="Communities")
    query = {
        "status": 9,
        "deletedAt": {"$exists": True, "$lt": cutoff},
        "deletedBy": {"$exists": True},
    }
    purged = 0
    async for row in table.find(query, {"id": 1}):
        ndc = row.get("id")
        # Never touch the global database or anything without a positive id.
        if type(ndc) is not int or ndc <= 0:
            continue
        try:
            await db.connection.drop_database(f"x{ndc}")
            # Remove the row only if it is still the same soft-deleted community.
            await table.delete_one(
                {"id": ndc, "status": 9, "deletedAt": {"$exists": True}}
            )
            purged += 1
            log.info("Purged deleted community x%s", ndc)
        except Exception:
            log.exception("Failed to purge deleted community x%s", ndc)
    return purged


async def community_purge_loop() -> None:
    while True:
        try:
            db = await Database().init()
            try:
                await purge_once(db)
            finally:
                db.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Community purge loop failed")
        await asyncio.sleep(INTERVAL_SECONDS)
