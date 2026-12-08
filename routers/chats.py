import asyncio
import re
from base64 import b64decode
from datetime import UTC, datetime
from random import choice
from re import escape as regex_escape
from string import ascii_letters, digits
from time import time as timestamp
from uuid import uuid4

from boto3 import resource
from fastapi import APIRouter, Request
from pymongo import DESCENDING

from helpers import coin_ledger, media_video
from helpers.adminWS import ApiBroadcastType
from helpers.adminWS import send_ws_message as send_admin_ws
from helpers.audio import audio_duration, detect_audio
from helpers.chat_access import (
    can_join,
    can_read,
    can_write,
    is_member,
    is_staff,
    may_invite,
)
from helpers.chat_media_metadata import preview_content, validate_extensions
from helpers.chat_preferences import parse_thread_ids, recent_rows, set_pin
from helpers.chat_send_limit import chat_send_limiter
from helpers.chat_video import cover_image, is_chat_upload, multipart_video, video_info
from helpers.config import Config
from helpers.constraint_decorator import not_banned
from helpers.database.models import Community, ModelFabric
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.decorators.bbnonsfw import bbnonsfw_manual_check
from helpers.decorators.strikecheck import strike_check
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.fan_access import can_use_fans_chat
from helpers.functions import (
    calculate_page_tokens,
    detect_file_ext,
    is_app_link,
    is_hex_str,
    parse_page_token,
)
from helpers.imageTools import image_for_upload
from helpers.processors.push import PushProcessor
from helpers.profile_read_fields import CHAT_FIELDS, CHAT_GLOBAL_FIELDS
from helpers.routers.cachable import CachableRoute
from helpers.tipping_limiter import check_and_increment_tipping_limit
from objects import Base, Chat, Errors, Push, User
from objects.types import ChatAlertOptions, ChatType, UserRole
from objects.types.store import StoreItemType
from services.store import StoreService

chats = APIRouter()
chats.route_class = CachableRoute

LEFT_OR_BANNED = (5, 9, 10)
DEFAULT_TIP_INFO = {
    "tipOptionList": [
        {"value": 2, "icon": "https://media.altamino.top/monetization/coins.png"},
        {
            "value": 10,
            "icon": "https://media.altamino.top/monetization/stack_of_coins.png",
        },
        {
            "value": 50,
            "icon": "https://media.altamino.top/monetization/tall_stack_of_coins.png",
        },
    ],
    "tipMaxCoin": 500,
    "tippersCount": 0,
    "tippable": True,
    "tipMinCoin": 1,
    "tipCustomOption": {
        "value": None,
        "icon": "https://media.altamino.top/monetization/bag_of_coins.png",
    },
    "tippedCoins": 0,
    "tippersList": [],
}


def _chat_uid(request):
    session = request.state.session
    return session.get("uid") if session.get("validsession") else None


def _chat_now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _chat_json(request):
    try:
        data = request.state.json_body
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _chat_staff_helper(db, ndcId, uid):
    user = await db.get(f"x{ndcId}", "Users").find_one({"id": uid}, {"role": 1}) or {}
    account = await db.get(table="Users").find_one({"id": uid}, {"role": 1}) or {}
    return UserRole.is_global_staff(account.get("role", 0)) or UserRole.is_local_staff(
        user.get("role", 0)
    )


def _chat_organizer(chat, uid):
    return uid == chat.get("hostId") or uid in (chat.get("cohostsIds") or [])


@chats.post("/x{ndcId}/s/chat/thread/{chatId}/mark-as-unread")
@chats.post("/g/s/chat/thread/{chatId}/mark-as-unread")
async def mark_as_unread(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        chats_table = db.get(f"x{ndcId}", "Chats")
        result = await chats_table.update_one(
            {"id": chatId, "memberList": uid},
            {"$set": {f"lastReadedList.{uid}": "2000-01-01T00:00:00Z"}},
        )
        if not result.matched_count:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            {"thread": await Chat.Info(chatId, db, ndcId=ndcId, trigger_uid=uid)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@chats.post("/x{ndcId}/s/chat/thread/leave")
@chats.post("/g/s/chat/thread/leave")
@chats.delete("/x{ndcId}/s/chat/thread/leave")
@chats.delete("/g/s/chat/thread/leave")
async def leave_many(request: Request, ndcId: int = 0, threadIds: str | None = None):
    """Batch 'leave chats'. Chats you host are skipped (transfer them first, like the single leave)."""
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    ids = threadIds
    if not ids:
        ids = (await _chat_json(request)).get("threadIds")
    if isinstance(ids, str):
        ids = [i for i in ids.replace(" ", "").split(",") if i]
    ids = [i for i in (ids or []) if isinstance(i, str)][:100]
    if not ids:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        chats_table = db.get(f"x{ndcId}", "Chats")
        left, skipped = [], []
        async for chat in chats_table.find(
            {"id": {"$in": ids}, "memberList": uid},
            {"id": 1, "hostId": 1, "chatType": 1},
        ):
            if chat.get("hostId") == uid and chat.get("chatType") != 0:
                skipped.append(chat["id"])
                continue
            await chats_table.update_one(
                {"id": chat["id"], "memberList": uid},
                {
                    "$pull": {"memberList": uid, "cohostsIds": uid},
                    "$inc": {"membersCount": -1},
                },
            )
            left.append(chat["id"])
        return Base.Answer(
            {"leftThreadIds": left, "skippedThreadIds": skipped},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@chats.get("/x{ndcId}/s/user-profile/{uid}/chat-invite-check/{target}")
@chats.get("/g/s/user-profile/{uid}/chat-invite-check/{target}")
async def chat_invite_check(request: Request, uid: str, target: str, ndcId: int = 0):
    """Can `target` be invited to a chat by the caller? No if they blocked each other or closed invites."""
    t1 = timestamp()
    me = _chat_uid(request)
    if not me:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        users = db.get(f"x{ndcId}", "Users") if ndcId else db.get(table="Users")
        row = await users.find_one({"id": target}, {"status": 1, "extensions": 1}) or {}
        if not row or row.get("status", 0) in LEFT_OR_BANNED:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
        g = db.get(table="Users")
        theirs = await g.find_one({"id": target}, {"blockedUidList": 1}) or {}
        mine = await g.find_one({"id": me}, {"blockedUidList": 1}) or {}
        blocked = me in (theirs.get("blockedUidList") or []) or target in (
            mine.get("blockedUidList") or []
        )
        closed = (row.get("extensions") or {}).get(
            "privilegeOfChatInviteRequest"
        ) is False
        if blocked or closed:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@chats.post("/x{ndcId}/s/chat/thread/{chatId}/transfer-organizer/apply")
@chats.post("/g/s/chat/thread/{chatId}/transfer-organizer/apply")
async def claim_organizer(request: Request, chatId: str, ndcId: int = 0):
    """Claim a chat whose host left or lost the account: a co-host first, else the oldest member."""
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        chats_table = db.get(f"x{ndcId}", "Chats")
        chat = await chats_table.find_one({"id": chatId})
        if not chat or uid not in (chat.get("memberList") or []):
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        host = chat.get("hostId")
        host_row = (
            await db.get(f"x{ndcId}", "Users").find_one({"id": host}, {"status": 1})
            if host
            else None
        )
        host_gone = (
            not host
            or host not in (chat.get("memberList") or [])
            or not host_row
            or host_row.get("status", 0) in LEFT_OR_BANNED
        )
        if not host_gone:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        cohosts = [
            c
            for c in (chat.get("cohostsIds") or [])
            if c in (chat.get("memberList") or [])
        ]
        if (
            cohosts
            and uid not in cohosts
            and not await _chat_staff_helper(db, ndcId, uid)
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await chats_table.update_one(
            {"id": chatId, "hostId": host},
            {
                "$set": {"hostId": uid, "tipInfo": dict(DEFAULT_TIP_INFO)},
                "$pull": {"cohostsIds": uid},
            },
        )
        return Base.Answer(
            {"thread": await Chat.Info(chatId, db, ndcId=ndcId, trigger_uid=uid)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@chats.post("/x{ndcId}/s/chat/thread/{chatId}/member/{target}/invite-av-chat")
@chats.post("/g/s/chat/thread/{chatId}/member/{target}/invite-av-chat")
async def invite_av_chat(request: Request, chatId: str, target: str, ndcId: int = 0):
    """Ring a chat member into the ongoing call (live-layer/websocket push)."""
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        chat = await db.get(f"x{ndcId}", "Chats").find_one(
            {"id": chatId}, {"memberList": 1, "title": 1}
        )
        if (
            not chat
            or uid not in (chat.get("memberList") or [])
            or target not in (chat.get("memberList") or [])
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        try:
            await send_admin_ws(
                {"ndcId": ndcId, "threadId": chatId, "inviter": uid, "threadType": 1},
                [target],
                ApiBroadcastType.InviteChatPush,
            )
        except Exception as e:
            print("invite-av-chat push failed:", type(e).__name__)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@chats.post("/x{ndcId}/s/chat/thread/{chatId}/vvchat-presenter/invite")
@chats.post("/g/s/chat/thread/{chatId}/vvchat-presenter/invite")
async def presenter_invite(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        chat = await db.get(f"x{ndcId}", "Chats").find_one(
            {"id": chatId}, {"hostId": 1, "cohostsIds": 1}
        )
        if not chat or not _chat_organizer(chat, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@chats.get("/x{ndcId}/s/chat/thread/{chatId}/avchat-reputation")
@chats.get("/g/s/chat/thread/{chatId}/avchat-reputation")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/avchat-reputation")
@chats.post("/g/s/chat/thread/{chatId}/avchat-reputation")
async def avchat_reputation(request: Request, chatId: str, ndcId: int = 0):
    """AltAmino does not award call reputation, so it reports none."""
    t1 = timestamp()
    if not _chat_uid(request):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    return Base.Answer(
        {"duration": 0, "participantCount": 0, "totalReputation": 0},
        spent_time=timestamp() - t1,
    )


@chats.post("/x{ndcId}/s/chat/thread/{chatId}/tipping-perm-status/{mode}")
@chats.post("/g/s/chat/thread/{chatId}/tipping-perm-status/{mode}")
async def tipping_permission(request: Request, chatId: str, mode: str, ndcId: int = 0):
    """Host/co-host switch for coin tips in the chat (tipInfo.tippable)."""
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if mode not in ("enable", "disable"):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        chats_table = db.get(f"x{ndcId}", "Chats")
        chat = await chats_table.find_one(
            {"id": chatId}, {"hostId": 1, "cohostsIds": 1, "tipInfo": 1}
        )
        if not chat:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if not _chat_organizer(chat, uid) and not await _chat_staff_helper(
            db, ndcId, uid
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        tip_info = dict(DEFAULT_TIP_INFO, **(chat.get("tipInfo") or {}))
        tip_info["tippable"] = mode == "enable"
        await chats_table.update_one({"id": chatId}, {"$set": {"tipInfo": tip_info}})
        return Base.Answer(
            {"thread": await Chat.Info(chatId, db, ndcId=ndcId, trigger_uid=uid)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


_KINDS = {
    "chat/thread": ("Chats", "hostId"),
    "blog": ("Blogs", "authorId"),
    "item": ("Blogs", "authorId"),
}


async def _thank(request, kind, objectId, tipper, ndcId):
    t1 = timestamp()
    uid = _chat_uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    table_name, owner_field = _KINDS[kind]
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", table_name)
        row = await table.find_one({"id": objectId}, {owner_field: 1})
        if not row:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if row.get(owner_field) != uid:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await table.update_one(
            {"id": objectId, "tipInfo.tippersList.uid": tipper},
            {"$set": {"tipInfo.tippersList.$.lastThankedTime": _chat_now()}},
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


for _kind in _KINDS:
    for _scope in ("tipping", "g-tipping"):
        for _prefix in ("/x{ndcId}/s/", "/g/s/"):

            async def _thank_route(
                request: Request, objectId: str, tipper: str, ndcId: int = 0, _k=_kind
            ):
                return await _thank(request, _k, objectId, tipper, ndcId)

            chats.add_api_route(
                f"{_prefix}{_kind}/{{objectId}}/{_scope}/tipped-users/{{tipper}}/thank",
                _thank_route,
                methods=["POST"],
            )


@chats.get("/x{ndcId}/s/chat/thread/{chatId}/g-tipping/tipped-users")
@chats.get("/g/s/chat/thread/{chatId}/g-tipping/tipped-users")
async def chat_global_tippers(
    request: Request, chatId: str, ndcId: int = 0, start: int = 0, size: int = 25
):
    return await tipped_users(
        request=request, chatId=chatId, ndcId=ndcId, start=start, size=size
    )


@chats.get("/x{ndcId}/s/blog/{blogId}/g-tipping/tipped-users")
@chats.get("/g/s/blog/{blogId}/g-tipping/tipped-users")
@chats.get("/x{ndcId}/s/item/{blogId}/g-tipping/tipped-users")
@chats.get("/g/s/item/{blogId}/g-tipping/tipped-users")
async def blog_global_tippers(
    request: Request, blogId: str, ndcId: int = 0, start: int = 0, size: int = 25
):
    from routers.blogs import get_blog_tiped_users_summary

    return await get_blog_tiped_users_summary(
        request=request, blogId=blogId, ndcId=ndcId, start=start, size=size
    )


"""
#подборка
{
  "featuredChatThreadList": [ChatThread, ...],  # Закрепленные чаты
  "liveChatThreadList": [ChatThread, ...],      # Активные лайв-чаты
  "normalLiveCategoryList": [LiveCategory, ...]  # Обычные категории лайв
}



ChatThread:
{
  "threadId": str,
  "title": str,
  "memberCount": int,
  "type": int,  # 1 = SR (screen room), 2 = VV (voice), 4 = video, 8 = audio2
  "thumbnail": str,  # YouTube URL или preview
  "hasYoutube": bool,
  "youtubeUrl": str  # Если есть YouTube stream
}

LiveCategory:
{
  "categoryId": int,
  "name": str,
  "icon": str
}


"""


@chats.get("/x{ndcId}/s/live-layer/speed-dial-public")
async def get_live_layer_chats(
    request: Request,
    ndcId: int = 0,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 5,
    v: int = 2,
):
    t1 = timestamp()
    from helpers.native_access import NativeAccess, NativeError

    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    if ndcId < 0 or start < 0 or not 1 <= size <= 100:
        return Errors.InvalidRequest()
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    try:
        access = NativeAccess()
        access.db = db
        trigger_uid = request.state.session["uid"]
        try:
            await access.account(trigger_uid, ndcId)
        except NativeError:
            return Errors.NotEnoughRights()
        table = db.get(f"x{ndcId}", "Chats")

        featured_query = {
            "featuredType": 5,
            "chatType": 2,
            "status": {"$nin": [5, 9, 10]},
            "bannedUids": {"$ne": trigger_uid},
            "$expr": {
                "$gt": [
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
                    int(t1 * 1000),
                ]
            },
        }

        featured_chats = [
            item
            async for item in table.find(featured_query)
            .sort([("featuredType", DESCENDING), ("featuredTime", DESCENDING)])
            .skip(start)
            .limit(size)
        ]

        trigger_uid = request.state.session.get("uid")
        featuredChatThreadList = [
            c
            for c in [
                await Chat.Info(
                    item["id"], trigger_uid=trigger_uid, connection=db, ndcId=ndcId
                )
                for item in featured_chats
            ]
            if c is not None
        ]
    finally:
        db.close()

    return Base.Answer(
        {
            "threadList": featuredChatThreadList,
            "liveLayerList": [],
            "playlistInThreadList": {},
            "userProfileListInThreadList": {},
        },
        spent_time=timestamp() - t1,
    )


async def _get_chatting_chat_ids(ndcId: int) -> list[str]:
    redis = get_redis()
    pattern = f"x{ndcId}:chat:*:chatting"
    chat_ids = []
    async for key in redis.scan_iter(pattern, count=2048):
        if isinstance(key, bytes):
            key = key.decode()
        # key: x{ndcId}:chat:{chatId}:chatting
        parts = key.split(":")
        if len(parts) >= 4:
            chat_ids.append(parts[2])
    return chat_ids


@chats.get("/g/s/live-layer/public-chats")
@chats.get("/x{ndcId}/s/live-layer/public-chats")
async def live_layer_public_chats(
    request: Request,
    ndcId: int = 0,
    start: int = 0,
    size: int = 20,
):
    from routers.live_detail import content_detail

    return await content_detail(request, "public-chats", ndcId, start, size)


# chat search
# /g/s/chat/thread/explore/search?q=Hello&size=25


@chats.get("/g/s/chat/thread/explore/search")
@chats.get("/x{ndcId}/s/chat/thread/explore/search")
async def user_search(
    request: Request,
    q: str = "",
    size: int = 25,
    pageToken: str | None = None,
    ndcId: int = 0,
):
    t1 = timestamp()
    size = size if 0 < size < 101 else 25

    start = parse_page_token(pageToken, 0)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Chats")
    query = {"chatType": 2, "title": {"$regex": regex_escape(q), "$options": "i"}}
    chats = [
        item
        async for item in table.find(query)
        .skip(start)
        .limit(size)
        .sort("timestamp", DESCENDING)
    ]
    threadList = [await Chat.Info(item["id"], db, ndcId=ndcId) for item in chats]
    if len(chats) > 0:
        answer = Base.Answer(
            {
                "threadListWrapper": {
                    "threadList": threadList,
                    "userInfoInThread": {
                        item["id"]: {"userProfileCount": 0, "userProfileList": []}
                        for item in chats
                    },
                    "paging": calculate_page_tokens(start, size, threadList),
                    "playlistInThreadList": {},
                },
                "communityInfoMapping": {},
            },
            spent_time=timestamp() - t1,
        )
        db.close()
        return answer
    else:
        db.close()
        return Base.Answer(
            {"messageList": [], "paging": {}}, spent_time=timestamp() - t1
        )


"""
{
  "categoryList": [
    {
      "threadCategory": {
        "categoryId": "some_id",
        "name": "Some category"
      },
      "threadListWrapper": {
        "paging": {},
        "playlistInThreadList": {},
        "threadList": [],
        "userInfoInThread": {}
      }
    }
  ],
  "communityInfoMapping": {}
}


"""


@chats.get("/g/s/chat/thread/explore/categories/{categoryId}")
@chats.get("/x{ndcId}/s/chat/thread/explore/categories/{categoryId}")
async def explore_chat_category(
    request: Request,
    categoryId: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 20,
    language: str = "en",
    pageToken: str | None = None,
    pagingType: str = "t",
):
    from helpers.chat_explore import get_category

    return await get_category(
        request, categoryId, ndcId, start, size, language, pageToken
    )


@chats.get("/g/s/chat/thread/explore/categories")
@chats.get("/x{ndcId}/s/chat/thread/explore/categories")
async def get_explore_chats(
    request: Request,
    ndcId: int = 0,
    threadPreviewSize: int = 20,
    language: str = "en",
    start: int = 0,
    size: int = 4,
    pageToken: str | None = None,
):
    from helpers.chat_explore import get_categories

    return await get_categories(
        request, ndcId, start, size, threadPreviewSize, language, pageToken
    )


@chats.get("/x{ndcId}/s/chat/thread/search")
@chats.get("/g/s/chat/thread/search")
async def chat_search(
    request: Request,
    ndcId: int = 0,
    q: str = "",
    action: int = 0,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t1 = timestamp()

    if pageToken:
        start = parse_page_token(pageToken, start)
    size = size if 0 < size < 101 else 25
    uid = request.state.session.get("uid")

    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Chats")
        query = {"memberList": uid}
        if q:
            query["title"] = {"$regex": regex_escape(q), "$options": "i"}

        threadCount = await table.count_documents(query)
        cursor = table.find(query).skip(start).limit(size)

        threadList = [
            await Chat.Info(item["id"], db, trigger_uid=uid, ndcId=ndcId)
            async for item in cursor
        ]
    finally:
        db.close()

    result = {
        "threadList": threadList,
        "communityInfoMapping": {},
        "threadCount": threadCount,
        "paging": calculate_page_tokens(start, size, threadList),
    }
    return Base.Answer(result, spent_time=timestamp() - t1)


# get chat info
# /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d


@chats.get("/g/s/chat/thread/{chatId}")
@chats.get("/x{ndcId}/s/chat/thread/{chatId}")
async def get_chat_info(chatId: str, request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    chat = await db.get(f"x{ndcId}", "Chats").find_one({"id": chatId})
    if not chat:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if not can_read(chat, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    thread = await Chat.Info(chat, connection=db, trigger_uid=trigger_uid, ndcId=ndcId)
    db.close()
    if not thread:
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    return Base.Answer(
        {"thread": thread},
        spent_time=timestamp() - t1,
    )


# vvchat permission precheck
# [POST] /g/s/chat/thread/{chatId}/vvchat-permission
@chats.post("/g/s/chat/thread/{chatId}/vvchat-permission")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/vvchat-permission")
async def vvchat_permission(
    request: Request,
    chatId: str,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")
    payload = request.state.json_body
    value = payload.get("vvChatJoinType") if isinstance(payload, dict) else None
    if type(value) is not int or value not in (1, 2, 3):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Chats")
        chat = await table.find_one({"id": chatId})
        if not chat or chat.get("status", 0) in (5, 9, 10):
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        account = await db.get(table="Users").find_one({"id": trigger_uid})
        member = await db.get(f"x{ndcId}", "Users").find_one({"id": trigger_uid})
        if (
            not account
            or not member
            or account.get("status", 0) in (5, 9, 10)
            or member.get("status", 0) in (5, 9, 10)
            or not can_write(chat, trigger_uid)
            or (
                trigger_uid != chat.get("hostId")
                and trigger_uid not in chat.get("cohostsIds", [])
                and chat.get("chatType") != 0
            )
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if Config.AGORA_ADMIN_ONLY_MODE and not UserRole.is_global_staff(
            account.get("role", 0)
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await table.update_one({"id": chatId}, {"$set": {"vvChatJoinType": value}})
        return Base.Answer(
            {
                "threadId": chatId,
                "ndcId": ndcId,
                "uid": trigger_uid,
                "vvChatJoinType": value,
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


async def chat_apply_bubble(
    request, t1: float, ndcId: int, data: dict, trigger_uid: str
):

    bubble_id = data.get("bubbleId")
    chatId = data.get("threadId")
    apply_to_all = int(data.get("applyToAll", 0)) == 1

    if not chatId and not apply_to_all:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    try:
        if bubble_id:
            owned = db.get(table="UserStoreItems")
            ownership = await owned.find_one(
                {
                    "uid": trigger_uid,
                    "objectType": StoreItemType.ChatBubble,
                    "objectId": bubble_id,
                }
            )
            if not ownership:
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        else:
            bubble_id = "85045ed8-b05b-40de-907e-ec886889d086"  # defaultBubbleId

        table = db.get(f"x{ndcId}", "Users")
        user = await table.find_one({"id": trigger_uid})
        if user is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        if apply_to_all:
            await table.update_one(
                {"id": trigger_uid},
                {"$set": {"bubbleId": bubble_id, "chatBubbles": {}}},
            )
        else:
            await table.update_one(
                {"id": trigger_uid},
                {"$set": {f"chatBubbles.{chatId}": bubble_id}},
            )

        """
		await owned.update_one(
			{"_id": ownership["_id"]},
			{"$set": {"isActivated": True}},
		)
		"""
    finally:
        db.close()

    return Base.Answer(spent_time=timestamp() - t1)


# edit chat
# [POST] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d


@chats.post("/g/s/chat/thread/{chatId}")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}")
@not_banned()
async def edit_chat(chatId: str, request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    data = request.state.json_body
    trigger_uid = request.state.session.get("uid")
    if chatId == "apply-bubble":
        return await chat_apply_bubble(request, t1, ndcId, data, trigger_uid)

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Chats")
    chat_info = await table.find_one({"id": chatId})

    if chat_info["hostId"] == trigger_uid or trigger_uid in chat_info.get(
        "cohostsIds", []
    ):
        ext = data.get("extensions", {})
        if not isinstance(ext, dict):
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        bg = ext.get("bm")
        if isinstance(bg, list):
            bg = bg[1] if len(bg) > 1 else None

        update_chat = {}
        if isinstance(data.get("content"), str):
            update_chat["description"] = data["content"][:2000]
        if isinstance(data.get("title"), str) and data["title"].strip():
            update_chat["title"] = data["title"][:100]
        # Only our own media hosts are kept; foreign links are ignored.
        if isinstance(data.get("icon"), str) and is_app_link(data["icon"]):
            update_chat["icon"] = data["icon"]
        if isinstance(bg, str) and is_app_link(bg):
            update_chat["background"] = bg

        update_chat.update(
            {
                "pinAnnouncement": ext.get("pinAnnouncement", False),
                "announcement": ext.get("announcement"),
            }
        )
        if "fansOnly" in ext:
            from helpers.fan_access import club_enabled

            update_chat["fansOnly"] = bool(
                ext["fansOnly"] is True
                and await club_enabled(db, ndcId, chat_info["hostId"])
            )

        if "publishToGlobal" in data:
            publish = data["publishToGlobal"]
            if type(publish) is not int or publish not in (0, 1):
                db.close()
                return Errors.InvalidRequest()
            if publish and (
                chat_info.get("chatType") != 2
                or update_chat.get("fansOnly", chat_info.get("fansOnly", False))
            ):
                db.close()
                return Errors.InvalidRequest()
            update_chat["publishToGlobal"] = publish
        if update_chat.get("fansOnly") is True:
            update_chat["publishToGlobal"] = 0

        if len(update_chat) > 1:
            await table.update_one({"id": chatId}, {"$set": update_chat})
            if "publishToGlobal" in update_chat:
                from helpers.chat_explore import sync_publication

                await sync_publication(
                    db, ndcId, chatId, update_chat["publishToGlobal"] == 1
                )

        answer = Base.Answer(
            {
                "thread": await Chat.Info(
                    chatId, trigger_uid=trigger_uid, connection=db, ndcId=ndcId
                )
            },
            spent_time=timestamp() - t1,
        )

        db.close()
        return answer

    else:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)


# set background
# [POST] /api/v1/g/s/chat/thread/.../member/.../background
@chats.post("/g/s/chat/thread/{chatId}/member/{uid}/background")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/member/{uid}/background")
@not_banned()
async def edit_background_chat(
    chatId: str,
    request: Request,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    data = request.state.json_body
    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Chats")
    chat_info = await table.find_one({"id": chatId})
    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if chat_info["hostId"] == trigger_uid or trigger_uid in chat_info.get(
        "cohostsIds", []
    ):
        bg = None

        if len(data.get("media", [])) > 2:
            bg = data["media"][1]
            if not is_app_link(bg):
                db.close()
                return Errors.InvalidMediaContent()

        elif data.get("mediaUploadValue"):
            value = data["mediaUploadValue"]
            if len(value) > Config.MAX_IMAGE_BASE64_SIZE:
                db.close()
                return Errors.BigMediaContent(timestamp() - t1, lang=request.state.lang)

            s3 = resource(
                service_name=Config.S3_SERVICE_NAME,
                aws_access_key_id=Config.S3_ACCESS_KEY,
                aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
                endpoint_url=Config.S3_ENDPOINT_URL,
            )
            image_bytes = b64decode(value)
            if len(image_bytes) > Config.MAX_IMAGE_FILE_SIZE:
                db.close()
                return Errors.BigMediaContent(timestamp() - t1, lang=request.state.lang)
            filetype = detect_file_ext(image_bytes[:128])
            if filetype is None:
                db.close()
                return Errors.InvalidMediaContent(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            filename = (
                Config.S3_IMAGES_FOLDER
                + "".join([choice(ascii_letters + digits) for _ in range(64)])
                + filetype
            )
            try:
                body = await image_for_upload(
                    image_bytes, filetype[1:], trigger_uid, db
                )
            except (ValueError, TypeError):
                db.close()
                return Errors.InvalidMediaContent(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            s3.Bucket(Config.S3_BUCKET_NAME).put_object(
                Key=filename, Body=body, ContentType="image/" + filetype[1:]
            )
            bg = Config.MEDIA_BASE_URL + filename

        if bg:
            await table.update_one({"id": chatId}, {"$set": {"background": bg}})

        answer = Base.Answer(
            {
                "thread": await Chat.Info(
                    chatId, trigger_uid=trigger_uid, connection=db, ndcId=ndcId
                )
            },
            spent_time=timestamp() - t1,
        )

        db.close()
        return answer

    return Errors.NotEnoughRights()


# delete chat
# [DELETE] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d


@chats.delete("/g/s/chat/thread/{chatId}")
@chats.delete("/x{ndcId}/s/chat/thread/{chatId}")
@not_banned()
async def delete_chat(chatId: str, request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    table = db.get(f"x{ndcId}", "Chats")
    chat_info = await table.find_one({"id": chatId})
    sensitive_table = db.get(table="Users")
    user = await sensitive_table.find_one({"id": trigger_uid})
    if chat_info["hostId"] == trigger_uid or (
        user and UserRole.is_global_staff(user.get("role", 0))
    ):
        await table.delete_one({"id": chatId})
        db.close()
        return Base.Answer()
    else:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)


# if chat exists + where user is


@chats.get("/g/s/chat/thread")
@chats.get("/x{ndcId}/s/chat/thread")
async def if_chat_exists(
    request: Request,
    type: str,
    q: str | None = None,
    size: int = 25,
    start: int = 0,
    ndcId: int = 0,
    stoptime: str | None = None,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session.get("uid")
    if type == "exist-single" and q:
        db = await Database().init()
        table = db.get(f"x{ndcId}", "Chats")
        query = {
            "chatType": 0,
            "$or": [
                {"memberList": {"$all": [uid, q]}},
                {"invitedList": {"$all": [uid, q]}},
                {"$and": [{"memberList": uid}, {"invitedList": q}]},
                {"$and": [{"memberList": q}, {"invitedList": uid}]},
            ],
        }
        req = await table.find_one(query)
        if req is not None:
            r = Base.Answer(
                {
                    "threadList": [
                        await Chat.Info(req["id"], db, trigger_uid=uid, ndcId=ndcId)
                    ]
                }
            )

            db.close()
            return r
        else:
            return Errors.MythicData(timestamp() - t1, lang=request.state.lang)
    elif type in ("exist-multi", "joined-me", "recent", "recent-chats"):
        size = size if 0 < size < 101 else 25
        if start < 0 or start > 10000:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        try:
            ids = parse_thread_ids(q) if type == "exist-multi" else None
            stop_ms = None
            if stoptime:
                cutoff = datetime.fromisoformat(stoptime.replace("Z", "+00:00"))
                stop_ms = int(
                    cutoff.replace(tzinfo=cutoff.tzinfo or UTC).timestamp() * 1000
                )
        except (ValueError, TypeError):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        db = await Database().init()
        try:
            rows = await recent_rows(
                db,
                uid,
                ndcId,
                ids,
                size,
                start,
                stop_ms,
                all_scopes=type != "joined-me",
            )
            items = [
                await Chat.Info(row, db, trigger_uid=uid, ndcId=scope)
                for scope, row, _ in rows
            ]
            return Base.Answer(
                {"threadList": items, "playlistInThreadList": {}},
                spent_time=timestamp() - t1,
            )
        finally:
            db.close()
    elif type == "public-all":
        size = size if 0 < size < 101 else 25

        db = await Database().init()
        table = db.get(f"x{ndcId}", "Chats")
        items = [
            await Chat.Info(item, db, trigger_uid=uid, ndcId=ndcId)
            async for item in table.find({"chatType": 2})
            .skip(start)
            .limit(size)
            .sort("lastMessageTimestamp", DESCENDING)
        ]

        db.close()
        return Base.Answer(
            {"threadList": items},
            spent_time=timestamp() - t1,
        )
    elif type == "public-disabled":
        # Public chats hidden by moderators (status 9): staff-only list of the Advanced menu.
        size = size if 0 < size < 101 else 25

        db = await Database().init()
        try:
            from routers.moderation_tools import check_rights

            allowed, _ = await check_rights(db, uid, ndcId)
            if not allowed:
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            table = db.get(f"x{ndcId}", "Chats")
            items = [
                await Chat.Info(item, db, trigger_uid=uid, ndcId=ndcId)
                async for item in table.find({"chatType": 2, "status": 9})
                .skip(start)
                .limit(size)
                .sort("lastMessageTimestamp", DESCENDING)
            ]
            return Base.Answer({"threadList": items}, spent_time=timestamp() - t1)
        finally:
            db.close()
    elif type == "public-keyword":
        size = size if 0 < size < 101 else 25

        db = await Database().init()
        table = db.get(f"x{ndcId}", "Chats")
        query = {"chatType": 2, "title": {"$regex": regex_escape(q), "$options": "i"}}
        items = [
            await Chat.Info(item, db, trigger_uid=uid, ndcId=ndcId)
            async for item in table.find(query)
            .skip(start)
            .limit(size)
            .sort("timestamp", DESCENDING)
        ]

        db.close()
        return Base.Answer(
            {"threadList": items},
            spent_time=timestamp() - t1,
        )
    else:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)


# create chat
# /g/s/chat/thread


@chats.post("/g/s/chat/thread")
@chats.post("/x{ndcId}/s/chat/thread")
@turtlelimiter(limit=1, period=TurtleTime.minute, tag="create-chat")
@strike_check
@not_banned()
async def create_chat(request: Request, ndcId: int = 0):
    t1 = timestamp()

    data = request.state.json_body
    chatType = data.get("type")
    if type(chatType) is not int:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    inviteeUids = data.get("inviteeUids") or []
    if not isinstance(inviteeUids, list) or not all(
        isinstance(uid, str) for uid in inviteeUids
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session.get("uid")
    if chatType == ChatType.Private and (inviteeUids == [] or len(inviteeUids) != 1):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if chatType == ChatType.PrivateGroup and inviteeUids == []:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    if inviteeUids:
        blocked_by = await db.get(table="Users").find_one(
            {"id": {"$in": inviteeUids}, "blockedUidList": trigger_uid}
        )
        trigger_row = await db.get(table="Users").find_one({"id": trigger_uid})
        if blocked_by and not UserRole.is_global_staff(trigger_row.get("role", 0)):
            db.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    table = db.get(f"x{ndcId}", "Chats")

    if chatType == ChatType.Private:
        query = {
            "chatType": ChatType.Private,
            "$or": [
                {"memberList": {"$all": [trigger_uid] + inviteeUids}},
                {"invitedList": {"$all": [trigger_uid] + inviteeUids}},
            ],
        }
        req = await table.find_one(query)
    else:
        req = None

    if req is not None:
        chatId = req["id"]
        chatObj = req
    else:
        chatId = str(uuid4())
        if chatType == ChatType.Public:
            extensions = data.get("extensions") or {}
            if not isinstance(extensions, dict):
                db.close()
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            bm = extensions.get("bm") or [None, None]
            bg = bm[1] if len(bm) > 1 else None
            chatObj = ModelFabric.Construct(
                Community.Chats,
                chatType=chatType,
                id=chatId,
                hostId=trigger_uid,
                invitedList=inviteeUids,
                memberList=[trigger_uid],
                background=(
                    bg
                    if isinstance(bg, str)
                    else "https://media.altamino.top/default-chat-room-background/10_00.png"
                ),
                title=data.get("title", "Unnamed chat"),
                description=data.get("content", ""),
                icon=data.get("icon"),
            )
            if (extensions or {}).get("fansOnly") is True:
                from helpers.fan_access import club_enabled

                if await club_enabled(db, ndcId, trigger_uid):
                    chatObj["fansOnly"] = True
        else:
            chatObj = ModelFabric.Construct(
                Community.Chats,
                chatType=chatType,
                id=chatId,
                hostId=trigger_uid,
                invitedList=inviteeUids,
                memberList=[trigger_uid],
            )
    # The creator must have a profile in this community; a chat whose host has no
    # profile breaks Chat.Info for every member.
    creator_profile = await db.get(f"x{ndcId}", "Users").find_one(
        {"id": trigger_uid}, {"_id": 1}
    )
    if creator_profile is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    await table.insert_one(chatObj)

    lastMsgId = str(uuid4())
    messages = [
        ModelFabric.Construct(
            Community.Message,
            messageId=lastMsgId,
            authorId=trigger_uid,
            messageType=103,
        )
    ]
    if data.get("initialMessageContent"):
        lastMsgId = str(uuid4())
        messages.append(
            ModelFabric.Construct(
                Community.Message,
                messageId=lastMsgId,
                authorId=trigger_uid,
                messageType=0,
                content=data["initialMessageContent"],
            )
        )

    xndc_users = db.get(f"x{ndcId}", "Users")
    history = db.get(f"x{ndcId}", f"_Chat:{chatId}")
    await history.insert_many(messages)
    await table.update_one(
        {"id": chatId},
        {
            "$set": {
                "lastMessageId": lastMsgId,
                "lastMessageTimestamp": messages[-1]["timestamp"],
                f"lastReadedList.{trigger_uid}": messages[-1]["createdTime"],
            }
        },
    )

    chatInfo_obj = await Chat.Info(
        chatId, db, trigger_uid=trigger_uid, xndc_users=xndc_users, ndcId=ndcId
    )

    messages_obj = []

    for message in messages:
        user = await xndc_users.find_one({"id": message["authorId"]}) or {}

        globalBubbleId = user.get("bubbleId")
        chatBubbleId = user.get("chatBubbles", {}).get(chatId)

        bubbleId = chatBubbleId or globalBubbleId
        bubbleVersion = None

        if bubbleId:
            bubbles_table = db.get(table="ChatBubbles")
            bubble = await bubbles_table.find_one({"bubbleId": bubbleId}) or {}
            bubbleVersion = bubble.get("version", 1)

        messages_obj.append(
            await Chat.LongMessage(
                message,
                chatId,
                xndc_users,
                history_table=table,
                ndcId=ndcId,
                chatBubbleVersion=bubbleVersion,
                chatBubbleId=bubbleId,
            )
        )

    # -----

    users = db.get(f"x{ndcId}", "Users")
    g_users = db.get(table="Users")
    row2 = await users.find_one({"id": trigger_uid})

    if row2 is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    global_row = await g_users.find_one({"id": trigger_uid})

    if global_row:
        if not row2.get("tagList"):
            global_tag_list = global_row.get("tagList")
            if global_tag_list:
                row2["tagList"] = global_tag_list

        if "isTeamMember" in global_row:
            row2["isTeamMember"] = global_row["isTeamMember"]

        if "isVerified" in global_row:
            row2["isVerified"] = global_row["isVerified"]
        if global_row.get("status", 0) in [9, 10]:
            row2["status"] = global_row["status"]
        if global_row.get("extensions", {}).get("__disabledLevel__"):
            row2["extensions"]["__disabledLevel__"] = global_row["extensions"][
                "__disabledLevel__"
            ]

        if ndcId == 0:
            row2 = global_row | row2

    async with await StoreService.create(trigger_uid, ndcId) as svc:
        row2["iconFrame"] = await svc.frame_icon(row2.get("frameId"))

    inviter = User.GetUserInfo(
        row2, triggerUserId=trigger_uid, extensions=row2.get("extensions"), ndcId=ndcId
    )

    if data.get("inviteeUids", []):
        asyncio.get_event_loop().create_task(
            send_admin_ws(
                {
                    "ndcId": ndcId,
                    "threadId": chatId,
                    "inviter": inviter,
                    "threadType": data["type"],
                },
                data["inviteeUids"],
                ApiBroadcastType.InviteChatPush,
            )
        )

    db.close()
    return Base.Answer(
        {"thread": chatInfo_obj, "messageList": messages_obj},
        spent_time=timestamp() - t1,
    )


# get chat history
# /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/message?pagingType=t&size=25


@chats.get("/g/s/chat/thread/{chatId}/message")
@chats.get("/x{ndcId}/s/chat/thread/{chatId}/message")
async def get_chat_messages(
    request: Request, chatId: str, size: int = 25, pageToken: str = None, ndcId: int = 0
):
    t1 = timestamp()

    size = size if 0 < size < 101 else 25

    # parse page token
    start = parse_page_token(pageToken, 0)

    db = await Database().init()

    chat_info = await db.get(f"x{ndcId}", "Chats").find_one({"id": chatId})
    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session.get("uid")

    if not can_read(chat_info, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    if not await can_use_fans_chat(
        db,
        ndcId,
        chat_info,
        trigger_uid,
    ):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    table = db.get(f"x{ndcId}", f"_Chat:{chatId}")
    messages = [
        item
        async for item in table.find()
        .skip(start)
        .limit(size)
        .sort("timestamp", DESCENDING)
    ]
    import asyncio

    from helpers.history_lookup import PageLookup

    author_ids = [m["authorId"] for m in messages]
    reply_ids = []
    for message in messages:
        ext = message.get("extensions")
        reply_id = ext.get("replyMessageId") if isinstance(ext, dict) else None
        if (
            isinstance(reply_id, str)
            and len(reply_id) <= 100
            and reply_id != message.get("messageId")
        ):
            reply_ids.append(reply_id)
    reply_lookup = await PageLookup.load(table, "messageId", reply_ids)
    reply_authors = []
    for reply_id in set(reply_ids):
        reply = await reply_lookup.find_one({"messageId": reply_id})
        if reply and isinstance(reply.get("authorId"), str):
            reply_authors.append(reply["authorId"])
    xndc_users, global_user = await asyncio.gather(
        PageLookup.load(
            db.get(f"x{ndcId}", "Users"),
            "id",
            author_ids + reply_authors,
            CHAT_FIELDS,
        ),
        PageLookup.load(db.get(table="Users"), "id", author_ids, CHAT_GLOBAL_FIELDS),
    )
    bubble_ids = []
    for uid in set(author_ids):
        user = await xndc_users.find_one({"id": uid}) or {}
        bubble_id = user.get("chatBubbles", {}).get(chatId) or user.get("bubbleId")
        if bubble_id:
            bubble_ids.append(bubble_id)
    bubbles_table = await PageLookup.load(
        db.get(table="ChatBubbles"),
        "bubbleId",
        bubble_ids,
        {"bubbleId": 1, "version": 1},
    )
    messageList = []
    frame_cache = {}

    for message in messages:
        user = await xndc_users.find_one({"id": message["authorId"]}) or {}

        globalBubbleId = user.get("bubbleId")
        chatBubbleId = user.get("chatBubbles", {}).get(chatId)

        bubbleId = chatBubbleId or globalBubbleId
        bubbleVersion = None

        if bubbleId:
            bubble = await bubbles_table.find_one({"bubbleId": bubbleId}) or {}
            bubbleVersion = bubble.get("version", 1)

        messageList.append(
            await Chat.LongMessage(
                message,
                chatId,
                xndc_users,
                history_table=reply_lookup,
                ndcId=ndcId,
                chatBubbleVersion=bubbleVersion,
                chatBubbleId=bubbleId,
                global_user=global_user,
                frame_cache=frame_cache,
            )
        )

    from routers.reactions import message_summaries

    summaries = await message_summaries(
        db,
        ndcId,
        chatId,
        [m.get("messageId") for m in messages],
        request.state.session.get("uid"),
    )
    for item in messageList:
        summary = summaries.get(item.get("messageId"))
        if summary and isinstance(item, dict):
            item["extensions"] = {
                **(item.get("extensions") or {}),
                "reactionSummary": summary,
            }

    if len(messages) > 0:
        answer = Base.Answer(
            {
                "messageList": messageList,
                "paging": calculate_page_tokens(start, size, messageList),
            },
            spent_time=timestamp() - t1,
        )
        db.close()
        return answer
    else:
        db.close()
        return Base.Answer(
            {"messageList": [], "paging": {}}, spent_time=timestamp() - t1
        )


# send message
# /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/message

CALL_STATE_MESSAGE_TYPES = list(range(52, 61))
YTV_VALUE = re.compile(r"ytv://[A-Za-z0-9_-]{11}")


@chats.post("/g/s/chat/thread/{chatId}/message")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/message")
@chat_send_limiter
@strike_check
@not_banned()
async def send_message(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")

    try:
        video_upload = (
            await multipart_video(request) if is_chat_upload(request) else None
        )
        data = video_upload.data if video_upload else request.state.json_body
        if (
            data.get("mediaType") == 103
            and not data.get("mediaUploadValue")
            and isinstance(data.get("mediaValue"), str)
        ):
            # the app sends YouTube messages as mediaValue = "ytv://<id>" (nothing to upload)
            data["mediaUploadValue"] = data["mediaValue"]
        if data.get("mediaType") == 103 and not YTV_VALUE.fullmatch(
            str(data.get("mediaUploadValue", ""))
        ):
            raise ValueError("bad youtube value")
        allowed_types = [0, 2, 3, 4] + CALL_STATE_MESSAGE_TYPES
        is_call_state = data["type"] in CALL_STATE_MESSAGE_TYPES
        if (
            (data["type"] not in allowed_types)
            or (
                not is_call_state
                and data.get("mediaType")
                and data["mediaType"] != 113
                and (not data.get("mediaUploadValue"))
                and not video_upload
                and not (data["type"] == 4 and isinstance(data.get("mediaValue"), str))
            )
            or (
                not is_call_state
                and data.get("mediaType", 0) == 103
                and (
                    not data.get("mediaUploadValue", "").startswith("ytv://")
                    or data["type"] != 0
                )
            )
            or (
                not is_call_state
                and data.get("mediaType", 0) == 110
                and data["type"] != 2
            )
            or (
                not is_call_state
                and data["type"] != 0
                and data["type"] != 4
                and data.get("content") is not None
            )
            or (
                not is_call_state
                and data["type"] == 3
                and not isinstance(data.get("stickerId"), str)
            )
            or (
                not is_call_state
                and data["type"] == 0
                and data.get("mediaType", 0) == 0
                and not isinstance(data.get("content"), str)
            )
            or (
                data["type"] == 4
                and (
                    (
                        video_upload is None
                        and not isinstance(data.get("mediaValue"), str)
                    )
                    or data.get("mediaType") not in (102, 123)
                    or (
                        data.get("content") is not None
                        and not isinstance(data["content"], str)
                    )
                )
            )
        ):
            raise Exception()
    except Exception:
        return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    chat = db.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})

    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    staff = [chat_info["hostId"]] + chat_info.get("cohostsIds", [])
    if chat_info["isViewMode"] and trigger_uid not in staff:
        db.close()
        return Errors.ViewModeEnabled(timestamp() - t1, lang=request.state.lang)

    if not can_write(chat_info, trigger_uid):
        db.close()
        return Errors.UserNotJoined(timestamp() - t1, lang=request.state.lang)

    # A blocked pair cannot message each other in a private chat.
    if chat_info.get("chatType") == ChatType.Private:
        from helpers.constraint_decorator import blocked_between

        for other in chat_info.get("memberList", []):
            if other != trigger_uid and await blocked_between(db, trigger_uid, other):
                db.close()
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    if not await can_use_fans_chat(db, ndcId, chat_info, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    if data.get("content"):
        if len(data["content"]) > Config.MAX_TEXT_SIZE:
            db.close()
            return Errors.BigMessage(timestamp() - t1, lang=request.state.lang)

    try:
        extensions = validate_extensions(
            data.get("extensions"), data["type"], data.get("mediaType", 0)
        )
    except (ValueError, TypeError, AttributeError):
        db.close()
        return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)
    # Owner-configured chat controls. Host/cohosts retain ordinary moderation
    # privileges; call signalling is not a chat message and is unaffected.
    if (
        not is_call_state
        and trigger_uid not in staff
        and chat_info.get("chatType") == 2
    ):
        timeout = (chat_info.get("projectTimeouts") or {}).get(trigger_uid, 0)
        if type(timeout) is int and timeout > timestamp():
            db.close()
            return Base.Answer(
                api_status_code=403,
                api_message=f"Chat timeout: {int(timeout - timestamp()) + 1} seconds remaining",
                html_status_code=403,
            )
        if chat_info.get("projectMediaLocked") is True and (
            video_upload
            or data.get("type") in (2, 3, 4)
            or data.get("mediaType", 0) != 0
            or data.get("mediaValue")
            or data.get("mediaUploadValue")
            or data.get("stickerId")
            or extensions.get("linkSnippetList")
        ):
            db.close()
            return Base.Answer(
                api_status_code=403,
                api_message="Media is disabled in this chat",
                html_status_code=403,
            )
        seconds = chat_info.get("projectSlowSeconds", 0)
        if type(seconds) is int and seconds in (5, 10, 15, 30, 60, 120):
            if not await get_redis().set(
                f"project:slow:{ndcId}:{chatId}:{trigger_uid}", "1", ex=seconds, nx=True
            ):
                db.close()
                return Base.Answer(
                    api_status_code=219,
                    api_message=f"Slow mode: wait {seconds} seconds between messages",
                    html_status_code=429,
                )
    from helpers.chat_persona import attach_persona

    extensions = await attach_persona(db, ndcId, chat_info, trigger_uid, extensions)

    if video_upload:
        uploaded_keys = []
        try:
            details = video_info(video_upload.video)
            cover = cover_image(video_upload.cover)
            if cover is not None and await bbnonsfw_manual_check(cover):
                db.close()
                return Errors.NSFWContent(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            s3 = resource(
                service_name=Config.S3_SERVICE_NAME,
                aws_access_key_id=Config.S3_ACCESS_KEY,
                aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
                endpoint_url=Config.S3_ENDPOINT_URL,
            )
            bucket = s3.Bucket(Config.S3_BUCKET_NAME)
            video_key = Config.S3_UPLOADS_FOLDER + "videos/" + str(uuid4()) + ".mp4"
            bucket.put_object(
                Key=video_key, Body=video_upload.video, ContentType="video/mp4"
            )
            uploaded_keys.append(video_key)
            mediaLink = Config.MEDIA_BASE_URL + video_key
            details.pop("width", None)
            details.pop("height", None)
            if cover is not None:
                cover_key = Config.S3_IMAGES_FOLDER + str(uuid4()) + ".jpg"
                bucket.put_object(Key=cover_key, Body=cover, ContentType="image/jpeg")
                uploaded_keys.append(cover_key)
                details["coverImage"] = Config.MEDIA_BASE_URL + cover_key
            # This is the native ChatMessage.getVideoInfo()/setVideoInfo key.
            # Never preserve a client-supplied external cover or fake duration.
            extensions["videoExtensions"] = details
        except Exception:
            for key in uploaded_keys:
                try:
                    bucket.Object(key).delete()
                except Exception:
                    pass
            db.close()
            return Errors.InvalidMediaContent(
                spent_time=timestamp() - t1, lang=request.state.lang
            )
    elif data["type"] == 4:
        details = await media_video.uploaded(db, trigger_uid, data.get("mediaValue"))
        if details is None:
            db.close()
            return Errors.InvalidMediaContent(
                spent_time=timestamp() - t1, lang=request.state.lang
            )
        mediaLink = data["mediaValue"]
        details.pop("width", None)
        details.pop("height", None)
        extensions["videoExtensions"] = details
    elif data.get("mediaUploadValue"):
        try:
            limit = (
                Config.MAX_IMAGE_BASE64_SIZE
                if data.get("mediaType") == 100
                else Config.MAX_FILE_SIZE
            )
            if len(data.get("mediaUploadValue")) > limit:
                db.close()
                return Errors.BigMediaContent(timestamp() - t1, lang=request.state.lang)
            s3 = resource(
                service_name=Config.S3_SERVICE_NAME,
                aws_access_key_id=Config.S3_ACCESS_KEY,
                aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
                endpoint_url=Config.S3_ENDPOINT_URL,
            )
            if data["mediaType"] == 100:
                image_bytes = b64decode(data["mediaUploadValue"])
                if len(image_bytes) > Config.MAX_IMAGE_FILE_SIZE:
                    db.close()
                    return Errors.BigMediaContent(
                        timestamp() - t1, lang=request.state.lang
                    )
                filetype = detect_file_ext(image_bytes)
                if filetype is None:
                    return Errors.InvalidMediaContent(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )

                if await bbnonsfw_manual_check(image_bytes):
                    return Errors.NSFWContent(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )

                filename = (
                    Config.S3_IMAGES_FOLDER
                    + "".join([choice(ascii_letters + digits) for _ in range(64)])
                    + filetype
                )
                try:
                    body = await image_for_upload(
                        image_bytes, filetype[1:], trigger_uid, db
                    )
                except (ValueError, TypeError):
                    db.close()
                    return Errors.InvalidMediaContent(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )
                s3.Bucket(Config.S3_BUCKET_NAME).put_object(
                    Key=filename, Body=body, ContentType="image/" + filetype[1:]
                )
                mediaLink = Config.MEDIA_BASE_URL + filename
            elif data["mediaType"] == 110:
                audio_bytes = b64decode(data["mediaUploadValue"])
                # Only real audio is stored; the container decides the extension.
                kind = detect_audio(audio_bytes[:16])
                if kind is None:
                    db.close()
                    return Errors.InvalidMediaContent(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )
                audio_ext, audio_type = kind
                filename = (
                    Config.S3_VOICES_FOLDER
                    + "".join([choice(ascii_letters + digits) for _ in range(64)])
                    + audio_ext
                )
                extensions = extensions | {
                    "duration": await asyncio.to_thread(
                        audio_duration, audio_bytes, audio_ext
                    )
                }
                await asyncio.to_thread(
                    s3.Bucket(Config.S3_BUCKET_NAME).put_object,
                    Key=filename,
                    Body=audio_bytes,
                    ContentType=audio_type,
                )
                mediaLink = Config.MEDIA_BASE_URL + filename
            elif data["mediaType"] == 103:
                ytv = data.get("mediaUploadValue", "ytv://dQw4w9WgXcQ")
                mediaLink = (
                    ytv if isinstance(ytv, str) and YTV_VALUE.fullmatch(ytv) else None
                )
            else:
                mediaLink = None
        except Exception as e:
            print("send message media failed:", type(e).__name__)
            db.close()
            return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)
    else:
        mediaLink = None

    # link snippet
    # it's bugged so for now we ignore it
    """
	if (
		data.get("extensions", {}).get("linkSnippetList")
		and len(data["extensions"]["linkSnippetList"]) >= 1
	):
		linksnippet = data["extensions"]["linkSnippetList"][0]
		s3 = resource(
			service_name=Config.S3_SERVICE_NAME,
			aws_access_key_id=Config.S3_ACCESS_KEY,
			aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
			endpoint_url=Config.S3_ENDPOINT_URL,
		)
		image_bytes = b64decode(linksnippet["mediaUploadValue"])
		filetype = detect_file_ext(image_bytes)
		if filetype is None:
			return Errors.InvalidMediaContent(spent_time=timestamp()-t1, lang=request.state.lang)
		filename = (
			Config.S3_IMAGES_FOLDER
			+ "".join([choice(ascii_letters + digits) for _ in range(64)])
			+ filetype
		)
		body = ImageTools.compress(image_bytes, filetype[1:])
		s3.Bucket(Config.S3_BUCKET_NAME).put_object(Key=filename, Body=body)
		mediaLink = Config.MEDIA_BASE_URL + filename
		del data["extensions"]["linkSnippetList"]
		data["extensions"]["linkSnippetList"] = [
			{
				"body": None,
				"title": None,
				"favicon": None,
				"source": None,
				"link": linksnippet["link"],
				"deepLink": None,
				"mediaList": [[100, mediaLink, None]],
			}
		]
	"""

    if data.get("replyMessageId"):
        extensions.update({"replyMessageId": data["replyMessageId"]})

    if data.get("stickerId"):
        if data["stickerId"][2:].isdigit() or is_hex_str(
            data["stickerId"][2:], limited_to=8
        ):
            extensions.update(Chat.InternalSticker(data["stickerId"][2:]))
            data["mediaType"] = 113
            mediaLink = f"ndcsticker://{data['stickerId']}"
        elif data["stickerId"].startswith("e/"):
            extensions.update(Chat.InternalSticker(data["stickerId"]))
            data["mediaType"] = 113
            mediaLink = f"ndcsticker://{data['stickerId']}"
        else:
            # custom sticker: own pack, an owned pack or this community's shared pack
            from routers.personal_stickers import resolve_chat_sticker

            sticker = await resolve_chat_sticker(
                db, ndcId, trigger_uid, data["stickerId"]
            )
            if not sticker:
                db.close()
                return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)
            extensions.update({"sticker": sticker})
            data["mediaType"] = 113
            mediaLink = sticker["icon"]
        """
        else:
            print("invalid stickerId:", data["stickerId"])
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )"""

    # Exact plain-text dice commands only; all native membership, ban, view-only,
    # fan-access and rate-limit checks above have already passed.
    from helpers.chat_dice import command, result_message

    dice = command(data)
    if dice is not None:
        profile = await db.get(f"x{ndcId}", "Users").find_one({"id": trigger_uid}) or {}
        if not profile.get("nickname"):
            profile = await db.get(table="Users").find_one({"id": trigger_uid}) or {}
        lang = data.get("altaminoDiceLanguage")
        if not isinstance(lang, str) or lang not in ("pt", "es", "en", "fr"):
            lang = request.state.lang
        data["content"] = result_message(dice, profile.get("nickname", "User"), lang)
        data["type"] = (
            200  # Custom info row; legacy clients retain readable fallback content.
        )
        extensions = {}  # Never allow mentions, reply markup or persona to alter an official result.

    messageId = str(uuid4())
    xndc_users = db.get(f"x{ndcId}", "Users")
    global_user = db.get(table="Users")
    table = db.get(f"x{ndcId}", f"_Chat:{chatId}")
    message = ModelFabric.Construct(
        Community.Message,
        messageId=messageId,
        authorId=trigger_uid,
        messageType=data["type"],
        clientRefId=data.get("clientRefId", 0),
        content=data.get("content"),
        extensions=extensions,
        mediaType=data.get("mediaType") or 0,
        mediaValue=mediaLink,
    )
    await table.insert_one(message)
    await chat.update_one(
        {"id": chatId},
        {
            "$set": {
                "lastMessageId": messageId,
                "lastMessageTimestamp": message["timestamp"],
                f"lastReadedList.{trigger_uid}": message["createdTime"],
            }
        },
    )

    user_table = db.get(f"x{ndcId}", "Users")
    user = await user_table.find_one({"id": trigger_uid}) or {}

    globalBubbleId = user.get("bubbleId")
    chatBubbleId = user.get("chatBubbles", {}).get(chatId)

    bubbleId = chatBubbleId or globalBubbleId
    bubbleVersion = None

    if bubbleId:
        bubbles_table = db.get(table="ChatBubbles")
        bubble = await bubbles_table.find_one({"bubbleId": bubbleId}) or {}
        bubbleVersion = bubble.get("version", 1)
    messageObj = await Chat.LongMessage(
        message,
        chatId,
        xndc_users,
        ndcId=ndcId,
        chatBubbleId=bubbleId,
        chatBubbleVersion=bubbleVersion,
        global_user=global_user,
    )
    from helpers.profile_badges import project_payload

    await project_payload(db, messageObj, request.state.lang, ndc_id=ndcId)
    answer = Base.Answer({"message": messageObj}, spent_time=timestamp() - t1)

    ws_send_obj = {
        "t": 1000,
        "o": {
            "ndcId": ndcId,
            "chatMessage": messageObj,
            "alertOption": 1,
            "membershipStatus": 1,
        },
    }
    target = chat_info.get("memberList", []) + chat_info.get("invitedList", [])
    asyncio.get_event_loop().create_task(send_admin_ws(ws_send_obj, target))

    alert_options = chat_info.get("alertOptions", {})
    mentioned_uids = [
        m.get("uid")
        for m in extensions.get("mentionedArray", [])
        if isinstance(m, dict)
    ]
    notify_targets = []
    for usr in target:
        if usr == trigger_uid:
            continue
        alert = alert_options.get(usr, 1)
        if alert == 2 and usr not in mentioned_uids:
            continue
        notify_targets.append(usr)

    if notify_targets:
        asyncio.get_event_loop().create_task(
            send_admin_ws(
                {
                    "ndcId": ndcId,
                    "threadId": chatId,
                    "messageType": data["type"],
                    "content": preview_content(data.get("content")),
                    "author": messageObj["author"],
                },
                notify_targets,
                ApiBroadcastType.ChatMessagePush,
            )
        )
        asyncio.get_event_loop().create_task(
            PushProcessor.SendToUsers(
                notify_targets,
                Push.ChatMessage(chat_info, message, messageObj["author"], ndcId),
                ndcId,
            )
        )

    db.close()
    return answer


# get message
# GET /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/message/3c10a84c-c9af-4ab1-84fe-ea0c8d5f2f0f


@chats.get("/g/s/chat/thread/{chatId}/message/{messageId}")
@chats.get("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}")
async def get_message(request: Request, chatId: str, messageId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    chat_table = db.get(f"x{ndcId}", "Chats")
    chat_info = await chat_table.find_one({"id": chatId})

    if not chat_info:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if not can_read(chat_info, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    if not await can_use_fans_chat(db, ndcId, chat_info, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    message_table = db.get(f"x{ndcId}", f"_Chat:{chatId}")
    message_data = await message_table.find_one({"messageId": messageId})

    if not message_data:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    xndc_users = db.get(f"x{ndcId}", "Users")

    user = await xndc_users.find_one({"id": message_data["authorId"]}) or {}

    globalBubbleId = user.get("bubbleId")
    chatBubbleId = user.get("chatBubbles", {}).get(chatId)

    bubbleId = chatBubbleId or globalBubbleId
    bubbleVersion = None

    if bubbleId:
        bubbles_table = db.get(table="ChatBubbles")
        bubble = await bubbles_table.find_one({"bubbleId": bubbleId}) or {}
        bubbleVersion = bubble.get("version", 1)

    message_obj = await Chat.LongMessage(
        message_data,
        chatId,
        xndc_users,
        history_table=message_table,
        ndcId=ndcId,
        chatBubbleVersion=bubbleVersion,
        chatBubbleId=bubbleId,
    )

    answer = Base.Answer({"message": message_obj}, spent_time=timestamp() - t1)
    db.close()
    return answer


# delete message
# DELETE /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/message/3c10a84c-c9af-4ab1-84fe-ea0c8d5f2f0f


@chats.delete("/g/s/chat/thread/{chatId}/message/{messageId}")
@chats.post("/g/s/chat/thread/{chatId}/message/{messageId}/{admin}")
@chats.delete("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}/{admin}")
@not_banned()
async def delete_message(
    request: Request, chatId: str, messageId: str, ndcId: int = 0, admin: str = ""
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")
    work = False

    db = await Database().init()
    chat = db.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    table = db.get(f"x{ndcId}", f"_Chat:{chatId}")
    original_message = await table.find_one({"messageId": messageId})
    if not original_message:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if admin.lower() == "admin":  # note: looks stupid
        xndc_users = db.get(f"x{ndcId}", "Users")

        user = await xndc_users.find_one({"id": trigger_uid})
        if user and user.get("role", 0) in [100, 101, 102, 250, 251, 555]:
            await table.delete_one({"messageId": messageId})

            # todo add it to moderation logs maybe?

            db.close()
            return Base.Answer(spent_time=timestamp() - t1)

    if not can_write(chat_info, trigger_uid):
        db.close()
        return Errors.UserNotJoined(timestamp() - t1, lang=request.state.lang)

    if original_message["authorId"] != trigger_uid:
        if not is_staff(chat_info, trigger_uid):
            db.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        work = True
    else:
        work = True

    if work:
        # Deleted messages keep no attachments or service metadata behind.
        await table.update_one(
            {"messageId": messageId},
            {
                "$set": {
                    "content": None,
                    "messageType": 100,
                    "mediaValue": None,
                    "mediaUploadValue": None,
                    "extensions": {},
                }
            },
        )
        private_id = (
            (original_message.get("extensions") or {}).get("viewOnce") or {}
        ).get("id")
        if private_id:
            from helpers.view_once import COLLECTION

            await db.get(table=COLLECTION).delete_one(
                {
                    "_id": private_id,
                    "ndcId": ndcId,
                    "threadId": chatId,
                    "messageId": messageId,
                }
            )

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@chats.post("/g/s/chat/thread/{chatId}/message/{messageId}")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/message/{messageId}")
@turtlelimiter(limit=5, period=TurtleTime.second, tag="edit-message")
@not_banned()
async def edit_message(
    request: Request,
    chatId: str,
    messageId: str,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")

    try:
        data = request.state.json_body
        if not isinstance(data.get("content"), str) or not data["content"].strip():
            raise Exception()
    except Exception:
        return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)

    if len(data["content"]) > Config.MAX_TEXT_SIZE:
        return Errors.BigMessage(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    chat = db.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})

    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if not can_write(chat_info, trigger_uid):
        db.close()
        return Errors.UserNotJoined(timestamp() - t1, lang=request.state.lang)

    message_table = db.get(f"x{ndcId}", f"_Chat:{chatId}")
    message = await message_table.find_one({"messageId": messageId})

    if not message:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if message["authorId"] != trigger_uid:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    if message.get("messageType") == 100:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if (
        message.get("messageType") != 0
        or message.get("mediaType", 0) != 0
        or (message.get("extensions") or {}).get("viewOnce")
    ):
        db.close()
        return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)

    edited_time = datetime.utcnow()

    await message_table.update_one(
        {"messageId": messageId},
        {
            "$set": {
                "content": data["content"],
                "isEdited": True,
                "editedTime": edited_time,
            }
        },
    )

    updated_message = await message_table.find_one({"messageId": messageId})

    xndc_users = db.get(f"x{ndcId}", "Users")
    global_user = db.get(table="Users")

    user_table = db.get(f"x{ndcId}", "Users")
    user = await user_table.find_one({"id": trigger_uid}) or {}
    globalBubbleId = user.get("bubbleId")
    chatBubbleId = user.get("chatBubbles", {}).get(chatId)
    bubbleId = chatBubbleId or globalBubbleId
    bubbleVersion = None
    if bubbleId:
        bubbles_table = db.get(table="ChatBubbles")
        bubble = await bubbles_table.find_one({"bubbleId": bubbleId}) or {}
        bubbleVersion = bubble.get("version", 1)

    messageObj = await Chat.LongMessage(
        updated_message,
        chatId,
        xndc_users,
        ndcId=ndcId,
        chatBubbleId=bubbleId,
        chatBubbleVersion=bubbleVersion,
        global_user=global_user,
    )

    from helpers.profile_badges import project_payload

    await project_payload(db, messageObj, request.state.lang, ndc_id=ndcId)
    answer = Base.Answer({"message": messageObj}, spent_time=timestamp() - t1)

    ws_send_obj = {
        "t": 1000,
        "o": {
            "ndcId": ndcId,
            "chatMessage": messageObj,
            "alertOption": 0,
            "membershipStatus": 1,
        },
    }
    target = chat_info.get("memberList", []) + chat_info.get("invitedList", [])
    asyncio.get_event_loop().create_task(send_admin_ws(ws_send_obj, target))

    db.close()
    return answer


# update message
# POST /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/message/3c10a84c-c9af-4ab1-84fe-ea0c8d5f2f0f

# to reduce complexity it will be in send message later
# like, "if you have valid message id - sure, we will update message for ya"

# get chat members
# /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/member?type=default&start=0&size=40


@chats.get("/g/s/chat/thread/{chatId}/member")
@chats.get("/x{ndcId}/s/chat/thread/{chatId}/member")
async def get_chat_members(
    request: Request,
    chatId: str,
    type: str = "default",
    start: int = 0,
    size: int = 25,
    ndcId: int = 0,
    q: str = "",
    pageToken: str | None = None,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    if type not in ["default", "co-host", "at", "organizer-transfer-candidates"]:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if start < 0 or not 0 < size <= 100:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session.get("uid")

    connection = await Database().init()
    chat_table = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat_table.find_one({"id": chatId})

    if not chat_info:
        connection.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if not can_read(chat_info, trigger_uid):
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    xndc_users = connection.get(f"x{ndcId}", "Users")

    if pageToken:
        start = parse_page_token(pageToken, start)
    if start < 0 or not 0 < size <= 100:
        connection.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if type == "default":
        chat_info = await chat_table.find_one(
            {"id": chatId}, {"memberList": 1, "invitedList": 1}
        )
        if not chat_info:
            connection.close()
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        members_in_chat = chat_info.get("memberList", [])
        invited_in_chat = chat_info.get("invitedList", [])
        all_ids = members_in_chat + invited_in_chat
        target_ids = all_ids[start : start + size]

        users_data = {
            u["id"]: u async for u in xndc_users.find({"id": {"$in": target_ids}})
        }

        member_list = []
        for uid in target_ids:
            if uid in users_data:
                udata = users_data[uid]
                async with await StoreService.create(uid, ndcId) as svc:
                    udata["iconFrame"] = await svc.frame_icon(udata.get("frameId"))

                member_list.append(
                    User.GetUserInfo(
                        udata,
                        membershipStatus=(1 if uid in members_in_chat else 2),
                        ndcId=ndcId,
                    )
                )

    elif type == "at":
        chat_info = await chat_table.find_one({"id": chatId}, {"memberList": 1})
        if not chat_info:
            connection.close()
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        members_in_chat = chat_info.get("memberList", [])
        query = {"id": {"$in": members_in_chat}}
        if q:
            query["nickname"] = {"$regex": f"^{regex_escape(q)}", "$options": "i"}

        member_list = []
        async for u in xndc_users.find(query).skip(start).limit(size):
            async with await StoreService.create(u["id"], ndcId) as svc:
                u["iconFrame"] = await svc.frame_icon(u.get("frameId"))

            member_list.append(User.GetUserInfo(u, membershipStatus=1, ndcId=ndcId))

    elif type == "co-host":
        chat_info = await chat_table.find_one(
            {"id": chatId}, {"memberList": 1, "cohostsIds": 1}
        )
        if not chat_info:
            connection.close()
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        members_in_chat = chat_info.get("memberList", [])
        cohosts_in_chat = chat_info.get("cohostsIds", [])

        temp_ids = []
        seen_ids = set()
        for uid in members_in_chat + cohosts_in_chat:
            if uid not in seen_ids:
                temp_ids.append(uid)
                seen_ids.add(uid)

        target_ids = [
            uid
            for uid in temp_ids
            if not (uid in members_in_chat and uid in cohosts_in_chat)
        ][start : start + size]

        query = {"id": {"$in": target_ids}}
        if q:
            query["nickname"] = {"$regex": f"^{regex_escape(q)}", "$options": "i"}

        users_data = {u["id"]: u async for u in xndc_users.find(query)}
        member_list = []

        for uid in target_ids:
            if uid in users_data:
                udata = users_data[uid]
                async with await StoreService.create(uid, ndcId) as svc:
                    udata["iconFrame"] = await svc.frame_icon(udata.get("frameId"))

                member_list.append(
                    User.GetUserInfo(udata, membershipStatus=1, ndcId=ndcId)
                )

    elif type == "organizer-transfer-candidates":
        chat_info = await chat_table.find_one(
            {"id": chatId}, {"memberList": 1, "cohostsIds": 1, "hostId": 1}
        )
        if not chat_info:
            connection.close()
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        members_in_chat = chat_info.get("memberList", [])
        cohosts_in_chat = chat_info.get("cohostsIds", [])
        all_ids = members_in_chat + cohosts_in_chat
        target_ids = all_ids[start : start + size]

        query = {"id": {"$in": target_ids}}
        if q:
            query["nickname"] = {"$regex": f"^{regex_escape(q)}", "$options": "i"}

        users_data = {u["id"]: u async for u in xndc_users.find(query)}

        member_list = []
        _temp = set()
        for uid in target_ids:
            if uid not in users_data or uid == chat_info.get("hostId") or uid in _temp:
                continue
            udata = users_data[uid]
            async with await StoreService.create(uid, ndcId) as svc:
                udata["iconFrame"] = await svc.frame_icon(udata.get("frameId"))
            user = User.GetUserInfo(
                udata,
                membershipStatus=(1 if uid in members_in_chat else 2),
                ndcId=ndcId,
            )
            user["isAvailableCandidate"] = True
            member_list.append(user)
            _temp.add(uid)

    else:
        connection.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    answer = Base.Answer(
        {
            "memberList": member_list,
            "paging": calculate_page_tokens(start, size, member_list),
        },
        spent_time=timestamp() - t1,
    )
    connection.close()
    return answer


# get cohosts
# /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/co-host&start=0&size=40


@chats.get("/g/s/chat/thread/{chatId}/co-host")
@chats.get("/x{ndcId}/s/chat/thread/{chatId}/co-host")
async def get_chat_cohosts(
    request: Request,
    chatId: str,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, start)
    trigger_uid = request.state.session.get("uid")

    connection = await Database().init()
    chat_table = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat_table.find_one(
        {"id": chatId}, {"cohostsIds": 1, "hostId": 1}
    )

    if not chat_info:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if trigger_uid != chat_info["hostId"]:
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    cohosts_ids_all = chat_info.get("cohostsIds", [])
    cohosts_ids_sliced = cohosts_ids_all[start : start + size]
    xndc_users = connection.get(f"x{ndcId}", "Users")

    users_data = {
        u["id"]: u async for u in xndc_users.find({"id": {"$in": cohosts_ids_sliced}})
    }
    user_list = []
    for uid in cohosts_ids_sliced:
        udata = users_data[uid]
        if uid in users_data:
            async with await StoreService.create(uid, ndcId) as svc:
                udata["iconFrame"] = await svc.frame_icon(udata.get("frameId"))
            user_list.append(User.GetUserInfo(udata, membershipStatus=1, ndcId=ndcId))

    answer = Base.Answer(
        {
            "userProfileList": user_list,
            "paging": calculate_page_tokens(start, size, user_list),
        },
        spent_time=timestamp() - t1,
    )
    connection.close()
    return answer


# set cohosts
# [POST] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/co-host


@chats.post("/g/s/chat/thread/{chatId}/co-host")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/co-host")
@not_banned()
async def set_cohosts(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    data = request.state.json_body
    trigger_uid = request.state.session.get("uid")
    new_cohosts = data.get("uidList", [])
    if not isinstance(new_cohosts, list) or not all(
        isinstance(uid, str) for uid in new_cohosts
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if trigger_uid != chat_info["hostId"]:
        sensitive_table = connection.get(table="Users")

        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            connection.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    await chat.update_one(
        {"id": chatId}, {"$push": {"cohostsIds": {"$each": new_cohosts}}}
    )

    xndc_users = connection.get(f"x{ndcId}", "Users")
    users_data = {
        u["id"]: u async for u in xndc_users.find({"id": {"$in": new_cohosts}})
    }

    user_profile_list = []
    for uid in new_cohosts:
        udata = users_data[uid]
        if uid in users_data:
            async with await StoreService.create(uid, ndcId) as svc:
                udata["iconFrame"] = await svc.frame_icon(udata.get("frameId"))
            user_profile_list.append(
                User.GetUserInfo(udata, membershipStatus=1, ndcId=ndcId)
            )

    answer = Base.Answer(
        {"userProfileList": user_profile_list, "paging": {}},
        spent_time=timestamp() - t1,
    )

    connection.close()
    return answer


# remove cohost
# [delete] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/co-host/010a4dd5-290f-404d-a671-a7048199d83f


@chats.delete("/g/s/chat/thread/{chatId}/co-host/{uid}")
@chats.delete("/x{ndcId}/s/chat/thread/{chatId}/co-host/{uid}")
@not_banned()
async def del_cohosts(request: Request, chatId: str, uid: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if trigger_uid != chat_info["hostId"]:
        sensitive_table = connection.get(table="Users")
        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            connection.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    await chat.update_one({"id": chatId}, {"$pull": {"cohostsIds": uid}})

    chat_info = await chat.find_one({"id": chatId})
    cohosts = chat_info.get("cohostsIds", [])
    xndc_users = connection.get(f"x{ndcId}", "Users")

    users_data = {u["id"]: u async for u in xndc_users.find({"id": {"$in": cohosts}})}

    user_profile_list = []
    for uid in cohosts:
        udata = users_data[uid]
        if uid in users_data:
            async with await StoreService.create(uid, ndcId) as svc:
                udata["iconFrame"] = await svc.frame_icon(udata.get("frameId"))
            user_profile_list.append(
                User.GetUserInfo(udata, membershipStatus=1, ndcId=ndcId)
            )

    answer = Base.Answer(
        {"userProfileList": user_profile_list, "paging": {}},
        spent_time=timestamp() - t1,
    )

    connection.close()
    return answer


# TODO: We will need to create a system for sending and receiving requests to assume the host role—though it is not yet clear exactly how.
@chats.post("/g/s/chat/thread/{chatId}/transfer-organizer")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/transfer-organizer")
@not_banned()
async def transfer_host(
    request: Request,
    chatId: str,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    data = request.state.json_body
    trigger_uid = request.state.session.get("uid")
    host_candidates = data.get("uidList", [])
    if not host_candidates:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if isinstance(host_candidates, str):
        host_candidates = [host_candidates]
    elif not isinstance(host_candidates, list) or not all(
        isinstance(uid, str) for uid in host_candidates
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if trigger_uid != chat_info["hostId"]:
        sensitive_table = connection.get(f"x{ndcId}", "Users")
        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            connection.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    # The new host has to be somebody who is already in this chat.
    new_host = host_candidates[0]
    if new_host not in (chat_info.get("memberList") or []):
        connection.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    reset_tip_info = {
        "tipOptionList": [
            {"value": 2, "icon": "https://media.altamino.top/monetization/coins.png"},
            {
                "value": 10,
                "icon": "https://media.altamino.top/monetization/stack_of_coins.png",
            },
            {
                "value": 50,
                "icon": "https://media.altamino.top/monetization/tall_stack_of_coins.png",
            },
        ],
        "tipMaxCoin": 500,
        "tippersCount": 0,
        "tippable": True,
        "tipMinCoin": 1,
        "tipCustomOption": {
            "value": None,
            "icon": "https://media.altamino.top/monetization/bag_of_coins.png",
        },
        "tippedCoins": 0,
        "tippersList": [],
    }

    await chat.update_one(
        {"id": chatId},
        {"$set": {"hostId": new_host, "tipInfo": reset_tip_info}},
    )
    answer = Base.Answer(
        spent_time=timestamp() - t1,
    )

    connection.close()
    return answer


@chats.post("/x{ndcId}/s/chat/thread/{chatId}/tipping")
@chats.post("/g/s/chat/thread/{chatId}/tipping")
@not_banned()
async def tip_chat(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session.get("uid")

    try:
        data = request.state.json_body
        raw = data.get("coins", 0)
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    # Whole coins only: a float/NaN must not slip past the range check.
    if type(raw) is not int or not 1 <= raw <= 500:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    coins = raw

    is_blocked, _ = await check_and_increment_tipping_limit(trigger_uid)
    if is_blocked:
        return Errors.TooManyRequest(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    users_table = connection.get(table="Users")
    sender = await users_table.find_one({"id": trigger_uid})
    if sender is None:
        connection.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    if sender.get("coins", 0.0) < coins:
        connection.close()
        return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)

    chat_table = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat_table.find_one({"id": chatId})
    if chat_info is None:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    if not can_write(chat_info, trigger_uid):
        connection.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    host_id = chat_info.get("hostId")

    if host_id == trigger_uid:
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    # Deduct from sender (only if the balance still covers it) and credit chat host
    if not await coin_ledger.debit(connection, trigger_uid, coins):
        connection.close()
        return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)
    await coin_ledger.record(
        connection,
        trigger_uid,
        -coins,
        "tip_sent",
        ndcId,
        targetType="chat",
        targetId=chatId,
        title=chat_info.get("title"),
    )
    if host_id:
        await users_table.update_one({"id": host_id}, {"$inc": {"coins": coins}})
        await coin_ledger.record(
            connection,
            host_id,
            coins,
            "tip_received",
            ndcId,
            targetType="chat",
            targetId=chatId,
            title=chat_info.get("title"),
        )

    # Update chat tipInfo leaderboard
    tip_info = chat_info.get("tipInfo", {})
    tippers_list = tip_info.get("tippersList", [])

    tipper_entry = next((t for t in tippers_list if t.get("uid") == trigger_uid), None)
    if tipper_entry:
        tipper_entry["totalTippedCoins"] = round(
            tipper_entry.get("totalTippedCoins", 0.0) + coins, 2
        )
    else:
        ndc_users = connection.get(f"x{ndcId}", "Users")
        ndc_sender = await ndc_users.find_one({"id": trigger_uid}) or sender
        tipper_entry = {
            "uid": trigger_uid,
            "nickname": ndc_sender.get("nickname", ""),
            "icon": ndc_sender.get("icon"),
            "reputation": ndc_sender.get("reputation", 0),
            "totalTippedCoins": round(coins, 2),
        }
        tippers_list.append(tipper_entry)

    tippers_list.sort(key=lambda x: x.get("totalTippedCoins", 0.0), reverse=True)
    new_tipped_coins = round(tip_info.get("tippedCoins", 0.0) + coins, 2)

    updated_tip_info = {
        "tipOptionList": [
            {"value": 2, "icon": "https://media.altamino.top/monetization/coins.png"},
            {
                "value": 10,
                "icon": "https://media.altamino.top/monetization/stack_of_coins.png",
            },
            {
                "value": 50,
                "icon": "https://media.altamino.top/monetization/tall_stack_of_coins.png",
            },
        ],
        "tipMaxCoin": 500,
        "tippersCount": len(tippers_list),
        "tippable": True,
        "tipMinCoin": 1,
        "tipCustomOption": {
            "value": None,
            "icon": "https://media.altamino.top/monetization/bag_of_coins.png",
        },
        "tippedCoins": new_tipped_coins,
        "tippersList": tippers_list,
    }

    await chat_table.update_one({"id": chatId}, {"$set": {"tipInfo": updated_tip_info}})

    g_table = connection.get(table="Users")
    table = connection.get(database=f"x{ndcId}", table="Users")

    row2 = await table.find_one({"id": trigger_uid})
    if row2 is not None:
        global_row = await g_table.find_one({"id": trigger_uid})
        if global_row:
            row2["tagList"] = list(
                set(global_row.get("tagList", []) + row2.get("tagList", []))
            )

            row2["isPaidSubscriber"] = global_row.get("isPaidSubscriber", False)

            if "isTeamMember" in global_row:
                row2["isTeamMember"] = global_row["isTeamMember"]

            if "isVerified" in global_row:
                row2["isVerified"] = global_row["isVerified"]
            if global_row.get("status", 0) in [9, 10]:
                row2["status"] = global_row["status"]
            if global_row.get("extensions", {}).get("__disabledLevel__"):
                row2["extensions"]["__disabledLevel__"] = global_row["extensions"][
                    "__disabledLevel__"
                ]

            if ndcId == 0:
                row2 = global_row | row2

        connection.close()
        async with await StoreService.create(trigger_uid, ndcId) as svc:
            row2["iconFrame"] = await svc.frame_icon(row2.get("frameId"))

        message = ModelFabric.Construct(
            Community.Message,
            authorId=trigger_uid,
            messageType=120,
            extensions={"tippingCoins": coins},
        )

        message["threadId"] = chatId
        message["author"] = User.GetUserInfo(
            row2,
            triggerUserId=trigger_uid,
            extensions=row2.get("extensions"),
            ndcId=ndcId,
        )

        ws_send_obj = {
            "t": 1000,
            "o": {"ndcId": ndcId, "membershipStatus": 1, "chatMessage": message},
        }
        ws_send_obj["o"]["chatMessage"]["type"] = ws_send_obj["o"]["chatMessage"].pop(
            "messageType"
        )

        target = chat_info.get("memberList", []) + chat_info.get("invitedList", [])
        asyncio.get_event_loop().create_task(send_admin_ws(ws_send_obj, target))

    return Base.Answer({"tipInfo": updated_tip_info}, spent_time=timestamp() - t1)


async def _tip_log_list_response(
    connection, ndcId: str, chatId: str, start: int, size: int, t1
):
    chat_table = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat_table.find_one({"id": chatId})
    if chat_info is None:
        return None

    tip_info = chat_info.get("tipInfo", {})
    tippers_list = tip_info.get("tippersList", [])

    return {
        "tipSummary": {
            "tippersCount": tip_info.get("tippersCount", len(tippers_list)),
            "totalCoins": tip_info.get("tippedCoins", 0),
        },
        "globalTipSummary": {
            "tippersCount": 0,
            "totalCoins": 0,
        },
        "paging": {
            "nextPageToken": str(start + size)
            if start + size < len(tippers_list)
            else None,
            "prevPageToken": str(max(start - size, 0)) if start > 0 else None,
        },
    }


@chats.get("/x{ndcId}/s/chat/thread/{chatId}/tipping/tipped-users")
@chats.get("/g/s/chat/thread/{chatId}/tipping/tipped-users")
async def tipped_users(
    request: Request, chatId: str, ndcId: int = 0, start: int = 0, size: int = 25
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session.get("uid")

    connection = await Database().init()
    chat_table = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat_table.find_one({"id": chatId})
    if chat_info is None:
        connection.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    tip_info = chat_info.get("tipInfo", {})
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


@chats.get("/x{ndcId}/s/chat/thread/{chatId}/tipping/tipped-users-summary")
@chats.get("/g/s/chat/thread/{chatId}/tipping/tipped-users-summary")
async def tipped_users_summary(
    request: Request, chatId: str, ndcId: int = 0, start: int = 0, size: int = 15
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    result = await _tip_log_list_response(connection, ndcId, chatId, start, size, t1)
    connection.close()
    if result is None:
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    return Base.Answer(result, spent_time=timestamp() - t1)


# invite to chat
# /g/s/chat/thread/9978643e-5fa5-4b0b-82a4-70a5c71e32b1/member/invite


@chats.post("/g/s/chat/thread/{chatId}/member/invite")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/member/invite")
@strike_check
@not_banned()
async def invite_to_chat(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    data = request.state.json_body
    uid = request.state.session.get("uid")
    toInvite = data.get("uids", [])
    if not isinstance(toInvite, list) or not all(
        isinstance(member, str) for member in toInvite
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if uid in [None, "", False]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    # Only members may invite, and nobody is invited into a private chat:
    # a private chat is made for two people, so it has no invite list at all.
    if not may_invite(chat_info, uid):
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    actuallyInvite = []
    for member in toInvite:
        if member in chat_info["bannedUids"] and uid != chat_info["hostId"]:
            continue
        # Do not force an invite on someone who blocked the inviter (or vice versa).
        from helpers.constraint_decorator import blocked_between

        if await blocked_between(connection, uid, member):
            continue
        if member in chat_info["invitedList"] or member in chat_info["memberList"]:
            continue
        actuallyInvite.append(member)

    users = connection.get(f"x{ndcId}", "Users")
    g_users = connection.get(table="Users")
    row2 = await users.find_one({"id": uid})

    if row2 is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    global_row = await g_users.find_one({"id": uid})

    if global_row:
        if not row2.get("tagList"):
            global_tag_list = global_row.get("tagList")
            if global_tag_list:
                row2["tagList"] = global_tag_list

        if "isTeamMember" in global_row:
            row2["isTeamMember"] = global_row["isTeamMember"]

        if "isVerified" in global_row:
            row2["isVerified"] = global_row["isVerified"]
        if global_row.get("status", 0) in [9, 10]:
            row2["status"] = global_row["status"]
        if global_row.get("extensions", {}).get("__disabledLevel__"):
            row2["extensions"]["__disabledLevel__"] = global_row["extensions"][
                "__disabledLevel__"
            ]

        if ndcId == 0:
            row2 = global_row | row2

    async with await StoreService.create(uid, ndcId) as svc:
        row2["iconFrame"] = await svc.frame_icon(row2.get("frameId"))

    inviter = User.GetUserInfo(
        row2, triggerUserId=uid, extensions=row2.get("extensions"), ndcId=ndcId
    )

    await chat.update_one(
        {"id": chatId}, {"$push": {"invitedList": {"$each": actuallyInvite}}}
    )

    connection.close()
    asyncio.get_event_loop().create_task(
        send_admin_ws(
            {
                "ndcId": ndcId,
                "threadId": chatId,
                "inviter": inviter,
                "threadType": chat_info["chatType"],
            },
            actuallyInvite,
            ApiBroadcastType.InviteChatPush,
        )
    )
    return Base.Answer(spent_time=timestamp() - t1)


# join chat
# /g/s/chat/thread/a8b4942e-58e7-4699-957c-6dde40f2f5e8/member/9b1ef6f0-707c-4bc2-979f-a5650109a6c0


@chats.post("/g/s/chat/thread/{chatId}/member/{userId}")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/member/{userId}")
@turtlelimiter(limit=1, period=TurtleTime.second, tag="jl-chat")
@not_banned()
async def join_chat(request: Request, chatId: str, userId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session.get("uid")

    if uid in [None, "", False]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    if userId != uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if userId in chat_info["memberList"]:
        connection.close()
        return Base.Answer({"membershipStatus": 1}, timestamp() - t1)
    if userId in chat_info["bannedUids"]:
        connection.close()
        return Errors.RemovedFromChat(timestamp() - t1, lang=request.state.lang)

    # Open chats need nothing, closed chats need an invitation.
    if not can_join(chat_info, userId):
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    if not await can_use_fans_chat(connection, ndcId, chat_info, userId):
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    messageId = str(uuid4())

    table = connection.get(f"x{ndcId}", f"_Chat:{chatId}")
    message = ModelFabric.Construct(
        Community.Message,
        messageId=messageId,
        authorId=userId,
        messageType=101,
        clientRefId=0,
        content=None,
    )
    await table.insert_one(message)

    await chat.update_one(
        {"id": chatId},
        {
            "$addToSet": {"memberList": userId},
            "$pull": {"invitedList": userId},
            "$set": {
                "lastMessageId": messageId,
                "lastMessageTimestamp": message["timestamp"],
                f"lastReadedList.{userId}": message["createdTime"],
            },
        },
    )

    xndc_users = connection.get(f"x{ndcId}", "Users")
    messageObj = await Chat.LongMessage(message, chatId, xndc_users, ndcId=ndcId)
    ws_send_obj = {
        "t": 1000,
        "o": {
            "ndcId": ndcId,
            "chatMessage": messageObj,
            "alertOption": 1,
            "membershipStatus": 1,
        },
    }
    target = chat_info.get("memberList", []) + chat_info.get("invitedList", [])
    asyncio.get_event_loop().create_task(send_admin_ws(ws_send_obj, target))

    connection.close()
    return Base.Answer({"membershipStatus": 1}, timestamp() - t1)


# leave chat
# /g/s/chat/thread/a8b4942e-58e7-4699-957c-6dde40f2f5e8/member/9b1ef6f0-707c-4bc2-979f-a5650109a6c0


@chats.delete("/g/s/chat/thread/{chatId}/member/{userId}")
@chats.delete("/x{ndcId}/s/chat/thread/{chatId}/member/{userId}")
@turtlelimiter(limit=1, period=TurtleTime.second, tag="jl-chat")
@not_banned()
async def leave_chat(
    request: Request,
    chatId: str,
    userId: str,
    allowRejoin: int = 0,
    allow_rejoin: int | None = None,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session.get("uid")
    messageId = str(uuid4())
    work = False
    ban = False

    if uid in [None, "", False]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    if not isinstance(chatId, str):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    # The client may send this flag as allowRejoin or allow_rejoin, in the query
    # string or in the body. Reading only one of them meant a plain kick was
    # always treated as a ban, so the user could never come back.
    if allow_rejoin is not None:
        allowRejoin = allow_rejoin
    body = request.state.json_body
    if isinstance(body, dict):
        for key in ("allowRejoin", "allow_rejoin"):
            value = body.get(key)
            if type(value) is bool:
                allowRejoin = 1 if value else 0
            elif type(value) is int:
                allowRejoin = value

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if userId == uid:
        work = True

    if userId != uid:
        if userId == chat_info["hostId"]:
            connection.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        elif uid not in chat_info.get("cohostsIds", []) and uid != chat_info["hostId"]:
            connection.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        else:
            work = True
    elif not is_member(chat_info, userId):
        # Leaving a chat you are not in would post a fake "left" message.
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    if allowRejoin != 1:
        if uid in chat_info.get("cohostsIds", []) or uid == chat_info["hostId"]:
            ban = True
        else:
            ban = False
    if ban is True and userId == uid:
        ban = False

    if work:
        table = connection.get(f"x{ndcId}", f"_Chat:{chatId}")
        message = ModelFabric.Construct(
            Community.Message,
            messageId=messageId,
            authorId=userId,
            messageType=102,
            clientRefId=0,
            content=None,
        )
        await table.insert_one(message)

        isBan = {"$push": {"bannedUids": userId}} if ban else {}
        update = {
            # A leaver keeps no rights, co-host included.
            "$pull": {"memberList": userId, "cohostsIds": userId},
            "$set": {
                "lastMessageId": messageId,
                "lastMessageTimestamp": message["timestamp"],
            },
        }
        if ban:
            update["$pull"]["invitedList"] = userId
        elif userId == uid:
            # Voluntary leave: nothing to come back to on its own.
            update["$pull"]["invitedList"] = userId
        else:
            # Kicked without a ban: leave the account able to rejoin
            # (non-public chats need an invitation, which this provides).
            update["$addToSet"] = {"invitedList": userId}
        await chat.update_one({"id": chatId}, update | isBan)

        xndc_users = connection.get(f"x{ndcId}", "Users")
        messageObj = await Chat.LongMessage(message, chatId, xndc_users, ndcId=ndcId)
        ws_send_obj = {
            "t": 1000,
            "o": {
                "ndcId": ndcId,
                "chatMessage": messageObj,
                "alertOption": 1,
                "membershipStatus": 1,
            },
        }

        target = chat_info.get("memberList", []) + chat_info.get("invitedList", [])
        asyncio.get_event_loop().create_task(send_admin_ws(ws_send_obj, target))

    connection.close()
    return Base.Answer({"membershipStatus": 0}, spent_time=timestamp() - t1)


# mark chat as read
# /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/mark-as-read


@chats.post("/g/s/chat/thread/{chatId}/mark-as-read")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/mark-as-read")
async def mark_as_read(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session.get("uid")

    try:
        data = request.state.json_body
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("messageId"), str)
            or not data.get("createdTime")
        ):
            raise Exception()
    except Exception:
        return Errors.InvalidMessage(timestamp() - t1, lang=request.state.lang)

    connection = await Database().init()
    chat = connection.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        connection.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if not can_read(chat_info, uid):
        connection.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    history = connection.get(f"x{ndcId}", f"_Chat:{chatId}")
    msg = await history.find_one({"messageId": data["messageId"]})
    if msg:
        readTimestamp = msg["createdTime"]
        await chat.update_one(
            {"id": chatId}, {"$set": {f"lastReadedList.{uid}": readTimestamp}}
        )

        connection.close()
        return Base.Answer({"lastReadTime": readTimestamp}, spent_time=timestamp() - t1)

    connection.close()
    return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)


# toggle things
# [POST] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/view-only/enable
# [POST] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/view-only/disable
# [POST] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/members-can-invite/enable
# [POST] /g/s/chat/thread/434cd5b4-a984-42c4-8375-46c1c6e0803d/members-can-invite/disable


@chats.post("/g/s/chat/thread/{chatId}/{parameter}/{mode}")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/{parameter}/{mode}")
@not_banned()
async def toggle_things(
    chatId: str, mode: str, parameter: str, request: Request, ndcId: int = 0
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    if mode not in ["disable", "enable"]:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    if parameter not in ["members-can-invite", "view-only"]:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    table = db.get(f"x{ndcId}", "Chats")
    chat_info = await table.find_one({"id": chatId})
    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    if not can_write(chat_info, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    if chat_info["hostId"] == trigger_uid or trigger_uid in chat_info.get(
        "cohostsIds", []
    ):
        if parameter == "view-only":
            await table.update_one(
                {"id": chatId},
                {"$set": {"isViewMode": True if mode == "enable" else False}},
            )

            history = db.get(f"x{ndcId}", f"_Chat:{chatId}")
            messageId = str(uuid4())
            message = ModelFabric.Construct(
                Community.Message,
                messageId=messageId,
                authorId=trigger_uid,
                messageType=125 if mode == "enable" else 126,
            )
            await history.insert_one(message)
            await table.update_one(
                {"id": chatId},
                {
                    "$set": {
                        "lastMessageId": messageId,
                        "lastMessageTimestamp": message["timestamp"],
                        f"lastReadedList.{trigger_uid}": message["createdTime"],
                    }
                },
            )

            xndc_users = db.get(f"x{ndcId}", "Users")
            user = await xndc_users.find_one({"id": message["authorId"]}) or {}

            globalBubbleId = user.get("bubbleId")
            chatBubbleId = user.get("chatBubbles", {}).get(chatId)

            bubbleId = chatBubbleId or globalBubbleId
            bubbleVersion = None

            if bubbleId:
                bubbles_table = db.get(table="ChatBubbles")
                bubble = await bubbles_table.find_one({"bubbleId": bubbleId}) or {}
                bubbleVersion = bubble.get("version", 1)

            messageObj = await Chat.LongMessage(
                message,
                chatId,
                xndc_users,
                ndcId=ndcId,
                chatBubbleVersion=bubbleVersion,
                chatBubbleId=bubbleId,
            )

            ws_send_obj = {
                "t": 1000,
                "o": {
                    "ndcId": ndcId,
                    "chatMessage": messageObj,
                    "alertOption": 1,
                    "membershipStatus": 1,
                },
            }
            target = chat_info.get("memberList", []) + chat_info.get("invitedList", [])
            asyncio.get_event_loop().create_task(send_admin_ws(ws_send_obj, target))
        elif parameter == "members-can-invite":
            await table.update_one(
                {"id": chatId},
                {"$set": {"canMembersInvite": True if mode == "enable" else False}},
            )

        db.close()
        return Base.Answer(spent_time=timestamp() - t1)

    else:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)


@chats.post("/g/s/chat/thread/{chatId}/member/{userId}/alert")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/member/{userId}/alert")
async def chat_alert_options(
    chatId: str,
    userId: str,
    request: Request,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session.get("uid")
    if uid in [None, "", False]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if uid != userId:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    data = request.state.json_body
    alert_option = data.get("alertOption")

    if alert_option not in (ChatAlertOptions.ON, ChatAlertOptions.OFF):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    chat = db.get(f"x{ndcId}", "Chats")
    chat_info = await chat.find_one({"id": chatId})
    if not chat_info:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if not can_read(chat_info, uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    await chat.update_one(
        {"id": chatId}, {"$set": {f"alertOptions.{uid}": alert_option}}
    )
    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@chats.post("/g/s/chat/thread/{chatId}/pin")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/pin")
@chats.post("/g/s/chat/thread/{chatId}/unpin")
@chats.post("/x{ndcId}/s/chat/thread/{chatId}/unpin")
async def pin_chat(request: Request, chatId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()
    db = await Database().init()
    try:
        uid = request.state.session.get("uid")
        pinned = request.url.path.endswith("/pin")
        if not await set_pin(db, uid, ndcId, chatId, pinned):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            {"thread": await Chat.Info(chatId, db, ndcId=ndcId, trigger_uid=uid)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()
