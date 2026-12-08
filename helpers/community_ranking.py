"""Materialized community discovery, immutable generations and server-only refresh."""

import asyncio
import logging
import math
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from uuid import uuid4
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from helpers.database.mongo import Database
from helpers.community_ranking_config import CONFIG
from helpers.community_ranking_signals import score, search_fields

log = logging.getLogger(__name__)
RANKS = "CommunityRanking"
META = "CommunityRankingMeta"
HISTORY = "CommunityRankingHistory"


def now_utc():
    return datetime.now(timezone.utc)


def public_filter(language=None):
    query = {
        "id": {"$gt": 0},
        "aminoId": {"$ne": "g"},
        "hidden": {"$ne": True},
        "status": 0,
        "joinType": {"$in": [0, 1, None]},
        "searchable": {"$ne": False},
        "listedStatus": {"$in": [2, None]},
    }
    if language:
        query["lang"] = language
    return query


async def indexes(db):
    await db.get(table="Communities").create_index("id", name="discovery_id")
    table = db.get(table=RANKS)
    await table.create_index(
        [("generation", 1), ("id", 1)], unique=True, name="ranking_generation_id"
    )
    await table.create_index("expireAt", expireAfterSeconds=0, name="ranking_expiry")
    for mode in ("general", "trending", "popular", "emerging"):
        await table.create_index(
            [("generation", 1), ("lang", 1), (mode, -1), ("id", 1)],
            name="ranking_" + mode,
        )
    for field in (
        "nameGrams",
        "nameTokens",
        "descriptionTokens",
        "tagTokens",
        "nameNorm",
        "aminoNorm",
    ):
        await table.create_index(
            [("generation", 1), ("lang", 1), (field, 1)], name="ranking_" + field
        )
    await db.get(table=HISTORY).create_index(
        [("id", 1), ("day", 1)], unique=True, name="ranking_history_day"
    )
    await db.get(table=HISTORY).create_index(
        "expireAt", expireAfterSeconds=0, name="ranking_history_expiry"
    )


async def collect_metrics(db, row, now):
    from objects.communities import _compute_community_heat

    users = db.get("x" + str(row["id"]), "Users")
    # Keep the native heat EXACTLY as currently defined, including its sample shrinkage.
    heat = await _compute_community_heat(users)
    days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(14)]
    pipeline = [
        {"$match": {"status": {"$nin": [5, 9, 10, 11]}}},
        {
            "$project": {
                "entries": {
                    "$filter": {
                        "input": {
                            "$objectToArray": {
                                "$cond": [
                                    {"$eq": [{"$type": "$activeTime"}, "object"]},
                                    "$activeTime",
                                    {},
                                ]
                            }
                        },
                        "as": "e",
                        "cond": {"$in": ["$$e.k", days]},
                    }
                }
            }
        },
        {
            "$project": {
                "entries": {
                    "$map": {
                        "input": "$entries",
                        "as": "e",
                        "in": {
                            "day": "$$e.k",
                            "seconds": {
                                "$min": [
                                    CONFIG.participant_day_cap_seconds,
                                    {
                                        "$max": [
                                            0,
                                            {
                                                "$convert": {
                                                    "input": "$$e.v",
                                                    "to": "double",
                                                    "onError": 0,
                                                    "onNull": 0,
                                                }
                                            },
                                        ]
                                    },
                                ]
                            },
                        },
                    }
                }
            }
        },
        {
            "$project": {
                "entries": 1,
                "current": {
                    "$sum": {
                        "$map": {
                            "input": "$entries",
                            "as": "e",
                            "in": {
                                "$cond": [
                                    {"$in": ["$$e.day", days[:7]]},
                                    "$$e.seconds",
                                    0,
                                ]
                            },
                        }
                    }
                },
                "previous": {
                    "$sum": {
                        "$map": {
                            "input": "$entries",
                            "as": "e",
                            "in": {
                                "$cond": [
                                    {"$in": ["$$e.day", days[7:]]},
                                    "$$e.seconds",
                                    0,
                                ]
                            },
                        }
                    }
                },
            }
        },
        {
            "$facet": {
                "counts": [
                    {
                        "$group": {
                            "_id": None,
                            "participants7": {
                                "$sum": {"$cond": [{"$gte": ["$current", 300]}, 1, 0]}
                            },
                            "repeatParticipants14": {
                                "$sum": {
                                    "$cond": [
                                        {
                                            "$and": [
                                                {"$gte": ["$current", 300]},
                                                {"$gte": ["$previous", 300]},
                                            ]
                                        },
                                        1,
                                        0,
                                    ]
                                }
                            },
                            "total": {"$sum": "$current"},
                            "top": {"$max": "$current"},
                        }
                    }
                ],
                "daily": [
                    {"$unwind": "$entries"},
                    {
                        "$match": {
                            "entries.seconds": {
                                "$gte": CONFIG.participant_day_threshold_seconds
                            }
                        }
                    },
                    {"$group": {"_id": "$entries.day", "count": {"$sum": 1}}},
                ],
            }
        },
    ]
    result = (
        await users.aggregate(pipeline, maxTimeMS=CONFIG.max_source_ms).to_list(1)
    )[0]
    counts = (result.get("counts") or [{}])[0]
    daily = {d["_id"]: d["count"] for d in result.get("daily", [])}
    metrics = {
        "heat": heat,
        "participants7": counts.get("participants7", 0),
        "repeatParticipants14": counts.get("repeatParticipants14", 0),
        "topTimeShare": counts.get("top", 0) / max(1, counts.get("total", 0)),
        "dailyParticipants": [daily.get(d, 0) for d in days],
    }
    # Only published community blogs: never scan private chat messages or collect their text.
    cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    posts = [
        {
            "$match": {
                "status": 0,
                "createdTime": {
                    "$gte": cutoff,
                    "$lte": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                "authorId": {"$type": "string"},
            }
        },
        {
            "$project": {
                "authorId": 1,
                "day": {"$substrCP": ["$createdTime", 0, 10]},
                "fingerprint": {
                    "$toLower": {
                        "$trim": {
                            "input": {
                                "$concat": [
                                    {
                                        "$substrCP": [
                                            {"$ifNull": ["$title", ""]},
                                            0,
                                            128,
                                        ]
                                    },
                                    " ",
                                    {
                                        "$substrCP": [
                                            {"$ifNull": ["$content", ""]},
                                            0,
                                            256,
                                        ]
                                    },
                                ]
                            }
                        }
                    }
                },
            }
        },
        {
            "$group": {
                "_id": {"author": "$authorId", "day": "$day", "text": "$fingerprint"}
            }
        },
        {
            "$group": {
                "_id": {"author": "$_id.author", "day": "$_id.day"},
                "n": {"$sum": 1},
            }
        },
        {
            "$group": {
                "_id": "$_id.author",
                "posts": {"$sum": {"$min": ["$n", CONFIG.posts_per_author_day_cap]}},
            }
        },
        {
            "$lookup": {
                "from": "Users",
                "localField": "_id",
                "foreignField": "id",
                "as": "author",
            }
        },
        {"$match": {"author": {"$elemMatch": {"status": {"$nin": [5, 9, 10, 11]}}}}},
        {
            "$group": {
                "_id": None,
                "postAuthors7": {"$sum": 1},
                "cappedPosts7": {"$sum": "$posts"},
            }
        },
    ]
    result = (
        await db.get("x" + str(row["id"]), "Blogs")
        .aggregate(posts, maxTimeMS=CONFIG.max_source_ms)
        .to_list(1)
    )
    metrics.update(result[0] if result else {"postAuthors7": 0, "cappedPosts7": 0})
    metrics.pop("_id", None)
    return metrics


async def refresh(db=None):
    own = db is None
    if own:
        db = await Database().init()
    owner = uuid4().hex
    now = now_utc()
    meta = db.get(table=META)
    try:
        try:
            lease = await meta.find_one_and_update(
                {
                    "_id": "lease",
                    "$or": [{"until": {"$lt": now}}, {"until": {"$exists": False}}],
                },
                {
                    "$set": {
                        "owner": owner,
                        "until": now + timedelta(seconds=CONFIG.refresh_seconds),
                    }
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            return None
        if not lease or lease.get("owner") != owner:
            return None
        await indexes(db)
        generation = now.strftime("%Y%m%dT%H%M%S") + "-" + owner[:8]
        defaults = await db.get(table="Communities").find_one({"id": 0}) or {}
        count = 0
        async for row in (
            db.get(table="Communities").find(public_filter()).sort("id", 1)
        ):
            ndc = row["id"]
            await meta.update_one(
                {"_id": "lease", "owner": owner},
                {
                    "$set": {
                        "until": now_utc() + timedelta(seconds=CONFIG.refresh_seconds)
                    }
                },
            )
            metrics = await collect_metrics(db, row, now)
            history = await db.get(table=HISTORY).find_one(
                {
                    "id": ndc,
                    "day": {"$lte": (now - timedelta(days=7)).strftime("%Y-%m-%d")},
                },
                sort=[("day", -1)],
            )
            if history:
                history["elapsedDays"] = (
                    now.date() - datetime.strptime(history["day"], "%Y-%m-%d").date()
                ).days
            scores = score(row, metrics, history, defaults, now)
            from objects.communities import _get_community_head_list
            from objects import User

            users = db.get("x" + str(ndc), "Users")
            agent = await users.find_one({"id": row.get("agent")})
            projection = {
                "agent": User.OwnNonSensetiveProfile(agent, ndc) if agent else None,
                "heads": await _get_community_head_list(users, ndc, row.get("agent")),
                "heat": metrics["heat"],
            }
            doc = dict(
                id=ndc,
                generation=generation,
                lang=row.get("lang", "en"),
                updatedAt=now,
                expireAt=now + timedelta(seconds=CONFIG.generation_retention_seconds),
                metrics=metrics,
                projection=projection,
                **scores,
                **search_fields(row),
            )
            await db.get(table=RANKS).insert_one(doc)
            await db.get(table=HISTORY).update_one(
                {"id": ndc, "day": now.strftime("%Y-%m-%d")},
                {
                    "$setOnInsert": {
                        "membersCount": max(0, row.get("membersCount", 0)),
                        "heat": metrics["heat"],
                        "expireAt": now + timedelta(days=CONFIG.history_days),
                    }
                },
                upsert=True,
            )
            count += 1
        # Publish atomically only after the entire bounded-memory sweep succeeded.
        await meta.update_one(
            {"_id": "current"},
            {"$set": {"generation": generation, "updatedAt": now, "count": count}},
            upsert=True,
        )
        log.info(
            "community ranking generation ready: %s, %d communities", generation, count
        )
        return generation
    finally:
        await meta.delete_one({"_id": "lease", "owner": owner})
        if own:
            db.close()


async def ranking_loop():
    while True:
        try:
            if CONFIG.enabled:
                await refresh()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "community ranking refresh failed; last complete generation retained"
            )
        await asyncio.sleep(CONFIG.refresh_seconds)


@asynccontextmanager
async def lifespan(app):
    from helpers.renewals import lifespan as renewals_lifespan

    async with renewals_lifespan(app):
        task = asyncio.create_task(ranking_loop())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
