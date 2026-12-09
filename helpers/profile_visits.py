"""Profile visit log: latest visit per (community, owner, visitor)."""

from datetime import UTC, datetime, timedelta

from pymongo import DESCENDING

from helpers.database.redis import get as get_redis

CAPACITY = 100
RETENTION = timedelta(days=30)
_indexed = False


def iso(value):
    if not value:
        return None
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _visits(db):
    return db.get(table="ProfileVisits")


def _checks(db):
    return db.get(table="ProfileVisitChecks")


async def _ensure_indexes(db):
    global _indexed
    if _indexed:
        return
    await _visits(db).create_index(
        [("ndcId", 1), ("owner", 1), ("visitor", 1)], unique=True
    )
    await _visits(db).create_index([("owner", 1), ("visitTime", -1)])
    await _visits(db).create_index(
        "visitTime", expireAfterSeconds=int(RETENTION.total_seconds())
    )
    await _checks(db).create_index([("ndcId", 1), ("owner", 1)], unique=True)
    _indexed = True


async def record(db, ndcId: int, owner: str, visitor: str):
    """Record a profile visit; never fails the profile request."""
    if not owner or not visitor or owner == visitor:
        return
    # one upsert per visitor per minute is enough for a latest-visit log
    try:
        if not await get_redis().set(
            f"visit:{ndcId}:{owner}:{visitor}", "1", ex=60, nx=True
        ):
            return
    except Exception:
        pass  # Redis unavailable: fall through and record in Mongo
    try:
        await _ensure_indexes(db)
        await _visits(db).update_one(
            {"ndcId": ndcId, "owner": owner, "visitor": visitor},
            {"$set": {"visitTime": datetime.now(UTC)}},
            upsert=True,
        )
    except Exception as e:
        print("profile visit not recorded:", type(e).__name__)


async def _last_check(db, ndcId, owner):
    row = (
        await _checks(db).find_one({"ndcId": ndcId, "owner": owner}, {"checkedAt": 1})
        or {}
    )
    return row.get("checkedAt")


async def listing(db, ndcId: int, owner: str, start: int, size: int):
    await _ensure_indexes(db)
    query = {"ndcId": ndcId, "owner": owner}
    total = min(await _visits(db).count_documents(query), CAPACITY)
    if start >= CAPACITY:
        return [], total, await _last_check(db, ndcId, owner)
    rows = [
        r
        async for r in _visits(db)
        .find(query)
        .sort("visitTime", DESCENDING)
        .skip(start)
        .limit(min(size, CAPACITY - start))
    ]
    return rows, total, await _last_check(db, ndcId, owner)


async def mark_checked(db, ndcId: int, owner: str):
    await _ensure_indexes(db)
    await _checks(db).update_one(
        {"ndcId": ndcId, "owner": owner},
        {"$set": {"checkedAt": datetime.now(UTC)}},
        upsert=True,
    )


async def total_count(db, ndcId: int, owner: str):
    return min(
        await _visits(db).count_documents(
            {"ndcId": ndcId, "owner": owner}, limit=CAPACITY
        ),
        CAPACITY,
    )


async def counts(db, ndcId: int, owner: str):
    query = {"ndcId": ndcId, "owner": owner}
    total = min(await _visits(db).count_documents(query, limit=CAPACITY), CAPACITY)
    last = await _last_check(db, ndcId, owner)
    unread = (
        await _visits(db).count_documents(
            dict(query, visitTime={"$gt": last}), limit=CAPACITY
        )
        if last
        else total
    )
    return total, min(unread, CAPACITY)


async def unseen_by_community(db, owner: str):
    """[{ndcId, count, latest}] communities with new visits since last check."""
    checks = {
        c["ndcId"]: c.get("checkedAt") async for c in _checks(db).find({"owner": owner})
    }
    rows = {}
    async for v in (
        _visits(db).find({"owner": owner}).sort("visitTime", DESCENDING).limit(2000)
    ):
        last = checks.get(v["ndcId"])
        visit_time = (
            v["visitTime"].replace(tzinfo=UTC)
            if v["visitTime"].tzinfo is None
            else v["visitTime"]
        )
        if last is not None and visit_time <= (
            last.replace(tzinfo=UTC) if last.tzinfo is None else last
        ):
            continue
        row = rows.setdefault(
            v["ndcId"], {"ndcId": v["ndcId"], "count": 0, "latest": v["visitor"]}
        )
        row["count"] += 1
    return sorted(rows.values(), key=lambda r: -r["count"])
