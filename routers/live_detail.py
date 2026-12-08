"""Native detail lists backed by valid, visible live activity leases."""

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Request

from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.follow_state import project_profiles
from helpers.functions import calculate_page_tokens, parse_page_token
from helpers.live_activity import LiveReader
from helpers.native_access import NativeAccess, NativeError
from helpers.routers.cachable import CachableRoute
from objects import Base, Blog, Errors
from objects.chats import Chat

router = APIRouter(route_class=CachableRoute)
KINDS = Literal[
    "pages",
    "blogs",
    "quizzes",
    "polls",
    "commenting-blogs",
    "voting-blogs",
    "public-chats",
    "public-live-chats",
    "public-vv-chats",
    "public-watching-videos",
]
PAGE_URLS = {"": "default", "featured": "featured", "shared-folder": "shared-folder"}


async def _profiles(db, ndc, viewer, uids):
    from routers.communities import _get_profiles_for_live_layer

    profiles = await _get_profiles_for_live_layer(ndc, sorted(uids))
    return await project_profiles(db, ndc, viewer, profiles)


async def _groups(db, ndc, viewer, kind):
    access = NativeAccess()
    access.db = db
    reader = LiveReader(access)
    groups = defaultdict(set)
    visibility = {}
    foreground = {}
    async for key in get_redis().scan_iter(match=f"x{ndc}:activity:*", count=2048):
        raw = await get_redis().get(key)
        try:
            entry = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            continue
        uid, path, actions = (
            entry.get("uid"),
            entry.get("path"),
            entry.get("actions", []),
        )
        if (
            not entry.get("visible")
            or not isinstance(uid, str)
            or not isinstance(path, str)
        ):
            continue
        if kind == "pages":
            match = "Browsing" in actions and path in PAGE_URLS
        elif kind == "blogs":
            match = "Browsing" in actions and path.startswith("blog/")
        elif kind == "quizzes":
            match = path.startswith(("blog/", "quiz/")) and (
                "Playing" in actions
                or (path.startswith("quiz/") and "Browsing" in actions)
            )
        elif kind == "polls":
            match = path.startswith(("blog/", "poll/")) and (
                "Polling" in actions
                or (path.startswith("poll/") and "Browsing" in actions)
            )
        elif kind == "commenting-blogs":
            match = path.startswith("blog/") and "Commenting" in actions
        elif kind == "voting-blogs":
            match = path.startswith("blog/") and "Voting" in actions
        elif kind == "public-chats":
            match = path.startswith("chat-thread/") and bool(
                {"Browsing", "Chatting"} & set(actions)
            )
        else:
            match = False
        if not match:
            continue
        try:
            if uid not in visibility:
                visibility[uid] = await access.visible(uid, ndc)
            if not visibility[uid]:
                continue
            if entry.get("requiresForeground"):
                if uid not in foreground:
                    foreground[uid] = await access.foreground(uid, ndc)
                if not foreground[uid]:
                    continue
            await reader.resource(uid, ndc, path)
        except NativeError:
            continue
        groups[path if kind == "pages" else path.split("/", 1)[1]].add(uid)
    if kind in ("public-live-chats", "public-vv-chats", "public-watching-videos"):
        channel_types = {
            "public-live-chats": [1],
            "public-vv-chats": [3, 4],
            "public-watching-videos": [5],
        }[kind]
        threshold = datetime.now(timezone.utc) - timedelta(seconds=90)
        async for state in db.get(table="WsChannelState").find(
            {
                "ndcId": ndc,
                "channelType": {"$in": channel_types},
                "members.lastSeen": {"$gt": threshold},
            }
        ):
            tid = state.get("threadId")
            for member in state.get("members", []):
                uid, seen = member.get("uid"), member.get("lastSeen")
                if (
                    not uid
                    or not isinstance(seen, datetime)
                    or seen.replace(tzinfo=seen.tzinfo or timezone.utc) <= threshold
                ):
                    continue
                try:
                    await access.room(uid, ndc, tid)
                    if await access.visible(uid, ndc):
                        groups[tid].add(uid)
                except NativeError:
                    continue
    return groups


@router.get("/g/s/live-layer/{kind}")
@router.get("/x{ndcId}/s/live-layer/{kind}")
async def content_detail(
    request: Request,
    kind: KINDS,
    ndcId: int = 0,
    start: int = 0,
    size: int = 20,
    pageToken: str | None = None,
):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    start = parse_page_token(pageToken, start)
    if ndcId < 0 or start < 0 or not 1 <= size <= 100:
        return Errors.InvalidRequest()
    # The native Global RecommendedChatList requests /g/s/live-layer/public-chats.
    # x0 contains only global threads; visible public live rooms are spread over
    # all discoverable communities, with explicit per-room privacy checks.
    if ndcId == 0 and kind == "public-chats":
        from helpers.global_chat_recommendations import global_public_chats

        return await global_public_chats(request, start, size)
    viewer = request.state.session["uid"]
    db = await Database().init()
    try:
        access = NativeAccess()
        access.db = db
        try:
            await access.account(viewer, ndcId)
        except NativeError:
            return Errors.NotEnoughRights()
        groups = await _groups(db, ndcId, viewer, kind)
        rows = []
        infos = {}
        for target, uids in sorted(groups.items(), key=lambda e: (-len(e[1]), e[0])):
            if kind == "pages":
                profiles = await _profiles(db, ndcId, viewer, uids)
                if not profiles:
                    continue
                rows.append(
                    {
                        "url": "ndc://" + PAGE_URLS[target],
                        "topic": f"ndtopic:x{ndcId}:users-browsing-pages",
                        "mediaList": [],
                        "userProfileCount": len(profiles),
                        "userProfileList": profiles[:20],
                    }
                )
            elif kind.startswith("public-"):
                room_query = {
                    "id": target,
                    "chatType": 2,
                    "status": {"$nin": [5, 9, 10]},
                }
                if kind != "public-chats":
                    room_query["channelType"] = {
                        "$in": {
                            "public-live-chats": [1],
                            "public-vv-chats": [3, 4],
                            "public-watching-videos": [5],
                        }[kind]
                    }
                room = await db.get(f"x{ndcId}", "Chats").find_one(room_query)
                if not room or viewer in room.get("bannedUids", []):
                    continue
                profiles = await _profiles(db, ndcId, viewer, uids)
                if not profiles:
                    continue
                dto = await Chat.Info(
                    room, connection=db, ndcId=ndcId, trigger_uid=viewer
                )
                if not dto:
                    continue
                rows.append(dto)
                infos[target] = {
                    "userProfileCount": len(profiles),
                    "userProfileList": profiles[:20],
                }
            else:
                query = {"id": target, "status": {"$nin": [5, 9, 10]}}
                if kind == "quizzes":
                    query["blogType"] = 6
                elif kind == "polls":
                    query["blogType"] = 4
                post = await db.get(f"x{ndcId}", "Blogs").find_one(query)
                if not post:
                    continue
                author = await db.get(f"x{ndcId}", "Users").find_one(
                    {"id": post.get("authorId"), "status": {"$nin": [5, 9, 10]}}
                )
                global_author = await db.get(table="Users").find_one(
                    {"id": post.get("authorId"), "status": {"$nin": [5, 9, 10]}}
                )
                if not author or not global_author:
                    continue
                profiles = await _profiles(db, ndcId, viewer, uids)
                if not profiles:
                    continue
                from routers.blogs import _wrap_wiki_for_blog_feed

                dto = await Blog.Info(post, db, ndcId=ndcId, trigger_uid=viewer)
                if dto.get("needHidden"):
                    continue
                rows.append(_wrap_wiki_for_blog_feed(dto))
                infos[target] = {
                    "userProfileCount": len(profiles),
                    "userProfileList": profiles[:20],
                }
        page = rows[start : start + size]
        paging = calculate_page_tokens(start, size, page)
        if kind == "pages":
            payload = {"liveLayerList": page, "paging": paging}
        elif kind.startswith("public-"):
            ids = {row["threadId"] for row in page}
            payload = {
                "threadList": page,
                "recommendedThreadList": [],
                "userInfoInThread": {k: v for k, v in infos.items() if k in ids},
                "playlistInThreadList": {},
                "paging": paging,
            }
        else:
            ids = {row["blogId"] for row in page}
            payload = {
                "blogList": page,
                "recommendedBlogList": [],
                "userInfoInBlog": {k: v for k, v in infos.items() if k in ids},
                "paging": paging,
            }
        return Base.Answer(payload)
    finally:
        db.close()
