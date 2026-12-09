from datetime import UTC, datetime
from re import IGNORECASE as REGEX_IGNORECASE_FLAG
from re import escape as regex_escape
from re import match as re_match
from time import time
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request
from pymongo import DESCENDING

from helpers import coin_ledger, stories
from helpers.community_access import is_member
from helpers.community_discovery import normalize_segment, resolve_segment
from helpers.constraint_decorator import not_banned
from helpers.content_guard import first_reason, guard_answer
from helpers.database.models import Community, ModelFabric
from helpers.database.mongo import Database
from helpers.decorators.strikecheck import strike_check
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.routers.cachable import CachableRoute
from helpers.tipping_limiter import check_and_increment_tipping_limit
from objects import Base, Blog, Errors, MediaList, User
from objects.types import BlogType, UserRole
from services.store import StoreService

blog_methods = APIRouter()
blog_methods.route_class = CachableRoute

# poll options are stored as documents; cap their count
MAX_POLL_OPTIONS = 20


def _post_text_reason(data: dict) -> str | None:
    """Scan every user-authored text field, including poll/quiz."""
    values = [data.get("title"), data.get("label"), data.get("content")]

    for item in data.get("polloptList") or ():
        if isinstance(item, dict):
            values.append(item.get("title"))

    extensions = data.get("extensions")
    if isinstance(extensions, dict):
        for item in extensions.get("props") or ():
            if isinstance(item, dict):
                values.extend((item.get("title"), item.get("value")))

    for question in data.get("quizQuestionList") or ():
        if not isinstance(question, dict):
            continue
        values.append(question.get("title"))
        question_extensions = question.get("extensions")
        if not isinstance(question_extensions, dict):
            continue
        values.append(question_extensions.get("quizAnswerExplanation"))
        for option in question_extensions.get("quizQuestionOptList") or ():
            if isinstance(option, dict):
                values.append(option.get("title"))

    return first_reason(*values)


def _wrap_wiki_for_blog_feed(item):
    item_id = item.get("itemId")
    if not item_id:
        return item

    ref_object = dict(item)
    wrapper = dict(item)
    wrapper.pop("itemId", None)
    wrapper.pop("label", None)
    wrapper["blogId"] = item_id
    wrapper["type"] = 1
    wrapper["refObjectId"] = item_id
    wrapper["refObjectType"] = 2
    wrapper["refObject"] = ref_object
    author = ref_object.get("author")
    if isinstance(author, dict) and "catalogAuthorRole" in author:
        real = {k: v for k, v in author.items() if k != "catalogAuthorRole"}
        real["role"] = author["catalogAuthorRole"]
        wrapper["author"] = real
    return wrapper


@blog_methods.get("/x{ndcId}/s/feed/blog-recommended")
async def get_recommended_blogs(request: Request, ndcId: int):
    # stub
    return Base.Answer({"blogList": []})


def _featured_window_expr(current_time: int, op: str = "$gt") -> dict:
    """Expiry check that tolerates legacy non-numeric featured fields."""
    legacy = {
        "$add": [
            {
                "$convert": {
                    "input": "$featuredTime",
                    "to": "long",
                    "onError": 0,
                    "onNull": 0,
                }
            },
            {
                "$multiply": [
                    {
                        "$convert": {
                            "input": "$featuredDuration",
                            "to": "long",
                            "onError": 0,
                            "onNull": 0,
                        }
                    },
                    1000,
                ]
            },
        ]
    }
    return {op: [{"$ifNull": ["$featuredUntil", legacy]}, current_time]}


@blog_methods.post("/x{ndcId}/s/feed/featured/reorder")
@not_banned()
async def reorder_featured_blogs(request: Request, ndcId: int, body: dict):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    object_id_list = body.get("objectIdList", [])
    if not isinstance(object_id_list, list):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    object_id_list = [i for i in object_id_list if isinstance(i, str)][:500]
    base_time = body.get("timestamp", int(time() * 1000))
    if type(base_time) is not int:
        base_time = int(time() * 1000)

    db = await Database().init()
    from routers.moderation_tools import check_rights

    allowed, _ = await check_rights(db, request.state.session["uid"], ndcId)
    if not allowed:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    table = db.get(f"x{ndcId}", "Blogs")

    for index, object_id in enumerate(object_id_list):
        # freeze expiry for legacy docs so reordering can't extend the window
        await table.update_one(
            {"id": object_id},
            [
                {
                    "$set": {
                        "featuredUntil": {
                            "$ifNull": [
                                "$featuredUntil",
                                {
                                    "$add": [
                                        {
                                            "$convert": {
                                                "input": "$featuredTime",
                                                "to": "long",
                                                "onError": 0,
                                                "onNull": 0,
                                            }
                                        },
                                        {
                                            "$multiply": [
                                                {
                                                    "$convert": {
                                                        "input": "$featuredDuration",
                                                        "to": "long",
                                                        "onError": 0,
                                                        "onNull": 0,
                                                    }
                                                },
                                                1000,
                                            ]
                                        },
                                    ]
                                },
                            ]
                        },
                        "featuredTime": base_time - index,
                    }
                }
            ],
        )

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@blog_methods.get("/x{ndcId}/s/feed/featured")
async def get_featured_blogs(
    request: Request,
    ndcId: int,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):

    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    current_time = int(time() * 1000)
    query = {
        "catalogSourceItemId": {"$exists": False},
        "$or": [
            {"featuredType": 1, "$expr": _featured_window_expr(current_time)},
            {"featuredType": 2},
        ],
    }

    blogs = [
        item
        async for item in table.find(query)
        .skip(start)
        .limit(size)
        .sort([("featuredType", DESCENDING), ("featuredTime", DESCENDING)])
    ]

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )

    featuredList = [
        {
            "ndcId": str(ndcId),
            "refObject": item,
            "refObjectId": item.get("id"),
            "refObjectType": item.get("blogType", 0),
        }
        for item in blogList
    ]

    db.close()

    return Base.Answer(
        {
            "featuredList": featuredList,
            "paging": calculate_page_tokens(start, size, blogList),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.get("/x{ndcId}/s/blog-category/{categoryId}/blog-list")
@blog_methods.get("/g/s/blog-category/{categoryId}/blog-list")
async def get_blog_category_list(
    request: Request,
    categoryId: str,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    if categoryId == "featured":
        query = {
            "$or": [
                {
                    "featuredType": 1,
                    "$expr": _featured_window_expr(int(time() * 1000)),
                },
                {"featuredType": 2},
            ]
        }
        sort_field = "featuredTime"
    else:
        query = {
            "$or": [
                {"taggedBlogCategoryIdList": categoryId},
                {"categoryId": categoryId},
            ],
            "status": 0,
        }
        sort_field = "createdTime"

    blogs = [
        item
        async for item in table.find(query)
        .skip(start)
        .limit(size)
        .sort(sort_field, DESCENDING)
    ]

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )

    db.close()
    return Base.Answer(
        {
            "blogList": blogList,
            "paging": calculate_page_tokens(start, size, blogList),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.get("/x{ndcId}/s/feed/featured-more")
@blog_methods.get("/g/s/feed/featured-more")
async def get_featured_more(
    request: Request,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    current_time = int(time() * 1000)
    query = {
        "catalogSourceItemId": {"$exists": False},
        "featuredType": 1,
        "$expr": _featured_window_expr(current_time, "$lte"),
    }

    blogs = [
        item
        async for item in table.find(query)
        .skip(start)
        .limit(size)
        .sort("createdTime", DESCENDING)
    ]

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )
    blogList = [_wrap_wiki_for_blog_feed(item) for item in blogList]

    db.close()
    return Base.Answer(
        {
            "blogList": blogList,
            "featuredBlogCategory": {
                "categoryId": "featured",
                "label": "Featured",
                "content": "",
                "icon": None,
                "type": 0,
                "style": 0,
                "position": 0,
                "status": 0,
                "blogsCount": len(blogList),
                "createdTime": None,
                "modifiedTime": None,
            },
            "timestamp": str(current_time),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.get("/x{ndcId}/s/feed/blog-all")
@blog_methods.get("/g/s/feed/blog-all")
async def get_latest_blog_posts(
    request: Request,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 5,
    q: str | None = None,
):
    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    query = {"catalogSourceItemId": {"$exists": False}}
    if q:
        query["title"] = {"$regex": regex_escape(q.strip()), "$options": "i"}

    blogs = [
        item
        async for item in table.find(query)
        .skip(start)
        .limit(size)
        .sort("createdTime", DESCENDING)
    ]

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )
    blogList = [_wrap_wiki_for_blog_feed(item) for item in blogList]

    db.close()
    return Base.Answer(
        {
            "blogList": blogList,
            "paging": calculate_page_tokens(start, size, blogList),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.get("/g/s/blog")
@blog_methods.get("/x{ndcId}/s/blog")
@blog_methods.get("/x{ndcId}/s/item")
async def get_blogs(
    request: Request,
    q: str | None = None,
    uid: str | None = None,
    ndcId: int = 0,
    size: int = 25,
    pageToken: str | None = None,
    start: int = 0,
    type: str | None = None,
):
    if type in (
        "external-source",
        "external-posts-recent",
    ) and not request.url.path.endswith("/item"):
        from routers.acm_external import external_posts

        return await external_posts(request, ndcId, q, start, size, pageToken)
    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    is_wiki = request.url.path.endswith("/item")
    query = {}
    if is_wiki:
        query["blogType"] = 2
        query["status"] = 0
        if type == "catalog-all":
            query["isCurated"] = True
    else:
        query["catalogSourceItemId"] = {"$exists": False}

    if q or uid:
        raw_q = q.strip() if q else uid.strip()
        if type in ["user", "user-all"] and re_match(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
            raw_q,
            REGEX_IGNORECASE_FLAG,
        ):
            query["authorId"] = raw_q
        else:
            query["title"] = {"$regex": regex_escape(raw_q), "$options": "i"}

    if is_wiki and type == "user-all" and "authorId" in query:
        from routers.catalog import profile_item_rows

        blogs = (await profile_item_rows(db, ndcId, query["authorId"]))[
            start : start + size
        ]
    else:
        blogs = [
            item
            async for item in table.find(query)
            .skip(start)
            .limit(size)
            .sort("createdTime", DESCENDING)
        ]

    from helpers.blog_page import project_blog_page

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )
    extra = {}
    if is_wiki:
        from routers.catalog import favorites_mapping

        extra["inMyFavoritesMapping"] = await favorites_mapping(
            db, ndcId, request.state.session.get("uid"), [item["id"] for item in blogs]
        )
    if not is_wiki:
        blogList = [_wrap_wiki_for_blog_feed(item) for item in blogList]

    key_name = "itemList" if is_wiki else "blogList"

    db.close()
    return Base.Answer(
        {
            key_name: blogList,
            "paging": calculate_page_tokens(start, size, blogList),
            **extra,
        },
        spent_time=timestamp() - t1,
    )


def _announcement_cover(info: dict) -> dict:
    """Add the cover image required by the Android announcement UI."""
    info = dict(info)
    # native copy reads Feed.shareURLFullPath, without link translation
    from uuid import UUID

    blog_id = info.get("blogId")
    try:
        if isinstance(blog_id, str) and str(UUID(blog_id)) == blog_id.lower():
            url = "https://altamino.top/p/" + blog_id
            info["shareURLFullPath"] = url
            info["shareURLShortCode"] = url
    except ValueError:
        pass
    extensions = dict(info.get("extensions") or {})
    style = dict(extensions.get("style") or {})

    def image(items):
        if not isinstance(items, list):
            return None
        for item in items:
            if (
                isinstance(item, (list, tuple))
                and len(item) > 1
                and item[0] == 100
                and isinstance(item[1], str)
                and item[1].startswith(("https://", "http://"))
            ):
                return list(item)
        return None

    cover = (
        image(style.get("coverMediaList"))
        or image(info.get("mediaList"))
        or image(style.get("backgroundMediaList"))
    )
    if cover is None:
        cover = [
            100,
            "https://media.altamino.top/always-static/global-background.jpg",
            None,
        ]
    style["coverMediaList"] = [cover]
    extensions["style"] = style
    info["extensions"] = extensions
    return info


TEAM_AMINO_ID = "teamaltamino"


def announcement_query(segment, exact=False):
    query = {"blogType": 0, "status": {"$in": [0, None]}}
    if segment == "all":
        query["announcementSegment"] = {"$in": ["all", None]}
    elif exact:
        query["announcementSegment"] = segment
    else:
        query["announcementSegment"] = {"$in": [segment, "all", None]}
    return query


@blog_methods.get("/g/s/announcement")
async def announcement(
    request: Request,
    start: int = 0,
    size: int = 25,
    language: str | None = None,
    pageToken: str | None = None,
    exact: bool = False,
):
    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = max(0, parse_page_token(pageToken, start))
    db = await Database().init()
    try:
        uid = request.state.session.get("uid")
        if exact:
            row = (
                await db.get(table="Users").find_one(
                    {"id": uid}, {"role": 1, "status": 1}
                )
                if request.state.session.get("validsession") and uid
                else None
            )
            if (
                not row
                or row.get("status", 0) in (5, 9, 10)
                or not UserRole.is_global_staff(row.get("role", 0))
            ):
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            segment = "all" if language == "all" else normalize_segment(language)
            if not segment:
                return Errors.InvalidRequest()
        else:
            segment = await resolve_segment(db, uid, language, request)
        table = db.get("x0", "Blogs")
        query = announcement_query(segment, exact)
        blogs = (
            await table.find(query)
            .sort([("createdTime", DESCENDING), ("_id", DESCENDING)])
            .skip(start)
            .limit(size)
            .to_list(size)
        )
        blogList = [
            _announcement_cover(item)
            for item in await project_blog_page(db, 0, uid, blogs)
        ]
        return Base.Answer(
            {
                "blogList": blogList,
                "paging": calculate_page_tokens(start, size, blogList),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@blog_methods.get("/g/s/announcement/{blogId}")
async def get_announcement(
    request: Request,
    blogId: str,
):
    t1 = timestamp()

    db = await Database().init()
    table = db.get("x0", "Blogs")

    blog = await table.find_one(
        {"id": blogId, "blogType": 0, "status": {"$in": [0, None]}}
    )
    if blog:
        blog_info = _announcement_cover(
            await Blog.Info(
                blog, db, ndcId=0, trigger_uid=request.state.session.get("uid")
            )
        )
        db.close()

        return Base.Answer(
            {"blog": blog_info},
            spent_time=timestamp() - t1,
        )
    db.close()
    return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)


@blog_methods.get("/g/s/blog/{blogId}")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}")
@blog_methods.get("/x{ndcId}/s/item/{blogId}")
async def get_blog(
    request: Request,
    blogId: str,
    ndcId: int = 0,
):
    t1 = timestamp()

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    blog = await table.find_one({"id": blogId})
    if blog:
        if (blog.get("extensions") or {}).get("fansOnly"):
            from helpers.fan_access import can_read_fan_content

            if not await can_read_fan_content(
                db, ndcId, blog.get("authorId"), request.state.session.get("uid")
            ):
                db.close()
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if blog.get("featuredType") == 1:
            current_time = int(time() * 1000)
            expires_at = (
                blog.get("featuredTime", 0) + blog.get("featuredDuration", 0) * 1000
            )
            if expires_at <= current_time:
                blog["featuredType"] = 0

        blog_info = await Blog.Info(
            blog, db, ndcId=ndcId, trigger_uid=request.state.session.get("uid")
        )
        if ndcId == 0 and blog.get("blogType") == 0 and blog.get("status") in (0, None):
            blog_info = _announcement_cover(blog_info)
        extra = {}
        if blog["blogType"] == 2:
            from routers.catalog import favorites_mapping

            mapping = await favorites_mapping(
                db, ndcId, request.state.session.get("uid"), [blog["id"]]
            )
            extra["inMyFavorites"] = mapping.get(blog["id"], 0)
        db.close()

        answ_key = "item" if blog["blogType"] == 2 else "blog"
        return Base.Answer(
            {answ_key: blog_info, **extra},
            spent_time=timestamp() - t1,
        )

    if ndcId > 0 and not request.url.path.endswith("/item"):
        from routers.acm_external import external_detail

        external = await external_detail(db, request, ndcId, blogId)
        if external:
            db.close()
            return Base.Answer({"blog": external}, spent_time=timestamp() - t1)
    db.close()
    return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)


@blog_methods.post("/g/s/blog/{blogId}")
@blog_methods.post("/x{ndcId}/s/blog/{blogId}")
@blog_methods.post("/x{ndcId}/s/item/{blogId}")
@not_banned()
async def edit_blog(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    data = request.state.json_body

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    blog = await table.find_one({"id": blogId})
    if not blog:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if blog.get("catalogSourceItemId"):
        from helpers.community_access import staff_level

        allowed = bool(await staff_level(db, ndcId, trigger_uid))
    else:
        allowed = blog["authorId"] == trigger_uid
        if not allowed and ndcId == 0 and blog.get("blogType") == 0:
            # official announcements belong to the Team account; global staff may edit
            editor = await db.get(table="Users").find_one(
                {"id": trigger_uid}, {"role": 1, "status": 1}
            )
            allowed = bool(
                editor
                and editor.get("status", 0) not in (5, 9, 10)
                and UserRole.is_global_staff(editor.get("role", 0))
            )
    if not allowed:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    preparedQueries = {"modifiedTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if ndcId == 0 and blog.get("blogType") == 0 and "announcementSegment" in data:
        staff = await db.get(table="Users").find_one(
            {"id": trigger_uid}, {"role": 1, "status": 1}
        )
        if (
            not staff
            or staff.get("status", 0) in (5, 9, 10)
            or not UserRole.is_global_staff(staff.get("role", 0))
        ):
            db.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        value = data["announcementSegment"]
        segment = "all" if value == "all" else normalize_segment(value)
        if not segment:
            db.close()
            return Errors.InvalidRequest()
        preparedQueries["announcementSegment"] = segment

    if "title" in data:
        preparedQueries["title"] = data["title"]
    if "label" in data:
        preparedQueries["title"] = data["label"]
    if "content" in data:
        preparedQueries["content"] = data["content"]
    reason = first_reason(data.get("title"), data.get("label"), data.get("content"))
    if reason is not None:
        db.close()
        return guard_answer(reason, timestamp() - t1, request.state.lang)
    if "mediaList" in data:
        preparedQueries["mediaList"] = MediaList.List(data["mediaList"])
    if data.get("taggedBlogCategoryIdList") is not None:
        from routers.blog_categories import valid_category_ids

        category_ids = await valid_category_ids(
            db, ndcId, data["taggedBlogCategoryIdList"]
        )
        if category_ids is None:
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        preparedQueries["taggedBlogCategoryIdList"] = category_ids

    extensions = data.get("extensions", {})
    if extensions:
        current_extensions = blog.get("extensions", {})
        style = extensions.get("style", {})
        if style:
            current_style = current_extensions.get("style", {})
            # keep only our media hosts; drop foreign links
            for k in ("backgroundMediaList", "coverMediaList"):
                if k in style:
                    current_style[k] = (
                        MediaList.List(style[k]) if isinstance(style[k], list) else None
                    )
            if isinstance(style.get("backgroundColor"), str):
                current_style["backgroundColor"] = style["backgroundColor"]
            if isinstance(style.get("coverMediaIndexList"), list):
                current_style["coverMediaIndexList"] = [
                    i for i in style["coverMediaIndexList"] if type(i) is int
                ][:20]
            current_extensions["style"] = current_style

        if "privilegeOfCommentOnPost" in extensions:
            current_extensions["commentAllowance"] = extensions[
                "privilegeOfCommentOnPost"
            ]
        if "fansOnly" in extensions:
            from helpers.fan_access import club_enabled

            current_extensions["fansOnly"] = bool(
                extensions["fansOnly"] is True
                and await club_enabled(db, ndcId, trigger_uid)
            )

        if "props" in extensions:
            preparedQueries["props"] = [
                {
                    "title": item["title"],
                    "type": item["type"]
                    if item["type"]
                    in ["text", "levelStar", "date", "levelCost", "levelHeart"]
                    else "text",
                    "value": item["value"],
                }
                for item in extensions["props"]
            ]

        preparedQueries["extensions"] = current_extensions

    await table.update_one({"id": blogId}, {"$set": preparedQueries})
    updated_blog = await table.find_one({"id": blogId})
    blog_info = await Blog.Info(updated_blog, db, ndcId=ndcId, trigger_uid=trigger_uid)

    db.close()

    key = "item" if updated_blog["blogType"] == 2 else "blog"
    return Base.Answer({key: blog_info}, spent_time=timestamp() - t1)


@blog_methods.delete("/g/s/blog/{blogId}")
@blog_methods.delete("/x{ndcId}/s/blog/{blogId}")
@blog_methods.delete("/x{ndcId}/s/item/{blogId}")
@not_banned()
async def delete_blog(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    blog = await table.find_one({"id": blogId})
    if not blog:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    users = db.get(f"x{ndcId}", "Users")
    user = await users.find_one({"id": trigger_uid})
    if (
        blog.get("catalogSourceItemId")
        and blog["authorId"] == trigger_uid
        and not (user and UserRole.is_global_staff(user.get("role", 0)))
    ):
        db.close()  # staff remove catalog copies via batch-delete
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    if blog["authorId"] != trigger_uid and (
        not user or not UserRole.is_global_staff(user.get("role", 0))
    ):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    await table.delete_one({"id": blogId})

    db.close()
    return Base.Answer({}, spent_time=timestamp() - t1)


@blog_methods.post("/g/s/announcement/{blogId}/g-vote")
@blog_methods.post("/g/s/announcement/{blogId}/vote")
@blog_methods.post("/g/s/blog/{blogId}/vote")
@blog_methods.post("/g/s/item/{blogId}/vote")
@blog_methods.post("/g/s/blog/{blogId}/g-vote")
@blog_methods.post("/x{ndcId}/s/blog/{blogId}/vote")
@blog_methods.post("/x{ndcId}/s/item/{blogId}/vote")
@not_banned()
async def vote_blog(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    value = data.get("value", 4)
    if type(value) is not int or value not in (-1, 1, 2, 3, 4):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    # voting needs active membership; left/banned are read-only
    if ndcId and not await is_member(db, ndcId, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    table = db.get(f"x{ndcId}", "Blogs")

    target = await table.find_one(
        {"id": blogId, "status": {"$nin": [5, 9, 10]}}, {"id": 1}
    )
    if not target:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if value in [1, 2, 3, 4]:
        await table.update_one(
            {"id": blogId},
            {
                "$addToSet": {"upvote": trigger_uid},
                "$pull": {"downvote": trigger_uid},
            },
        )
    elif value == -1:
        await table.update_one(
            {"id": blogId},
            {
                "$addToSet": {"downvote": trigger_uid},
                "$pull": {"upvote": trigger_uid},
            },
        )

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@blog_methods.delete("/g/s/blog/{blogId}/g-vote")
@blog_methods.delete("/g/s/announcement/{blogId}/g-vote")
@blog_methods.delete("/g/s/announcement/{blogId}/vote")
@blog_methods.delete("/g/s/blog/{blogId}/vote")
@blog_methods.delete("/g/s/item/{blogId}/vote")
@blog_methods.delete("/x{ndcId}/s/blog/{blogId}/vote")
@blog_methods.delete("/x{ndcId}/s/item/{blogId}/vote")
@not_banned()
async def remove_vote_from_blog(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    await table.update_one(
        {"id": blogId}, {"$pull": {"upvote": trigger_uid, "downvote": trigger_uid}}
    )

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@blog_methods.get("/g/s/announcement/{blogId}/g-vote")
@blog_methods.get("/g/s/blog/{blogId}/g-vote")
@blog_methods.get("/g/s/blog/{blogId}/vote")
@blog_methods.get("/g/s/item/{blogId}/vote")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}/vote")
@blog_methods.get("/x{ndcId}/s/item/{blogId}/vote")
async def get_blog_voters(
    request: Request,
    blogId: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
):
    t1 = timestamp()

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if blog is None:
        db.close()
        return Base.Answer({"userProfileList": []}, spent_time=timestamp() - t1)

    votes = blog.get("upvote", []) + blog.get("downvote", [])
    votes_selected = votes[start : start + size]

    xndc_users = db.get(f"x{ndcId}", "Users")
    trigger_uid = request.state.session.get("uid")

    voters_list = [
        User.GetUserInfo(u, ndcId=ndcId, triggerUserId=trigger_uid)
        for item in votes_selected
        if (u := await xndc_users.find_one({"id": item}))
    ]

    db.close()
    return Base.Answer({"userProfileList": voters_list}, spent_time=timestamp() - t1)


@blog_methods.post("/g/s/blog")
@blog_methods.post("/x{ndcId}/s/blog")
@blog_methods.post("/x{ndcId}/s/item")
@turtlelimiter(limit=2, period=TurtleTime.second, tag="post-blog")
@strike_check
@not_banned()
async def post_blog(request: Request, ndcId: int = 0):
    t1 = timestamp()
    trigger_uid = request.state.session["uid"]

    data = request.state.json_body
    try:
        is_wiki = request.url.path.endswith("/item")
        blog_type = 2 if is_wiki else data["type"]
        title = data["label"] if is_wiki else data["title"]
        content = data["content"]
        extensions = data.get("extensions", {})
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if blog_type not in [
        BlogType.Basic,
        BlogType.Image,
        BlogType.Question,
        BlogType.Vote,
        BlogType.Wiki,
        BlogType.Quiz,
    ]:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if content is None and blog_type != BlogType.Image:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    reason = _post_text_reason(data)
    if reason is not None:
        return guard_answer(reason, timestamp() - t1, request.state.lang)

    db = await Database().init()

    if ndcId > 0:
        xndcid_users = db.get(f"x{ndcId}", "Users")
        user_in_community = await xndcid_users.find_one({"id": trigger_uid})
        if not user_in_community:
            db.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    else:
        users = db.get(table="Users")
        user = await users.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            db.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    style = extensions.get("style", {}) or {}
    useful_extensions = {
        "commentAllowance": extensions.get("privilegeOfCommentOnPost", 1),
        "style": {},
        "coverAnimation": extensions.get("coverAnimation", "none"),
    }
    if extensions.get("fansOnly") is True:
        from helpers.fan_access import club_enabled

        if await club_enabled(db, ndcId, trigger_uid):
            useful_extensions["fansOnly"] = True
    # keep only our media hosts; drop foreign links
    style_out = {}
    if isinstance(style.get("backgroundColor"), str):
        style_out["backgroundColor"] = style["backgroundColor"]
    for k in ("backgroundMediaList", "coverMediaList"):
        if k in style:
            style_out[k] = (
                MediaList.List(style[k]) if isinstance(style[k], list) else None
            )
    if isinstance(style.get("coverMediaIndexList"), list):
        style_out["coverMediaIndexList"] = [
            i for i in style["coverMediaIndexList"] if type(i) is int
        ][:20]
    useful_extensions["style"] = style_out

    blogId = str(uuid4())
    blog_data = ModelFabric.Construct(
        Community.Blogs,
        id=blogId,
        authorId=trigger_uid,
        title=title,
        content=content,
        blogType=blog_type,
        mediaList=MediaList.List(data.get("mediaList") or []),
        extensions=useful_extensions,
    )
    if ndcId == 0 and blog_type == 0:
        value = data.get("announcementSegment", "all")
        segment = "all" if value == "all" else normalize_segment(value)
        if not segment:
            db.close()
            return Errors.InvalidRequest()
        blog_data["announcementSegment"] = segment
        team = await db.get(table="Users").find_one(
            {"aminoId": TEAM_AMINO_ID, "status": {"$in": [0, None]}}, {"id": 1}
        )
        if team:  # announcements come from the Team account
            blog_data["authorId"] = team["id"]
            blog_data["postedBy"] = trigger_uid
    if "durationInDays" in data:
        duration = data["durationInDays"]
        if type(duration) is not int or not 1 <= duration <= 365:
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        blog_data["pollDuration"] = duration
        blog_data["pollTimestamp"] = int(timestamp() * 1000)
    if "polloptList" in data:
        blog_data["pollOptions"] = [
            {
                "polloptId": str(uuid4()),
                "type": 0,
                "status": 0,
                "title": item["title"],
                "mediaList": MediaList.List(item.get("mediaList", [])),
                "voted": [],
            }
            for item in data["polloptList"]
        ]
    if "props" in extensions:
        blog_data["props"] = [
            {
                "title": item["title"],
                "type": item["type"]
                if item["type"]
                in ["text", "levelStar", "date", "levelCost", "levelHeart"]
                else "text",
                "value": item["value"],
            }
            for item in extensions["props"]
        ]

    if blog_type == BlogType.Quiz and "quizQuestionList" in data:
        quiz_questions = []
        for q in data["quizQuestionList"]:
            q_id = str(uuid4())
            opt_list = []
            for opt in q.get("extensions", {}).get("quizQuestionOptList", []):
                opt_list.append(
                    {
                        "optId": str(uuid4()),
                        "title": opt["title"],
                        "mediaList": MediaList.List(opt.get("mediaList", [])),
                        "isCorrect": bool(opt.get("isCorrect", False)),
                    }
                )
            quiz_questions.append(
                {
                    "quizQuestionId": q_id,
                    "title": q.get("title", ""),
                    "mediaList": MediaList.List(q.get("mediaList", [])),
                    "parentId": blogId,
                    "parentType": 1,
                    "extensions": {
                        "quizAnswerExplanation": q.get("extensions", {}).get(
                            "quizAnswerExplanation", ""
                        ),
                        "quizQuestionOptList": opt_list,
                    },
                }
            )
        blog_data["quizQuestionList"] = quiz_questions
        blog_data["extensions"]["quizTotalQuestionCount"] = len(quiz_questions)
        blog_data["quizPlayedTimes"] = 0
        blog_data["quizResults"] = {}

    if data.get("taggedBlogCategoryIdList") is not None and blog_type != 2:
        from routers.blog_categories import valid_category_ids

        category_ids = await valid_category_ids(
            db, ndcId, data["taggedBlogCategoryIdList"]
        )
        if category_ids is None:
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        blog_data["taggedBlogCategoryIdList"] = category_ids

    table = db.get(f"x{ndcId}", "Blogs")
    await table.insert_one(blog_data)

    blog_info = await Blog.Info(blog_data, db, ndcId=ndcId, trigger_uid=trigger_uid)

    db.close()
    key = "item" if blog_type == 2 else "blog"
    return Base.Answer({key: blog_info}, spent_time=timestamp() - t1)


@blog_methods.post("/x{ndcId}/s/blog/{blogId}/tipping")
@blog_methods.post("/g/s/blog/{blogId}/tipping")
@turtlelimiter(limit=15, period=TurtleTime.minute, tag="tip")
@not_banned()
async def tip_blog(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    try:
        data = request.state.json_body
        coins = data.get("coins", 0)
        if type(coins) is not int:
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if coins < 1 or coins > 500:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    is_blocked, _ = await check_and_increment_tipping_limit(trigger_uid)
    if is_blocked:
        return Errors.TooManyRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    users_table = db.get(table="Users")
    sender = await users_table.find_one({"id": trigger_uid})
    if sender is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    if sender.get("coins", 0.0) < coins:
        db.close()
        return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)

    # tipping needs active membership; left/banned are read-only
    if ndcId and not await is_member(db, ndcId, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    blogs_table = db.get(f"x{ndcId}", "Blogs")
    blog = await blogs_table.find_one({"id": blogId})
    if blog is None:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    author_uid = blog.get("authorId")

    if author_uid == trigger_uid:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    # idempotent: a retried transactionId must not tip twice
    _ctx = data.get("tippingContext")
    _raw_tx = _ctx.get("transactionId") if isinstance(_ctx, dict) else None
    transaction_id = (
        _raw_tx
        if isinstance(_raw_tx, str) and 0 < len(_raw_tx) <= 200
        else str(uuid4())
    )
    marker = await db.get(table="TipTransactions").update_one(
        {"_id": transaction_id},
        {
            "$setOnInsert": {
                "uid": trigger_uid,
                "objectId": blogId,
                "ndcId": ndcId,
                "coins": coins,
                "createdAt": int(timestamp()),
            }
        },
        upsert=True,
    )
    if marker.upserted_id is None:
        current = await blogs_table.find_one({"id": blogId}, {"tipInfo": 1})
        db.close()
        return Base.Answer(
            {"tipInfo": (current or {}).get("tipInfo", {})},
            spent_time=timestamp() - t1,
        )

    # debit sender only if covered, then credit author
    if author_uid:
        if not await coin_ledger.debit(db, trigger_uid, coins):
            db.close()
            return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)
        await users_table.update_one({"id": author_uid}, {"$inc": {"coins": coins}})
        await coin_ledger.record(
            db,
            trigger_uid,
            -coins,
            "tip_sent",
            ndcId,
            targetType="blog",
            targetId=blogId,
            title=blog.get("title"),
        )
        await coin_ledger.record(
            db,
            author_uid,
            coins,
            "tip_received",
            ndcId,
            targetType="blog",
            targetId=blogId,
            title=blog.get("title"),
        )
    else:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    # atomic tip counters so concurrent tips don't overwrite each other
    inc = await blogs_table.update_one(
        {"id": blogId, "tipInfo.tippersList.uid": trigger_uid},
        {
            "$inc": {
                "tipInfo.tippedCoins": coins,
                "tipInfo.tippersList.$.totalTippedCoins": coins,
            }
        },
    )
    if inc.matched_count == 0:
        ndc_users = db.get(f"x{ndcId}", "Users")
        ndc_sender = await ndc_users.find_one({"id": trigger_uid}) or sender
        await blogs_table.update_one(
            {"id": blogId, "tipInfo.tippersList.uid": {"$ne": trigger_uid}},
            {
                "$inc": {"tipInfo.tippedCoins": coins},
                "$push": {
                    "tipInfo.tippersList": {
                        "$each": [
                            {
                                "uid": trigger_uid,
                                "nickname": ndc_sender.get("nickname", ""),
                                "icon": ndc_sender.get("icon"),
                                "reputation": ndc_sender.get("reputation", 0),
                                "totalTippedCoins": coins,
                            }
                        ],
                        "$sort": {"totalTippedCoins": -1},
                    }
                },
            },
        )
    tip_options = [
        {"value": 2, "icon": "https://media.altamino.top/monetization/coins.png"},
        {
            "value": 10,
            "icon": "https://media.altamino.top/monetization/stack_of_coins.png",
        },
        {
            "value": 50,
            "icon": "https://media.altamino.top/monetization/tall_stack_of_coins.png",
        },
    ]
    tip_custom_option = {
        "value": None,
        "icon": "https://media.altamino.top/monetization/bag_of_coins.png",
    }
    await blogs_table.update_one(
        {"id": blogId},
        {
            "$set": {
                "tipInfo.tippable": True,
                "tipInfo.tipMinCoin": 1,
                "tipInfo.tipMaxCoin": 500,
                "tipInfo.tipOptionList": tip_options,
                "tipInfo.tipCustomOption": tip_custom_option,
            }
        },
    )
    fresh = await blogs_table.find_one({"id": blogId}, {"tipInfo": 1})
    tip_info = (fresh or {}).get("tipInfo", {})
    tippers_list = sorted(
        tip_info.get("tippersList", []),
        key=lambda x: x.get("totalTippedCoins", 0.0),
        reverse=True,
    )
    updated_tip_info = {
        "tipOptionList": tip_options,
        "tipMaxCoin": 500,
        "tippersCount": len(tippers_list),
        "tippable": True,
        "tipMinCoin": 1,
        "tipCustomOption": tip_custom_option,
        "tippedCoins": tip_info.get("tippedCoins", 0),
        "tippersList": tippers_list,
    }
    db.close()

    return Base.Answer({"tipInfo": updated_tip_info}, spent_time=timestamp() - t1)


@blog_methods.get("/g/s/item/{blogId}/tipping/tipped-users-summary")
@blog_methods.get("/x{ndcId}/s/item/{blogId}/tipping/tipped-users-summary")
@blog_methods.get("/g/s/blog/{blogId}/tipping/tipped-users-summary")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}/tipping/tipped-users-summary")
@blog_methods.get("/g/s/item/{blogId}/tipping/tipped-users")
@blog_methods.get("/x{ndcId}/s/item/{blogId}/tipping/tipped-users")
@blog_methods.get("/g/s/blog/{blogId}/tipping/tipped-users")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}/tipping/tipped-users")
async def get_blog_tiped_users_summary(
    request: Request,
    blogId: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
):
    t1 = timestamp()
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    connection = await Database().init()
    blog_table = connection.get(f"x{ndcId}", "Blogs")
    blog_info = await blog_table.find_one({"id": blogId})
    if blog_info is None:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    tip_info = blog_info.get("tipInfo", {})
    tippers_list = tip_info.get("tippersList", [])
    page = tippers_list[start : start + size]

    ndc_users = connection.get(f"x{ndcId}", "Users")
    g_table = connection.get(table="Users")

    tipped_user_list = []
    local_rows, global_rows = {}, {}
    page_ids = list(
        dict.fromkeys(
            e["uid"] for e in page if isinstance(e.get("uid"), str) and e["uid"]
        )
    )
    for offset in range(0, len(page_ids), 128):
        query = {"id": {"$in": page_ids[offset : offset + 128]}}
        async for user in ndc_users.find(query):
            local_rows.setdefault(user["id"], user)
        async for user in g_table.find(
            query,
            {
                "id": 1,
                "tagList": 1,
                "isPaidSubscriber": 1,
                "isTeamMember": 1,
                "isVerified": 1,
                "status": 1,
            },
        ):
            global_rows.setdefault(user["id"], user)
    for entry in page:
        uid = entry.get("uid")
        if not isinstance(uid, str):
            continue
        row = local_rows.get(uid)
        row = dict(row) if row is not None else None
        global_row = global_rows.get(uid)
        if row is None or global_row is None:
            continue

        row["tagList"] = list(
            set(global_row.get("tagList", []) + row.get("tagList", []))
        )
        row["isPaidSubscriber"] = global_row.get("isPaidSubscriber", False)
        if "isTeamMember" in global_row:
            row["isTeamMember"] = global_row["isTeamMember"]
        if "isVerified" in global_row:
            row["isVerified"] = global_row["isVerified"]
        if global_row.get("status", 0) in [9, 10]:
            row["status"] = global_row["status"]

        row["iconFrame"] = None
        if row.get("frameId"):
            async with await StoreService.create(uid, ndcId) as svc:
                row["iconFrame"] = await svc.frame_icon(row.get("frameId"))

        tipper_user = User.GetUserInfo(
            row,
            triggerUserId=trigger_uid,
            extensions=row.get("extensions"),
            ndcId=ndcId,
        )

        tipped_user_list.append(
            {
                "tipper": tipper_user,
                "totalTippedCoins": entry.get("totalTippedCoins", 0.0),
                "lastTippedTime": entry.get("lastTippedTime"),
                "lastThankedTime": entry.get("lastThankedTime"),
                "isTipperAccessible": True,
            }
        )

    connection.close()
    return Base.Answer(
        {"tippedUserList": tipped_user_list}, spent_time=timestamp() - t1
    )


# TODO (poll blogs)
@blog_methods.get("/g/s/blog/{blogId}/poll/options-active-voterssummary")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}/poll/options-active-voterssummary")
async def get_blog_poll_voters(
    request: Request,
    blogId: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
):
    t1 = timestamp()

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if blog is None:
        db.close()
        return Base.Answer({"userProfileList": []}, spent_time=timestamp() - t1)

    votes = blog.get("pollVoters", [])
    votes_selected = votes[start : start + size]

    xndc_users = db.get(f"x{ndcId}", "Users")
    trigger_uid = request.state.session.get("uid")

    voters_list = [
        User.GetUserInfo(u, ndcId=ndcId, triggerUserId=trigger_uid)
        for item in votes_selected
        if (u := await xndc_users.find_one({"id": item}))
    ]

    db.close()
    return Base.Answer({"userProfileList": voters_list}, spent_time=timestamp() - t1)


@blog_methods.post("/g/s/blog/{blogId}/quiz/result")
@blog_methods.post("/x{ndcId}/s/blog/{blogId}/quiz/result")
@not_banned()
async def submit_quiz_result(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    data = request.state.json_body
    mode = data.get("mode", 0)  # 0 = normal, 1 = hell
    answer_list = data.get("quizAnswerList", [])

    db = await Database().init()
    if ndcId and not await is_member(db, ndcId, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if not blog or blog.get("blogType") not in (BlogType.Quiz, stories.STORY):
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    quiz_list = (
        stories.quiz_questions(blog)
        if blog["blogType"] == stories.STORY
        else blog.get("quizQuestionList", [])
    )
    questions = {q["quizQuestionId"]: q for q in quiz_list}
    total_questions = len(questions)
    correct_count = 0

    for answer in answer_list:
        q = questions.get(answer.get("quizQuestionId"))
        if not q:
            continue
        opt_ids = set(answer.get("optIdList", []))
        opts = {
            o["optId"]: o
            for o in q.get("extensions", {}).get("quizQuestionOptList", [])
        }
        correct_ids = {oid for oid, o in opts.items() if o.get("isCorrect")}
        if opt_ids and opt_ids == correct_ids:
            correct_count += 1

    score = round(correct_count / total_questions * 100) if total_questions else 0
    is_finished = total_questions > 0 and correct_count == total_questions

    quiz_results = blog.get("quizResults", {})
    user_result = quiz_results.get(
        trigger_uid,
        {
            "normal": {"totalTimes": 0, "highestScore": 0, "isFinished": False},
            "hell": {"totalTimes": 0, "highestScore": 0, "isFinished": False},
        },
    )
    mode_key = "hell" if mode == 1 else "normal"
    mode_result = user_result[mode_key]
    mode_result["totalTimes"] += 1
    mode_result["latestScore"] = score
    mode_result["highestScore"] = max(score, mode_result.get("highestScore", 0))
    mode_result["isFinished"] = mode_result.get("isFinished", False) or is_finished
    user_result[mode_key] = mode_result
    quiz_results[trigger_uid] = user_result

    await table.update_one(
        {"id": blogId},
        {
            "$set": {f"quizResults.{trigger_uid}": user_result},
            "$inc": {"quizPlayedTimes": 1},
        },
    )

    all_scores = [
        v.get(mode_key, {}).get("latestScore", 0)
        for v in quiz_results.values()
        if mode_key in v
    ]
    beat_rate = (
        sum(1 for s in all_scores if s < score) / len(all_scores)
        if len(all_scores) > 1
        else 1.0
    )

    result = {
        "highestMode": mode,
        "highestScore": mode_result["highestScore"],
        "latestMode": mode,
        "latestScore": score,
        "totalTimes": mode_result["totalTimes"],
        "isFinished": mode_result["isFinished"],
        "hellIsFinished": user_result["hell"]["isFinished"],
        "beatRate": beat_rate,
        "lastBeatRate": beat_rate,
    }

    db.close()
    return Base.Answer({"quizResult": result}, spent_time=timestamp() - t1)


@blog_methods.get("/g/s/blog/{blogId}/quiz/result")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}/quiz/result")
async def get_quiz_result_ranking(
    request: Request,
    blogId: str,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)
    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if not blog or blog.get("blogType") not in (BlogType.Quiz, stories.STORY):
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    quiz_results = blog.get("quizResults", {})

    ranking_entries = sorted(
        quiz_results.items(),
        key=lambda kv: kv[1].get("normal", {}).get("highestScore", 0),
        reverse=True,
    )
    page = ranking_entries[start : start + size]

    users_table = db.get(f"x{ndcId}", "Users")
    ranking_list = []
    user_rows = {}
    page_ids = list(dict.fromkeys(uid for uid, _ in page))
    if page_ids:
        async for user in users_table.find({"id": {"$in": page_ids}}):
            user_rows.setdefault(user["id"], user)
    for uid, res in page:
        user_row = user_rows.get(uid)
        if not user_row:
            continue
        author_info = User.GetUserInfo(user_row, ndcId=ndcId, triggerUserId=trigger_uid)
        normal = res.get("normal", {})
        hell = res.get("hell", {})
        ranking_list.append(
            {
                "author": author_info,
                "quizResult": {
                    "highestMode": 0,
                    "highestScore": normal.get("highestScore", 0),
                    "latestMode": 0,
                    "latestScore": normal.get("latestScore", 0),
                    "totalTimes": normal.get("totalTimes", 0),
                    "isFinished": normal.get("isFinished", False),
                    "hellIsFinished": hell.get("isFinished", False),
                    "beatRate": 0.0,
                    "lastBeatRate": 0.0,
                },
                "highestMode": 0,
                "highestScore": normal.get("highestScore", 0),
                "latestMode": 0,
                "latestScore": normal.get("latestScore", 0),
                "isFinished": normal.get("isFinished", False),
                "hellIsFinished": hell.get("isFinished", False),
                "beatRate": 0.0,
            }
        )

    current_user_result = None
    if trigger_uid and trigger_uid in quiz_results:
        normal = quiz_results[trigger_uid].get("normal", {})
        hell = quiz_results[trigger_uid].get("hell", {})
        current_user_result = {
            "highestMode": 0,
            "highestScore": normal.get("highestScore", 0),
            "latestMode": 0,
            "latestScore": normal.get("latestScore", 0),
            "totalTimes": normal.get("totalTimes", 0),
            "isFinished": normal.get("isFinished", False),
            "hellIsFinished": hell.get("isFinished", False),
            "beatRate": 0.0,
            "lastBeatRate": 0.0,
        }

    db.close()
    return Base.Answer(
        {
            "quizInBestQuizzes": blog.get("extensions", {}).get(
                "quizInBestQuizzes", False
            ),
            "quizPlayedTimes": blog.get("quizPlayedTimes", 0),
            "quizResultOfCurrentUser": current_user_result,
            "quizResultRankingList": ranking_list,
            "paging": calculate_page_tokens(start, size, ranking_list),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.get("/x{ndcId}/s/feed/blog-disabled")
async def get_disabled_blogs(
    request: Request,
    ndcId: int,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    """Posts hidden by moderators (status 9) for the staff Advanced menu."""
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    try:
        from routers.moderation_tools import check_rights

        allowed, _ = await check_rights(db, request.state.session["uid"], ndcId)
        if not allowed:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "Blogs")
        blogs = [
            item
            async for item in table.find({"status": 9})
            .skip(start)
            .limit(size)
            .sort("modifiedTime", DESCENDING)
        ]
        blogList = [
            await Blog.Info(
                item, db, ndcId=ndcId, trigger_uid=request.state.session.get("uid")
            )
            for item in blogs
        ]
        return Base.Answer(
            {
                "blogList": blogList,
                "paging": calculate_page_tokens(start, size, blogList),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@blog_methods.get("/g/s/feed/quiz-best-quizzes")
@blog_methods.get("/x{ndcId}/s/feed/quiz-best-quizzes")
async def get_quiz_best(
    request: Request,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    blogs = [
        item
        async for item in table.find(
            {"blogType": BlogType.Quiz, "extensions.quizInBestQuizzes": True}
        )
        .skip(start)
        .limit(size)
        .sort("quizPlayedTimes", DESCENDING)
    ]

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )

    db.close()
    return Base.Answer(
        {
            "blogList": blogList,
            "paging": calculate_page_tokens(start, size, blogList),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.get("/g/s/feed/quiz-trending")
@blog_methods.get("/x{ndcId}/s/feed/quiz-trending")
async def get_quiz_trending(
    request: Request,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    from helpers.blog_page import project_blog_page

    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")

    blogs = [
        item
        async for item in table.find({"blogType": BlogType.Quiz})
        .skip(start)
        .limit(size)
        .sort("createdTime", DESCENDING)
    ]

    blogList = await project_blog_page(
        db, ndcId, request.state.session.get("uid"), blogs
    )

    db.close()
    return Base.Answer(
        {
            "blogList": blogList,
            "paging": calculate_page_tokens(start, size, blogList),
        },
        spent_time=timestamp() - t1,
    )


@blog_methods.post("/g/s/blog/{blogId}/poll/option/{optionId}/g-vote")
@blog_methods.post("/x{ndcId}/s/blog/{blogId}/poll/option/{optionId}/g-vote")
@blog_methods.post("/g/s/blog/{blogId}/poll/option/{optionId}/vote")
@blog_methods.post("/x{ndcId}/s/blog/{blogId}/poll/option/{optionId}/vote")
@not_banned()
async def vote_poll_option(
    request: Request, blogId: str, optionId: str, ndcId: int = 0
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    value = data.get("value", 1)
    if type(value) is not int or value not in (-1, 0, 1, 2, 3, 4):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    if ndcId and not await is_member(db, ndcId, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if (
        not blog
        or blog.get("status", 0) in (5, 9, 10)
        or not isinstance(blog.get("pollOptions"), list)
    ):
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    options = blog.get("pollOptions", [])
    if any(not isinstance(option, dict) for option in options):
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if not any(o.get("polloptId") == optionId for o in options):
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    # one choice per account; atomic operators keep concurrent votes safe
    if value > 0:
        await table.update_one(
            {"id": blogId},
            {"$pull": {"pollOptions.$[].voted": trigger_uid}},
        )
        await table.update_one(
            {"id": blogId, "pollOptions.polloptId": optionId},
            {"$addToSet": {"pollOptions.$.voted": trigger_uid}},
        )
    else:
        await table.update_one(
            {"id": blogId},
            {"$pull": {"pollOptions.$[].voted": trigger_uid}},
        )

    updated_blog = await table.find_one({"id": blogId})
    blog_info = await Blog.Info(updated_blog, db, ndcId=ndcId, trigger_uid=trigger_uid)
    db.close()

    return Base.Answer({"blog": blog_info}, spent_time=timestamp() - t1)


@blog_methods.post("/g/s/blog/{blogId}/poll/option")
@blog_methods.post("/x{ndcId}/s/blog/{blogId}/poll/option")
@not_banned()
async def add_poll_option(request: Request, blogId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    data = request.state.json_body
    title = data.get("title")
    if not isinstance(title, str) or not 1 <= len(title) <= 200:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if not blog:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    # only the poll author may add options
    if blog.get("blogType") != BlogType.Vote or blog.get("authorId") != trigger_uid:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    options = blog.get("pollOptions")
    if options is not None and not isinstance(options, list):
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if len(options or []) >= MAX_POLL_OPTIONS:
        db.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    new_option = {
        "polloptId": str(uuid4()),
        "type": data.get("type", 0),
        "status": 0,
        "title": title,
        "mediaList": MediaList.List(data.get("mediaList", [])),
        # adding an option doesn't vote; author votes separately
        "voted": [],
    }

    # count in the filter prevents parallel requests exceeding the limit
    result = await table.update_one(
        {
            "id": blogId,
            "authorId": trigger_uid,
            "blogType": BlogType.Vote,
            "$or": [
                {"pollOptions": {"$exists": False}},
                {"pollOptions": {"$size": {"$lt": MAX_POLL_OPTIONS}}},
            ],
        },
        {"$push": {"pollOptions": new_option}},
    )
    if result.modified_count != 1:
        db.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    updated_blog = await table.find_one({"id": blogId})
    blog_info = await Blog.Info(updated_blog, db, ndcId=ndcId, trigger_uid=trigger_uid)
    db.close()

    return Base.Answer({"blog": blog_info}, spent_time=timestamp() - t1)


@blog_methods.get("/g/s/blog/{blogId}/poll/options-joined")
@blog_methods.get("/x{ndcId}/s/blog/{blogId}/poll/options-joined")
async def get_poll_options_joined(
    request: Request,
    blogId: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Blogs")
    blog = await table.find_one({"id": blogId})
    if not blog:
        db.close()
        return Base.Answer({"polloptList": []}, spent_time=timestamp() - t1)

    options = blog.get("pollOptions", [])
    joined = [o for o in options if trigger_uid in o.get("voted", [])]
    page = joined[start : start + size]

    polopt_list = [Blog.PollOption(o, trigger_uid) for o in page]

    db.close()
    return Base.Answer(
        {
            "polloptList": polopt_list,
            "paging": calculate_page_tokens(start, size, polopt_list),
        },
        spent_time=timestamp() - t1,
    )


# following feed, quiz chaining, pending poll options


@blog_methods.get("/x{ndcId}/s/feed/blog-following")
@blog_methods.get("/g/s/feed/blog-following")
async def feed_following(
    request: Request,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    """Newest posts from the members you follow in this community."""
    t1 = timestamp()
    uid = request.state.session.get("uid")
    if not request.state.session.get("validsession") or not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    size = size if 0 < size <= 100 else 25
    start = parse_page_token(pageToken, start)
    db = await Database().init()
    try:
        me = (
            await db.get(f"x{ndcId}", "Users").find_one({"id": uid}, {"following": 1})
            or {}
        )
        following = me.get("following") or []
        following = (
            list(following.keys()) if isinstance(following, dict) else list(following)
        )
        blog_list = []
        if following:
            cursor = (
                db.get(f"x{ndcId}", "Blogs")
                .find(
                    {
                        "authorId": {"$in": following[:5000]},
                        "status": {"$nin": [9, 10]},
                        "catalogSourceItemId": {"$exists": False},
                    }
                )
                .sort("createdTime", DESCENDING)
                .skip(start)
                .limit(size)
            )
            blog_list = [
                await Blog.Info(item, db, ndcId=ndcId, trigger_uid=uid)
                async for item in cursor
            ]
        return Base.Answer(
            {
                "blogList": blog_list,
                "paging": calculate_page_tokens(start, size, blog_list),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@blog_methods.get("/g/s/feed/blog")
@blog_methods.get("/x{ndcId}/s/feed/blog")
async def feed_blog(
    request: Request,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 25,
):
    return await get_latest_blog_posts(
        request=request, ndcId=ndcId, pageToken=pageToken, start=start, size=size
    )


@blog_methods.get("/x{ndcId}/s/blog/{blogId}/quiz/next")
@blog_methods.get("/g/s/blog/{blogId}/quiz/next")
async def quiz_next(request: Request, blogId: str, ndcId: int = 0):
    """Another live quiz from this community, newest first, lightly shuffled."""
    from random import choice

    t1 = timestamp()
    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        cursor = (
            db.get(f"x{ndcId}", "Blogs")
            .find(
                {
                    "type": BlogType.Quiz,
                    "id": {"$ne": blogId},
                    "status": {"$nin": [9, 10]},
                }
            )
            .sort("createdTime", DESCENDING)
            .limit(20)
        )
        quizzes = [q async for q in cursor]
        if not quizzes:
            cursor = (
                db.get(f"x{ndcId}", "Blogs")
                .find(
                    {
                        "blogType": BlogType.Quiz,
                        "id": {"$ne": blogId},
                        "status": {"$nin": [9, 10]},
                    }
                )
                .sort("createdTime", DESCENDING)
                .limit(20)
            )
            quizzes = [q async for q in cursor]
        if not quizzes:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        blog = await Blog.Info(choice(quizzes[:8]), db, ndcId=ndcId, trigger_uid=uid)
        return Base.Answer({"blog": blog}, spent_time=timestamp() - t1)
    finally:
        db.close()


@blog_methods.get("/x{ndcId}/s/blog/{blogId}/poll/options-pending")
@blog_methods.get("/g/s/blog/{blogId}/poll/options-pending")
async def poll_options_pending(request: Request, blogId: str, ndcId: int = 0):
    """Member-suggested poll options awaiting author; none are queued here."""
    t1 = timestamp()
    return Base.Answer({"polloptList": [], "paging": {}}, spent_time=timestamp() - t1)
