"""Native global chat recommendations across discoverable public communities.

Feeds com.narvii.chat.global.chat.RecommendChatAdapter using real live
channel leases; never show private, banned, fans-only or hidden rooms.
"""

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from helpers.community_ranking import public_filter
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.functions import calculate_page_tokens
from helpers.native_access import NativeAccess, NativeError
from objects import Base, Errors
from objects.chats import Chat
from objects.communities import Communities

ACTIVE_TYPES = (1, 3, 4, 5)
MAX_STATES = 300
MAX_PROFILES = 20


def recent_members(state, cutoff):
    """Use real channel heartbeats, not static chat member counts."""
    found = set()
    for member in state.get("members", []):
        uid, seen = member.get("uid"), member.get("lastSeen")
        if not isinstance(uid, str) or not isinstance(seen, datetime):
            continue
        seen = (
            seen.replace(tzinfo=timezone.utc)
            if seen.tzinfo is None
            else seen.astimezone(timezone.utc)
        )
        if seen > cutoff:
            found.add(uid)
    return found


async def _candidates(db, viewer, cutoff):
    # Find live rooms across ALL communities, not just the Global x0 database.
    cursor = (
        db.get(table="WsChannelState")
        .find(
            {
                "channelType": {"$in": list(ACTIVE_TYPES)},
                "members.lastSeen": {"$gt": cutoff},
            },
            {"ndcId": 1, "threadId": 1, "channelType": 1, "members": 1},
        )
        .limit(MAX_STATES)
    )
    live = {}
    async for state in cursor:
        ndc, tid, kind = (
            state.get("ndcId"),
            state.get("threadId"),
            state.get("channelType"),
        )
        if (
            not isinstance(ndc, int)
            or isinstance(ndc, bool)
            or ndc < 0
            or not isinstance(tid, str)
            or kind not in ACTIVE_TYPES
        ):
            continue
        ids = recent_members(state, cutoff)
        if not ids:
            continue
        target = live.setdefault(
            (ndc, tid), {"uids": set(), "type": kind, "live": True}
        )
        target["uids"].update(ids)

    # Retain original Global public chat discovery for users who are actively
    # chatting in x0 even when the room does not have a live voice channel.
    # Read leases in bounded mget batches instead of one Redis round trip each.
    redis = get_redis()
    keys = []
    async for key in redis.scan_iter(match="x0:activity:*", count=2048):
        keys.append(key)
        if len(keys) >= 128:
            await _merge_activities(db, redis, live, keys)
            keys = []
    if keys:
        await _merge_activities(db, redis, live, keys)
    return live


async def _merge_activities(db, redis, live, keys):
    # Bound reads to one fresh lease/ACL snapshot, never cached across feeds.
    from helpers.native_access import native_id

    activities = []
    for raw in await redis.mget(keys):
        try:
            entry = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            continue
        path = entry.get("path")
        if (
            not entry.get("visible")
            or not isinstance(path, str)
            or not path.startswith("chat-thread/")
            or not ({"Chatting", "Browsing"} & set(entry.get("actions") or []))
        ):
            continue
        tid, uid = path.split("/", 1)[1], entry.get("uid")
        if not isinstance(uid, str):
            continue
        try:
            native_id(tid)
        except NativeError:
            continue
        activities.append((tid, uid))
    if not activities:
        return
    access = NativeAccess()
    access.db = db
    visible = await access.visible_targets(list({uid for _, uid in activities}), 0)
    tids = list({tid for tid, uid in activities if uid in visible})
    if not tids:
        return
    rooms = {}
    duplicates = set()
    async for room in db.get("x0", "Chats").find(
        {"id": {"$in": tids}}, {"id": 1, "status": 1, "memberList": 1, "bannedUids": 1}
    ):
        tid = room.get("id")
        if tid in rooms:
            duplicates.add(tid)
        else:
            rooms[tid] = room
    for tid, uid in activities:
        room = rooms.get(tid)
        if (
            uid not in visible
            or tid in duplicates
            or not room
            or room.get("status", 0) in (5, 9, 10)
            or uid not in room.get("memberList", [])
            or uid in room.get("bannedUids", [])
        ):
            continue
        target = live.setdefault((0, tid), {"uids": set(), "type": 0, "live": False})
        target["uids"].add(uid)


async def _eligible_rows(db, viewer, candidates):
    public_rows = [r async for r in db.get(table="Communities").find(public_filter())]
    public = {r["id"]: r for r in public_rows}
    access = NativeAccess()
    access.db = db
    rows = []
    for (ndc, tid), item in candidates.items():
        if ndc != 0 and ndc not in public:
            continue
        room = await db.get(f"x{ndc}", "Chats").find_one(
            {
                "id": tid,
                "chatType": 2,
                "status": {"$nin": [5, 9, 10]},
                "fansOnly": {"$ne": True},
                "bannedUids": {"$ne": viewer},
            }
        )
        if not room or room.get("chatType") != 2:
            continue
        if viewer in room.get("bannedUids", []) or room.get("fansOnly"):
            continue
        if item["live"] and room.get("channelType") != item["type"]:
            continue  # Closed or changed live: don't show a stale badge.
        members = set(room.get("memberList") or [])
        banned = set(room.get("bannedUids") or [])
        valid = [
            uid for uid in sorted(item["uids"]) if uid in members and uid not in banned
        ]
        if valid:
            rows.append((ndc, room, valid, item["live"]))
    # Fresh authorization is shared only within this one feed operation. Reuse
    # the existing bounded batch ACL reader, never cached snapshots or DTOs.
    targets = defaultdict(set)
    for ndc, room, uids, is_live in rows:
        targets[ndc].update(uids)
    visible = {}
    for ndc, uids in targets.items():
        try:
            visible[ndc] = await access.visible_targets(sorted(uids), ndc)
        except NativeError:
            visible[ndc] = set()
    rows = [
        (ndc, room, [uid for uid in uids if uid in visible[ndc]], is_live)
        for ndc, room, uids, is_live in rows
    ]
    rows = [row for row in rows if row[2]]
    rows.sort(key=lambda x: (-int(x[3]), -len(x[2]), x[0], x[1]["id"]))
    return rows, public


async def global_public_chats(request, start=0, size=20):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    viewer = request.state.session["uid"]
    db = await Database().init()
    try:
        access = NativeAccess()
        access.db = db
        try:
            await access.account(viewer, 0)
        except NativeError:
            return Errors.NotEnoughRights()
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=90)
        candidates = await _candidates(db, viewer, cutoff)
        rows, public = await _eligible_rows(db, viewer, candidates)
        threads, profile_mapping, community_mapping = [], {}, {}
        # The native RecommendChatAdapter displays at most four cards.
        # Still respect pagination for all other callers of the endpoint.
        for ndc, room, uids, is_live in rows[start : start + size]:
            from routers.live_detail import _profiles

            profiles = await _profiles(db, ndc, viewer, set(uids[:MAX_PROFILES]))
            if not profiles:
                continue
            chat = await Chat.Info(room, connection=db, ndcId=ndc, trigger_uid=viewer)
            if not chat:
                continue
            # Native HangoutListAdapter only renders community attribution when
            # ChatThread.publishToGlobal == 1. Mark the recommended card as
            # Global-discoverable without changing the room publication setting.
            if ndc:
                chat["publishToGlobal"] = 1
            threads.append(chat)
            profile_mapping[room["id"]] = {
                "userProfileCount": len(uids),
                "userProfileList": profiles[:MAX_PROFILES],
            }
            if ndc and str(ndc) not in community_mapping:
                community_mapping[str(ndc)] = await Communities.Info(
                    public[ndc],
                    connection=db,
                    trigger_uid=viewer,
                    discovery={"agent": None, "heads": [], "heat": 0.0},
                )
        page = calculate_page_tokens(start, size, threads)
        return Base.Answer(
            {
                "threadList": threads,
                "recommendedThreadList": [],
                "userInfoInThread": profile_mapping,
                "playlistInThreadList": {},
                "communityInfoMapping": community_mapping,
                "paging": page,
            }
        )
    finally:
        db.close()
