"""Native global chat recommendations from discoverable communities, backed by live leases, never private or hidden."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta

from helpers.community_ranking import public_filter
from helpers.database.mongo import Database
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
        seen = seen.replace(tzinfo=UTC) if seen.tzinfo is None else seen.astimezone(UTC)
        if seen > cutoff:
            found.add(uid)
    return found


async def _candidates(db, viewer, cutoff):
    # live rooms across all communities, not just the global x0 db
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

    # keep x0 discovery for active users without a live voice channel
    from helpers.presence_index import activity

    await _merge_activities(db, await activity(0), live)
    return live


async def _merge_activities(db, entries, live):
    # bound reads to one fresh lease/ACL snapshot, never cached across feeds
    from helpers.native_access import native_id

    activities = []
    for entry in entries:
        path = entry.get("path")
        if (
            not isinstance(path, str)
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
    # fresh auth for this feed only; reuse the bounded batch ACL reader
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
        cutoff = datetime.now(UTC) - timedelta(seconds=90)
        candidates = await _candidates(db, viewer, cutoff)
        rows, public = await _eligible_rows(db, viewer, candidates)
        threads, profile_mapping, community_mapping = [], {}, {}
        # adapter shows four cards; still honor pagination for other callers
        for ndc, room, uids, is_live in rows[start : start + size]:
            from routers.live_detail import _profiles

            profiles = await _profiles(db, ndc, viewer, set(uids[:MAX_PROFILES]))
            if not profiles:
                continue
            chat = await Chat.Info(room, connection=db, ndcId=ndc, trigger_uid=viewer)
            if not chat:
                continue
            # HangoutListAdapter shows attribution only when publishToGlobal == 1
            # set it on the card without changing the room publication setting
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
