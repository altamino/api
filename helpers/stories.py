"""Stories (blogType 9): posts made of scenes (the app's story editor), shown in story players and feeds.

A story lives in its community (x{n}.Blogs, like any post). Global places (Discover, a member's stories on the
global profile, liked stories) find them through a small global index, StoryIndex = {blogId, ndcId, authorId,
createdTime, global}; every read re-checks the post itself, so deleted/hidden stories never show.

Votes and comments use the post's single pool. The app keeps community and global counters apart and also
adds them up, so community answers fill the community counters and global answers fill the global ones.
"""

import json
from uuid import uuid4

from helpers.concurrency import gather_map

STORY = 9
MAX_SCENES = 30
MAX_SCENES_BYTES = 256 * 1024


def clean_scenes(value):
    """The editor's scene list, kept as sent; every scene gets a sceneId (poll/quiz votes use it)."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_SCENES:
        raise ValueError("sceneList")
    if len(json.dumps(value, separators=(",", ":"), default=str)) > MAX_SCENES_BYTES:
        raise ValueError("sceneList")
    scenes = []
    for scene in value:
        if not isinstance(scene, dict):
            raise ValueError("sceneList")
        scene = dict(scene)
        if not isinstance(scene.get("sceneId"), str) or not scene["sceneId"]:
            scene["sceneId"] = str(uuid4())
        poll = scene.get("pollAttach")
        if poll is not None:
            scene["pollAttach"] = _clean_poll(poll)
        if scene.get("question") is not None:
            scene["question"] = _clean_question(scene["question"])
        scenes.append(scene)
    return scenes


def _clean_poll(poll):
    """Poll scene: every option gets an id; counts come from the stored votes, never from the client."""
    if (
        not isinstance(poll, dict)
        or not isinstance(poll.get("polloptList"), list)
        or not 2 <= len(poll["polloptList"]) <= 10
    ):
        raise ValueError("pollAttach")
    poll = dict(poll)
    if not isinstance(poll.get("attachId"), str) or not poll["attachId"]:
        poll["attachId"] = str(uuid4())
    options = []
    for option in poll["polloptList"]:
        if not isinstance(option, dict):
            raise ValueError("pollAttach")
        option = {
            k: v
            for k, v in option.items()
            if k
            not in (
                "votesCount",
                "votedValue",
                "globalVotesCount",
                "globalVotedValue",
                "votesSum",
            )
        }
        if not isinstance(option.get("polloptId"), str) or not option["polloptId"]:
            option["polloptId"] = str(uuid4())
        options.append(option)
    if len({o["polloptId"] for o in options}) != len(options):
        raise ValueError("pollAttach")
    poll["polloptList"] = options
    return poll


def _clean_question(question):
    """Quiz scene: the question and its options get ids (the quiz result is graded with them)."""
    if not isinstance(question, dict):
        raise ValueError("question")
    question = dict(question)
    if (
        not isinstance(question.get("quizQuestionId"), str)
        or not question["quizQuestionId"]
    ):
        question["quizQuestionId"] = str(uuid4())
    ext = question.get("extensions")
    if isinstance(ext, dict) and isinstance(ext.get("quizQuestionOptList"), list):
        opts = []
        for opt in ext["quizQuestionOptList"]:
            if not isinstance(opt, dict):
                raise ValueError("question")
            if not isinstance(opt.get("optId"), str) or not opt["optId"]:
                opt = dict(opt, optId=str(uuid4()))
            opts.append(opt)
        question["extensions"] = dict(ext, quizQuestionOptList=opts)
    return question


def quiz_questions(blog):
    """The quiz questions of a story's quiz scenes, shaped like a quiz post's quizQuestionList."""
    return [
        sc["question"]
        for sc in blog.get("sceneList") or []
        if isinstance(sc.get("question"), dict) and sc["question"].get("quizQuestionId")
    ]


def poll_option(blog, scene_id, option_id):
    """True when the story has this poll scene and option."""
    for scene in blog.get("sceneList") or []:
        if scene.get("sceneId") == scene_id and isinstance(
            scene.get("pollAttach"), dict
        ):
            return any(
                o.get("polloptId") == option_id
                for o in scene["pollAttach"].get("polloptList") or []
            )
    return False


async def vote_poll(db, ndc, blog_id, scene_id, option_id, uid):
    """One vote per member per poll scene; voting again moves it."""
    await db.get(f"x{ndc}", "ScenePollVotes").update_one(
        {"sceneId": scene_id, "uid": uid},
        {
            "$set": {
                "sceneId": scene_id,
                "uid": uid,
                "blogId": blog_id,
                "optionId": option_id,
            }
        },
        upsert=True,
    )


async def _with_poll_counts(db, ndc, scenes, viewer):
    ids = [
        sc["sceneId"]
        for sc in scenes
        if isinstance(sc.get("pollAttach"), dict) and sc.get("sceneId")
    ]
    if not ids:
        return scenes
    counts, mine = {}, {}
    async for row in db.get(f"x{ndc}", "ScenePollVotes").aggregate(
        [
            {"$match": {"sceneId": {"$in": ids}}},
            {"$group": {"_id": {"s": "$sceneId", "o": "$optionId"}, "n": {"$sum": 1}}},
        ]
    ):
        counts[(row["_id"]["s"], row["_id"]["o"])] = row["n"]
    if viewer:
        async for row in db.get(f"x{ndc}", "ScenePollVotes").find(
            {"sceneId": {"$in": ids}, "uid": viewer}
        ):
            mine[row["sceneId"]] = row["optionId"]
    out = []
    for scene in scenes:
        poll = scene.get("pollAttach")
        if isinstance(poll, dict) and scene.get("sceneId") in ids:
            sid = scene["sceneId"]
            poll = dict(
                poll,
                polloptList=[
                    dict(
                        o,
                        votesCount=counts.get((sid, o.get("polloptId")), 0),
                        votedValue=1 if mine.get(sid) == o.get("polloptId") else 0,
                        globalVotesCount=0,
                        globalVotedValue=0,
                    )
                    for o in poll.get("polloptList") or []
                ],
            )
            scene = dict(scene, pollAttach=poll)
        out.append(scene)
    return out


async def story_info(data: dict, db, ndc, viewer) -> dict:
    """Extra fields Blog.Info returns for a story (poll scenes carry their live counts and the viewer's vote)."""
    return {
        "sceneList": await _with_poll_counts(
            db, ndc, data.get("sceneList") or [], viewer
        ),
        "publishToGlobal": 1 if data.get("publishToGlobal") else 0,
        "duration": data.get("storyDuration", 0),
        "credits": data.get("credits"),
        "metadata": data.get("storyMetadata"),
        "userAddedTopicList": [],
        "globalVotesCount": 0,
        "globalCommentsCount": 0,
        "globalVotedValue": 0,
    }


def as_global(blog: dict) -> dict:
    """The same numbers, as the app reads them in global scope (Discover, global profile)."""
    blog = dict(blog)
    blog["globalVotesCount"] = blog.get("votesCount", 0)
    blog["globalCommentsCount"] = blog.get("commentsCount", 0)
    blog["globalVotedValue"] = blog.get("votedValue", 0)
    blog["votesCount"] = 0
    blog["commentsCount"] = 0
    blog["votedValue"] = 0
    return blog


async def index(db, ndc, blog):
    await db.get(table="StoryIndex").update_one(
        {"blogId": blog["id"]},
        {
            "$set": {
                "blogId": blog["id"],
                "ndcId": ndc,
                "authorId": blog["authorId"],
                "createdTime": blog["createdTime"],
                "global": bool(blog.get("publishToGlobal")),
            }
        },
        upsert=True,
    )


async def ensure_indexes(db):
    table = db.get(table="StoryIndex")
    await table.create_index("blogId", unique=True)
    await table.create_index([("global", 1), ("createdTime", -1)])
    await table.create_index([("authorId", 1), ("createdTime", -1)])


async def load(db, refs, viewer, Blog):
    """Index rows -> live story posts (status 0) as Blog.Info, in the same order."""
    refs = list(refs)
    skip = object()

    async def one(ref):
        doc = await db.get(f"x{ref['ndcId']}", "Blogs").find_one(
            {"id": ref["blogId"], "blogType": STORY}
        )
        if not doc:  # deleted post: drop its index row
            await db.get(table="StoryIndex").delete_one({"blogId": ref["blogId"]})
            return skip
        if doc.get("status", 0) != 0:
            return skip
        return await Blog.Info(doc, db, ndcId=ref["ndcId"], trigger_uid=viewer)

    return [r for r in await gather_map(one, refs) if r is not skip]


async def community_mapping(db, blogs, viewer):
    from objects.communities import Communities

    async def one(ndc):
        community = await db.get(table="Communities").find_one({"id": ndc})
        if not community:
            return None
        return str(ndc), await Communities.Info(community, db, viewer)

    results = await gather_map(one, {b.get("ndcId") for b in blogs if b.get("ndcId")})
    return dict(r for r in results if r)


async def global_page(db, query, start, size, viewer, Blog, exclude=None):
    """Global index page (newest first), skipping the story the player already shows."""
    if exclude:
        query = {**query, "blogId": {"$ne": exclude}}
    refs = [
        r
        async for r in db.get(table="StoryIndex")
        .find(query, {"_id": 0})
        .sort("createdTime", -1)
        .skip(start)
        .limit(size)
    ]
    blogs = [as_global(b) for b in await load(db, refs, viewer, Blog)]
    return blogs, len(refs)


async def community_page(db, ndc, query, start, size, viewer, Blog, exclude=None):
    query = {**query, "blogType": STORY, "status": {"$in": [0, None]}}
    if exclude:
        query["id"] = {"$ne": exclude}
    docs = [
        d
        async for d in db.get(f"x{ndc}", "Blogs")
        .find(query)
        .sort("createdTime", -1)
        .skip(start)
        .limit(size)
    ]
    return (
        await gather_map(
            lambda d: Blog.Info(d, db, ndcId=ndc, trigger_uid=viewer), docs
        ),
        len(docs),
    )


async def liked_page(db, uid, start, size, viewer, Blog):
    """Stories this member liked, newest first, across the communities that have stories."""
    ndcs = await db.get(table="StoryIndex").distinct("ndcId")
    found = []
    for ndc in ndcs:
        async for d in db.get(f"x{ndc}", "Blogs").find(
            {"blogType": STORY, "upvote": uid, "status": {"$in": [0, None]}},
            {"id": 1, "createdTime": 1},
        ):
            found.append(
                {
                    "blogId": d["id"],
                    "ndcId": ndc,
                    "createdTime": d.get("createdTime", ""),
                }
            )
    found.sort(key=lambda r: r["createdTime"], reverse=True)
    refs = found[start : start + size]
    return [as_global(b) for b in await load(db, refs, viewer, Blog)], len(refs)
