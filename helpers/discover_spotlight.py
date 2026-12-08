"""Discover Spotlight: public community posts, real native Headline envelopes."""

import asyncio, math, re, time
from datetime import datetime, timezone
from helpers.community_ranking import public_filter
from helpers.functions import parse_page_token, calculate_page_tokens
from objects.blogs import Blog
from objects.communities import Communities

MODES = ("spotlight", "manual_post")
TYPES = (0, 2, 3, 4, 6, 7)
CACHE = {}
LOCKS = {}


def query():
    return {
        "status": 0,
        "blogType": {"$in": list(TYPES)},
        "extensions.fansOnly": {"$ne": True},
        "catalogSourceItemId": {"$exists": False},
        "hidden": {"$ne": True},
        "needHidden": {"$ne": True},
    }


def community_query(lang):
    return public_filter(lang) | {"joinType": {"$in": [0, None]}}


def featured(b):
    return b.get("featuredType") == 2 or (
        b.get("featuredType") == 1
        and isinstance(b.get("featuredTime"), (int, float))
        and b["featuredTime"] + 1000 * (b.get("featuredDuration") or 0)
        > time.time() * 1000
    )


async def eligible(db, lang, ndc, bid, viewer=None):
    if (
        type(ndc) != int
        or ndc <= 0
        or not isinstance(bid, str)
        or not re.fullmatch(r"[a-fA-F0-9-]{36}", bid)
    ):
        return None
    c = await db.get(table="Communities").find_one(community_query(lang) | {"id": ndc})
    if not c:
        return None
    b = await db.get(f"x{ndc}", "Blogs").find_one(query() | {"id": bid})
    if not b or not b.get("authorId"):
        return None
    uid = b["authorId"]
    for table in (db.get(table="Users"), db.get(f"x{ndc}", "Users")):
        if not await table.find_one(
            {"id": uid, "status": {"$nin": [5, 9, 10]}}, {"id": 1}
        ):
            return None
    if viewer:
        member = await db.get(f"x{ndc}", "Users").find_one(
            {"id": viewer}, {"status": 1}
        )
        if member and member.get("status") in (5, 9, 10):
            return None
    return b, c


async def discover_candidates(db, lang, q="", ndc=0, auto=True):
    commq = community_query(lang)
    if ndc:
        commq["id"] = ndc
    comms = (
        await db.get(table="Communities")
        .find(commq, {"id": 1, "name": 1})
        .sort("id", 1)
        .limit(500)
        .to_list(500)
    )
    sem = asyncio.Semaphore(8)

    async def scan(c):
        filt = query()
        if auto:
            filt["$or"] = [
                {"featuredType": 2},
                {
                    "featuredType": 1,
                    "$expr": {
                        "$gt": [
                            {
                                "$add": [
                                    {"$ifNull": ["$featuredTime", 0]},
                                    {
                                        "$multiply": [
                                            {"$ifNull": ["$featuredDuration", 0]},
                                            1000,
                                        ]
                                    },
                                ]
                            },
                            int(time.time() * 1000),
                        ]
                    },
                },
            ]
        if q:
            filt["$or"] = [
                {"title": {"$regex": re.escape(q[:100]), "$options": "i"}},
                {"id": q},
            ]
        async with sem:
            rows = (
                await db.get(f"x{c['id']}", "Blogs")
                .find(
                    filt,
                    {
                        "id": 1,
                        "title": 1,
                        "createdTime": 1,
                        "featuredTime": 1,
                        "featuredDuration": 1,
                        "featuredType": 1,
                        "blogType": 1,
                        "mediaList": 1,
                        "upvote": 1,
                        "downvote": 1,
                        "authorId": 1,
                    },
                )
                .sort("createdTime", -1)
                .limit(8 if auto else 15)
                .to_list(8 if auto else 15)
            )
        return [(c, b) for b in rows]

    batches = await asyncio.gather(*(scan(c) for c in comms))
    rows = [r for batch in batches for r in batch]

    def score(row):
        c, b = row
        try:
            age = max(
                0,
                (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(b["createdTime"].replace("Z", "+00:00"))
                ).total_seconds()
                / 86400,
            )
        except (ValueError, TypeError, KeyError):
            age = 60
        votes = max(
            0, len(set(b.get("upvote") or [])) - len(set(b.get("downvote") or []))
        )
        return (
            8 * math.log1p(votes) + 10 * bool(b.get("mediaList")) + 15 / (1 + age / 7),
            b.get("createdTime", ""),
            b["id"],
        )

    rows.sort(key=score, reverse=True)
    if auto:
        # Interleave communities to keep smaller communities visible.
        groups = {}
        for c, b in rows:
            groups.setdefault(c["id"], []).append((c, b))
        rows = []
        for i in range(8):
            rows.extend(g[i] for g in groups.values() if len(g) > i)
    return rows[: 150 if auto else 60]


async def pointers(db, lang):
    lock = LOCKS.setdefault(lang, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        if lang in CACHE and CACHE[lang][0] > now:
            return CACHE[lang][1]
        rows = await discover_candidates(db, lang)
        ids = [(c["id"], b["id"]) for c, b in rows]
        CACHE[lang] = (now + 60, ids)
        return ids


def empty():
    return dict(
        postList=[],
        headlinePostList=[],
        communityInfoMapping={},
        userProfileMapping={},
        allItemCount=0,
        paging={},
    )


async def page(db, viewer, lang, s, start, size, page_token):
    start = max(0, min(1000, parse_page_token(page_token, start)))
    size = max(1, min(25, size))
    manual = s["mode"] == "manual_post"
    now = int(time.time())
    if manual:
        ids = [
            (p["ndcId"], p["blogId"])
            for p in s["pinned"]
            if p.get("startsAt", 0) <= now
            and (not p.get("endsAt") or p["endsAt"] > now)
        ]
    else:
        ids = await pointers(db, lang)
    selected = []
    for n, bid in dict.fromkeys(ids):
        found = await eligible(db, lang, n, bid, viewer)
        if found and (manual or featured(found[0])):
            selected.append((n, *found))
        if len(selected) >= start + size + 1:
            break
    posts = []
    mapping = {}
    for n, b, c in selected[start : start + size]:
        obj = await Blog.Info(b, db, ndcId=n, trigger_uid=viewer)
        if not obj or obj.get("status") != 0:
            continue
        oid = b["id"]
        typ = 2 if b["blogType"] == 2 else 1
        posts.append(
            {
                "ndcId": n,
                "refObjectId": oid,
                "refObjectType": typ,
                "refObjectSubtype": b["blogType"],
                "refObject": obj,
                "author": obj.get("author"),
                "title": obj.get("title"),
                "createdTime": obj.get("createdTime"),
                "votesCount": obj.get("votesCount", 0),
                "commentsCount": obj.get("commentsCount", 0),
            }
        )
        if str(n) not in mapping:
            mapping[str(n)] = await Communities.Info(
                c, db, viewer, discovery={"agent": None, "heads": [], "heat": 0.0}
            )
    return dict(
        postList=posts,
        headlinePostList=posts,
        communityInfoMapping=mapping,
        userProfileMapping={},
        allItemCount=len(selected),
        paging=calculate_page_tokens(start, size, posts),
    )
