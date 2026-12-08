"""Stories (blogType 9): post/edit, the story players' feeds and the global story lists.

Registered before the blogs/configurations routers: story requests are handled here, everything else on the
same paths is passed to the original handlers unchanged.
"""

from datetime import UTC, datetime
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request

from helpers import stories
from helpers.constraint_decorator import not_banned
from helpers.database.models import Community, ModelFabric
from helpers.database.mongo import Database
from helpers.decorators.strikecheck import strike_check
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.routers.cachable import CachableRoute
from objects import Base, Blog, Errors, MediaList

stories_router = APIRouter()
stories_router.route_class = CachableRoute


def _now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _size(size):
    return size if 0 < size < 51 else 15


def _answer(blogs, raw, start, size, t1, mapping=None):
    payload = {
        "blogList": blogs,
        "paging": calculate_page_tokens(start, size, [None] * raw),
    }
    if mapping is not None:
        payload["communityInfoMapping"] = mapping
    return Base.Answer(payload, spent_time=timestamp() - t1)


def _style(extensions):
    style = (extensions or {}).get("style") or {}
    # Only our own media hosts are kept; foreign links are dropped.
    out = {}
    if isinstance(style.get("backgroundColor"), str):
        out["backgroundColor"] = style["backgroundColor"]
    for k in ("backgroundMediaList", "coverMediaList"):
        if k in style:
            out[k] = MediaList.List(style[k]) if isinstance(style[k], list) else None
    if isinstance(style.get("coverMediaIndexList"), list):
        out["coverMediaIndexList"] = [
            i for i in style["coverMediaIndexList"] if type(i) is int
        ][:20]
    return out


# ---------------------------------------------------------------- post / edit


@stories_router.post("/g/s/blog")
@stories_router.post("/x{ndcId}/s/blog")
async def post_blog_or_story(request: Request, ndcId: int = 0):
    try:
        data = request.state.json_body
    except Exception:
        data = None
    if not isinstance(data, dict) or data.get("type") != stories.STORY:
        from routers.blogs import post_blog

        return await post_blog(request=request, ndcId=ndcId)
    return await _post_story(request=request, ndcId=ndcId, data=data)


@turtlelimiter(limit=1, period=TurtleTime.second, tag="post-blog")
@strike_check
@not_banned()
async def _post_story(request, ndcId, data):
    t1 = timestamp()
    session = request.state.session
    if not session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = session["uid"]
    try:
        scenes = stories.clean_scenes(data.get("sceneList"))
        title = data.get("title") or ""
        content = data.get("content") or ""
        if (
            not isinstance(title, str)
            or not isinstance(content, str)
            or len(title) > 300
            or len(content) > 5000
        ):
            raise ValueError("text")
    except (ValueError, TypeError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        users = db.get(f"x{ndcId}", "Users")
        me = await users.find_one({"id": uid})
        if not me:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if me.get("status", 0) in (9, 10):  # banned/disabled in this community
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if ndcId == 0:
            from objects.types.users import UserRole

            account = await db.get(table="Users").find_one({"id": uid})
            if not account or not UserRole.is_global_staff(account.get("role", 0)):
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        extensions = data.get("extensions") or {}
        if not isinstance(extensions, dict) or (
            extensions.get("style") is not None
            and not isinstance(extensions["style"], dict)
        ):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        blog = ModelFabric.Construct(
            Community.Blogs,
            id=str(uuid4()),
            authorId=uid,
            title=title,
            content=content,
            blogType=stories.STORY,
            mediaList=[],
            extensions={
                "commentAllowance": extensions.get("privilegeOfCommentOnPost", 1),
                "style": _style(extensions),
                "coverAnimation": "none",
            },
        )
        blog.update(
            sceneList=scenes,
            publishToGlobal=1
            if data.get("publishToGlobal", 1 if ndcId == 0 else 0) == 1
            else 0,
            storyDuration=data.get("duration")
            if isinstance(data.get("duration"), (int, float))
            else 0,
            credits=data.get("credits")
            if isinstance(data.get("credits"), str)
            else None,
            storyMetadata=data.get("metadata")
            if isinstance(data.get("metadata"), dict)
            else None,
        )
        await db.get(f"x{ndcId}", "Blogs").insert_one(blog)
        await stories.index(db, ndcId, blog)
        info = await Blog.Info(blog, db, ndcId=ndcId, trigger_uid=uid)
        return Base.Answer({"blog": info}, spent_time=timestamp() - t1)
    finally:
        db.close()


@stories_router.post("/g/s/blog/{blogId}")
@stories_router.post("/x{ndcId}/s/blog/{blogId}")
async def edit_blog_or_story(request: Request, blogId: str, ndcId: int = 0):
    db = await Database().init()
    try:
        doc = await db.get(f"x{ndcId}", "Blogs").find_one(
            {"id": blogId}, {"blogType": 1, "authorId": 1}
        )
    finally:
        db.close()
    if not doc or doc.get("blogType") != stories.STORY:
        from routers.blogs import edit_blog

        return await edit_blog(request=request, blogId=blogId, ndcId=ndcId)
    return await _edit_story(request=request, ndcId=ndcId, blogId=blogId)


@not_banned()
async def _edit_story(request, ndcId, blogId):
    t1 = timestamp()
    session = request.state.session
    if not session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = session["uid"]
    try:
        data = request.state.json_body
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    if not isinstance(data, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Blogs")
        blog = await table.find_one({"id": blogId})
        if not blog:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        if blog["authorId"] != uid:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        changes = {"modifiedTime": _now()}
        try:
            if "sceneList" in data:
                changes["sceneList"] = stories.clean_scenes(data["sceneList"])
            for key in ("title", "content"):
                if key in data:
                    if not isinstance(data[key], str):
                        raise ValueError(key)
                    changes[key] = data[key]
        except (ValueError, TypeError):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        if "publishToGlobal" in data:
            changes["publishToGlobal"] = 1 if data["publishToGlobal"] == 1 else 0
        if isinstance(data.get("extensions"), dict) and data["extensions"].get("style"):
            changes["extensions.style"] = _style(data["extensions"])
        await table.update_one({"id": blogId}, {"$set": changes})
        blog = await table.find_one({"id": blogId})
        await stories.index(db, ndcId, blog)
        info = await Blog.Info(blog, db, ndcId=ndcId, trigger_uid=uid)
        return Base.Answer({"blog": info}, spent_time=timestamp() - t1)
    finally:
        db.close()


@stories_router.get("/g/s/blog/{blogId}/uneditable-widgets")
@stories_router.get("/x{ndcId}/s/blog/{blogId}/uneditable-widgets")
async def uneditable_widgets(request: Request, blogId: str, ndcId: int = 0):
    """Polls/quizzes that already have answers can't be edited; none are tracked yet."""
    return Base.Answer({"uneditableWidgetList": [], "sceneList": []})


# ---------------------------------------------------------------- feeds


@stories_router.get("/x{ndcId}/s/feed/story")
async def community_story_feed(
    request: Request,
    ndcId: int,
    type: str = "community-player",
    profileUid: str | None = None,
    refererObjectId: str | None = None,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 15,
):
    """The community story player: the community's stories, or one member's (user-player), newest first."""
    t1 = timestamp()
    size = _size(size)
    start = parse_page_token(pageToken, start)
    query = {"authorId": profileUid} if type == "user-player" and profileUid else {}
    db = await Database().init()
    try:
        blogs, raw = await stories.community_page(
            db,
            ndcId,
            query,
            start,
            size,
            request.state.session.get("uid"),
            Blog,
            exclude=refererObjectId,
        )
        return _answer(blogs, raw, start, size, t1)
    finally:
        db.close()


@stories_router.get("/g/s/topic/{topicId}/feed/story")
@stories_router.get("/g/s/topic/{topicId}/feed/story/{section}")
@stories_router.get("/g/s/feed/story")
async def global_story_feed(
    request: Request,
    topicId: int = 0,
    section: str | None = None,
    type: str | None = None,
    refererObjectId: str | None = None,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 15,
    moduleId: str | None = None,
):
    """Discover: stories published to global, newest first (topics aren't separate yet: all show the same)."""
    t1 = timestamp()
    size = _size(size)
    start = parse_page_token(pageToken, start)
    viewer = request.state.session.get("uid")
    db = await Database().init()
    try:
        blogs, raw = await stories.global_page(
            db, {"global": True}, start, size, viewer, Blog, exclude=refererObjectId
        )
        mapping = await stories.community_mapping(db, blogs, viewer)
        if moduleId is not None:  # home module card list (old stub shape)
            return Base.Answer(
                {
                    "itemList": blogs,
                    "blogList": blogs,
                    "communityInfoMapping": mapping,
                    "allItemCount": len(blogs),
                    "paging": calculate_page_tokens(start, size, [None] * raw),
                },
                spent_time=timestamp() - t1,
            )
        return _answer(blogs, raw, start, size, t1, mapping)
    finally:
        db.close()


@stories_router.get("/g/s/blog")
async def global_blog_list(
    request: Request,
    type: str | None = None,
    q: str | None = None,
    uid: str | None = None,
    blogType: int | None = None,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    """Global profile story lists (blogType=9): a member's stories (type=user) or the ones they liked (user-liked)."""
    if blogType != stories.STORY:
        from routers.blogs import get_blogs

        return await get_blogs(
            request=request,
            q=q,
            uid=uid,
            ndcId=0,
            size=size,
            pageToken=pageToken,
            start=start,
            type=type,
        )
    t1 = timestamp()
    size = _size(size)
    start = parse_page_token(pageToken, start)
    viewer = request.state.session.get("uid")
    db = await Database().init()
    try:
        if type == "user-liked":
            if not viewer:
                return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
            blogs, raw = await stories.liked_page(db, viewer, start, size, viewer, Blog)
        else:
            author = (q or uid or "").strip()
            query = {"authorId": author}
            if author != viewer:
                query["global"] = True  # others see what was published to global
            blogs, raw = await stories.global_page(db, query, start, size, viewer, Blog)
        mapping = await stories.community_mapping(db, blogs, viewer)
        return _answer(blogs, raw, start, size, t1, mapping)
    finally:
        db.close()


@stories_router.get("/g/s/asset/story-template")
@stories_router.get("/x{ndcId}/s/asset/story-template")
async def story_templates(request: Request, ndcId: int = 0):
    return Base.Answer({"templateList": []})


# ---------------------------------------------------------------- scene polls / compose check


@stories_router.post("/x{ndcId}/s/scene/{sceneId}/poll/option/{optionId}/vote")
async def scene_poll_vote(request: Request, ndcId: int, sceneId: str, optionId: str):
    return await _scene_poll_vote(
        request=request, ndcId=ndcId, sceneId=sceneId, optionId=optionId
    )


@not_banned()
async def _scene_poll_vote(request, ndcId, sceneId, optionId):
    t1 = timestamp()
    uid = request.state.session["uid"]
    db = await Database().init()
    try:
        blog = await db.get(f"x{ndcId}", "Blogs").find_one(
            {"sceneList.sceneId": sceneId, "blogType": stories.STORY},
            {"id": 1, "sceneList": 1, "status": 1},
        )
        if (
            not blog
            or blog.get("status", 0) != 0
            or not stories.poll_option(blog, sceneId, optionId)
        ):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        await stories.vote_poll(db, ndcId, blog["id"], sceneId, optionId, uid)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@stories_router.get("/g/s/user-profile/{userId}/compose-eligible-check")
async def global_compose_check(
    request: Request,
    userId: str,
    objectType: str | None = None,
    objectSubtype: str | None = None,
):
    """Starting a post from the global side (the story "+" in Discover); the community is picked afterwards."""
    if objectType != "blog":
        from routers.mock import compose_eligible_check_mock

        return await compose_eligible_check_mock(
            request=request, objectType=objectType, objectSubtype=objectSubtype
        )
    t1 = timestamp()
    session = request.state.session
    if not session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if session.get("uid") != userId:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(spent_time=timestamp() - t1)
