"""Project liveness separately from the owner's saved visibility preference."""

import asyncio
from time import monotonic

from helpers.database.redis import get as get_redis

# Global-scope liveness ("online in any community") comes from one keyspace pass per worker
# every ONLINE_REFRESH seconds instead of a full SCAN per response; leases already live for
# tens of seconds, so this adds at most a couple of seconds of delay to the dot.
ONLINE_REFRESH = 2.0
ONLINE_STALE_OK = 30.0  # serve the last pass this long if Valkey briefly fails
_online: tuple[float, frozenset] | None = None
_online_flight: asyncio.Task | None = None


async def _scan_online(redis) -> frozenset:
    started = monotonic()
    found = set()
    async for raw in redis.scan_iter(match="x*:online:*", count=2048):
        key = raw.decode() if isinstance(raw, bytes) else raw
        found.add(key.rsplit(":", 1)[-1])
    global _online
    snapshot = frozenset(found)
    _online = (started, snapshot)
    return snapshot


def _retrieve(task: asyncio.Task):
    if not task.cancelled():
        task.exception()


async def online_anywhere(redis=None) -> frozenset:
    """uids holding an online lease in any community, at most ONLINE_REFRESH seconds old."""
    global _online_flight
    cached = _online
    if cached and monotonic() - cached[0] < ONLINE_REFRESH:
        return cached[1]
    if _online_flight is None or _online_flight.done():
        _online_flight = asyncio.ensure_future(_scan_online(redis or get_redis()))
        _online_flight.add_done_callback(_retrieve)
    try:
        return await asyncio.shield(_online_flight)
    except Exception:
        if cached and monotonic() - cached[0] < ONLINE_STALE_OK:
            return cached[1]
        raise


async def project_presence(db, payload, viewer_uid=None, ndc_id=0, *, projection=None):
    # login has no incoming SID; auid comes from the login route
    if viewer_uid is None and isinstance(payload, dict) and payload.get("sid"):
        viewer_uid = payload.get("auid")
    if projection is None:
        nodes = []

        def walk(value):
            if isinstance(value, dict):
                if isinstance(value.get("uid"), str) and "nickname" in value:
                    scope = value.get("ndcId", ndc_id)
                    if type(scope) is not int or scope < 0:
                        scope = ndc_id
                    nodes.append((value, scope))
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(payload)
        ids = list({node["uid"] for node, _ in nodes})
        if not ids:
            return
        projection = {"id": 1, "onlineStatus": 1, "status": 1}
        global_rows = {
            r["id"]: r
            async for r in db.get(table="Users").find({"id": {"$in": ids}}, projection)
        }
        scopes = {0} | {scope for _, scope in nodes}
        rows = {
            scope: {
                r["id"]: r
                async for r in db.get(f"x{scope}", "Users").find(
                    {"id": {"$in": ids}}, projection
                )
            }
            for scope in scopes
        }
    else:
        nodes = projection.nodes
        if not nodes:
            return
        global_rows = projection.global_users
        rows = {scope: projection.local(scope) for scope in projection.scopes}
    redis = get_redis()

    # compute eligibility once; only visible active profiles hit Redis
    eligible = {}
    visible_by_key = {}
    for node, scope in nodes:
        uid = node["uid"]
        local = rows[scope].get(uid, {})
        global_pref = rows[0].get(uid, {})
        visible = all(
            r.get("onlineStatus", 1) not in (2, 3) for r in (local, global_pref)
        )
        active = bool(local and global_rows.get(uid)) and all(
            r.get("status", 0) not in (5, 9, 10)
            for r in (local, global_rows.get(uid, {}))
        )
        key = (uid, scope)
        eligible[key] = visible and active
        visible_by_key[key] = visible

    online = {}

    # community-scoped profiles: one pipelined EXISTS batch per 256 keys
    scoped = [key for key, ok in eligible.items() if ok and key[1]]
    for offset in range(0, len(scoped), 256):
        batch = scoped[offset : offset + 256]
        async with redis.pipeline(transaction=False) as pipe:
            for uid, scope in batch:
                pipe.exists(f"x{scope}:online:{uid}")
            values = await pipe.execute()
        online.update({key: bool(value) for key, value in zip(batch, values)})

    # global profiles: the worker's shared liveness pass, not a keyspace scan per response
    global_pending = {uid for (uid, scope), ok in eligible.items() if ok and not scope}
    if global_pending:
        anywhere = await online_anywhere(redis)
        for uid in global_pending:
            if uid in anywhere:
                online[(uid, 0)] = True

    for node, scope in nodes:
        uid = node["uid"]
        key = (uid, scope)
        node["onlineStatus"] = 1 if eligible.get(key) and online.get(key, False) else 2
        if uid == viewer_uid:
            settings = node.setdefault("settings", {})
            if not isinstance(settings, dict):
                settings = node["settings"] = {}
            settings["onlineStatus"] = 1 if visible_by_key.get(key) else 2
        elif isinstance(node.get("settings"), dict):
            node["settings"].pop("onlineStatus", None)
