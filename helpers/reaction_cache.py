"""Valkey cache for reaction summaries (shared aggregate + per-reactor keys).

One snapshot serves every viewer: it holds the ordered items with counts and, per reactor,
the keys that reactor chose; "selected" is derived for the viewer at read time. Access is
never cached: callers resolve the target (chat membership, bans, message state, blog access)
on every request before asking for a summary.

Freshness: every mutation bumps ``rx:{ndc}:{target}:v`` after its Mongo write and before the
websocket invalidation goes out. A snapshot records the version it was built from, is
written only if that version is still current (atomic check in Valkey) and is served only
while it matches, so a rebuild that raced a mutation is never served. Version keys outlive
snapshots, so an expired version cannot resurrect an older snapshot.

Bounds: snapshots expire after SNAPSHOT_TTL; targets with more than MAX_REACTORS people are
not cached; concurrent misses for the same target version share one Mongo read per worker.
"""

import asyncio
import json
import logging

from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis

log = logging.getLogger(__name__)

SNAPSHOT_TTL = 300
VERSION_TTL = 86400
MAX_REACTORS = 1000
_FIELDS = {"_id": 0, "uid": 1, "key": 1, "kind": 1, "value": 1, "icon": 1}
_PUBLISH = """
if (redis.call('GET', KEYS[1]) or '0') ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[2])
redis.call('HSET', KEYS[2], unpack(ARGV, 3))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]))
return 1
"""
_inflight: dict[tuple, asyncio.Task] = {}
_script = None


def _keys(ndcId: int, target: str) -> tuple[str, str]:
    base = f"rx:{ndcId}:{target}"
    return base + ":v", base + ":s"


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def load(db, ndcId: int, target: str) -> tuple[list, dict]:
    """Mongo rows -> ([key, kind, value, icon, count] in first-reaction order, {uid: [keys]})."""
    items: dict[str, list] = {}
    reactors: dict[str, list] = {}
    seen = set()
    async for row in (
        db.get(f"x{ndcId}", "Reactions")
        .find({"target": target}, _FIELDS)
        .sort("createdTime", 1)
    ):
        identity = (row.get("uid"), row.get("key"))
        if identity in seen:
            continue  # tolerate duplicate legacy rows without counting a person twice
        seen.add(identity)
        item = items.get(row["key"])
        if item is None:
            item = items[row["key"]] = [
                row["key"],
                row["kind"],
                row["value"],
                row.get("icon"),
                0,
            ]
        item[4] += 1
        reactors.setdefault(row["uid"], []).append(row["key"])
    return list(items.values()), reactors


def render(items: list, mine) -> list:
    selected = set(mine or ())
    return [
        {
            "key": key,
            "kind": kind,
            "value": value,
            "icon": icon,
            "count": count,
            "selected": key in selected,
        }
        for key, kind, value, icon, count in items
    ]


async def _publish(ndcId: int, target: str, version: str, items, reactors):
    global _script
    if len(reactors) > MAX_REACTORS:
        return
    vkey, skey = _keys(ndcId, target)
    args = [version, SNAPSHOT_TTL, "v", version, "s", _dump(items)]
    for uid, keys in reactors.items():
        args += ("u:" + uid, _dump(keys))
    try:
        if _script is None:
            _script = get_redis().register_script(_PUBLISH)
        await _script(keys=[vkey, skey], args=args)
    except Exception as exc:
        log.warning("Reaction cache write failed: %s", type(exc).__name__)


async def _rebuild(ndcId: int, target: str, version: str | None):
    db = await Database().init()
    try:
        items, reactors = await load(db, ndcId, target)
    finally:
        db.close()
    if version is not None:  # None: Valkey unavailable, serve without publishing
        await _publish(ndcId, target, version, items, reactors)
    return items, reactors


def _retrieve(task: asyncio.Task):
    if not task.cancelled():
        task.exception()  # waiters may all be gone; don't log "never retrieved"


async def _shared(ndcId: int, target: str, version: str | None):
    """Single flight per worker: concurrent misses for one target version share one read."""
    flight = (ndcId, target, version)
    task = _inflight.get(flight)
    if task is None:
        task = asyncio.ensure_future(_rebuild(ndcId, target, version))
        _inflight[flight] = task
        task.add_done_callback(lambda t: _inflight.pop(flight, None))
        task.add_done_callback(_retrieve)
    return await asyncio.shield(task)


async def summary(db, ndcId: int, target: str, viewer: str) -> list:
    """reactionList for an already authorized target."""
    vkey, skey = _keys(ndcId, target)
    try:
        pipe = get_redis().pipeline(transaction=False)
        pipe.get(vkey)
        pipe.hmget(skey, "v", "s", "u:" + viewer)
        version, (built, shared, mine) = await pipe.execute()
    except Exception as exc:
        log.warning("Reaction cache read failed: %s", type(exc).__name__)
        items, reactors = await _shared(ndcId, target, None)
        return render(items, reactors.get(viewer))
    version = version or "0"
    if built == version and shared is not None:
        return render(json.loads(shared), json.loads(mine) if mine else None)
    items, reactors = await _shared(ndcId, target, version)
    return render(items, reactors.get(viewer))


async def bump(ndcId: int, target: str) -> str | None:
    """Call after every committed (or attempted) write to the target's reactions."""
    vkey, skey = _keys(ndcId, target)
    failure = None
    for _ in range(2):
        try:
            pipe = get_redis().pipeline(transaction=True)
            pipe.incr(vkey)
            pipe.expire(vkey, VERSION_TTL)
            pipe.delete(skey)
            version, _, _ = await pipe.execute()
            return str(version)
        except Exception as exc:
            failure = exc
    log.warning("Reaction cache invalidation failed: %s", type(failure).__name__)
    return None


async def summary_after_write(db, ndcId: int, target: str, viewer: str, version):
    """Fresh reactionList for the writer; also republishes the snapshot for the new version."""
    items, reactors = await _shared(ndcId, target, version)
    return render(items, reactors.get(viewer))
