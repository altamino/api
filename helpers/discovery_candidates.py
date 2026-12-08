"""Reuse immutable numeric ranks, never source visibility or user permissions."""

import asyncio
import math
import time
from collections import OrderedDict

_cache = OrderedDict()
_TTL = 60
_MAX_KEYS = 32
_MAX_ROWS = 10000
_FIELDS = {
    k: 1
    for k in (
        "id",
        "topic",
        "topics",
        "general",
        "trending",
        "popular",
        "emerging",
        "activityGate",
    )
}
_FIELDS["_id"] = 0


async def _load(db, table, generation, language, timeout_ms):
    rows = (
        await db.get(table=table)
        .find({"generation": generation, "lang": language}, _FIELDS)
        .max_time_ms(timeout_ms)
        .limit(_MAX_ROWS + 1)
        .to_list(_MAX_ROWS + 1)
    )
    if len(rows) > _MAX_ROWS:
        return None
    ids = set()
    for row in rows:
        identity = row.get("id")
        if type(identity) is not int or identity in ids:
            return None
        ids.add(identity)
        if type(row.get("topic")) is not str:
            return None
        if not isinstance(row.get("topics"), list) or any(
            type(x) is not str for x in row["topics"]
        ):
            return None
        for field in ("general", "trending", "popular", "emerging"):
            value = row.get(field)
            if type(value) not in (int, float) or not math.isfinite(value):
                return None
        value = row.get("activityGate", 1)
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
    return rows


async def ranks(db, table, generation, language, timeout_ms):
    key = (generation, language)
    now = time.monotonic()
    entry = _cache.get(key)
    if entry is None or entry[0] <= now:
        task = asyncio.create_task(_load(db, table, generation, language, timeout_ms))
        entry = (now + _TTL, task)
        _cache[key] = entry
        while len(_cache) > _MAX_KEYS:
            _cache.popitem(last=False)
    else:
        _cache.move_to_end(key)
    try:
        return await asyncio.shield(entry[1])
    except BaseException:
        if entry[1].done() and _cache.get(key) is entry:
            _cache.pop(key, None)
        raise


async def page(
    db,
    table,
    generation,
    language,
    mode,
    public,
    interests,
    start,
    size,
    config,
    quiet_gate,
):
    if mode not in ("general", "trending", "popular", "emerging"):
        return None
    rows = await ranks(db, table, generation, language, config.max_source_ms)
    if rows is None:
        return None
    # This query is deliberately fresh for EVERY request. No access decisions,
    # source documents, joined memberships or user-specific DTOs are cached.
    visible = {
        r["id"]
        async for r in db.get(table="Communities")
        .find(public, {"_id": 0, "id": 1})
        .max_time_ms(config.max_source_ms)
    }
    affinity_topics = set(interests)
    ranked = []
    for row in rows:
        if row["id"] not in visible:
            continue
        score = row[mode]
        if affinity_topics and mode == "general":
            score += min(
                config.max_affinity_points, len(set(row["topics"]) & affinity_topics)
            )
        ranked.append([row, score])
    if mode != "popular":
        positions = {}
        for row, score in sorted(ranked, key=lambda r: (-r[1], r[0]["id"])):
            partition = row["topic"] or str(row["id"])
            positions[row["id"]] = positions.get(partition, 0)
            positions[partition] = positions.get(partition, 0) + 1
        for entry in ranked:
            row, score = entry
            entry[1] = score - min(
                config.diversity_max_penalty,
                config.diversity_penalty * positions[row["id"]],
            )
    ranked.sort(
        key=lambda entry: (
            int(entry[0].get("activityGate", 1) <= quiet_gate),
            -entry[1],
            entry[0]["id"],
        )
    )
    ids = [entry[0]["id"] for entry in ranked[start : start + size]]
    if not ids:
        return {"items": [], "count": len(ranked)}
    # Recheck primary source visibility after selecting the page, including
    # membership/agent exclusions. A concurrent change must not expose a DTO.
    communities = {
        r["id"]: r
        async for r in db.get(table="Communities")
        .find({"$and": [public, {"id": {"$in": ids}}]})
        .max_time_ms(config.max_source_ms)
    }
    projections = {
        r["id"]: r.get("projection")
        async for r in db.get(table=table)
        .find(
            {"generation": generation, "id": {"$in": ids}}, {"id": 1, "projection": 1}
        )
        .max_time_ms(config.max_source_ms)
    }
    return {
        "count": len(ranked),
        "items": [
            {
                "community": communities[identity],
                "projection": projections.get(identity),
            }
            for identity in ids
            if identity in communities
        ],
    }
