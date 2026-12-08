"""Native Global Explore: public-only room discovery. The index stores pointers, not content."""

from datetime import datetime, timedelta, timezone

from helpers.community_ranking import public_filter
from helpers.database.mongo import Database
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.native_access import NativeAccess, NativeError
from objects import Base, Errors
from objects.chats import Chat

LIVE_TYPES = (1, 3, 4, 5)
CATALOG = {"live": "Live Chats", "published": "Published to Global"}
MAX_CANDIDATES = 300


async def sync_publication(db, ndc, tid, enabled):
    table = db.get(table="GlobalPublishedChats")
    key = f"{ndc}:{tid}"
    if enabled:
        await table.update_one(
            {"_id": key},
            {
                "$set": {
                    "ndcId": ndc,
                    "threadId": tid,
                    "updatedAt": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
    else:
        await table.delete_one({"_id": key})


def public_room(room, viewer):
    return (
        room.get("chatType") == 2
        and room.get("status", 0) not in (5, 9, 10)
        and viewer not in room.get("bannedUids", [])
        and not room.get("fansOnly", False)
    )


async def pointers(db, ndc, kind):
    if kind == "live":
        since = datetime.now(timezone.utc) - timedelta(seconds=90)
        query = {
            "channelType": {"$in": list(LIVE_TYPES)},
            "members.lastSeen": {"$gt": since},
        }
        if ndc:
            query["ndcId"] = ndc
        cur = (
            db.get(table="WsChannelState")
            .find(query, {"ndcId": 1, "threadId": 1})
            .limit(MAX_CANDIDATES)
        )
        return [(x.get("ndcId"), x.get("threadId")) async for x in cur]
    if ndc:
        cur = (
            db.get(f"x{ndc}", "Chats")
            .find(
                {"chatType": 2, "publishToGlobal": 1, "status": {"$nin": [5, 9, 10]}},
                {"id": 1},
            )
            .limit(MAX_CANDIDATES)
        )
        return [(ndc, x.get("id")) async for x in cur]
    cur = (
        db.get(table="GlobalPublishedChats")
        .find({}, {"ndcId": 1, "threadId": 1})
        .sort("updatedAt", -1)
        .limit(MAX_CANDIDATES)
    )
    result = [(x.get("ndcId"), x.get("threadId")) async for x in cur]
    cur = (
        db.get("x0", "Chats")
        .find({"chatType": 2, "publishToGlobal": 1}, {"id": 1})
        .limit(MAX_CANDIDATES)
    )
    result.extend([(0, x.get("id")) async for x in cur])
    return result


async def eligible(db, viewer, ndc, kind):
    seen = set()
    cache = {}
    rows = []
    for source, tid in await pointers(db, ndc, kind):
        if (
            not isinstance(source, int)
            or isinstance(source, bool)
            or source < 0
            or not isinstance(tid, str)
        ):
            continue
        if ndc and ndc != source:
            continue
        if (source, tid) in seen:
            continue
        seen.add((source, tid))
        if not ndc and source:
            if source not in cache:
                query = public_filter()
                query["id"] = source
                cache[source] = bool(
                    await db.get(table="Communities").find_one(query, {"id": 1})
                )
            if not cache[source]:
                continue
        room = await db.get(f"x{source}", "Chats").find_one(
            {
                "id": tid,
                "chatType": 2,
                "status": {"$nin": [5, 9, 10]},
                "bannedUids": {"$ne": viewer},
                "fansOnly": {"$ne": True},
            }
        )
        if not room or not public_room(room, viewer):
            continue
        if kind == "published" and room.get("publishToGlobal") != 1:
            continue
        if kind == "live" and room.get("channelType") not in LIVE_TYPES:
            continue
        rows.append((source, room))
    return rows


async def preview_profiles(db, access, source, room):
    """Only real, visible, active-account members; never synthesize online status."""
    from objects.user import User

    candidates = [room.get("hostId")] + list(room.get("memberList") or [])
    profiles = []
    seen = set()
    users = db.get(f"x{source}", "Users")
    for uid in candidates[:25]:
        if not isinstance(uid, str) or uid in seen:
            continue
        seen.add(uid)
        try:
            # Respect invisibility and disabled community accounts.
            if not await access.visible(uid, source):
                continue
            member = await users.find_one({"id": uid, "status": {"$nin": [5, 9, 10]}})
            if not member:
                continue
            profiles.append(User.OwnNonSensetiveProfile(member, source))
        except (NativeError, KeyError, TypeError, ValueError):
            continue
        if len(profiles) == 10:
            break
    return profiles


async def wrap(db, viewer, rows, start, size):
    from objects.communities import Communities

    access = NativeAccess()
    access.db = db
    threads, user_info, communities = [], {}, {}
    for source, room in rows[start : start + size]:
        profiles = await preview_profiles(db, access, source, room)
        if not profiles:
            continue  # Native card filters require a genuine public member preview.
        info = await Chat.Info(room, connection=db, ndcId=source, trigger_uid=viewer)
        if not info:
            continue
        threads.append(info)
        user_info[room["id"]] = {
            "userProfileCount": len(profiles),
            "userProfileList": profiles,
        }
        if source and str(source) not in communities:
            public = public_filter()
            public["id"] = source
            comm = await db.get(table="Communities").find_one(public)
            if comm:
                communities[str(source)] = await Communities.Info(
                    comm,
                    connection=db,
                    trigger_uid=viewer,
                    discovery={"agent": None, "heads": [], "heat": 0.0},
                )
    wrapper = {
        "threadList": threads,
        "userInfoInThread": user_info,
        "playlistInThreadList": {},
        "paging": calculate_page_tokens(start, size, threads),
        "threadCount": len(rows),
    }
    return wrapper, communities


def title(kind, language):
    names = {
        "pt": {"live": "Chats ao vivo", "published": "Publicados no Global"},
        "es": {"live": "Chats en vivo", "published": "Publicados en Global"},
        "fr": {"live": "Chats en direct", "published": "Publiés sur Global"},
    }
    return names.get(str(language).split("-")[0].lower(), {}).get(kind, CATALOG[kind])


async def get_categories(
    request, ndc=0, start=0, size=4, preview=20, language="en", page_token=None
):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    start = parse_page_token(page_token, start)
    if ndc < 0 or start < 0 or not 1 <= size <= 50 or not 1 <= preview <= 50:
        return Errors.InvalidRequest()
    viewer = request.state.session["uid"]
    db = await Database().init()
    try:
        access = NativeAccess()
        access.db = db
        try:
            await access.account(viewer, ndc)
        except NativeError:
            return Errors.NotEnoughRights()
        categories = []
        community_map = {}
        for kind in CATALOG:
            rows = await eligible(db, viewer, ndc, kind)
            if rows:
                wrapper, mapping = await wrap(db, viewer, rows, 0, preview)
                if not wrapper["threadList"]:
                    continue
                community_map.update(mapping)
                categories.append(
                    {
                        "threadCategory": {
                            "categoryId": kind,
                            "name": title(kind, language),
                        },
                        "threadListWrapper": wrapper,
                    }
                )
        return Base.Answer(
            {
                "categoryList": categories[start : start + size],
                "communityInfoMapping": community_map,
            }
        )
    finally:
        db.close()


async def get_category(
    request, kind, ndc=0, start=0, size=20, language="en", page_token=None
):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    if kind not in CATALOG:
        return Errors.InvalidRequest()
    start = parse_page_token(page_token, start)
    if ndc < 0 or start < 0 or not 1 <= size <= 50:
        return Errors.InvalidRequest()
    viewer = request.state.session["uid"]
    db = await Database().init()
    try:
        access = NativeAccess()
        access.db = db
        try:
            await access.account(viewer, ndc)
        except NativeError:
            return Errors.NotEnoughRights()
        rows = await eligible(db, viewer, ndc, kind)
        wrapper, mapping = await wrap(db, viewer, rows, start, size)
        return Base.Answer(
            {
                "threadCategory": {"categoryId": kind, "name": title(kind, language)},
                "threadListWrapper": wrapper,
                "communityInfoMapping": mapping,
            }
        )
    finally:
        db.close()
