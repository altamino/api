"""Cached snapshots of the live presence/activity keyspace.

Online, activity, chatting, browsing and presence keys are written by the
WebSocket service; the API only reads them. A full keyspace pass per request is
O(keys), so each category is rebuilt at most once per TTL per worker and served
stale while a background task refreshes it.

A short TTL is acceptable: the underlying leases already live for tens of
seconds, so presence is at most ``TTL`` (+ refresh time) seconds stale.
"""

import asyncio
import json
from time import monotonic

from helpers.database.redis import get as get_redis

TTL = 3.0
STALE_OK = 30.0  # keep serving the last good snapshot if Redis briefly fails

_cache: dict[str, tuple[float, object]] = {}
_locks: dict[str, asyncio.Lock] = {}
_flights: dict[str, asyncio.Task] = {}


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _ndc(prefix: str) -> int | None:
    if not prefix.startswith("x"):
        return None
    digits = prefix[1:]
    return int(digits) if digits.isdigit() else None


def _activity_entry(raw) -> dict | None:
    if not raw:
        return None
    try:
        entry = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if (
        isinstance(entry, dict)
        and entry.get("visible")
        and isinstance(entry.get("uid"), str)
        and isinstance(entry.get("path"), str)
        and isinstance(entry.get("actions"), list)
        and all(isinstance(action, str) for action in entry["actions"])
    ):
        return entry
    return None


async def _build_online():
    redis = get_redis()
    per_ndc: dict[int, set[str]] = {}
    async for raw in redis.scan_iter(match="x*:online:*", count=2048):
        key = _text(raw)
        parts = key.split(":")
        if len(parts) < 3:
            continue
        ndc = _ndc(parts[0])
        if ndc is None:
            continue
        per_ndc.setdefault(ndc, set()).add(parts[-1])
    everywhere: set[str] = set()
    for uids in per_ndc.values():
        everywhere |= uids
    return per_ndc, frozenset(everywhere)


async def _build_activity():
    redis = get_redis()
    grouped: dict[int, list[str]] = {}
    async for raw in redis.scan_iter(match="x*:activity:*", count=2048):
        key = _text(raw)
        parts = key.split(":")
        if len(parts) < 3:
            continue
        ndc = _ndc(parts[0])
        if ndc is None:
            continue
        grouped.setdefault(ndc, []).append(key)
    result: dict[int, list[dict]] = {}
    for ndc, keys in grouped.items():
        entries: list[dict] = []
        for offset in range(0, len(keys), 256):
            for raw in await redis.mget(keys[offset : offset + 256]):
                entry = _activity_entry(raw)
                if entry is not None:
                    entries.append(entry)
        result[ndc] = entries
    return result


async def _build_chatting():
    redis = get_redis()
    grouped: dict[int, list[str]] = {}
    async for raw in redis.scan_iter(match="x*:chat:*:chatting", count=2048):
        key = _text(raw)
        parts = key.split(":")
        if len(parts) < 4 or parts[-1] != "chatting":
            continue
        ndc = _ndc(parts[0])
        if ndc is None:
            continue
        grouped.setdefault(ndc, []).append(key)
    uids: dict[int, set[str]] = {}
    chats: dict[int, set[str]] = {}
    for ndc, keys in grouped.items():
        members: set[str] = set()
        chat_ids = {key.split(":")[2] for key in keys}
        for offset in range(0, len(keys), 128):
            async with redis.pipeline(transaction=False) as pipe:
                for key in keys[offset : offset + 128]:
                    pipe.smembers(key)
                for batch in await pipe.execute():
                    members.update(_text(member) for member in batch)
        uids[ndc] = members
        chats[ndc] = chat_ids
    return uids, chats


async def _build_browsing():
    redis = get_redis()
    browsing: dict[tuple[int, str], set[str]] = {}
    per_target: dict[tuple[int, str, str], set[str]] = {}
    async for raw in redis.scan_iter(match="x*:browsing:*:*:*", count=2048):
        key = _text(raw)
        parts = key.split(":")
        if len(parts) < 5:
            continue
        ndc = _ndc(parts[0])
        if ndc is None:
            continue
        uid = parts[-1]
        browsing.setdefault((ndc, parts[2]), set()).add(uid)
        per_target.setdefault((ndc, parts[2], parts[3]), set()).add(uid)
    return browsing, per_target


async def _build_presence():
    redis = get_redis()
    grouped: dict[tuple[int, str], list[str]] = {}
    async for raw in redis.scan_iter(match="x*:presence:*", count=2048):
        key = _text(raw)
        parts = key.split(":")
        if len(parts) < 3:
            continue
        ndc = _ndc(parts[0])
        if ndc is None:
            continue
        grouped.setdefault((ndc, parts[2]), []).append(key)
    flat = [key for keys in grouped.values() for key in keys]
    values: dict[str, bool] = {}
    for offset in range(0, len(flat), 256):
        batch = flat[offset : offset + 256]
        for key, value in zip(batch, await redis.mget(batch)):
            values[key] = value in ("1", b"1")
    return {
        owner: any(values.get(key) for key in keys) for owner, keys in grouped.items()
    }


def _swallow(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


async def _refresh(key: str, builder) -> None:
    try:
        value = await builder()
    except Exception:
        return
    _cache[key] = (monotonic(), value)


async def _get(key: str, builder, ttl: float = TTL):
    now = monotonic()
    cached = _cache.get(key)
    if cached is not None:
        age = now - cached[0]
        if age < ttl:
            return cached[1]
        if age < STALE_OK:
            # serve stale promptly; one background task refreshes the snapshot
            flight = _flights.get(key)
            if flight is None or flight.done():
                task = asyncio.ensure_future(_refresh(key, builder))
                task.add_done_callback(_swallow)
                _flights[key] = task
            return cached[1]
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    async with lock:
        now = monotonic()
        cached = _cache.get(key)
        if cached is not None and now - cached[0] < ttl:
            return cached[1]
        value = await builder()
        _cache[key] = (monotonic(), value)
        return value


async def global_online() -> set[str]:
    _, everywhere = await _get("online", _build_online)
    return set(everywhere)


async def community_online(ndc: int) -> set[str]:
    per_ndc, _ = await _get("online", _build_online)
    return set(per_ndc.get(ndc, ()))


async def activity(ndc: int) -> list[dict]:
    grouped = await _get("activity", _build_activity)
    return grouped.get(ndc, [])


async def chatting(ndc: int) -> set[str]:
    uids, _ = await _get("chatting", _build_chatting)
    return set(uids.get(ndc, ()))


async def chatting_chats(ndc: int) -> set[str]:
    _, chats = await _get("chatting", _build_chatting)
    return set(chats.get(ndc, ()))


async def browsing(ndc: int, kind: str) -> set[str]:
    grouped, _ = await _get("browsing", _build_browsing)
    return set(grouped.get((ndc, kind), ()))


async def browsing_target(ndc: int, kind: str, target: str) -> set[str]:
    _, per_target = await _get("browsing", _build_browsing)
    return set(per_target.get((ndc, kind, target), ()))


async def foreground(ndc: int, uid: str) -> bool:
    presence = await _get("presence", _build_presence)
    return presence.get((ndc, uid), False)
