"""Server-configured Discover, using native community and chat cards."""

import re
from uuid import UUID, uuid5
from datetime import datetime, timedelta, timezone
from helpers.config import Config
from helpers.community_discovery import (
    select,
    request_content_segment,
    resolve_segment,
    normalize_segment,
)
from helpers.community_ranking import public_filter, RANKS, META
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.chat_explore import eligible, public_room, preview_profiles
from helpers.global_chat_recommendations import _candidates, _eligible_rows
from helpers.native_access import NativeAccess, NativeError
from helpers import discover_spotlight as spotlight
from objects import Communities
from objects.chats import Chat

TABLE = "DiscoverModuleSettings"
NS = UUID("cf275bdc-2115-49e0-bda3-46a24cf919e7")
NAMES = {
    "spotlight": (
        "Destaques do AltAmino",
        "AltAmino Spotlight",
        "Destacados de AltAmino",
    ),
    "manual_post": (
        "Publicacoes da equipe",
        "Team publications",
        "Publicaciones del equipo",
    ),
    "trending": ("Bombando agora", "Trending now", "En tendencia"),
    "general": ("Para voce", "For you", "Para ti"),
    "emerging": ("Em ascensao", "Rising communities", "En ascenso"),
    "hidden": ("Joias escondidas", "Hidden gems", "Joyas ocultas"),
    "new": ("Novas comunidades", "New communities", "Nuevas comunidades"),
    "manual_community": (
        "Comunidades da semana",
        "Communities of the week",
        "Comunidades de la semana",
    ),
    "live": ("Ao vivo agora", "Live now", "En vivo ahora"),
    "published": ("Chats publicos", "Public chats", "Chats publicos"),
    "manual_chat": ("Chats em destaque", "Featured chats", "Chats destacados"),
}
COMM_MODES = ("trending", "general", "emerging", "hidden", "new", "manual_community")
CHAT_MODES = ("live", "published", "manual_chat")
LEGACY = ("banner", "picks", "recommended", "story")
DEFAULT_ORDER = (
    "banner",
    "picks",
    "live",
    "trending",
    "recommended",
    "published",
    "emerging",
    "hidden",
    "spotlight",
    "story",
    "new",
    "manual_community",
    "manual_chat",
    "manual_post",
)


def key_title(key, lang):
    names = NAMES.get(key)
    if not names:
        return key
    title = names[0 if lang == "pt" else 2 if lang == "es" else 1]
    if lang == "pt":
        title = (
            title.replace("voce", "voc\u00ea")
            .replace("ascensao", "ascens\u00e3o")
            .replace("Joias", "Joias")
            .replace("publicos", "p\u00fablicos")
            .replace("Publicacoes", "Publica\u00e7\u00f5es")
        )
    if lang == "es":
        title = title.replace("publicos", "p\u00fablicos")
    return title


def defaults(lang):
    return [
        {
            "key": k,
            "mode": ("general" if k == "recommended" else k),
            "title": key_title(k, lang) if k not in LEGACY else "",
            "enabled": k not in ("manual_community", "manual_chat", "manual_post"),
            "pinned": [],
        }
        for k in DEFAULT_ORDER
    ]


async def settings(db, lang):
    row = await db.get(table=TABLE).find_one({"_id": lang}) or {}
    modules = row.get("modules", defaults(lang))
    if row and row.get("schemaVersion", 0) < 2:
        keys = {m["key"] for m in modules}
        for m in defaults(lang):
            if m["key"] in spotlight.MODES and m["key"] not in keys:
                modules.append(m)
    return modules, row.get("revision", 0)


def module_id(key, lang):
    return str(uuid5(NS, key + ":" + lang))


def native_module(spec, lang):
    k = spec["key"]
    mode = spec["mode"]
    chat = mode in CHAT_MODES
    mid = module_id(k, lang)
    post = mode in spotlight.MODES
    return {
        "createdTime": "2026-11-27T00:00:00Z",
        "contentPoolId": lang,
        "moduleType": "CustomizedPostFeed"
        if post
        else "RecommendedChats"
        if chat
        else "RecommendedCommunities",
        "status": 0,
        "style": "HeadlinePost"
        if post
        else "GeneralChatCard"
        if chat
        else "GeneralCommunityCard",
        "uid": "08c1cd67-b007-48b1-b5c4-bf4ace1f0db1",
        "moduleName": spec["title"],
        "contentVariety": 0,
        "customizable": False,
        "moduleId": mid,
        "extensions": None,
        "userRemovable": False,
        "isVirtual": False,
        "contentObjectType": 1 if post else 12 if chat else 16,
        "dataUrl": "/topic/0/feed/"
        + ("spotlight" if post else "chat" if chat else "community")
        + "?moduleId="
        + mid,
        "displayName": spec["title"],
        "topicLocked": False,
        "visibility": 1,
    }


async def compose(db, lang, legacy):
    specs, _ = await settings(db, lang)
    old = dict(zip(LEGACY, legacy))
    result = []
    for spec in specs:
        if not spec["enabled"]:
            continue
        k = spec["key"]
        if k in old:
            m = dict(old[k])
            if spec.get("title"):
                m.update(moduleName=spec["title"], displayName=spec["title"])
            result.append(m)
        elif spec["mode"] in (*COMM_MODES, *CHAT_MODES, *spotlight.MODES):
            if spec["mode"].startswith("manual_") and not spec["pinned"]:
                continue
            result.append(native_module(spec, lang))
    return result


async def find_spec(db, request, uid, language, mid):
    lang = request_content_segment(request) or await resolve_segment(
        db, uid, language, request
    )
    specs, _ = await settings(db, lang)
    for s in specs:
        if s["key"] not in LEGACY and module_id(s["key"], lang) == mid:
            return lang, s if s["enabled"] else None
    # A stale adapter must never bring the old segment into the new segment.
    for other in Config.LANG_SEGMENTS:
        if other == lang:
            continue
        old, _ = await settings(db, other)
        if any(
            module_id(s["key"], other) == mid for s in old if s["key"] not in LEGACY
        ):
            return lang, None
    return None, None


def paging(start, size, total):
    # Native paging uses the same tokens as the rest of this API.
    return calculate_page_tokens(start, size, [None] * min(size, max(0, total - start)))


def empty(chat=False):
    return (
        dict(
            threadList=[],
            userInfoInThread={},
            playlistInThreadList={},
            communityInfoMapping={},
            allItemCount=0,
            paging={},
        )
        if chat
        else dict(communityList=[], allItemCount=0, paging={})
    )


async def community_page(db, viewer, lang, s, start, size, pageToken, category_id=None):
    mode = s["mode"]
    if mode in ("general", "trending", "emerging"):
        return await select(
            db,
            viewer,
            mode=mode,
            language=lang,
            start=start,
            size=size,
            pageToken=pageToken,
            exclude_joined=mode == "general",
            category_id=category_id,
        )
    start = max(0, min(10000, parse_page_token(pageToken, start)))
    size = max(1, min(50, size))
    q = public_filter(lang)
    if category_id is not None:
        q["mainTopics"] = category_id
    table = db.get(table="Communities")
    if mode == "manual_community":
        ids = s["pinned"]
        rows = {r["id"]: r async for r in table.find(q | {"id": {"$in": ids}})}
        ordered = [rows[i] for i in ids if i in rows]
    elif mode == "new":
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        ordered = (
            await table.find(
                q | {"createdTime": {"$gte": cutoff}, "membersCount": {"$gte": 3}}
            )
            .sort([("createdTime", -1), ("id", 1)])
            .limit(150)
            .to_list(150)
        )
        ordered = [
            r
            for r in ordered
            if r.get("icon") and r.get("name") and r.get("description")
        ]
    else:
        meta = await db.get(table=META).find_one({"_id": "current"}) or {}
        ranks = (
            await db.get(table=RANKS)
            .find(
                {
                    "generation": meta.get("generation"),
                    "lang": lang,
                    "activityGate": {"$gt": 0.30},
                }
            )
            .sort([("emerging", -1), ("id", 1)])
            .limit(150)
            .to_list(150)
        )
        ids = [r["id"] for r in ranks]
        rows = {
            r["id"]: r
            async for r in table.find(
                q | {"id": {"$in": ids}, "membersCount": {"$lte": 200}}
            )
        }
        ordered = [rows[i] for i in ids if i in rows]
    result = [
        await Communities.Info(r, db, viewer) for r in ordered[start : start + size]
    ]
    return {
        "communityList": result,
        "allItemCount": len(ordered),
        "paging": paging(start, size, len(ordered)),
    }


async def eligible_room(db, viewer, lang, ndc, tid):
    # x0 rooms have no language metadata; don't guess their language.
    if (
        not isinstance(ndc, int)
        or isinstance(ndc, bool)
        or ndc <= 0
        or not isinstance(tid, str)
    ):
        return None
    comm = await db.get(table="Communities").find_one(public_filter(lang) | {"id": ndc})
    if not comm:
        return None
    room = await db.get("x" + str(ndc), "Chats").find_one(
        {
            "id": tid,
            "chatType": 2,
            "status": {"$nin": [5, 9, 10]},
            "fansOnly": {"$ne": True},
            "bannedUids": {"$ne": viewer},
        }
    )
    if not room or not public_room(room, viewer):
        return None
    return room, comm


async def chat_page(db, viewer, lang, s, start, size, pageToken):
    start = max(0, min(10000, parse_page_token(pageToken, start)))
    size = max(1, min(30, size))
    access = NativeAccess()
    access.db = db
    try:
        await access.account(viewer, 0)
    except NativeError:
        return empty(True)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=90)
    candidates = await _candidates(db, viewer, cutoff)
    mode = s["mode"]
    # Live modules are global. Published and manually curated chats retain their language scope.
    live_lang = None if mode == "live" else lang
    comms = {
        r["id"]: r
        async for r in db.get(table="Communities").find(public_filter(live_lang))
    }
    candidates = {
        k: v
        for k, v in candidates.items()
        if k[0] in comms or (mode == "live" and k[0] == 0)
    }
    active, _ = await _eligible_rows(db, viewer, candidates)
    live = {(n, r["id"]): (r, u) for n, r, u, l in active if l}
    if mode == "live":
        pointers = list(live)
    elif mode == "manual_chat":
        pointers = [(v["ndcId"], v["threadId"]) for v in s["pinned"]]
    else:
        # Global publication index is a hint; recheck the room's actual flag.
        rows = (
            await db.get(table="GlobalPublishedChats")
            .find({"ndcId": {"$in": list(comms)}}, {"ndcId": 1, "threadId": 1})
            .sort("updatedAt", -1)
            .limit(300)
            .to_list(300)
        )
        pointers = [
            (r["ndcId"], r["threadId"])
            for r in rows
            if isinstance(r.get("threadId"), str)
        ]
        pointers.sort(key=lambda k: (k not in live, -len(live.get(k, ({}, []))[1])))
    selected = []
    for ndc, tid in dict.fromkeys(pointers):
        if mode == "live" and ndc == 0:
            # Global public room, already checked against the current live state and viewer restrictions.
            if (ndc, tid) not in live:
                continue
            room = await db.get("x0", "Chats").find_one(
                {
                    "id": tid,
                    "chatType": 2,
                    "status": {"$nin": [5, 9, 10]},
                    "fansOnly": {"$ne": True},
                    "bannedUids": {"$ne": viewer},
                }
            )
            if not room or not public_room(room, viewer):
                continue
            comm = None
        else:
            found = await eligible_room(db, viewer, live_lang, ndc, tid)
            if not found:
                continue
            room, comm = found
        if mode != "live" and room.get("publishToGlobal") != 1:
            continue
        if mode == "live" and (ndc, tid) not in live:
            continue
        selected.append((ndc, room, comm))
    threads = []
    users = {}
    mapping = {}
    for ndc, room, comm in selected[start : start + size]:
        tid = room["id"]
        if (ndc, tid) in live:
            from routers.live_detail import _profiles

            ids = live[(ndc, tid)][1]
            profiles = await _profiles(db, ndc, viewer, set(ids[:20]))
        else:
            profiles = []
        info = await Chat.Info(room, connection=db, ndcId=ndc, trigger_uid=viewer)
        if not info:
            continue
        if ndc:
            info["publishToGlobal"] = 1  # card attribution, not persistent mutation
        if (ndc, tid) not in live:
            info.get("extensions", {}).update(channelType=0)
        threads.append(info)
        users[tid] = {"userProfileCount": len(profiles), "userProfileList": profiles}
        if ndc and comm and str(ndc) not in mapping:
            mapping[str(ndc)] = await Communities.Info(
                comm,
                connection=db,
                trigger_uid=viewer,
                discovery={"agent": None, "heads": [], "heat": 0.0},
            )
    return dict(
        threadList=threads,
        userInfoInThread=users,
        playlistInThreadList={},
        communityInfoMapping=mapping,
        allItemCount=len(selected),
        paging=paging(start, size, len(selected)),
    )
