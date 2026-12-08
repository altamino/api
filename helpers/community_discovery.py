"""Existing community response contract, Mongo-side matching/order/pagination."""

import base64
import hashlib
import json
import re
from datetime import timedelta

from helpers.acm_topics import CATEGORY_IDS
from helpers.community_ranking import CONFIG, META, RANKS, now_utc, public_filter
from helpers.community_ranking_signals import grams, labels, normalize, tokens
from helpers.concurrency import gather_map
from helpers.config import Config
from helpers.functions import calculate_page_tokens, parse_page_token
from objects import Communities

# Lists and search: communities with current activity first (in ranking order), then EVERY quiet one after them
# (activity gate at its floor), ordered by their own score. Nothing is dropped, so quiet segments still fill.
QUIET_GATE = 0.21


def normalize_segment(value):
    if not isinstance(value, str):
        return None
    value = value.strip().replace("_", "-").lower()
    if value in ("zh", "zh-cn", "zh-sg", "zh-hans", "zh-hans-cn"):
        return "zh-Hans"
    return next(
        (
            lang
            for lang in Config.LANG_SEGMENTS
            if lang.lower() == value or lang.lower() == value.split("-")[0]
        ),
        None,
    )


def request_content_segment(request):
    # Native ApiService sends ContentLanguageService's selected language in NDCLANG,
    # NOT the interface locale (which is sent in Accept-Language).
    if request is None:
        return None
    return normalize_segment(request.headers.get("NDCLANG")) or normalize_segment(
        request.headers.get("ndclang")
    )


async def resolve_segment(db, uid, language=None, request=None):
    header = request_content_segment(request)
    # Older native clients may append a second language to a stale module URL.
    if request is not None:
        params = request.query_params
        raw = (
            params.getlist("language")
            if hasattr(params, "getlist")
            else [params.get("language")]
        )
        values = list(dict.fromkeys(v for x in raw if (v := normalize_segment(x))))
        if len(values) > 1:
            return header if header in values else values[-1]
    candidates = [language]
    if request is not None:
        candidates.extend(
            request.query_params.get(k)
            for k in ("language", "segment", "contentPoolId", "contentLanguage", "lang")
        )
    for value in candidates:
        segment = normalize_segment(value)
        if segment:
            return segment
    # The stored choice wins over the NDCLANG header: after a restart a client
    # can send a stale interface locale, which used to reset the selection.
    if uid:
        row = await db.get(table="Users").find_one({"id": uid}, {"lang": 1}) or {}
        segment = normalize_segment(row.get("lang"))
        if segment:
            return segment
    if header:
        return header
    if request is not None:
        segment = normalize_segment(getattr(request.state, "lang", None))
        if segment:
            return segment
    return "en"


def text_expression(q):
    query = normalize(q)[: CONFIG.max_query_chars]
    qt = tokens(query)[: CONFIG.max_query_tokens]
    qg = grams(query)[: CONFIG.max_search_grams]
    name = {"$ifNull": ["$nameNorm", ""]}
    nt = {"$ifNull": ["$nameTokens", []]}
    all_words = {"$setIsSubset": [qt, nt]}
    # Text tier always precedes the independent quality score.
    dice = {
        "$max": {
            "$map": {
                "input": {"$ifNull": ["$nameTokenGrams", []]},
                "as": "g",
                "in": {
                    "$divide": [
                        {
                            "$multiply": [
                                2,
                                {"$size": {"$setIntersection": ["$$g", qg]}},
                            ]
                        },
                        {"$max": [1, {"$add": [len(qg), {"$size": "$$g"}]}]},
                    ]
                },
            }
        }
    }
    fuzzy = {
        "$cond": [
            {"$gte": [dice, CONFIG.fuzzy_min_dice]},
            {"$add": [50, {"$multiply": [25, dice]}]},
            0,
        ]
    }
    amino = {"$ifNull": ["$aminoNorm", ""]}
    branches = [
        {"case": {"$eq": [amino, query]}, "then": 120},
        {"case": {"$eq": [{"$indexOfCP": [amino, query]}, 0]}, "then": 110},
        {"case": {"$gte": [{"$indexOfCP": [amino, query]}, 0]}, "then": 105},
        {"case": {"$eq": [name, query]}, "then": 100},
        {"case": {"$eq": [{"$indexOfCP": [name, query]}, 0]}, "then": 94},
        {"case": all_words, "then": 90},
        {"case": {"$gte": [{"$indexOfCP": [name, query]}, 0]}, "then": 85},
        {"case": {"$setIsSubset": [qt, {"$ifNull": ["$tagTokens", []]}]}, "then": 72},
        {
            "case": {"$setIsSubset": [qt, {"$ifNull": ["$descriptionTokens", []]}]},
            "then": 40,
        },
    ]
    return (
        {"$switch": {"branches": branches, "default": fuzzy if len(query) >= 4 else 0}},
        query,
        qt,
        qg,
    )


def token_context(mode, q, language, uid, category_id=None):
    return hashlib.sha256(
        json.dumps(
            [mode, normalize(q), language, uid, category_id], ensure_ascii=False
        ).encode()
    ).hexdigest()[:20]


def decode_token(token, start, key):
    if token:
        try:
            if not token.startswith("r1."):
                raise ValueError("legacy token")
            raw = token[3:]
            data = json.loads(
                base64.urlsafe_b64decode(raw + "=" * ((-len(raw)) % 4)).decode()
            )
            if (
                data.get("v") == 1
                and data.get("k") == key
                and isinstance(data.get("g"), str)
                and isinstance(data.get("o"), int)
            ):
                return max(0, min(CONFIG.max_offset, data["o"])), data["g"][:80]
        except (ValueError, TypeError, AttributeError, KeyError, UnicodeError):
            pass
    return max(0, min(CONFIG.max_offset, parse_page_token(token, start))), None


def paging(generation, start, size, count, key, has_more):
    def encode(offset):
        return "r1." + base64.urlsafe_b64encode(
            json.dumps(
                dict(v=1, g=generation, o=offset, k=key), separators=(",", ":")
            ).encode()
        ).decode().rstrip("=")

    return dict(
        prevPageToken=encode(max(0, start - size)),
        nextPageToken=encode(start + size) if has_more else None,
    )


async def joined_interests(db, uid):
    if not uid:
        return [], []
    row = await db.get(table="Users").find_one({"id": uid}, {"communityList": 1}) or {}
    joined = list(
        dict.fromkeys(x for x in row.get("communityList", []) if isinstance(x, int))
    )
    interests = []
    async for community in db.get(table="Communities").find(
        {"id": {"$in": joined}}, {"tags": 1, "userAddedTopicList": 1}
    ):
        interests.extend(labels(community))
    return joined, list(dict.fromkeys(interests))[:64]


async def project(items, db, uid):
    return [
        await Communities.Info(
            item["community"], db, uid, discovery=item.get("projection")
        )
        for item in items
    ]


async def select(
    db,
    uid=None,
    mode="general",
    q="",
    language=None,
    start=0,
    size=25,
    pageToken=None,
    exclude_joined=False,
    category_id=None,
):
    language = normalize_segment(language) or await resolve_segment(db, uid)
    if category_id is not None and category_id not in CATEGORY_IDS:
        raise ValueError("Invalid community category")
    mode = (
        mode
        if mode in ("general", "trending", "popular", "emerging", "search")
        else "general"
    )
    size = size if 0 < size <= 100 else 25
    q = q[: CONFIG.max_query_chars].strip()
    key = token_context(mode, q, language, uid if exclude_joined else None, category_id)
    start, requested_generation = decode_token(pageToken, start, key)
    meta = await db.get(table=META).find_one({"_id": "current"}) or {}
    updated = meta.get("updatedAt")
    if updated and updated.tzinfo is None:
        updated = updated.replace(tzinfo=now_utc().tzinfo)
    fresh = updated and updated > now_utc() - timedelta(seconds=CONFIG.max_age_seconds)
    joined, interests = await joined_interests(db, uid) if exclude_joined else ([], [])
    public = public_filter(language)
    if category_id is not None:
        public["mainTopics"] = category_id
    if exclude_joined and uid:
        public.update(
            {
                "id": {"$gt": 0, "$nin": joined},
                "memberList": {"$ne": uid},
                "agent": {"$ne": uid},
            }
        )
    if (
        not CONFIG.enabled
        or meta.get("enabled") is False
        or not meta.get("generation")
        or (not requested_generation and not fresh)
    ):
        return await fallback(
            db, uid, q if mode == "search" else "", public, start, size
        )
    generation = requested_generation or meta["generation"]
    if mode != "search" and generation == meta.get("generation"):
        from helpers.discovery_candidates import page as ranked_page

        cached = await ranked_page(
            db,
            RANKS,
            generation,
            language,
            mode,
            public,
            interests,
            start,
            size,
            CONFIG,
            QUIET_GATE,
        )
        if cached is not None:
            items = await project(cached["items"], db, uid)
            return dict(
                communityList=items,
                allItemCount=cached["count"],
                paging=paging(
                    generation,
                    start,
                    size,
                    len(items),
                    key,
                    start + len(items) < cached["count"],
                ),
            )
    match = {"generation": generation}
    match["lang"] = language
    pipe = [{"$match": match}]
    if mode == "search" and normalize(q):
        expression, query, qt, qg = text_expression(q)
        candidate = [
            {"nameNorm": {"$regex": re.escape(query)}},
            {"aminoNorm": {"$regex": re.escape(query)}},
            {"nameTokens": {"$in": qt}},
            {"tagTokens": {"$in": qt}},
            {"descriptionTokens": {"$in": qt}},
        ]
        if qg:
            candidate.append({"nameGrams": {"$in": qg}})
        pipe += [
            {"$match": {"$or": candidate}},
            {"$set": {"_text": expression}},
            {"$match": {"_text": {"$gte": CONFIG.search_min_relevance}}},
        ]
    else:
        pipe += [{"$set": {"_text": 0}}]
    # Keep public profile projections and diagnostic metrics out of the ranking sort.
    pipe += [
        {
            "$project": {
                "id": 1,
                "_text": 1,
                "topic": 1,
                "topics": 1,
                "general": 1,
                "trending": 1,
                "popular": 1,
                "emerging": 1,
                "activityGate": 1,
            }
        }
    ]
    # Re-check current source visibility before count and pagination. No stale private cache.
    pipe += [
        {
            "$lookup": {
                "from": "Communities",
                "localField": "id",
                "foreignField": "id",
                "as": "_live",
            }
        },
        {"$match": {"_live": {"$elemMatch": public}}},
        {"$set": {"community": {"$arrayElemAt": ["$_live", 0]}}},
        {"$unset": "_live"},
    ]
    rank_field = mode if mode in ("trending", "popular", "emerging") else "general"
    affinity = (
        {
            "$min": [
                CONFIG.max_affinity_points,
                {
                    "$size": {
                        "$setIntersection": [{"$ifNull": ["$topics", []]}, interests]
                    }
                },
            ]
        }
        if interests and mode == "general"
        else 0
    )
    data = [{"$set": {"_score": {"$add": ["$" + rank_field, affinity]}}}]
    if mode not in ("search", "popular"):
        data += [
            {
                "$set": {
                    "_windowKey": {"score": {"$multiply": ["$_score", -1]}, "id": "$id"}
                }
            },
            {
                "$setWindowFields": {
                    "partitionBy": {
                        "$cond": [
                            {"$ne": ["$topic", ""]},
                            "$topic",
                            {"$toString": "$id"},
                        ]
                    },
                    "sortBy": {"_windowKey": 1},
                    "output": {"_topicPosition": {"$documentNumber": {}}},
                }
            },
            {
                "$set": {
                    "_score": {
                        "$subtract": [
                            "$_score",
                            {
                                "$min": [
                                    CONFIG.diversity_max_penalty,
                                    {
                                        "$multiply": [
                                            CONFIG.diversity_penalty,
                                            {"$subtract": ["$_topicPosition", 1]},
                                        ]
                                    },
                                ]
                            },
                        ]
                    }
                }
            },
        ]
    data += [
        {
            "$set": {
                "_quiet": {
                    "$cond": [
                        {"$lte": [{"$ifNull": ["$activityGate", 1]}, QUIET_GATE]},
                        1,
                        0,
                    ]
                }
            }
        }
    ]
    if mode != "search":
        order = {"_quiet": 1, "_score": -1, "id": 1}
    else:
        # Search: exact Amino ID / exact name always first; then active matches, then quiet matches,
        # each by how well the text matches and then by score. Every match stays in the results.
        data += [{"$set": {"_exact": {"$cond": [{"$gte": ["$_text", 100]}, 1, 0]}}}]
        order = {"_exact": -1, "_quiet": 1, "_text": -1, "_score": -1, "id": 1}
    data += [
        {"$sort": order},
        {"$skip": start},
        {"$limit": size},
        {
            "$lookup": {
                "from": RANKS,
                "localField": "_id",
                "foreignField": "_id",
                "as": "_cached",
            }
        },
        {
            "$project": {
                "community": 1,
                "projection": {"$arrayElemAt": ["$_cached.projection", 0]},
            }
        },
    ]
    pipe += [{"$facet": {"items": data, "count": [{"$count": "n"}]}}]
    result = (
        await db.get(table=RANKS)
        .aggregate(pipe, maxTimeMS=CONFIG.max_source_ms, allowDiskUse=True)
        .to_list(1)
    )[0]
    count = result["count"][0]["n"] if result["count"] else 0
    items = await project(result["items"], db, uid)
    return dict(
        communityList=items,
        allItemCount=count,
        paging=paging(
            generation, start, size, len(items), key, start + len(items) < count
        ),
    )


async def fallback(db, uid, q, query, start, size):
    # ID first also during startup, stale snapshots or feature rollback.
    table = db.get(table="Communities")
    if q:
        escaped = re.escape(q)
        query = dict(
            query,
            **{
                "$or": [
                    {"aminoId": {"$regex": escaped, "$options": "i"}},
                    {"name": {"$regex": escaped, "$options": "i"}},
                ]
            },
        )
        amino = {"$ifNull": ["$aminoId", ""]}
        relevance = {
            "$switch": {
                "branches": [
                    {
                        "case": {
                            "$regexMatch": {
                                "input": amino,
                                "regex": "^" + escaped + "$",
                                "options": "i",
                            }
                        },
                        "then": 3,
                    },
                    {
                        "case": {
                            "$regexMatch": {
                                "input": amino,
                                "regex": "^" + escaped,
                                "options": "i",
                            }
                        },
                        "then": 2,
                    },
                    {
                        "case": {
                            "$regexMatch": {
                                "input": amino,
                                "regex": escaped,
                                "options": "i",
                            }
                        },
                        "then": 1,
                    },
                ],
                "default": 0,
            }
        }
        rows = await table.aggregate(
            [
                {"$match": query},
                {"$set": {"_idPriority": relevance}},
                {"$sort": {"_idPriority": -1, "id": 1}},
                {"$skip": start},
                {"$limit": size},
            ],
            maxTimeMS=CONFIG.max_source_ms,
        ).to_list(size)
    else:
        rows = (
            await table.find(query).sort("id", 1).skip(start).limit(size).to_list(size)
        )
    count = await table.count_documents(query)
    items = await gather_map(lambda row: Communities.Info(row, db, uid), rows)
    return dict(
        communityList=items,
        allItemCount=count,
        paging=calculate_page_tokens(start, size, items),
    )
