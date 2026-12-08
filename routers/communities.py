from datetime import UTC, datetime, timedelta
from re import escape as regex_escape
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from helpers import coin_ledger
from helpers.acm_topics import CATEGORY_IDS
from helpers.aioyaml import aioyaml
from helpers.checkins import date_str, server_today
from helpers.community_access import (
    is_member,
    now_iso,
    page,
    profile,
    staff_level,
)
from helpers.community_discovery import resolve_segment
from helpers.community_discovery import select as discover_communities
from helpers.concurrency import gather_map
from helpers.config import Config
from helpers.constraint_decorator import not_banned
from helpers.database.models import dttmn
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.decorators.validauth import validauth_required
from helpers.follow_state import project_profiles
from helpers.functions import (
    calculate_page_tokens,
    is_app_link,
    parse_page_token,
    str2b85,
)
from helpers.live_activity import activity_users
from helpers.native_access import NativeError
from helpers.profile_read_fields import LIVE_FIELDS, OWN_FIELDS, PAGE_FIELDS
from helpers.routers.cachable import CachableRoute
from helpers.store import _iso, _restriction
from helpers.tipping_limiter import check_and_increment_tipping_limit
from objects import Base, Communities, Errors, User
from objects.types import OnlineStatus, UserGroupType, UserRole
from objects.types.blogs import BlogType
from objects.types.store import StoreItemType
from services.store import StoreService

communities = APIRouter()
communities.route_class = CachableRoute


# ------------------------------------------------------------------ ACM pickers: members who can receive a role

# who is left out of each picker: people who already have that role (or a higher one)
_ACM_CANDIDATES = {
    "vip-candidates": {"influencerInfo": {"$exists": False}},
    "curator-candidates": {"role": {"$nin": [100, 101, 102]}},
    "leader-candidates": {"role": {"$nin": [100, 102]}},
}


async def _acm_candidates(request, ndcId, type, q, start, size):
    """ACM 'Select a Member' (add VIP / curator / leader) asked for these types and got 400.
    Same audience and rights as the staff-only 'all' member list, minus who already holds the role."""
    import re

    t1 = timestamp()
    viewer = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not viewer:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    q = (q or "").strip()
    if len(q) > 100:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    size = size if 0 < size <= 100 else 25

    db = await Database().init()
    try:
        account = (
            await db.get(table="Users").find_one(
                {"id": viewer}, {"role": 1, "status": 1, "banned": 1}
            )
            or {}
        )
        community = await db.get(table="Communities").find_one(
            {"id": ndcId, "status": 0}, {"memberList": 1, "agent": 1}
        )
        if (
            ndcId <= 0
            or not community
            or account.get("status", 0) in (5, 9, 10, 11)
            or account.get("banned")
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if (
            account.get("role") not in (200, 201, 555)
            and await staff_level(db, ndcId, viewer) < 2
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        members = list(
            dict.fromkeys(
                (community.get("memberList") or [])
                + ([community["agent"]] if community.get("agent") else [])
            )
        )
        query = {
            "id": {"$in": members},
            "status": {"$nin": [5, 9, 10, 11]},
            "banned": {"$ne": True},
            **_ACM_CANDIDATES[type],
        }
        if q:
            pattern = {"$regex": re.escape(q), "$options": "i"}
            query["$or"] = [{"nickname": pattern}, {"aminoId": pattern}, {"id": q}]
        table = db.get(f"x{ndcId}", "Users")
        total = await table.count_documents(query)
        cursor = (
            table.find(query, {"id": 1})
            .sort([("createdTime", -1), ("id", 1)])
            .skip(max(start, 0))
            .limit(size)
        )
        users = [
            p
            for p in await gather_map(
                lambda u: profile(db, ndcId, u, viewer),
                [row["id"] async for row in cursor],
            )
            if p
        ]
        return Base.Answer(
            {"userProfileList": users, "userProfileCount": total},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


async def _acm_name_search(request, ndcId, q, start, size):
    """type=name (the members search box)."""
    import re

    t1 = timestamp()
    viewer = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not viewer:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    q = (q or "").strip()
    size = size if 0 < size <= 100 else 25
    if not q:
        return Base.Answer(
            {"userProfileList": [], "userProfileCount": 0}, spent_time=timestamp() - t1
        )
    if len(q) > 100:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        pattern = {"$regex": re.escape(q), "$options": "i"}
        cursor = (
            db.get(f"x{ndcId}", "Users")
            .find(
                {
                    "status": {"$nin": [5, 9, 10, 11]},
                    "$or": [{"nickname": pattern}, {"aminoId": pattern}],
                },
                {"id": 1},
            )
            .skip(max(start, 0))
            .limit(size)
        )
        users = [
            p
            for p in await gather_map(
                lambda u: profile(db, ndcId, u, viewer),
                [row["id"] async for row in cursor],
            )
            if p
        ]
        return Base.Answer(
            {"userProfileList": users, "userProfileCount": len(users)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


# ------------------------------------------------------------------ ACM: community icon and cover

MEDIA_HOSTS = ("media.altamino.top", "static.altamino.top")


def _media_path(value):
    """ACM sends a crop object {path, x, y, width, height, imageMatrix}; keep the uploaded URL."""
    from urllib.parse import urlsplit

    if isinstance(value, list):
        value = value[0] if value else None
    path = value.get("path") if isinstance(value, dict) else value
    if not isinstance(path, str) or len(path) > 2048:
        raise ValueError
    url = urlsplit(path)
    if url.scheme != "https" or url.hostname not in MEDIA_HOSTS:
        raise ValueError
    return path


# ------------------------------------------------------------------ side panel: every page lives in level 1 or level 2


def _complete_side_panel(community):
    """ACM's Navigation Layout only drags pages between level1 and level2; level2 came back empty. Enabled
    pages that are in neither level go to the end of level2 (Amino's 'more' section); a saved order keeps."""
    try:
        conf = community.get("configuration") or {}
        nav = conf["appearance"]["leftSidePanel"]["navigation"]
        page_conf = conf.get("page") or {}
    except (AttributeError, KeyError, TypeError):
        return community
    if not isinstance(nav, dict):
        return community
    level1 = [i for i in (nav.get("level1") or []) if isinstance(i, dict)]
    level2 = [i for i in (nav.get("level2") or []) if isinstance(i, dict)]
    seen = {i.get("id") for i in level1 + level2}
    for p in list(page_conf.get("defaultList") or []) + list(
        page_conf.get("customList") or []
    ):
        pid = p.get("id") if isinstance(p, dict) else None
        if pid and pid not in seen:
            level2.append({"id": pid})
            seen.add(pid)
    nav["level2"] = level2
    return community


def _install_side_panel_fill():
    from objects.communities import Communities as _Communities

    original = _Communities.Info
    if getattr(original, "_side_panel_fill", False):
        return

    async def info(*args, **kwargs):
        result = await original(*args, **kwargs)
        return _complete_side_panel(result) if isinstance(result, dict) else result

    info._side_panel_fill = True
    _Communities.Info = staticmethod(info)


_install_side_panel_fill()


@communities.get("/g/s/chat/thread-check/human-readable")
async def humanreadable(request: Request, ndcIds: str = ""):
    chunks = ndcIds.split(",")

    return Base.Answer(
        {
            "treatedNdcIds": [int(chunk) for chunk in chunks],
            "threadCheckResultInCommunities": {chunk: [] for chunk in chunks},
        }
    )


# communities you currently in
@communities.get("/g/s/community/joined")
async def joined_communities(
    request: Request,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
    q: str = "",
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Base.Answer(
            {
                "communityList": [],
                "userInfoInCommunities": {},
                "showStoreBadge": False,
            },
            spent_time=timestamp() - t1,
        )
    # parse page token
    if pageToken:
        start = parse_page_token(pageToken, start)
    uid = request.state.session.get("uid")
    size = size if 0 < size < 101 else 25
    db = await Database().init()
    try:
        table = db.get(table="Users")
        row1 = await table.find_one({"id": uid}, {"_id": 0, "communityList": 1})
        if row1 is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        table = db.get("x0", "Users")
        row2 = await table.find_one({"id": uid}, OWN_FIELDS)
        if row2 is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        table = db.get(table="Communities")
        all_joined_ids = row1.get("communityList", [])

        q = q.strip()
        if q:
            # фильтруем id по совпадению имени, сохраняя исходный порядок
            matched_cursor = table.find(
                {
                    "id": {"$in": all_joined_ids},
                    "name": {"$regex": regex_escape(q), "$options": "i"},
                },
                {"id": 1},
            )
            matched_ids = {doc["id"] async for doc in matched_cursor}
            filtered_ids = [ndcId for ndcId in all_joined_ids if ndcId in matched_ids]
        else:
            filtered_ids = all_joined_ids

        cl_needed = filtered_ids[start : start + size]

        items_by_id = {}
        async for item in table.find({"id": {"$in": cl_needed}}):
            info = await Communities.Info(item, db, uid) | {"membershipStatus": 1}
            items_by_id[item["id"]] = info

        communityList = [
            items_by_id[ndcId] for ndcId in cl_needed if ndcId in items_by_id
        ]

        result = {
            "communityList": communityList,
            "userInfoInCommunities": {
                str(item): {
                    "userProfile": User.OwnNonSensetiveProfile(
                        row2, ndcId=item, membershipStatus=1
                    )
                    | {
                        "ndcId": item,
                        "isCurrentUserJoined": True,
                        "joined": True,
                        "membershipStatus": 1,
                        "accountMembershipStatus": 1,
                    }
                }
                | {
                    "ndcId": item,
                    "isCurrentUserJoined": True,
                    "joined": True,
                    "membershipStatus": 1,
                    "accountMembershipStatus": 1,
                }
                for item in cl_needed
            },
            "tags": "fancysomemore",
            "paging": calculate_page_tokens(start, size, communityList),
            "showStoreBadge": False,
        }
    finally:
        db.close()
    # print(result)
    return Base.Answer(
        result,
        spent_time=timestamp() - t1,
    )


# communities search
@communities.get("/g/s/community/search")
async def search_community(
    request: Request,
    q: str = "",
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
    language: str | None = None,
    categoryId: int | None = None,
):
    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    if pageToken:
        start = parse_page_token(pageToken, start)

    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if categoryId is not None and categoryId not in CATEGORY_IDS:
            return Errors.InvalidRequest()
        segment = await resolve_segment(db, uid, language, request)
        result = await discover_communities(
            db,
            uid,
            mode="search",
            q=q,
            language=segment,
            start=start,
            size=size,
            pageToken=pageToken,
            category_id=categoryId,
        )
        return Base.Answer(result, spent_time=timestamp() - t1)
    finally:
        db.close()


# all communities available
@communities.get("/g/s/community/popular")
@communities.get("/g/s/community/emerging")
@communities.get("/g/s/community/trending")
@communities.get("/g/s/community/suggested")
async def all_communities_list(
    request: Request,
    language: str | None = None,
    categoryId: int | None = None,
    size: int = 25,
    start: int = 0,
    pageToken: str | None = None,
):
    t1 = timestamp()
    uid = request.state.session.get("uid")
    start = parse_page_token(pageToken, start)

    db = await Database().init()
    try:
        mode = request.url.path.rsplit("/", 1)[-1]
        if mode == "suggested":
            mode = "general"
        # "trending" is also the empty search screen: list the whole segment, joined ones included.
        if categoryId is not None and categoryId not in CATEGORY_IDS:
            return Errors.InvalidRequest()
        segment = await resolve_segment(db, uid, language, request)
        result = await discover_communities(
            db,
            uid,
            mode=mode,
            language=segment,
            start=start,
            size=size,
            pageToken=pageToken,
            exclude_joined=(mode != "trending"),
            category_id=categoryId,
        )
        return Base.Answer(result, spent_time=timestamp() - t1)
    finally:
        db.close()


# community search by aminoid
@communities.get("/g/s/search/amino-id-and-link")
async def search_community_by_amino_id(
    request: Request,
    q: str = "",
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    if pageToken:
        start = parse_page_token(pageToken, start)
    start = max(0, start)

    q = q.strip()

    if is_app_link(q) and "/c/" in q:
        q = q[q.find("/c/") + 3 :]
        q = q.split("/")[0].split("?")[0].strip()

    if not q:
        return Base.Answer(
            {"resultList": [], "paging": calculate_page_tokens(start, size, [])},
            spent_time=timestamp() - t1,
        )

    uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        table = db.get(table="Communities")
        from helpers.community_ranking import public_filter

        query = public_filter()
        query["aminoId"] = {"$regex": regex_escape(q), "$options": "i"}
        items = [item async for item in table.find(query).skip(start).limit(size)]
        communityList = [
            {"refObject": await Communities.Info(item, db, uid)} for item in items
        ]
        return Base.Answer(
            {
                "resultList": communityList,
                "paging": calculate_page_tokens(start, size, communityList),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


# community join
@communities.post("/x{ndcId}/s/community/join")
@turtlelimiter(limit=1, period=TurtleTime.minute, tag="jl-community")
@not_banned()
async def join_community(request: Request, ndcId: int):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(lang=request.state.lang)
    invitation = request.query_params.get("invitationId")
    if await request.body():
        try:
            data = request.state.json_body
            if not isinstance(data, dict):
                raise ValueError
            invitation = data.get("invitationId", invitation)
        except (ValueError, TypeError):
            return Errors.InvalidRequest(lang=request.state.lang)
    return await _join_community_member(
        ndcId,
        request.state.session["uid"],
        request.state.lang,
        invitation_id=invitation,
    )


async def _join_community_member(
    ndcId: int,
    trigger_uid: str,
    lang: str,
    approved_request_id: str | None = None,
    review_token: str | None = None,
    invitation_id: str | None = None,
):
    """Internal join operation. Approval can only originate from a claimed server-side request."""
    t1 = timestamp()
    if ndcId <= 0:
        return Errors.InvalidRequest(timestamp() - t1, lang=lang)
    db = await Database().init()
    try:
        # checking if user is banned globally
        table_accounts = db.get(table="Users")
        account = await table_accounts.find_one({"id": trigger_uid})
        if not account:
            return Errors.AccountNotExist(timestamp() - t1, lang=lang)
        if account.get("status", 0) in (5, 9, 10, 11):
            return Errors.UserBanned(timestamp() - t1, lang=lang)

        table_communities = db.get(table="Communities")
        community = await table_communities.find_one({"id": ndcId})
        if not community or community.get("status", 0) != 0:
            return Errors.DataNotExist(timestamp() - t1, lang=lang)
        already_member = trigger_uid == community.get("agent") or trigger_uid in (
            community.get("memberList") or []
        )
        join_type = community.get("joinType", 0)
        invitation = None
        if not already_member and invitation_id:
            from routers.acm_invitations import valid_invitation

            invitation = await valid_invitation(db, invitation_id, ndcId)
            if not invitation:
                return Errors.NotEnoughRights(timestamp() - t1, lang=lang)
        if not already_member and join_type != 0 and not invitation:
            if join_type != 1 or not approved_request_id or not review_token:
                return Errors.NotEnoughRights(timestamp() - t1, lang=lang)
            approval = await db.get(f"x{ndcId}", "MembershipRequests").find_one(
                {
                    "requestId": approved_request_id,
                    "uid": trigger_uid,
                    "status": 1,
                    "reviewToken": review_token,
                    "reviewUntil": {
                        "$gt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    },
                }
            )
            if not approval:
                return Errors.NotEnoughRights(timestamp() - t1, lang=lang)

        # adding profile info if not exist
        table_community_users = db.get(f"x{ndcId}", "Users")
        user_info = await table_community_users.find_one({"id": trigger_uid})

        if user_info and (
            user_info.get("status") in (9, 10, 11) or user_info.get("banned")
        ):
            return Errors.UserBanned(timestamp() - t1, lang=lang)

        if not user_info:
            g_table = db.get("x0", "Users")
            g_data = await g_table.find_one({"id": trigger_uid})
            if not g_data:
                return Errors.AccountNotExist(timestamp() - t1, lang=lang)

            # prepare new profile data
            new_profile = g_data.copy()
            new_profile["whoFollows"] = []
            new_profile["following"] = []
            new_profile["wall"] = {}
            new_profile["reputation"] = 0
            # Per-community progress and appearance start empty; the global account
            # must not leak its check-in streak or cosmetic extensions into a join.
            new_profile["consecutiveDaysOfCheckIns"] = 0
            new_profile["checkInHistory"] = {}
            new_profile["lastCheckInDate"] = None
            new_profile["extensions"] = {}

            new_profile["role"] = (
                0 if new_profile["role"] not in [555] else new_profile["role"]
                # new_profile["role"] if role in [200, 201, 254] profile will be like "amino team" with altamino avatar ect in android
            )
            for field in ["_id", "createdTime", "modifiedTime"]:
                new_profile.pop(field, None)

            new_timestamp = dttmn()
            new_profile["createdTime"] = new_timestamp
            new_profile["modifiedTime"] = new_timestamp

            # Parallel joins must not create two rows: $setOnInsert is idempotent.
            await table_community_users.update_one(
                {"id": trigger_uid},
                {"$setOnInsert": new_profile},
                upsert=True,
            )
            user_info = (
                await table_community_users.find_one({"id": trigger_uid}) or new_profile
            )

        # update community profile that user joined
        await table_community_users.update_one(
            {"id": trigger_uid}, {"$set": {"status": 0}}
        )

        if account.get("isVerified"):
            await table_community_users.update_one(
                {"id": trigger_uid},
                {"$set": {"isVerified": True, "tagList": account.get("tagList", [])}},
            )

        # update community
        await table_communities.update_one(
            {"id": ndcId},
            [
                {
                    "$set": {
                        "memberList": {
                            "$setUnion": [
                                {"$ifNull": ["$memberList", []]},
                                [trigger_uid],
                            ]
                        }
                    }
                },
                {"$set": {"membersCount": {"$size": "$memberList"}}},
            ],
        )

        # update global user info
        table_global_users = db.get(table="Users")
        await table_global_users.update_one(
            {"id": trigger_uid}, {"$addToSet": {"communityList": ndcId}}
        )

        if invitation:
            from routers.acm_invitations import log_use

            await log_use(db, invitation, trigger_uid)
            await db.get(f"x{ndcId}", "MembershipRequests").update_one(
                {"_id": trigger_uid, "status": 1},
                {
                    "$set": {
                        "status": 2,
                        "modifiedTime": datetime.now(UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                },
            )

        return Base.Answer(
            {"userProfile": User.OwnNonSensetiveProfile(user_info, ndcId)},
            spent_time=timestamp() - t1,
        )
    except Exception as e:
        print(f"Error in join_community: {e}")
        return Errors.InternalServerError(timestamp() - t1, lang=lang)
    finally:
        db.close()


# community leave
@communities.post("/x{ndcId}/s/community/leave")
@turtlelimiter(limit=1, period=TurtleTime.second, tag="jl-community")
async def leave_community(request: Request, ndcId: int):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    try:
        table_communities = db.get(table="Communities")
        community = await table_communities.find_one({"id": ndcId})

        if not community:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

        if trigger_uid == community.get("agent") or ndcId == 0:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        if trigger_uid not in community.get("memberList", []):
            return Base.Answer(
                {"api:warning": "You was never part of this community."},
                spent_time=timestamp() - t1,
            )

        # Update community: remove member
        await table_communities.update_one(
            {"id": ndcId},
            [
                {
                    "$set": {
                        "memberList": {
                            "$setDifference": [
                                {"$ifNull": ["$memberList", []]},
                                [trigger_uid],
                            ]
                        }
                    }
                },
                {"$set": {"membersCount": {"$size": "$memberList"}}},
            ],
        )

        # update global user info
        table_global_users = db.get(table="Users")
        await table_global_users.update_one(
            {"id": trigger_uid}, {"$pull": {"communityList": ndcId}}
        )

        # update community user info
        table_xndc_users = db.get(f"x{ndcId}", "Users")
        user_info = await table_xndc_users.find_one({"id": trigger_uid})
        role = (
            0
            if not user_info or user_info["role"] not in [200, 201, 254, 555]
            else user_info["role"]
        )
        new_status = (
            user_info.get("status", 0)
            if user_info and user_info.get("status") in (9, 11)
            else 5
        )
        await table_xndc_users.update_one(
            {"id": trigger_uid},
            {"$set": {"role": role, "status": new_status}},
        )
        await Communities.invalidate_head_cache(ndcId)

        return Base.Answer({}, spent_time=timestamp() - t1)
    except Exception as e:
        print(f"Error in leave_community: {e}")
        return Errors.InternalServerError(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


# get community info
# [GET] /g/s/community/{ndcId}


@communities.get("/g/s/community/info")
@communities.get("/x{ndcId}/s/community/info")
@communities.get("/g/s-x{ndcId}/community/info")
async def get_community_info(request: Request, ndcId: int = 0):
    t1 = timestamp()
    uid = request.state.session.get("uid")

    db = await Database().init()
    try:
        ndc_info = await Communities.Info(ndcId, db, uid)
        if not ndc_info:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

        # influencerList came from a community field nothing writes; fill it from the members marked with
        # influencerInfo (POST /influencer/{uid}), otherwise ACM's VIP screen stays empty.
        if ndcId > 0 and isinstance(ndc_info, dict):
            rows = (
                db.get(f"x{ndcId}", "Users")
                .find(
                    {
                        "influencerInfo": {"$exists": True},
                        "status": {"$nin": [5, 9, 10, 11]},
                    },
                    {"id": 1},
                )
                .sort("createdTime", -1)
                .limit(100)
            )
            ndc_info["influencerList"] = [
                p
                for p in await gather_map(
                    lambda u: profile(db, ndcId, u, uid),
                    [row["id"] async for row in rows],
                )
                if p
            ]

        users_table = db.get(f"x{ndcId}", "Users")
        user_info = await users_table.find_one({"id": uid})
        if not user_info:
            full_user_data = None
        else:
            full_user_data = User.GetUserInfo(user_info, triggerUserId=uid, ndcId=ndcId)

        return Base.Answer(
            {
                "community": ndc_info,
                "isCurrentUserJoined": bool(ndc_info.get("membershipStatus", 0)),
                "currentUserInfo": {"userProfile": full_user_data},
                #| {"membershipStatus": ndc_info.get("membershipStatus", 0)},
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


# guidelines
@communities.get("/g/s/community/official-guideline")
@communities.get("/x{ndcId}/s/community/official-guideline")
async def get_official_guidelines(
    request: Request, ndcId: int = 0, language: str = "en"
):
    try:
        file = await aioyaml("files/guidelines.yaml")
        language = (
            language.lower() if language.lower() in Config.LANG_SEGMENTS else "en"
        )
        try:
            guideline = file[language]
        except Exception:
            guideline = file.get("en", "Error loading file.")
    except Exception as e:
        print("Cant get official guidelines via yaml!:", e)
        guideline = "[b]Oh no!\nSomething went wrong. Please try again later."
        # maybe do not hardcode strings? we can parse ndclang, lookup i18n...

    return Base.Answer(
        {
            "officialGuideline": {
                "content": guideline,
                "mediaList": [],
            },
        },
    )


@communities.get("/g/s/community/guideline")
@communities.get("/x{ndcId}/s/community/guideline")
@communities.get("/g/s-x{ndcId}/community/guideline")
async def get_community_guidelines(request: Request, ndcId: int = 0):
    t1 = timestamp()

    db = await Database().init()
    try:
        table = db.get(table="Communities")
        info = await table.find_one({"id": ndcId})

        if not info:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

        return Base.Answer(
            {
                "communityGuideline": {
                    "content": info.get("guideline", ""),
                    "mediaList": info.get("guidelineMediaList", []),
                }
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.get("/x{ndcId}/s/user-profile")
async def get_community_profiles(
    ndcId: int,
    request: Request,
    start: int = 0,
    size: int = 25,
    type: str = "",
    q: str = "",
    pageToken: str | None = None,
):
    t1 = timestamp()
    size = size if 0 < size < 101 else 25
    start = max(0, start)

    # The global directory (ndcId 0) is the whole user base; do not list it to
    # anonymous callers.
    if ndcId == 0 and not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    if type in _ACM_CANDIDATES:
        return await _acm_candidates(request, ndcId, type, q, start, size)
    if type == "name":
        return await _acm_name_search(request, ndcId, q, start, size)

    queries = {
        "all": {"status": {"$nin": [5, 9, 10, 11]}, "banned": {"$ne": True}},
        "leaders": {"role": {"$in": [102, 100]}},
        "curators": {"role": 101},
        "recent": {"status": {"$nin": [9, 10, 5]}},
        "summary": {"status": {"$nin": [9, 10, 5]}},  # banned, deleted, leaved
        "banned": {"status": 9},  # staff only, checked below
        "featured": {
            "featuredType": 4,
            "$expr": {
                "$gt": [
                    {
                        "$add": [
                            "$featuredTime",
                            {"$multiply": ["$featuredDuration", 1000]},
                        ]
                    },
                    int(t1 * 1000),
                ]
            },
        },
    }

    query = queries.get(type)
    if type == "uid":
        # Native RTC participants resolve comma-separated account IDs here.
        if not request.state.session.get("validsession"):
            return Errors.InvalidSession()
        from uuid import UUID

        ids = list(dict.fromkeys(part.strip() for part in q.split(",") if part.strip()))
        if len(ids) > 100:
            return Errors.InvalidRequest()
        try:
            if any(str(UUID(value)) != value.lower() for value in ids):
                return Errors.InvalidRequest()
        except ValueError:
            return Errors.InvalidRequest()
        query = {"id": {"$in": ids}, "status": {"$nin": [9, 10, 5]}}
        start = max(0, start)
    if query is None:
        return Errors.InvalidRequest()

    if type == "all":
        from helpers.community_access import page

        start, size = page(start, size, pageToken)
        sort_order = [("createdTime", DESCENDING), ("id", 1)]
    elif type == "featured":
        sort_order = [("featuredType", DESCENDING), ("featuredTime", DESCENDING)]
    elif type in ("recent", "summary"):
        sort_order = [("createdTime", DESCENDING)]
    else:
        sort_order = [("role", DESCENDING), ("createdTime", DESCENDING)]

    db = await Database().init()
    try:
        if type == "all":
            import re

            from helpers.community_access import is_member
            from helpers.functions import str2b85

            if not request.state.session.get("validsession"):
                return Errors.InvalidSession(lang=request.state.lang)
            viewer = request.state.session.get("uid")
            account = await db.get(table="Users").find_one(
                {"id": viewer}, {"role": 1, "status": 1, "banned": 1}
            )
            community = await db.get(table="Communities").find_one(
                {"id": ndcId, "status": 0}, {"memberList": 1, "agent": 1}
            )
            if (
                ndcId <= 0
                or not account
                or account.get("status", 0) in (5, 9, 10, 11)
                or account.get("banned")
                or not community
            ):
                return Errors.NotEnoughRights(lang=request.state.lang)
            global_staff = account.get("role") in (200, 201, 555)
            local = await db.get(f"x{ndcId}", "Users").find_one(
                {"id": viewer}, {"role": 1, "status": 1, "banned": 1}
            )
            local_staff = bool(
                local
                and local.get("role") in (100, 101, 102)
                and local.get("status", 0) not in (5, 9, 10, 11)
                and not local.get("banned")
                and await is_member(db, ndcId, viewer)
            )
            if not (global_staff or local_staff):
                return Errors.NotEnoughRights(lang=request.state.lang)
            member_ids = list(
                dict.fromkeys(
                    (community.get("memberList") or [])
                    + ([community["agent"]] if community.get("agent") else [])
                )
            )
            # Staff-only list: current members, plus banned ones (also after they left) so they can be found and unbanned.
            query = {
                "$or": [
                    {
                        "id": {"$in": member_ids},
                        "status": {"$nin": [5, 9, 10, 11]},
                        "banned": {"$ne": True},
                    },
                    {"status": 9},
                ]
            }
            q = q.strip()
            if len(q) > 100:
                return Errors.InvalidRequest(lang=request.state.lang)
            if q:
                pattern = {"$regex": re.escape(q), "$options": "i"}
                query = {
                    "$and": [
                        query,
                        {
                            "$or": [
                                {"nickname": pattern},
                                {"aminoId": pattern},
                                {"id": q},
                            ]
                        },
                    ]
                }
        if type == "banned":
            from routers.moderation_tools import check_rights

            allowed, _ = await check_rights(db, request.state.session.get("uid"), ndcId)
            if not allowed:
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "Users")
        g_table = db.get(table="Users")

        items = []
        total = await table.count_documents(query)

        page_rows = [
            item
            async for item in table.find(query, PAGE_FIELDS)
            .skip(start)
            .limit(size)
            .sort(sort_order)
        ]
        global_rows = {}
        page_ids = list(dict.fromkeys(item["id"] for item in page_rows))
        if page_ids:
            async for row in g_table.find(
                {"id": {"$in": page_ids}},
                {
                    "id": 1,
                    "tagList": 1,
                    "isPaidSubscriber": 1,
                    "isTeamMember": 1,
                    "isVerified": 1,
                    "status": 1,
                    "extensions.__disabledLevel__": 1,
                },
            ):
                global_rows.setdefault(row["id"], row)
        from helpers.live_profile_frames import attach_frames

        await attach_frames(db, ndcId, page_rows)
        for item in page_rows:
            uid = item["id"]
            global_row = global_rows.get(uid)
            if global_row:
                item["tagList"] = list(
                    set(global_row.get("tagList", []) + item.get("tagList", []))
                )

                item["isPaidSubscriber"] = global_row.get("isPaidSubscriber", False)

                if "isTeamMember" in global_row:
                    item["isTeamMember"] = global_row["isTeamMember"]

                if "isVerified" in global_row:
                    item["isVerified"] = global_row["isVerified"]
                if global_row.get("status", 0) in [9, 10]:
                    item["status"] = global_row["status"]
                if global_row.get("extensions", {}).get("__disabledLevel__"):
                    item["extensions"]["__disabledLevel__"] = global_row["extensions"][
                        "__disabledLevel__"
                    ]

            items.append(
                User.GetUserInfo(
                    item, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
                )
            )

        items = await project_profiles(
            db, ndcId, request.state.session.get("uid"), items
        )
        return Base.Answer(
            {
                "userProfileCount": total,
                "userProfileList": items,
                **(
                    {
                        "paging": {
                            "nextPageToken": str2b85(str(start + size))
                            if start + size < total
                            else None,
                            "prevPageToken": str2b85(str(max(0, start - size)))
                            if start
                            else None,
                        }
                    }
                    if type == "all"
                    else {}
                ),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.post("/x{ndcId}/s/user-profile/featured/reorder")
@not_banned()
async def reorder_featured_users(request: Request, ndcId: int, body: dict):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    uid_list = body.get("uidList") or []
    if not isinstance(uid_list, list) or len(uid_list) > 100:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    uid_list = [i for i in uid_list if isinstance(i, str)]
    base_time = body.get("timestamp", int(timestamp() * 1000))
    if type(base_time) is not int:
        base_time = int(timestamp() * 1000)

    db = await Database().init()
    try:
        from routers.moderation_tools import check_rights

        allowed, _ = await check_rights(db, request.state.session["uid"], ndcId)
        if not allowed:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "Users")
        for index, uid in enumerate(uid_list):
            await table.update_one(
                {"id": uid, "featuredType": 4},
                {"$set": {"featuredTime": base_time - index}},
            )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


def _unique_quick_targets(values):
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and v))


async def _quick_profiles(db, ndcId, uid, targets, online_only=False):
    users = []
    for target in _unique_quick_targets(targets)[:50]:
        if online_only:
            redis = get_redis()
            if ndcId:
                online = bool(await redis.exists(f"x{ndcId}:online:{target}"))
            else:
                online = False
                async for _ in redis.scan_iter(match=f"x*:online:{target}", count=512):
                    online = True
                    break
            if not online:
                continue
        p = await profile(db, ndcId, target, uid)
        if p:
            users.append(p)
    return users


@communities.get("/g/s/user-group/{userGroupType}")
@communities.get("/x{ndcId}/s/user-group/{userGroupType}")
async def get_user_groups(
    request: Request,
    userGroupType: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 20,
    type: str | None = None,
    pageToken: str | None = None,
    stoptime: str | None = None,
):
    t1 = timestamp()
    if userGroupType != UserGroupType.QuickAccess:
        return Base.Answer({"userProfileList": []}, spent_time=timestamp() - t1)
    session = request.state.session
    uid = session.get("uid") if session.get("validsession") else None
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        row = await db.get(f"x{ndcId}", "QuickAccess").find_one({"uid": uid}) or {}
        start = max(0, parse_page_token(pageToken, start))
        size = size if 0 < size <= 100 else 20
        users = await _quick_profiles(
            db, ndcId, uid, row.get("targets"), type == "online"
        )
        total = len(users)
        items = users[start : start + size]
        paging = {
            "nextPageToken": str2b85(str(start + size))
            if start + size < total
            else None,
            "prevPageToken": str2b85(str(max(0, start - size))) if start else None,
        }
        return Base.Answer(
            {
                "userProfileList": items,
                "memberList": items,
                "userList": items,
                "userProfileCount": total,
                "paging": paging,
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.post("/g/s/user-group/{userGroupType}/position")
@communities.post("/x{ndcId}/s/user-group/{userGroupType}/position")
@not_banned()
async def reorder_user_group(request: Request, userGroupType: str, ndcId: int = 0):
    t1 = timestamp()
    if userGroupType != UserGroupType.QuickAccess:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    session = request.state.session
    uid = session.get("uid") if session.get("validsession") else None
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    order = _unique_quick_targets(
        data.get("uidList") or data.get("userIds") or data.get("uids") or []
    )[:50]
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "QuickAccess")
        for _ in range(5):
            row = await table.find_one({"uid": uid})
            if row is None:
                return Base.Answer({}, spent_time=timestamp() - t1)
            current = _unique_quick_targets(row.get("targets"))
            ordered = (
                [u for u in order if u in current]
                + [u for u in current if u not in order]
            )[:50]
            guard = (
                {"_id": row["_id"], "targets": row["targets"]}
                if "targets" in row
                else {"_id": row["_id"], "targets": {"$exists": False}}
            )
            result = await table.update_one(guard, {"$set": {"targets": ordered}})
            if result.matched_count:
                return Base.Answer({}, spent_time=timestamp() - t1)
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@communities.post("/g/s/user-group/{userGroupType}/{targetId}")
@communities.post("/x{ndcId}/s/user-group/{userGroupType}/{targetId}")
@not_banned()
async def add_to_user_group(
    request: Request, userGroupType: str, targetId: str, ndcId: int = 0
):
    t1 = timestamp()
    if userGroupType != UserGroupType.QuickAccess:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    session = request.state.session
    uid = session.get("uid") if session.get("validsession") else None
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "QuickAccess")
        users = db.get(f"x{ndcId}", "Users") if ndcId else db.get(table="Users")
        if not await users.find_one({"id": targetId}, {"_id": 1}):
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
        await table.update_one(
            {"uid": uid}, {"$addToSet": {"targets": targetId}}, upsert=True
        )
        await table.update_one(
            {"uid": uid}, {"$push": {"targets": {"$each": [], "$slice": -50}}}
        )
        return Base.Answer({}, spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.delete("/g/s/user-group/{userGroupType}/{targetId}")
@communities.delete("/x{ndcId}/s/user-group/{userGroupType}/{targetId}")
@not_banned()
async def remove_from_user_group(
    request: Request, userGroupType: str, targetId: str, ndcId: int = 0
):
    t1 = timestamp()
    if userGroupType != UserGroupType.QuickAccess:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    session = request.state.session
    uid = session.get("uid") if session.get("validsession") else None
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        await db.get(f"x{ndcId}", "QuickAccess").update_one(
            {"uid": uid}, {"$pull": {"targets": targetId}}
        )
        return Base.Answer({}, spent_time=timestamp() - t1)
    finally:
        db.close()


_BROWSING_TOPIC_KINDS = {
    "users-browsing-blog-at": "blog",
    "users-browsing-blogs": "blogs",
    "users-browsing-item": "item",
    "users-browsing-item-at": "item",
    "users-browsing-user-profile-at": "user-profile",
    "users-chatting": "chatting",
    "users-chatting-private": "chatting-private",
}


def _pattern_browsing(ndcId: str, kind: str, target_id: str) -> str:
    return f"x{ndcId}:browsing:{kind}:{target_id}:*"


async def _get_browsing_uids(ndcId: str, kind: str, target_id: str | None) -> list[str]:
    redis = get_redis()
    pattern = _pattern_browsing(ndcId, kind, target_id or "-")
    uids = []
    async for key in redis.scan_iter(pattern, count=2048):
        if isinstance(key, bytes):
            key = key.decode()
        uids.append(key.split(":")[-1])
    return uids


async def _get_online_uids(ndcId: int, topic: str | None = None) -> list[str]:
    redis = get_redis()

    if topic and not topic.endswith(":online-members"):
        # ndtopic:x{ndcId}:users-browsing-blog-at:{uuid}
        parts = topic.split(":")
        if len(parts) >= 4 and parts[2] in _BROWSING_TOPIC_KINDS:
            kind = _BROWSING_TOPIC_KINDS[parts[2]]
            target_id = parts[3]
            return await _get_browsing_uids(ndcId, kind, target_id)
        return []

    pattern = f"x{ndcId}:online:*"
    uids = []
    async for key in redis.scan_iter(pattern, count=2048):
        if isinstance(key, bytes):
            key = key.decode()
        uids.append(key.split(":")[2])
    return uids


async def _get_profiles_for_live_layer(ndcId: int, uids: list[str]) -> list[dict]:
    if not uids:
        return []
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Users")
        g_table = db.get(table="Users")
        cursor = table.find(
            {"id": {"$in": uids}, "onlineStatus": {"$ne": OnlineStatus.OFFLINE}},
            LIVE_FIELDS,
        )
        rows_by_id = {row["id"]: row async for row in cursor}
        from helpers.live_profile_frames import attach_frames

        await attach_frames(db, ndcId, list(rows_by_id.values()))
        global_rows = {}
        async for user in g_table.find(
            {"id": {"$in": list(rows_by_id)}},
            {
                "id": 1,
                "tagList": 1,
                "isPaidSubscriber": 1,
                "isTeamMember": 1,
                "isVerified": 1,
                "status": 1,
                "extensions.__disabledLevel__": 1,
            },
        ):
            global_rows.setdefault(user["id"], user)
        result = []
        for u in uids:
            if u in rows_by_id:
                row = rows_by_id[u]
                uid = row["id"]
                global_row = global_rows.get(uid)
                if global_row:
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
                    if global_row.get("extensions", {}).get("__disabledLevel__"):
                        row["extensions"]["__disabledLevel__"] = global_row[
                            "extensions"
                        ]["__disabledLevel__"]
                row["onlineStatus"] = row.get("onlineStatus", OnlineStatus.ONLINE)

                result.append(
                    User.OwnNonSensetiveProfile(row, ndcId=ndcId, membershipStatus=1)
                )
        return result
    finally:
        db.close()


# https://dev-service.altamino.top/api/v1/x3/s/live-layer/public-chats?start=0&size=5
# https://dev-service.altamino.top/api/v1/x3/s/live-layer/blogs?start=0&size=5


@communities.get("/g/s/live-layer")
@communities.get("/x{ndcId}/s/live-layer")
async def live_layer_topic(
    request: Request,
    ndcId: int = 0,
    topic: str | None = None,
    start: int = 0,
    size: int = 20,
):
    if topic is None:
        return Errors.InvalidRequest()

    effective_ndcId = ndcId
    if not effective_ndcId and topic:
        parts = topic.split(":")
        if len(parts) >= 2:
            ndc_part = parts[1]
            if ndc_part.startswith("x"):
                try:
                    effective_ndcId = int(ndc_part[1:])
                except ValueError:
                    pass

    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    if start < 0 or not 1 <= size <= 100:
        return Errors.InvalidRequest()
    if ndcId and effective_ndcId != ndcId:
        return Errors.InvalidRequest()
    if topic.startswith("ndtopic:"):
        scope = topic.split(":", 2)[1]
        expected = "x" + str(effective_ndcId) if effective_ndcId else "g"
        if scope != expected:
            return Errors.InvalidRequest()
    db = await Database().init()
    try:
        viewer = await db.get(f"x{effective_ndcId}", "Users").find_one(
            {"id": request.state.session["uid"]}, {"status": 1}
        )
        if viewer and viewer.get("status", 0) in (9, 10):
            return Errors.NotEnoughRights()
        if not viewer or viewer.get("status", 0) == 5:
            # Visitors (never joined / left) may look at a public community's live layer, like its other pages.
            community = await db.get(table="Communities").find_one(
                {"id": effective_ndcId, "status": 0}, {"joinType": 1}
            )
            if not community or community.get("joinType", 0) not in (0, 1, None):
                return Errors.NotEnoughRights()
            visitor = True
        else:
            visitor = False
    finally:
        db.close()
    try:
        all_uids = await activity_users(
            effective_ndcId, topic, request.state.session["uid"], visitor=visitor
        )
    except NativeError:
        return Errors.NotEnoughRights()
    profiles = await _get_profiles_for_live_layer(effective_ndcId, all_uids)
    db = await Database().init()
    try:
        profiles = await project_profiles(
            db, effective_ndcId, request.state.session["uid"], profiles
        )
    finally:
        db.close()
    total = len(profiles)
    page_profiles = profiles[start : start + size]

    return Base.Answer(
        Base.LiveLayerTopic(
            topic_name=topic,
            users_count=total,
            users_list=page_profiles,
        )
    )


async def _get_chatting_uids(ndcId: int) -> list[str]:
    redis = get_redis()
    pattern = f"x{ndcId}:chat:*:chatting"
    uids = set()
    async for key in redis.scan_iter(pattern, count=2048):
        members = await redis.smembers(key)
        uids.update(m.decode() if isinstance(m, bytes) else m for m in members)
    return list(uids)


async def _get_browsing_kind_uids(ndcId: int, kind: str) -> list[str]:
    redis = get_redis()
    pattern = f"x{ndcId}:browsing:{kind}:*:*"
    uids = set()
    async for key in redis.scan_iter(pattern, count=2048):
        if isinstance(key, bytes):
            key = key.decode()
        uids.add(key.split(":")[-1])
    return list(uids)


async def _homepage_topics(ndcId: int, viewer: str) -> list[dict]:
    topics = []
    # Reuse a single activity scan across every topic for this homepage load.
    raw_cache = {}
    for category in (
        "users-chatting",
        "users-browsing-blogs",
        "users-playing-quizzes",
        "users-polling-polls",
        "users-voting-blogs",
        "users-commenting-blogs",
        "users-browsing-pages",
        "users-live-chatting",
    ):
        name = f"ndtopic:{'x' + str(ndcId) if ndcId else 'g'}:{category}"
        uids = await activity_users(ndcId, name, viewer, raw_cache=raw_cache)
        profiles = await _get_profiles_for_live_layer(ndcId, uids)
        db = await Database().init()
        try:
            profiles = await project_profiles(db, ndcId, viewer, profiles)
        finally:
            db.close()
        topics.append(
            Base.LiveLayerTopic(
                topic_name=name, users_count=len(profiles), users_list=profiles[:20]
            )
        )
    return topics


@communities.get("/g/s/live-layer/homepage")
@communities.get("/x{ndcId}/s/live-layer/homepage")
async def live_layer(request: Request, ndcId: int = 0):
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    try:
        topics = await _homepage_topics(ndcId, request.state.session["uid"])
    except NativeError:
        return Errors.NotEnoughRights()
    return Base.Answer({"liveLayerList": topics})


@communities.post("/g/s/community/joined/reorder")
async def reorder_communities(request: Request):
    t1 = timestamp()
    uid = request.state.session.get("uid")
    data = request.state.json_body
    if not isinstance(data, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    ndcIdList = data.get("ndcIdList", [])
    if (
        not isinstance(ndcIdList, list)
        or not ndcIdList
        or len(ndcIdList) > 1000
        or any(type(i) is not int or i <= 0 for i in ndcIdList)
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    # Dedupe while preserving the requested order.
    ndcIdList = list(dict.fromkeys(ndcIdList))

    db = await Database().init()
    try:
        table = db.get(table="Users")
        row1 = await table.find_one({"id": uid})
        if row1 is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        current_order = row1.get("communityList", [])

        new_front = [ndcId for ndcId in ndcIdList if ndcId in current_order]
        new_front_set = set(new_front)

        remaining = [ndcId for ndcId in current_order if ndcId not in new_front_set]

        new_order = new_front + remaining

        await table.update_one({"id": uid}, {"$set": {"communityList": new_order}})
    finally:
        db.close()

    return Base.Answer(
        spent_time=timestamp() - t1,
    )


# looks like this request allows precheck if you can do it
# for now it will be mocked
# GET /api/v1/x1/s/user-profile/de838eb4-312c-4ba0-9d81-9aad3fc984e1/compose-eligible-check?objectType=chat-thread&objectSubtype=public
@communities.get("/x{ndcId}/s/user-profile/{uid}/compose-eligible-check")
@validauth_required
async def compose_eligible_check(request: Request, ndcId: int, uid: str):
    trigger_uid = request.state.session.get("uid")
    if trigger_uid != uid:
        return Errors.InvalidRequest()

    return Base.Answer()


# Leader's Picks: native ACM and Amino clients use these same routes.
KINDRED_FIELD = "kindredCommunityIds"
KINDRED_LIMIT = 25


def _kindred_ids(row):
    raw = row.get(KINDRED_FIELD) or []
    return list(dict.fromkeys(i for i in raw if type(i) is int and i > 0))[
        :KINDRED_LIMIT
    ]


async def _kindred_source(db, ndcId, uid, write=False):
    from helpers.community_ranking import public_filter

    if ndcId <= 0:
        return None
    table = db.get(table="Communities")
    source = await table.find_one({"id": ndcId, "status": 0})
    if not source:
        return None
    if write:
        if not uid:
            return None
        account = await db.get(table="Users").find_one({"id": uid}, {"status": 1})
        if not account or account.get("status", 0) in (5, 9, 10, 11):
            return None
        member = await db.get(f"x{ndcId}", "Users").find_one({"id": uid})
        if (
            not member
            or member.get("banned")
            or member.get("status", 0) in (5, 9, 10, 11)
        ):
            return None
        if member.get("role") not in (UserRole.Leader, UserRole.Agent):
            return None
        if not await is_member(db, ndcId, uid):
            return None
    elif not await table.find_one(public_filter() | {"id": ndcId}, {"id": 1}):
        if not await is_member(db, ndcId, uid):
            return None
    return source


@communities.get("/g/s/community/kindred")
@communities.get("/x{ndcId}/s/community/kindred")
@communities.get("/g/s-x{ndcId}/community/kindred")
async def get_leaders_choice(
    request: Request,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):

    start = max(0, parse_page_token(pageToken, start))
    size = max(1, min(size, KINDRED_LIMIT))
    t1 = timestamp()
    uid = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not ndcId:
        return Base.Answer(
            {
                "communityList": [],
                "paging": {"nextPageToken": None, "prevPageToken": None},
            },
            spent_time=timestamp() - t1,
        )
    from helpers.community_ranking import public_filter

    db = await Database().init()
    try:
        source = await _kindred_source(db, ndcId, uid)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        ids = [i for i in _kindred_ids(source) if i != ndcId]
        docs = {
            x["id"]: x
            async for x in db.get(table="Communities").find(
                public_filter() | {"id": {"$in": ids}}
            )
        }
        visible = [i for i in ids if i in docs]
        items = [
            await Communities.Info(docs[i], db, uid)
            for i in visible[start : start + size]
        ]
        paging = {
            "nextPageToken": str2b85(str(start + size))
            if start + size < len(visible)
            else None,
            "prevPageToken": str2b85(str(max(0, start - size))) if start else None,
        }
        return Base.Answer(
            {"communityList": items, "communityCount": len(visible), "paging": paging},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.post("/g/s-x{ndcId}/community/kindred")
@communities.post("/x{ndcId}/s/community/kindred")
async def add_leaders_choice(request: Request, ndcId: int):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
        target = data.get("ndcId")
        if type(target) is not int or target <= 0 or target == ndcId:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    from helpers.community_ranking import public_filter

    db = await Database().init()
    try:
        table = db.get(table="Communities")
        source = await _kindred_source(
            db, ndcId, request.state.session["uid"], write=True
        )
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if not await table.find_one(public_filter() | {"id": target}, {"id": 1}):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        # Compare-and-set preserves order and avoids lost updates during concurrent edits.
        for _ in range(5):
            ids = _kindred_ids(source)
            if target in ids:
                return Base.Answer(spent_time=timestamp() - t1)
            if len(ids) >= KINDRED_LIMIT:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            match = {"id": ndcId, "status": 0, KINDRED_FIELD: source.get(KINDRED_FIELD)}
            res = await table.update_one(
                match, {"$set": {KINDRED_FIELD: ids + [target]}}
            )
            if res.matched_count:
                return Base.Answer(spent_time=timestamp() - t1)
            source = await _kindred_source(
                db, ndcId, request.state.session["uid"], write=True
            )
            if source is None:
                break
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@communities.delete("/g/s-x{ndcId}/community/kindred/{target}")
@communities.delete("/x{ndcId}/s/community/kindred/{target}")
async def remove_leaders_choice(request: Request, ndcId: int, target: int):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        source = await _kindred_source(
            db, ndcId, request.state.session["uid"], write=True
        )
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await db.get(table="Communities").update_one(
            {"id": ndcId, "status": 0}, {"$pull": {KINDRED_FIELD: target}}
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.post("/g/s-x{ndcId}/community/kindred/reorder")
@communities.post("/x{ndcId}/s/community/kindred/reorder")
async def reorder_leaders_choice(request: Request, ndcId: int):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
        order = data.get("ndcIdList")
        if (
            not isinstance(order, list)
            or len(order) > KINDRED_LIMIT
            or any(type(i) is not int or i <= 0 for i in order)
            or len(set(order)) != len(order)
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    from helpers.community_ranking import public_filter

    db = await Database().init()
    try:
        table = db.get(table="Communities")
        source = await _kindred_source(
            db, ndcId, request.state.session["uid"], write=True
        )
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        ids = _kindred_ids(source)
        visible = {
            x["id"]
            async for x in table.find(public_filter() | {"id": {"$in": ids}}, {"id": 1})
        }
        if set(order) != visible:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        # Preserve temporarily unavailable picks; they are never returned to the client.
        result = order + [i for i in ids if i not in visible]
        res = await table.update_one(
            {"id": ndcId, "status": 0, KINDRED_FIELD: source.get(KINDRED_FIELD)},
            {"$set": {KINDRED_FIELD: result}},
        )
        if not res.matched_count:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.get("/x{ndcId}/s/community/user-titles")
async def get_community_titles(request: Request, ndcId: int = 0):
    t1 = timestamp()
    db = await Database().init()
    titles = []
    try:
        table = db.get(f"x{ndcId}", "Users")
        user = await table.find_one({})
        titles = user.get("titles", []) if user else []
    finally:
        db.close()
    return Base.Answer({"userTitleList": titles}, spent_time=timestamp() - t1)


REP_PER_MINUTE = 0.5
MAX_ACTIVE_SECONDS_PER_DAY = 16 * 3600
MAX_REP_PER_DAY_FROM_ACTIVE_TIME = REP_PER_MINUTE * 60 * MAX_ACTIVE_SECONDS_PER_DAY
MIN_SECONDS_BETWEEN_REPORTS = 20


# ----stickers

"""
types:
community-shared
my-active-collection
my-favorite-collection
my-collection
"""


async def _shape_collection(
    db, doc: dict, ndcId: int, includeStickers: bool, reader_uid: str | None = None
) -> dict:
    doc = dict(doc)
    doc.pop("_id", None)
    doc.pop("shareRequest", None)
    doc.pop("shareRevision", None)

    sticker_list = doc.get("stickerList", [])
    for sticker in sticker_list:
        sticker.pop("_id", None)

    doc["stickerList"] = sticker_list if includeStickers else []

    author = None
    creator_id = doc.get("creatorId")
    if not doc.get("availableNdcIds", []):
        doc["availableNdcIds"] = [ndcId]
    if creator_id:
        author_doc = await db.get("x0", table="Users").find_one(
            {"id": creator_id}, projection={"_id": 0}
        )
        if author_doc:
            author = User.GetUserInfo(author_doc, ndcId=ndcId)

    if (
        doc.get("isShared")
        and doc.get("collectionType") == 3
        and doc.get("ndcId") == ndcId
    ):
        if not author and creator_id:
            author_doc = await db.get(table="Users").find_one(
                {"id": creator_id}, {"_id": 0}
            )
            if author_doc:
                author = User.GetUserInfo(author_doc, ndcId=ndcId)
        if author:
            author = {**author, "role": 254}
    doc["author"] = author
    # The APK reads uid(), restrictionInfo and ownershipInfo, not the storage columns.
    doc["uid"] = creator_id or doc.get("uid")
    restriction = _restriction(
        price=doc.get("price", 0),
        restrictType=doc.get("restrictType"),
        discountStatus=doc.get("discountStatus"),
        discountValue=doc.get("discountValue"),
        availableDuration=doc.get("availableDuration", 0),
    )
    # Native canUseSticker recognizes 3 (free), 4 (coins) and 2 (A+).
    # Database FREE=1 is an acquisition rule, not a usable native pack restriction.
    if restriction["restrictType"] == 1 and not doc.get("price", 0):
        restriction["restrictType"] = 3
    doc["restrictionInfo"] = restriction
    owned = await _is_owned(db, reader_uid, doc["collectionId"]) if reader_uid else None
    doc["ownershipInfo"] = (owned or {}).get("ownershipInfo")
    doc["isActivated"] = bool((owned or {}).get("isActivated"))
    return doc


async def _is_owned(db, uid: str, collectionId: str) -> dict | None:
    return await db.get(table="UserStoreItems").find_one(
        {
            "uid": uid,
            "objectType": StoreItemType.StickerCollection,
            "objectId": collectionId,
        }
    )


async def _grant_ownership(
    db, uid: str, collectionId: str, isActivated: bool = True
) -> None:
    owned = db.get(table="UserStoreItems")
    existing = await owned.find_one(
        {
            "uid": uid,
            "objectType": StoreItemType.StickerCollection,
            "objectId": collectionId,
        }
    )
    if existing:
        return

    await owned.insert_one(
        {
            "uid": uid,
            "objectId": collectionId,
            "objectType": StoreItemType.StickerCollection,
            "isActivated": isActivated,
            "ownershipInfo": {
                "createdTime": _iso(),
                "expiredTime": None,
                "isAutoRenew": False,
                "ownershipStatus": 1,
            },
            "createdTime": _iso(),
        }
    )


@communities.post("/g/s/sticker-collection/creatable-check")
@communities.post("/x{ndcId}/s/sticker-collection/creatable-check")
@not_banned()
async def sticker_creatable_check(
    request: Request,
    ndcId: int = 0,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")
        g_user = await sensitive_table.find_one({"id": trigger_uid})

        if ndcId == 0:
            if not g_user or not UserRole.is_global_staff(g_user.get("role", 0)):
                return Errors.NotEnoughRights(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

        try:
            body = request.state.json_body
        except Exception:
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        _timestamp = body.get("timestamp")
        collectionType = body.get("collectionType")
    finally:
        db.close()

    return Base.Answer(spent_time=timestamp() - t1)


@communities.get("/g/s/sticker-collection/{collectionId}")
@communities.get("/x{ndcId}/s/sticker-collection/{collectionId}")
async def get_sticker_collection(
    request: Request,
    collectionId: str,
    includeStickers: bool = False,
    ndcId: int = 0,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    db = await Database().init()
    try:
        table = db.get(table="StickerCollections")
        doc = await table.find_one({"collectionId": collectionId})

        if not doc:
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        # A personal pack (collectionType 2) belongs to one account. Other
        # accounts may read it only if it was published (shared) somewhere.
        viewer = request.state.session.get("uid")
        if (
            doc.get("collectionType") == 2
            and doc.get("creatorId") != viewer
            and not doc.get("isShared")
        ):
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        collection = await _shape_collection(
            db, doc, ndcId, includeStickers, reader_uid=viewer
        )
    finally:
        db.close()

    return Base.Answer({"stickerCollection": collection}, spent_time=timestamp() - t1)


@communities.get("/g/s/sticker-collection")
@communities.get("/x{ndcId}/s/sticker-collection")
async def sticker_collections(
    request: Request,
    type: str | None = None,
    includeStickers: bool = False,
    start: int = 0,
    size: int = 20,
    stoptime: str | None = None,
    ndcId: int = 0,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    trigger_uid = request.state.session.get("uid")
    size = size if 0 < size < 101 else 20

    db = await Database().init()
    try:
        table = db.get(table="StickerCollections")

        if type in ("my-active-collection", "my-favorite-collection"):
            from routers.personal_stickers import sync_personal

            await sync_personal(db, trigger_uid, request.state.lang)
            owned_query = {
                "uid": trigger_uid,
                "objectType": StoreItemType.StickerCollection,
            }
            if type == "my-active-collection":
                owned_query["isActivated"] = True

            owned_docs = (
                await db.get(table="UserStoreItems")
                .find(owned_query, {"_id": 0, "objectId": 1})
                .to_list(length=None)
            )
            owned_ids = [d["objectId"] for d in owned_docs]

            query = {
                "status": 0,
                "collectionId": {"$in": owned_ids},
                "$or": [
                    {"collectionType": {"$ne": 3}},
                    {"creatorId": trigger_uid},
                    {"ndcId": ndcId, "isShared": True},
                ],
            }

        elif type == "my-collection":
            query = {"status": 0, "creatorId": trigger_uid}

        elif type == "community-shared":
            from routers.community_sticker_share import manager, member

            if not await member(db, ndcId, trigger_uid) and not await manager(
                db, ndcId, trigger_uid
            ):
                return Errors.NotEnoughRights(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            query = {"status": 0, "isShared": True, "ndcId": ndcId, "collectionType": 3}

        else:
            # Personal packs (collectionType 2) of other accounts stay private
            # unless they were published (shared).
            query = {
                "status": 0,
                "ndcId": ndcId,
                "$or": [
                    {"collectionType": {"$ne": 2}},
                    {"creatorId": trigger_uid},
                    {"isShared": True},
                ],
            }

        if stoptime:
            query["createdTime"] = {"$lt": stoptime}

        total = await table.count_documents(query)
        items = []
        # the community shared section follows the order its leaders set (sharedOrder), newest after
        sort = (
            [("sharedOrder", 1), ("createdTime", -1)]
            if type == "community-shared"
            else [("createdTime", -1)]
        )
        async for doc in table.find(query).sort(sort).skip(start).limit(size):
            items.append(
                await _shape_collection(
                    db,
                    doc,
                    ndcId,
                    includeStickers,
                    reader_uid=request.state.session.get("uid"),
                )
            )
    finally:
        db.close()

    return Base.Answer(
        {"stickerCollectionCount": total, "stickerCollectionList": items},
        spent_time=timestamp() - t1,
    )


@communities.post("/g/s/sticker-collection")
@communities.post("/x{ndcId}/s/sticker-collection")
@not_banned()
async def create_sticker_collection(
    request: Request,
    ndcId: int = 0,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    trigger_uid = request.state.session.get("uid")

    try:
        body = request.state.json_body
    except Exception:
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    description = body.get("description", "")
    collection_icon_index = body.get("iconSourceStickerIndex", 0)
    collection_type = body.get("collectionType")
    collection_name = body.get("name", "Sticker Collection Fallback Name")
    sticker_list = body.get("stickerList", [])

    if not sticker_list or not isinstance(sticker_list, list):
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    if not isinstance(collection_icon_index, int) or isinstance(
        collection_icon_index, bool
    ):
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    if not (0 <= collection_icon_index < len(sticker_list)):
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    if collection_type is not None and (
        isinstance(collection_type, bool) or not isinstance(collection_type, int)
    ):
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    collection_id = str(uuid4())

    if len(sticker_list) > 100:
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    prepared_stickers = []
    for sticker in sticker_list:
        if not isinstance(sticker, dict):
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        name = sticker.get("name")
        icon = sticker.get("icon")

        if not isinstance(name, str) or not name.strip():
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        if (
            not isinstance(icon, str)
            or not icon.strip()
            or len(icon) > 1000
            or not is_app_link(icon)
        ):
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        prepared_stickers.append(
            {
                "stickerId": str(uuid4()),
                "stickerCollectionId": collection_id,
                "name": name.strip(),
                "icon": icon.strip(),
                "iconV2": icon.strip(),
                "smallIcon": icon.strip(),
                "smallIconV2": icon.strip(),
                "mediumIcon": icon.strip(),
                "mediumIconV2": icon.strip(),
                "usedCount": 0,
                "status": 0,
                "extensions": {},
                "createdTime": now,
            }
        )

    icon_sticker = prepared_stickers[collection_icon_index]

    collection = {
        "collectionId": collection_id,
        "ndcId": ndcId,
        "creatorId": trigger_uid,
        "name": collection_name.strip()
        if isinstance(collection_name, str)
        else "Sticker Collection Fallback Name",
        "description": description if isinstance(description, str) else "",
        "collectionType": collection_type,
        "icon": icon_sticker["icon"],
        "smallIcon": icon_sticker["icon"],
        "bannerUrl": None,
        "stickersCount": len(prepared_stickers),
        "usedCount": 0,
        "status": 0,
        "isShared": False,
        "availableNdcIds": [ndcId] if ndcId else [],
        "extensions": {"iconSourceStickerId": icon_sticker["stickerId"]},
        "discountStatus": 0,
        "discountValue": 0,
        "ownerType": 0,
        "restrictType": 1,
        "price": 0,
        "restrictValue": None,
        "availableDuration": 0,
        "stickerList": prepared_stickers,
        "createdTime": now,
        "modifiedTime": now,
    }

    db = await Database().init()
    try:
        global_user = await db.get(table="Users").find_one(
            {"id": trigger_uid}, {"role": 1}
        )
        is_staff = bool(global_user) and UserRole.is_global_staff(
            global_user.get("role", 0)
        )
        # Only platform staff may publish to the official (global) catalog, and
        # only staff choose the type; a member's pack is a community pack (3).
        if ndcId == 0 and not is_staff:
            return Errors.NotEnoughRights(
                spent_time=timestamp() - t1, lang=request.state.lang
            )
        if not is_staff:
            collection["collectionType"] = 3
        elif collection.get("collectionType") not in (1, 2, 3):
            collection["collectionType"] = 2
        collection_type = collection["collectionType"]

        if ndcId > 0 and collection_type == 3:
            from routers.community_sticker_share import member

            if not await member(db, ndcId, trigger_uid):
                return Errors.NotEnoughRights(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
        table = db.get(table="StickerCollections")
        await table.insert_one(dict(collection))

        # автор сразу владеет и активирует собственный пак
        await _grant_ownership(db, trigger_uid, collection_id, isActivated=True)

        result = await _shape_collection(
            db,
            collection,
            ndcId,
            includeStickers=True,
            reader_uid=request.state.session.get("uid"),
        )
    finally:
        db.close()

    return Base.Answer({"stickerCollection": result}, spent_time=timestamp() - t1)


@communities.post("/g/s/sticker-collection/{collectionId}")
@communities.post("/x{ndcId}/s/sticker-collection/{collectionId}")
@not_banned()
async def edit_sticker_collection(
    request: Request,
    collectionId: str,
    ndcId: int = 0,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    trigger_uid = request.state.session.get("uid")

    try:
        body = request.state.json_body
    except Exception:
        return Errors.InvalidRequest(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    db = await Database().init()
    try:
        table = db.get(table="StickerCollections")
        doc = await table.find_one({"collectionId": collectionId})

        if not doc:
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        is_owner = doc.get("creatorId") == trigger_uid
        is_staff = False
        if not is_owner:
            sensitive_table = db.get(table="Users")
            global_user = await sensitive_table.find_one({"id": trigger_uid})
            is_staff = bool(global_user) and UserRole.is_global_staff(
                global_user.get("role", 0)
            )
        is_allowed = is_owner or is_staff

        if not is_allowed:
            return Errors.NotEnoughRights(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        existing_stickers = {
            s["stickerId"]: s for s in doc.get("stickerList", []) if s.get("stickerId")
        }

        set_ops = {}

        if "name" in body:
            name = body["name"]
            if not isinstance(name, str) or not name.strip():
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            set_ops["name"] = name.strip()

        if "description" in body:
            description = body["description"]
            if not isinstance(description, str):
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            set_ops["description"] = description

        if "collectionType" in body:
            collection_type = body["collectionType"]
            if collection_type is not None and (
                isinstance(collection_type, bool)
                or not isinstance(collection_type, int)
            ):
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            # Changing the type (e.g. turning a personal pack into an official one)
            # is staff-only; sending the same value is harmless.
            if collection_type != doc.get("collectionType") and not is_staff:
                return Errors.NotEnoughRights(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            if (
                doc.get("collectionType") == 3
                and doc.get("ndcId", 0) > 0
                and collection_type != 3
            ):
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
            set_ops["collectionType"] = collection_type

        prepared_stickers = None
        if "stickerList" in body:
            sticker_list = body["stickerList"]
            if not sticker_list or not isinstance(sticker_list, list):
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

            now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            prepared_stickers = []

            for sticker in sticker_list:
                if not isinstance(sticker, dict):
                    return Errors.InvalidRequest(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )

                name = sticker.get("name")
                icon = sticker.get("icon")

                if not isinstance(name, str) or not name.strip():
                    return Errors.InvalidRequest(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )

                if not isinstance(icon, str) or not icon.strip():
                    return Errors.InvalidRequest(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )

                sticker_id = sticker.get("stickerId")
                existing = existing_stickers.get(sticker_id) if sticker_id else None

                if existing:
                    prepared_stickers.append(
                        {
                            "stickerId": existing["stickerId"],
                            "stickerCollectionId": collectionId,
                            "name": name.strip(),
                            "icon": icon.strip(),
                            "iconV2": icon.strip(),
                            "smallIcon": icon.strip(),
                            "smallIconV2": icon.strip(),
                            "mediumIcon": icon.strip(),
                            "mediumIconV2": icon.strip(),
                            "usedCount": existing.get("usedCount", 0),
                            "status": existing.get("status", 0),
                            "extensions": existing.get("extensions", {}),
                            "createdTime": existing.get("createdTime", now),
                        }
                    )
                else:
                    prepared_stickers.append(
                        {
                            "stickerId": str(uuid4()),
                            "stickerCollectionId": collectionId,
                            "name": name.strip(),
                            "icon": icon.strip(),
                            "iconV2": icon.strip(),
                            "smallIcon": icon.strip(),
                            "smallIconV2": icon.strip(),
                            "mediumIcon": icon.strip(),
                            "mediumIconV2": icon.strip(),
                            "usedCount": 0,
                            "status": 0,
                            "extensions": {},
                            "createdTime": now,
                        }
                    )

            set_ops["stickerList"] = prepared_stickers
            set_ops["stickersCount"] = len(prepared_stickers)

        if "iconSourceStickerIndex" in body:
            icon_index = body["iconSourceStickerIndex"]
            if not isinstance(icon_index, int) or isinstance(icon_index, bool):
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

            reference_stickers = (
                prepared_stickers
                if prepared_stickers is not None
                else doc.get("stickerList", [])
            )

            if not (0 <= icon_index < len(reference_stickers)):
                return Errors.InvalidRequest(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

            icon_sticker = reference_stickers[icon_index]
            set_ops["icon"] = icon_sticker["icon"]
            set_ops["smallIcon"] = icon_sticker["icon"]
            set_ops["extensions"] = {
                **doc.get("extensions", {}),
                "iconSourceStickerId": icon_sticker["stickerId"],
            }

        if not set_ops:
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        set_ops["modifiedTime"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        if doc.get("collectionType") == 3 and doc.get("ndcId", 0) > 0:
            # Edits cannot swap content after review. The pack owner can submit the new version.
            changed = any(
                doc.get(k) != v for k, v in set_ops.items() if k != "modifiedTime"
            )
            if changed:
                set_ops["isShared"] = False
                result = await table.update_one(
                    {
                        "collectionId": collectionId,
                        "shareRevision": doc.get("shareRevision"),
                    },
                    {
                        "$set": set_ops,
                        "$inc": {"shareRevision": 1},
                        "$unset": {"shareRequest": "", "sharedOrder": ""},
                    },
                )
                if not result.matched_count:
                    return Errors.InvalidRequest(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )
            else:
                await table.update_one(
                    {"collectionId": collectionId}, {"$set": set_ops}
                )
        else:
            await table.update_one({"collectionId": collectionId}, {"$set": set_ops})
        updated = await table.find_one({"collectionId": collectionId})
        collection = await _shape_collection(
            db,
            updated,
            ndcId,
            includeStickers=True,
            reader_uid=request.state.session.get("uid"),
        )
    finally:
        db.close()

    return Base.Answer({"stickerCollection": collection}, spent_time=timestamp() - t1)


@communities.delete("/g/s/sticker-collection/{collectionId}")
@communities.delete("/x{ndcId}/s/sticker-collection/{collectionId}")
@not_banned()
async def delete_sticker_collection(
    request: Request,
    collectionId: str,
    ndcId: int = 0,
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    try:
        table = db.get(table="StickerCollections")
        doc = await table.find_one({"collectionId": collectionId})

        if not doc:
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        is_owner = doc.get("creatorId") == trigger_uid
        is_allowed = is_owner

        if not is_allowed:
            sensitive_table = db.get(table="Users")
            global_user = await sensitive_table.find_one({"id": trigger_uid})
            if global_user and UserRole.is_global_staff(global_user.get("role", 0)):
                is_allowed = True

        if not is_allowed:
            return Errors.NotEnoughRights(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        await table.delete_one({"collectionId": collectionId})

        # чистим владение у всех, кто добавил себе этот пак
        await db.get(table="UserStoreItems").delete_many(
            {"objectType": StoreItemType.StickerCollection, "objectId": collectionId}
        )
    finally:
        db.close()

    return Base.Answer(spent_time=timestamp() - t1)


@communities.post("/g/s/sticker-collection/{collectionId}/activate")
@communities.post("/x{ndcId}/s/sticker-collection/{collectionId}/activate")
async def activate_sticker_collection(
    request: Request,
    collectionId: str,
    ndcId: int = 0,
):
    return await _set_collection_activation(request, collectionId, ndcId, True)


@communities.post("/g/s/sticker-collection/{collectionId}/deactivate")
@communities.post("/x{ndcId}/s/sticker-collection/{collectionId}/deactivate")
@not_banned()
async def deactivate_sticker_collection(
    request: Request,
    collectionId: str,
    ndcId: int = 0,
):
    return await _set_collection_activation(request, collectionId, ndcId, False)


async def _set_collection_activation(
    request: Request, collectionId: str, ndcId: int, activate: bool
):
    t1 = timestamp()

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    try:
        table = db.get(table="StickerCollections")
        doc = await table.find_one({"collectionId": collectionId})

        if not doc:
            return Errors.DataNotExist(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        if (
            activate
            and doc.get("collectionType") == 3
            and doc.get("ndcId", 0) > 0
            and doc.get("creatorId") != trigger_uid
        ):
            from routers.community_sticker_share import member

            if not (
                doc.get("status") == 0
                and doc.get("isShared")
                and doc.get("ndcId") == ndcId
                and await member(db, ndcId, trigger_uid)
            ):
                return Errors.NotEnoughRights(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )
        owned = db.get(table="UserStoreItems")
        existing = await owned.find_one(
            {
                "uid": trigger_uid,
                "objectType": StoreItemType.StickerCollection,
                "objectId": collectionId,
            }
        )

        if existing:
            await owned.update_one(
                {
                    "uid": trigger_uid,
                    "objectType": StoreItemType.StickerCollection,
                    "objectId": collectionId,
                },
                {"$set": {"isActivated": activate}},
            )
        elif activate:
            # Self-activation only adds a pack the account does not own yet, so it
            # must be free and visible: paid, subscription-only or hidden packs
            # have to go through the normal purchase flow.
            if doc.get("creatorId") != trigger_uid:
                free = not doc.get("price") and doc.get("restrictType") in (
                    None,
                    0,
                    1,
                    3,
                )
                visible = doc.get("status") == 0 and (
                    doc.get("isShared") or doc.get("collectionType") != 2
                )
                if not (free and visible):
                    return Errors.NotEnoughRights(
                        spent_time=timestamp() - t1, lang=request.state.lang
                    )
            await _grant_ownership(db, trigger_uid, collectionId, isActivated=True)
        else:
            return Errors.InvalidRequest(
                spent_time=timestamp() - t1, lang=request.state.lang
            )

        collection = await _shape_collection(
            db,
            doc,
            ndcId,
            includeStickers=True,
            reader_uid=request.state.session.get("uid"),
        )
    finally:
        db.close()

    return Base.Answer({"stickerCollection": collection}, spent_time=timestamp() - t1)


@communities.post("/x{ndcId}/s/tipping")
@communities.post("/g/s/blog/tipping")
@turtlelimiter(limit=5, period=TurtleTime.minute, tag="tip")
@not_banned()
async def tipping(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session.get("uid")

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

    objectId = data.get("objectId")
    objectType = data.get("objectType")
    if not isinstance(objectId, str) or not objectId or type(objectType) is not int:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    _ctx = data.get("tippingContext")
    _raw_tx = _ctx.get("transactionId") if isinstance(_ctx, dict) else None
    transactionId = (
        _raw_tx
        if isinstance(_raw_tx, str) and 0 < len(_raw_tx) <= 200
        else str(uuid4())
    )

    # remake it later
    tables = {}
    for x in [
        BlogType.Basic,
        BlogType.Wiki,
        BlogType.Question,
        BlogType.Vote,
        BlogType.Image,
    ]:
        tables[x] = "Blogs"

    table = tables.get(objectType)
    if not table:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    users_table = db.get(table="Users")
    sender = await users_table.find_one({"id": trigger_uid})
    if sender is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    if sender.get("coins", 0.0) < coins:
        db.close()
        return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)

    blogs_table = db.get(f"x{ndcId}", table)
    _object = await blogs_table.find_one({"id": objectId})
    if _object is None:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    author_uid = _object.get("authorId")

    if author_uid == trigger_uid:
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    # A tipped community post requires active membership: left (status 5) and banned
    # members are read-only and must not move coins.
    if ndcId and not await is_member(db, ndcId, trigger_uid):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    # Idempotency: a retried request with the same transactionId must not tip twice.
    tip_tx = db.get(table="TipTransactions")
    marker = await tip_tx.update_one(
        {"_id": transactionId},
        {
            "$setOnInsert": {
                "uid": trigger_uid,
                "objectId": objectId,
                "ndcId": ndcId,
                "coins": coins,
                "createdAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        },
        upsert=True,
    )
    if marker.upserted_id is None:
        current = await blogs_table.find_one({"id": objectId}, {"tipInfo": 1})
        db.close()
        return Base.Answer(
            {"tipInfo": (current or {}).get("tipInfo", {})},
            spent_time=timestamp() - t1,
        )

    # Deduct from sender (only if the balance still covers it) and credit author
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
            targetId=objectId,
            title=_object.get("title"),
        )
        await coin_ledger.record(
            db,
            author_uid,
            coins,
            "tip_received",
            ndcId,
            targetId=objectId,
            title=_object.get("title"),
        )
    else:
        db.close()
        return Errors.DataNotExist(spent_time=timestamp() - t1, lang=request.state.lang)

    # Update blog tipInfo leaderboard. Atomic counters: concurrent tips must not
    # overwrite each other. The document shape is unchanged.
    inc = await blogs_table.update_one(
        {"id": objectId, "tipInfo.tippersList.uid": trigger_uid},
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
            {"id": objectId, "tipInfo.tippersList.uid": {"$ne": trigger_uid}},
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
    await blogs_table.update_one(
        {"id": objectId},
        {
            "$set": {
                "tipInfo.tippable": True,
                "tipInfo.tipMinCoin": 1,
                "tipInfo.tipMaxCoin": 500,
            }
        },
    )
    fresh = await blogs_table.find_one({"id": objectId}, {"tipInfo": 1})
    tip_info = (fresh or {}).get("tipInfo", {})
    tippers_list = sorted(
        tip_info.get("tippersList", []),
        key=lambda x: x.get("totalTippedCoins", 0.0),
        reverse=True,
    )
    updated_tip_info = {
        "tipMaxCoin": 500,
        "tippersCount": len(tippers_list),
        "tippable": True,
        "tipMinCoin": 1,
        "tippedCoins": tip_info.get("tippedCoins", 0),
        "tippersList": tippers_list,
    }
    db.close()

    return Base.Answer({"tipInfo": updated_tip_info}, spent_time=timestamp() - t1)


GONE = [5, 9, 10, 11]  # left, banned, deleted, disabled
# leaders, curators and the agent stay out of every ranking (staff competing with members is unfair)
STAFF_ROLES = [100, 101, 102]
ELIGIBLE = {"status": {"$nin": GONE}, "role": {"$nin": STAFF_ROLES}}
MAX_CHUNK = 3600
MAX_AGE = 3 * 24 * 3600  # chunks older than this are ignored
MAX_INTERVAL = Config.ACTIVE_REPORT_MAX_INTERVAL


def _week_key(dt):
    return (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")


def _covered_seconds(chunks, covered_until, now_ts):
    """Seconds of the chunks after covered_until (each second once) and the new covered_until."""
    spans = []
    for chunk in chunks or []:
        if not isinstance(chunk, dict):
            continue
        try:
            chunk_start, chunk_end = int(chunk.get("start")), int(chunk.get("end"))
        except (TypeError, ValueError):
            continue
        if (
            chunk_end <= chunk_start
            or chunk_end - chunk_start > MAX_CHUNK
            or chunk_end > now_ts + 60
            or chunk_end < now_ts - MAX_AGE
        ):
            continue
        spans.append((chunk_start, min(chunk_end, now_ts)))
    total = 0
    for chunk_start, chunk_end in sorted(spans):
        chunk_start = max(chunk_start, covered_until)
        if chunk_end > chunk_start:
            total += chunk_end - chunk_start
            covered_until = chunk_end
    return total, covered_until


@communities.post("/x{ndcId}/s/community/stats/user-active-time")
@not_banned()
async def user_active_time(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if ndcId == 0:
        return Base.Answer({})
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(
            spent_time=timestamp() - t1, lang=request.state.lang
        )
    uid = request.state.session.get("uid")
    try:
        body = request.state.json_body
    except Exception:
        body = {}
    chunks = body.get("userActiveTimeChunkList") if isinstance(body, dict) else None
    if not chunks or not isinstance(chunks, list):
        return Base.Answer({})

    now = datetime.now(UTC)
    now_ts = int(now.timestamp())
    today, week = now.strftime("%Y-%m-%d"), _week_key(now)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Users")
        for _ in range(
            3
        ):  # another report of the same member may land at the same time: retry on top of it
            row = await table.find_one(
                {"id": uid},
                {
                    "activeCoveredUntil": 1,
                    "lastActiveTime": 1,
                    "lastActiveReportTs": 1,
                    "lastActiveDay": 1,
                    "lastActiveWeek": 1,
                    "minutesPerDay": 1,
                    "minutesPerWeek": 1,
                    f"activeTime.{today}": 1,
                },
            )
            if row is None:
                return Base.Answer({}, spent_time=timestamp() - t1)
            had_report = "lastActiveReportTs" in row
            covered = int(
                row.get("activeCoveredUntil") or row.get("lastActiveTime") or 0
            )
            last_report = int(row.get("lastActiveReportTs") or 0)
            real_elapsed = (now_ts - last_report) if last_report else MAX_INTERVAL
            seconds, covered_after = _covered_seconds(chunks, covered, now_ts)
            seconds = min(seconds, max(real_elapsed, 0), MAX_INTERVAL)
            if seconds <= 0:
                return Base.Answer({}, spent_time=timestamp() - t1)

            day_changed, week_changed = (
                row.get("lastActiveDay") != today,
                row.get("lastActiveWeek") != week,
            )
            today_before = (
                0 if day_changed else ((row.get("activeTime") or {}).get(today) or 0)
            )
            capped = min(seconds, max(MAX_ACTIVE_SECONDS_PER_DAY - today_before, 0))
            per_day = 0 if day_changed else (row.get("minutesPerDay") or 0)
            per_week = 0 if week_changed else (row.get("minutesPerWeek") or 0)
            set_fields = {
                "lastActiveTime": now_ts,
                "lastActiveReportTs": now_ts,
                "lastActiveDay": today,
                "lastActiveWeek": week,
                "activeCoveredUntil": covered_after,
                "minutesPerDay": round(per_day + capped / 60, 2),
                "minutesPerWeek": round(per_week + capped / 60, 2),
            }
            update = {"$set": set_fields, "$unset": {"reportedChunkHashes": ""}}
            if capped > 0:
                rep_before = min(
                    today_before / 60 * REP_PER_MINUTE, MAX_REP_PER_DAY_FROM_ACTIVE_TIME
                )
                rep_after = min(
                    (today_before + capped) / 60 * REP_PER_MINUTE,
                    MAX_REP_PER_DAY_FROM_ACTIVE_TIME,
                )
                inc = {"activeTimeTotal": capped, f"activeTime.{today}": capped}
                if round(rep_after - rep_before, 2) > 0:
                    inc["reputation"] = round(rep_after - rep_before, 2)
                update["$inc"] = inc
            guard = (
                {"id": uid, "lastActiveReportTs": row["lastActiveReportTs"]}
                if had_report
                else {"id": uid, "lastActiveReportTs": {"$exists": False}}
            )
            if (await table.update_one(guard, update)).modified_count:
                break
        return Base.Answer({}, spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.get("/g/s-x{ndcId}/community/leaderboard")
@communities.get("/x{ndcId}/s/community/leaderboard")
async def get_leaderboard(
    request: Request,
    ndcId: int = 0,
    rankingType: int = 1,
    pageToken: str | None = None,
    start: int = 0,
    size: int = 20,
):
    t1 = timestamp()
    size = size if 0 < size < 101 else 20
    start = max(parse_page_token(pageToken, start), 0)
    viewer = request.state.session.get("uid")
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Users")
        streaks = {}
        if rankingType == 4:
            # Rank by the streak stored on the member row (kept current on every
            # check-in) so the whole collection is never loaded into memory.
            today = date_str(server_today())
            yesterday = date_str(server_today() - timedelta(days=1))
            query = {
                "consecutiveDaysOfCheckIns": {"$gt": 0},
                "lastCheckInDate": {"$in": [today, yesterday]},
                **ELIGIBLE,
            }
            users = [
                r
                async for r in table.find(query)
                .sort(
                    [
                        ("consecutiveDaysOfCheckIns", DESCENDING),
                        ("reputation", DESCENDING),
                        ("id", 1),
                    ]
                )
                .skip(start)
                .limit(size)
            ]
            streaks = {r["id"]: r.get("consecutiveDaysOfCheckIns") or 0 for r in users}
        else:
            now = datetime.now(UTC)
            field, scope = {
                1: ("minutesPerDay", {"lastActiveDay": now.strftime("%Y-%m-%d")}),
                2: ("minutesPerWeek", {"lastActiveWeek": _week_key(now)}),
                3: ("reputation", {}),
                5: ("totalQuizHighestScore", {}),
            }.get(
                rankingType,
                ("minutesPerDay", {"lastActiveDay": now.strftime("%Y-%m-%d")}),
            )
            users = [
                r
                async for r in table.find({field: {"$gt": 0}, **ELIGIBLE, **scope})
                .sort([(field, DESCENDING), ("id", 1)])
                .skip(start)
                .limit(size)
            ]

        result = []
        for item in users:
            async with await StoreService.create(item["id"], ndcId) as svc:
                item["iconFrame"] = await svc.frame_icon(item.get("frameId"))
            if item["id"] in streaks:
                item["consecutiveCheckInDays"] = streaks[item["id"]]
            info = User.GetUserInfo(item, ndcId=ndcId, triggerUserId=viewer)
            if isinstance(info, dict):
                # The app shows activeTime (int, seconds) as "N+ mins"; the stored activeTime is a per-day map,
                # so send the minutes of the board being shown (today for daily, this week otherwise).
                minutes = (
                    item.get("minutesPerWeek" if rankingType == 2 else "minutesPerDay")
                    or 0
                )
                if rankingType not in (1, 2):
                    minutes = (
                        item.get("minutesPerDay") or 0
                        if item.get("lastActiveDay")
                        == datetime.now(UTC).strftime("%Y-%m-%d")
                        else 0
                    )
                info["activeTime"] = int(round(float(minutes) * 60))
            result.append(info)
        return Base.Answer(
            {
                "userProfileList": result,
                "paging": calculate_page_tokens(start, size, result),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.post("/x{ndcId}/s/community/configuration")
@communities.post("/g/s-x{ndcId}/community/configuration")
async def acm_native_configuration(request: Request, ndcId: int):
    from helpers.acm_native_config import apply_config

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
        if not isinstance(data, dict):
            raise ValueError
    except (TypeError, ValueError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    db = await Database().init()
    try:
        for _ in range(4):
            source = await _kindred_source(db, ndcId, uid, write=True)
            if source is None:
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            old = source.get("configuration")
            try:
                conf = apply_config(old, data)
            except (TypeError, ValueError, KeyError, AttributeError) as error:
                # Diagnostics only: never log values, IDs, credentials, or arbitrary text.
                import logging
                import re

                ops = data.get("batch") if "batch" in data else [data]
                paths = []
                if isinstance(ops, list):
                    for op in ops[:20]:
                        path = op.get("path") if isinstance(op, dict) else None
                        if isinstance(path, str) and re.fullmatch(
                            r"(?:module|general|appearance|page)\.[A-Za-z0-9_.\[\]=\-]{1,200}",
                            path,
                        ):
                            paths.append(re.sub(r"\[id=[^\]]+\]", "[id]", path))
                        else:
                            paths.append("[invalid]")
                logging.getLogger(__name__).warning(
                    "ACM configuration rejected: paths=%s error=%s",
                    paths,
                    type(error).__name__,
                )
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            table = db.get(table="Communities")
            result = await table.update_one(
                {"id": ndcId, "status": 0, "configuration": old},
                {
                    "$set": {
                        "configuration": conf,
                        "modifiedTime": datetime.now(UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                },
            )
            if result.matched_count:
                updated = await table.find_one({"id": ndcId})
                community = await Communities.Info(updated, db, uid)
                return Base.Answer(
                    {
                        "community": community,
                        "configuration": community["configuration"],
                    },
                    spent_time=timestamp() - t1,
                )
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


def _native_media(value):
    from urllib.parse import urlsplit

    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError
    for item in value:
        if (
            not isinstance(item, list)
            or not 2 <= len(item) <= 5
            or type(item[0]) is not int
            or not isinstance(item[1], str)
        ):
            raise ValueError
        u = urlsplit(item[1])
        if u.scheme not in ("http", "https") or not u.hostname or len(item[1]) > 2048:
            raise ValueError
    return value


@communities.post("/x{ndcId}/s/community/settings")
@communities.post("/g/s-x{ndcId}/community/settings")
@communities.post("/x{ndcId}/s/community/guideline")
@communities.post("/g/s-x{ndcId}/community/guideline")
async def acm_native_settings(request: Request, ndcId: int):
    import re
    from urllib.parse import urlsplit

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    try:
        data = request.state.json_body
        if not isinstance(data, dict):
            raise ValueError
        updates = {}
        guideline = request.url.path.endswith("/guideline")
        if guideline:
            if "content" in data:
                if not isinstance(data["content"], str) or len(data["content"]) > 60000:
                    raise ValueError
                updates["guideline"] = data["content"]
            if "mediaList" in data:
                updates["guidelineMediaList"] = _native_media(data["mediaList"])
        else:
            # Native ACM uploads media first, then sends a crop object plus
            # transport metadata (uid and timestamp). Validate every setting
            # before the single community update.
            if "icon" in data:
                updates["icon"] = _media_path(data["icon"])
            if "promotionalMediaList" in data:
                updates["coverUrl"] = _media_path(data["promotionalMediaList"])
            for key, limit in (("name", 100), ("tagline", 500), ("content", 60000)):
                if key in data:
                    if (
                        not isinstance(data[key], str)
                        or len(data[key]) > limit
                        or (key == "name" and not data[key].strip())
                    ):
                        raise ValueError
                    updates["description" if key == "content" else key] = data[key]
            if "endpoint" in data:
                value = data["endpoint"]
                if (
                    not isinstance(value, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{2,80}", value)
                    or value.lower() in ("g", "global", "admin", "api")
                ):
                    raise ValueError
                updates["aminoId"] = value
            if "primaryLanguage" in data:
                if data["primaryLanguage"] not in Config.LANG_SEGMENTS:
                    raise ValueError
                updates["lang"] = data["primaryLanguage"]
            if "joinType" in data:
                if type(data["joinType"]) is not int or data["joinType"] not in (
                    0,
                    1,
                    2,
                ):
                    raise ValueError
                updates["joinType"] = data["joinType"]
            if "searchable" in data:
                if type(data["searchable"]) is not bool:
                    raise ValueError
                updates["searchable"] = data["searchable"]
            if "mediaList" in data:
                updates["mediaList"] = _native_media(data["mediaList"])
            if "userAddedTopicList" in data:
                topics = data["userAddedTopicList"]
                if not isinstance(topics, list) or len(topics) > 30:
                    raise ValueError
                if any(
                    not isinstance(t, dict)
                    or not isinstance(t.get("name"), str)
                    or len(t["name"]) > 100
                    for t in topics
                ):
                    raise ValueError
                # Store JSON-shaped native topic entries; prevent database operators and excessive data.
                import json

                if len(json.dumps(topics, ensure_ascii=False)) > 20000:
                    raise ValueError
                if any(any(k.startswith("$") or "." in k for k in t) for t in topics):
                    raise ValueError
                updates["userAddedTopicList"] = topics
            if "themePackUrl" in data:
                value = data["themePackUrl"]
                if not isinstance(value, str) or len(value) > 2048:
                    raise ValueError
                u = urlsplit(value)
                if u.scheme not in ("http", "https") or u.hostname not in (
                    "media.altamino.top",
                    "static.altamino.top",
                    "theme.altamino.top",
                ):
                    raise ValueError
                updates["themeUrl"] = value
        if not updates:
            raise ValueError
    except (TypeError, ValueError, KeyError, AttributeError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        source = await _kindred_source(db, ndcId, uid, write=True)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table="Communities")
        if "aminoId" in updates:
            # Restrict community link changes to the agent, not ordinary leaders.
            if source.get("agent") != uid:
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            if await table.find_one(
                {
                    "id": {"$ne": ndcId},
                    "aminoId": {
                        "$regex": "^" + re.escape(updates["aminoId"]) + "$",
                        "$options": "i",
                    },
                }
            ):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        updates["modifiedTime"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        await table.update_one({"id": ndcId, "status": 0}, {"$set": updates})
        updated = await table.find_one({"id": ndcId})
        return Base.Answer(
            {"community": await Communities.Info(updated, db, uid)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.get("/g/s-x{ndcId}/community/min-info")
@communities.get("/x{ndcId}/s/community/min-info")
async def acm_min_info(request: Request, ndcId: int):
    t1 = timestamp()
    uid = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    db = await Database().init()
    try:
        source = await _kindred_source(db, ndcId, uid)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            {"community": await Communities.Info(source, db, uid)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


# Native ACM statistics, based exclusively on recorded data.
async def _acm_stats_access(db, ndcId, uid):

    if not uid or ndcId <= 0:
        return False
    account = await db.get(table="Users").find_one({"id": uid}, {"status": 1})
    if not account or account.get("status", 0) in (5, 9, 10, 11):
        return False
    if not await db.get(table="Communities").find_one(
        {"id": ndcId, "status": 0}, {"id": 1}
    ):
        return False
    return await staff_level(db, ndcId, uid) >= 1 and await is_member(db, ndcId, uid)


@communities.get("/x{ndcId}/s/community/stats")
async def acm_community_stats(request: Request, ndcId: int):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        if not await _acm_stats_access(db, ndcId, request.state.session["uid"]):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        now = datetime.now(UTC)
        today = now.strftime("%Y-%m-%d")
        month = (now - timedelta(days=29)).strftime("%Y-%m-%d")
        com = await db.get(table="Communities").find_one(
            {"id": ndcId}, {"memberList": 1}
        )
        members = list(set(com.get("memberList") or []))
        users = db.get(f"x{ndcId}", "Users")
        result = await users.aggregate(
            [
                {
                    "$match": {
                        "id": {"$in": members},
                        "status": {"$nin": [5, 9, 10, 11]},
                    }
                },
                {
                    "$group": {
                        "_id": None,
                        "totalMembers": {"$sum": 1},
                        "dailyActiveMembers": {
                            "$sum": {
                                "$cond": [{"$eq": ["$lastActiveDay", today]}, 1, 0]
                            }
                        },
                        "monthlyActiveMembers": {
                            "$sum": {
                                "$cond": [
                                    {
                                        "$and": [
                                            {"$gte": ["$lastActiveDay", month]},
                                            {"$lte": ["$lastActiveDay", today]},
                                        ]
                                    },
                                    1,
                                    0,
                                ]
                            }
                        },
                        "newMembersToday": {
                            "$sum": {
                                "$cond": [
                                    {
                                        "$and": [
                                            {"$gte": ["$createdTime", today]},
                                            {
                                                "$lt": [
                                                    "$createdTime",
                                                    (now + timedelta(days=1)).strftime(
                                                        "%Y-%m-%d"
                                                    ),
                                                ]
                                            },
                                        ]
                                    },
                                    1,
                                    0,
                                ]
                            }
                        },
                    }
                },
            ]
        ).to_list(length=1)
        stats = {
            k: 0
            for k in (
                "totalMembers",
                "dailyActiveMembers",
                "monthlyActiveMembers",
                "newMembersToday",
            )
        }
        if result:
            stats.update({k: int(result[0].get(k, 0)) for k in stats})
        time_rows = await users.aggregate(
            [
                {
                    "$group": {
                        "_id": None,
                        "seconds": {"$sum": {"$ifNull": ["$activeTimeTotal", 0]}},
                    }
                }
            ]
        ).to_list(length=1)
        stats["totalTimeSpent"] = (
            max(0, int(time_rows[0]["seconds"])) if time_rows else 0
        )
        stats["totalPostsCreated"] = await db.get(f"x{ndcId}", "Blogs").count_documents(
            {}
        )
        return Base.Answer({"communityStats": stats}, spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.get("/x{ndcId}/s/community/stats/moderation")
async def acm_moderation_stats(
    request: Request,
    ndcId: int,
    type: str = "leader",
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    from helpers.functions import str2b85

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if type not in ("leader", "curator"):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        if not await _acm_stats_access(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        com = await db.get(table="Communities").find_one(
            {"id": ndcId}, {"memberList": 1, "agent": 1}
        )
        members = list(set((com.get("memberList") or []) + [com.get("agent")]) - {None})
        roles = (
            [UserRole.Leader, UserRole.Agent]
            if type == "leader"
            else [UserRole.Curator]
        )
        users = db.get(f"x{ndcId}", "Users")
        query = {
            "id": {"$in": members},
            "role": {"$in": roles},
            "status": {"$nin": [5, 9, 10, 11]},
        }
        rows = (
            await users.find(query)
            .sort("id", 1)
            .skip(start)
            .limit(size + 1)
            .to_list(length=size + 1)
        )
        more = len(rows) > size
        rows = rows[:size]
        now = datetime.now(UTC)
        days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
        counts = (
            await db.get(f"x{ndcId}", "ModerationHistory")
            .aggregate(
                [
                    {
                        "$match": {
                            "authorId": {"$in": [r["id"] for r in rows]},
                            "createdTime": {"$gte": days[-1]},
                        }
                    },
                    {"$group": {"_id": "$authorId", "count": {"$sum": 1}}},
                ]
            )
            .to_list(length=size)
        )
        by_uid = {r["_id"]: r["count"] for r in counts}
        items = []
        for row in rows:
            value = User.GetUserInfo(row, ndcId=ndcId, triggerUserId=uid)
            active = row.get("activeTime") or {}
            seconds = sum(
                max(0, active.get(day, 0))
                for day in days
                if isinstance(active.get(day, 0), (int, float))
            )
            value.update(
                {
                    "adminLogCountIn7Days": by_uid.get(row["id"], 0),
                    "avgDailySpendTimeIn7Days": int(seconds / 420),
                }
            )
            items.append(value)
        return Base.Answer(
            {
                "userList": items,
                "userProfileList": items,
                "paging": {
                    "nextPageToken": str2b85(str(start + size)) if more else None,
                    "prevPageToken": str2b85(str(max(0, start - size)))
                    if start
                    else None,
                },
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.get("/g/s-x{ndcId}/community/main-topics")
@communities.get("/x{ndcId}/s/community/main-topics")
@communities.post("/g/s-x{ndcId}/community/main-topics")
@communities.post("/x{ndcId}/s/community/main-topics")
async def acm_main_topics(request: Request, ndcId: int):
    from helpers.acm_topics import CATEGORY_IDS, category_options, clean_ids

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    db = await Database().init()
    try:
        source = await _kindred_source(db, ndcId, uid, write=True)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if request.method == "POST":
            try:
                data = request.state.json_body
                ids = clean_ids(data["mainTopics"])
            except (TypeError, ValueError, KeyError):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            result = await db.get(table="Communities").update_one(
                {"id": ndcId, "status": 0},
                {
                    "$set": {
                        "mainTopics": ids,
                        "modifiedTime": datetime.now(UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                },
            )
            if not result.matched_count:
                return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        else:
            ids = list(
                dict.fromkeys(
                    i
                    for i in (source.get("mainTopics") or [])
                    if type(i) is int and i in CATEGORY_IDS
                )
            )[:5]
        return Base.Answer(
            {
                "joinedTopicIdList": ids,
                "topicOptionList": category_options(source.get("lang", "en")),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.get("/x{ndcId}/s/topic/suggest-topics")
async def acm_topic_suggestions(
    request: Request, ndcId: int, q: str = "", language: str | None = None
):
    from helpers.acm_topics import category_options
    from helpers.community_ranking import public_filter
    from helpers.community_ranking_signals import normalize

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    q = normalize(q.strip()[:100])
    db = await Database().init()
    try:
        source = await _kindred_source(
            db, ndcId, request.state.session["uid"], write=True
        )
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        lang = source.get("lang", "en")
        candidates = {}
        for row in category_options(lang):
            candidates[normalize(row["name"])] = {
                "topicId": 0,
                "name": row["name"],
                "communityCount": 0,
            }
        if q:
            # Only suggest tags already publicly discoverable in this language.
            pipeline = [
                {"$match": public_filter(lang)},
                {"$unwind": "$userAddedTopicList"},
                {
                    "$match": {
                        "userAddedTopicList.name": {
                            "$type": "string",
                            "$regex": regex_escape(q),
                            "$options": "i",
                        }
                    }
                },
                {
                    "$group": {
                        "_id": "$userAddedTopicList.name",
                        "communityCount": {"$sum": 1},
                    }
                },
                {"$sort": {"communityCount": -1, "_id": 1}},
                {"$limit": 100},
            ]
            for row in (
                await db.get(table="Communities")
                .aggregate(pipeline, maxTimeMS=1500)
                .to_list(length=100)
            ):
                name = row["_id"].strip()
                if not name or len(name) > 100:
                    continue
                key = normalize(name)
                if key not in candidates:
                    candidates[key] = {
                        "topicId": 0,
                        "name": name,
                        "communityCount": row["communityCount"],
                    }
        matches = [(key, value) for key, value in candidates.items() if q and q in key]
        matches.sort(
            key=lambda pair: (
                not pair[0].startswith(q),
                -pair[1]["communityCount"],
                pair[0],
            )
        )
        return Base.Answer(
            {"topicList": [v for _, v in matches[:20]], "language": lang},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.get("/x{ndcId}/s/community/configuration")
@communities.get("/g/s-x{ndcId}/community/configuration")
async def acm_native_configuration_read(request: Request, ndcId: int):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = request.state.session["uid"]
    db = await Database().init()
    try:
        source = await _kindred_source(db, ndcId, uid, write=True)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        community = await Communities.Info(source, db, uid)
        return Base.Answer(
            {"configuration": community["configuration"], "community": community},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


# ================================================================== community membership requests, role
# invitations and the shared-sticker section (merged from the former gap_community router)


def _uid(request):
    session = request.state.session
    return session.get("uid") if session.get("validsession") else None


async def _json(request):
    try:
        data = request.state.json_body
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _request_public(row, applicant=None):
    return {
        k: row[k]
        for k in (
            "ndcId",
            "uid",
            "status",
            "message",
            "requestId",
            "createdTime",
            "modifiedTime",
        )
    } | {"applicant": applicant}


async def _review_allowed(db, ndcId, uid):
    from routers.communities import _kindred_source

    return await _kindred_source(db, ndcId, uid, write=True) is not None


@communities.post("/x{ndcId}/s/community/membership-request")
async def membership_request(request: Request, ndcId: int):
    """Create a real pending application. Open communities retain immediate joining."""
    from routers.communities import join_community

    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    data = await _json(request)
    message = data.get("message", "")
    if not isinstance(message, str) or len(message) > 500:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        community = await db.get(table="Communities").find_one(
            {"id": ndcId, "status": 0}
        )
        account = await db.get(table="Users").find_one({"id": uid})
        local = await db.get(f"x{ndcId}", "Users").find_one(
            {"id": uid}, {"status": 1, "banned": 1}
        )
        if not community or not account:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if account.get("status", 0) in (5, 9, 10, 11) or (
            local and (local.get("status", 0) in (9, 10, 11) or local.get("banned"))
        ):
            return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)
        if community.get("joinType", 0) == 0 or await is_member(db, ndcId, uid):
            answer = await join_community(request=request, ndcId=ndcId)
            if answer.status_code >= 400:
                return answer
            return Base.Answer(
                {
                    "communityMembershipRequest": {
                        "ndcId": ndcId,
                        "uid": uid,
                        "status": 2,
                        "message": message,
                    }
                },
                spent_time=timestamp() - t1,
            )
        if community.get("joinType") != 1:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "MembershipRequests")
        key = {"_id": uid}
        for _ in range(4):
            prev = await table.find_one(key)
            if prev and prev.get("status") == 1:
                return Base.Answer(
                    {"communityMembershipRequest": _request_public(prev)},
                    spent_time=timestamp() - t1,
                )
            now = now_iso()
            row = {
                "ndcId": ndcId,
                "uid": uid,
                "status": 1,
                "message": message,
                "requestId": str(uuid4()),
                "createdTime": now,
                "modifiedTime": now,
            }
            if prev:
                result = await table.update_one(
                    key | {"requestId": prev["requestId"], "status": prev["status"]},
                    {
                        "$set": row,
                        "$unset": {
                            "reviewToken": "",
                            "reviewUntil": "",
                            "reviewerUid": "",
                        },
                    },
                )
                if not result.matched_count:
                    continue
            else:
                try:
                    await table.insert_one(key | row)
                except DuplicateKeyError:
                    continue
            return Base.Answer(
                {"communityMembershipRequest": _request_public(row)},
                spent_time=timestamp() - t1,
            )
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@communities.get("/x{ndcId}/s/community/membership-request")
@communities.get("/x{ndcId}/s/community/membership-request/count")
async def membership_request_list(
    request: Request,
    ndcId: int,
    status: str = "pending",
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if status not in ("pending", "approved", "rejected"):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    start, size = page(start, size, pageToken)
    db = await Database().init()
    try:
        if not await _review_allowed(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "MembershipRequests")
        query = {"status": {"pending": 1, "approved": 2, "rejected": 3}[status]}
        count = await table.count_documents(query)
        if request.url.path.endswith("/count"):
            return Base.Answer(
                {"communityMembershipRequestCount": count}, spent_time=timestamp() - t1
            )
        rows = (
            await table.find(query)
            .sort([("createdTime", -1), ("requestId", 1)])
            .skip(start)
            .limit(size + 1)
            .to_list(length=size + 1)
        )
        more = len(rows) > size
        items = []
        for row in rows[:size]:
            applicant = await profile(db, 0, row["uid"], uid)
            items.append(_request_public(row, applicant))
        return Base.Answer(
            {
                "communityMembershipRequestCount": count,
                "communityMembershipRequestList": items,
                "paging": {
                    "nextPageToken": str2b85(str(start + size)) if more else None,
                    "prevPageToken": str2b85(str(max(0, start - size)))
                    if start
                    else None,
                },
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.post("/x{ndcId}/s/community/membership-request/{requestId}/approve")
@communities.post("/x{ndcId}/s/community/membership-request/{requestId}/reject")
async def membership_request_review(request: Request, ndcId: int, requestId: str):
    from routers.communities import _join_community_member

    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if len(requestId) > 128:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    approve = request.url.path.endswith("/approve")
    db = await Database().init()
    try:
        if not await _review_allowed(db, ndcId, uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "MembershipRequests")
        row = await table.find_one({"requestId": requestId})
        if not row:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        desired = 2 if approve else 3
        if row.get("status") == desired:
            return Base.Answer(
                {"communityMembershipRequest": _request_public(row)},
                spent_time=timestamp() - t1,
            )
        if row.get("status") != 1:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        now = now_iso()
        available = {
            "requestId": requestId,
            "status": 1,
            "$or": [
                {"reviewToken": {"$exists": False}},
                {"reviewUntil": {"$lte": now}},
            ],
        }
        if not approve:
            result = await table.update_one(
                available,
                {
                    "$set": {"status": 3, "modifiedTime": now, "reviewerUid": uid},
                    "$unset": {"reviewToken": "", "reviewUntil": ""},
                },
            )
            if not result.matched_count:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        else:
            token = str(uuid4())
            until = (datetime.now(UTC) + timedelta(minutes=3)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            result = await table.update_one(
                available, {"$set": {"reviewToken": token, "reviewUntil": until}}
            )
            if not result.matched_count:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            lock = {"requestId": requestId, "reviewToken": token, "status": 1}
            try:
                if not await _review_allowed(db, ndcId, uid):
                    return Errors.NotEnoughRights(
                        timestamp() - t1, lang=request.state.lang
                    )
                answer = await _join_community_member(
                    ndcId, row["uid"], request.state.lang, requestId, token
                )
                if answer.status_code >= 400:
                    return answer
                result = await table.update_one(
                    lock,
                    {
                        "$set": {
                            "status": 2,
                            "modifiedTime": now_iso(),
                            "reviewerUid": uid,
                        },
                        "$unset": {"reviewToken": "", "reviewUntil": ""},
                    },
                )
                if not result.matched_count:
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )
            finally:
                await table.update_one(
                    lock, {"$unset": {"reviewToken": "", "reviewUntil": ""}}
                )
        row = await table.find_one({"requestId": requestId})
        return Base.Answer(
            {"communityMembershipRequest": _request_public(row)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.get("/x{ndcId}/s/community/probation-log")
async def probation_log(request: Request, ndcId: int, start: int = 0, size: int = 25):
    """Probation (read-only period for new members) is not used by AltAmino: nothing to prompt."""
    t1 = timestamp()
    return Base.Answer(
        {"communityProbationLogCount": 0, "communityProbationLogList": []},
        spent_time=timestamp() - t1,
    )


_TEMPLATES = {
    "pt": [
        ("Aviso", "Olá! Lembre-se de seguir as diretrizes da comunidade. Obrigado!"),
        (
            "Conteúdo removido",
            "Seu conteúdo foi removido porque não segue as diretrizes da comunidade.",
        ),
        ("Spam", "Por favor, não envie spam ou propaganda na comunidade."),
    ],
    "es": [
        ("Aviso", "¡Hola! Recuerda seguir las normas de la comunidad. ¡Gracias!"),
        (
            "Contenido eliminado",
            "Tu contenido fue eliminado porque no sigue las normas de la comunidad.",
        ),
        ("Spam", "Por favor, no envíes spam ni publicidad en la comunidad."),
    ],
    "en": [
        ("Warning", "Hi! Please remember to follow the community guidelines. Thanks!"),
        (
            "Content removed",
            "Your content was removed because it does not follow the community guidelines.",
        ),
        ("Spam", "Please do not post spam or advertising in this community."),
    ],
    "fr": [
        (
            "Avertissement",
            "Bonjour ! N'oubliez pas de respecter les règles de la communauté. Merci !",
        ),
        (
            "Contenu supprimé",
            "Votre contenu a été supprimé car il ne respecte pas les règles de la communauté.",
        ),
        (
            "Spam",
            "Veuillez ne pas publier de spam ou de publicité dans cette communauté.",
        ),
    ],
}


@communities.get("/x{ndcId}/s/admin/message-template")
async def message_templates(request: Request, ndcId: int):
    """Ready-made texts for the staff message composer (leaders/curators only)."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        if await staff_level(db, ndcId, uid) < 1:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()
    lang = (request.state.lang or "en")[:2]
    rows = _TEMPLATES.get(lang, _TEMPLATES["en"])
    return Base.Answer(
        {
            "messageTemplateList": [
                {"title": t, "content": c, "messageType": 0} for t, c in rows
            ]
        },
        spent_time=timestamp() - t1,
    )


# Native role invitations. Only server-created notices can grant roles.
ROLE_INVITE_KIND = "acm-role-invitation-v1"
ROLE_INVITE_TYPES = {"leader": 1, "curator": 2}


async def _role_actor(db, ndcId, actor, notice_type):
    from routers.communities import _kindred_source

    source = await _kindred_source(db, ndcId, actor, write=True)
    if source is None or source.get("agentTransfer"):
        return None
    if notice_type == 1 and source.get("agent") != actor:
        return None
    return source


async def _role_target(db, ndcId, uid):
    from objects.types import UserRole

    if not await is_member(db, ndcId, uid):
        return None
    account = await db.get(table="Users").find_one(
        {"id": uid}, {"status": 1, "role": 1}
    )
    if (
        not account
        or account.get("status", 0) in (5, 9, 10, 11)
        or UserRole.is_global_staff(account.get("role", 0))
    ):
        return None
    return await db.get(f"x{ndcId}", "Users").find_one(
        {"id": uid, "status": {"$nin": [5, 9, 10, 11]}, "banned": {"$ne": True}}
    )


def _role_for_notice(notice_type):
    from objects.types import UserRole

    return {1: UserRole.Leader, 2: UserRole.Curator}[notice_type]


def _available_notice(now):
    return {
        "$or": [
            {"roleReviewToken": {"$exists": False}},
            {"roleReviewUntil": {"$lte": now}},
        ]
    }


@communities.post("/x{ndcId}/s/user-profile/{targetUid}/leader")
@communities.post("/x{ndcId}/s/user-profile/{targetUid}/curator")
async def acm_invite_role(request: Request, ndcId: int, targetUid: str):
    from objects.types import UserRole

    t1 = timestamp()
    actor = _uid(request)
    if not actor:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    notice_type = ROLE_INVITE_TYPES[request.url.path.rsplit("/", 1)[1]]
    db = await Database().init()
    try:
        source = await _role_actor(db, ndcId, actor, notice_type)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        target = await _role_target(db, ndcId, targetUid)
        if actor == targetUid or targetUid == source.get("agent") or not target:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        previous = target.get("role", UserRole.User)
        wanted = _role_for_notice(notice_type)
        if previous == wanted:
            return Base.Answer(spent_time=timestamp() - t1)
        allowed = (
            (UserRole.User, UserRole.Curator) if notice_type == 1 else (UserRole.User,)
        )
        if previous not in allowed:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(f"x{ndcId}", "Notices")
        key = {"_id": f"acm-role:{targetUid}:{notice_type}"}
        for _ in range(4):
            prev = await table.find_one(key)
            if prev and prev.get("status") == 1:
                return Base.Answer(
                    {"noticeId": prev["id"]}, spent_time=timestamp() - t1
                )
            now = now_iso()
            row = {
                "id": str(uuid4()),
                "kind": ROLE_INVITE_KIND,
                "targetUid": targetUid,
                "operatorUid": actor,
                "uid": targetUid,
                "triggerId": actor,
                "ndcId": ndcId,
                "status": 1,
                "noticeType": notice_type,
                "type": notice_type,
                "previousRole": previous,
                "createdTime": now,
                "modifiedTime": now,
                "title": "Leader invitation"
                if notice_type == 1
                else "Curator invitation",
                "content": "",
                "penaltyType": 0,
                "penaltyValue": 0,
            }
            if prev:
                result = await table.update_one(
                    key | {"id": prev["id"], "status": prev.get("status")},
                    {
                        "$set": row,
                        "$unset": {"roleReviewToken": "", "roleReviewUntil": ""},
                    },
                )
                if not result.matched_count:
                    continue
            else:
                try:
                    await table.insert_one(key | row)
                except DuplicateKeyError:
                    continue
            return Base.Answer({"noticeId": row["id"]}, spent_time=timestamp() - t1)
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@communities.delete("/x{ndcId}/s/user-profile/{targetUid}/leader")
@communities.delete("/x{ndcId}/s/user-profile/{targetUid}/curator")
async def acm_remove_role(request: Request, ndcId: int, targetUid: str):
    from objects.types import UserRole

    t1 = timestamp()
    actor = _uid(request)
    if not actor:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    notice_type = ROLE_INVITE_TYPES[request.url.path.rsplit("/", 1)[1]]
    db = await Database().init()
    try:
        source = await _role_actor(db, ndcId, actor, notice_type)
        if source is None:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        target = await _role_target(db, ndcId, targetUid)
        if not target or targetUid == source.get("agent") or actor == targetUid:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        if target.get("role") == UserRole.User:
            return Base.Answer(spent_time=timestamp() - t1)
        if target.get("role") != _role_for_notice(notice_type):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        result = await db.get(f"x{ndcId}", "Users").update_one(
            {
                "id": targetUid,
                "role": _role_for_notice(notice_type),
                "status": {"$nin": [5, 9, 10, 11]},
            },
            {"$set": {"role": UserRole.User}},
        )
        if not result.matched_count:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        await Communities.invalidate_head_cache(ndcId)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.delete("/x{ndcId}/s/notice/{noticeId}")
async def acm_cancel_role_invite(request: Request, ndcId: int, noticeId: str):
    t1 = timestamp()
    actor = _uid(request)
    if not actor:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Notices")
        row = await table.find_one({"id": noticeId, "kind": ROLE_INVITE_KIND})
        if not row:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if row.get("noticeType") == 3:
            from routers.acm_agent import cancel

            return await cancel(db, request, ndcId, row)
        source = await _role_actor(db, ndcId, actor, row["noticeType"])
        if not source:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        now = now_iso()
        result = await table.update_one(
            {"id": noticeId, "kind": ROLE_INVITE_KIND, "status": 1}
            | _available_notice(now),
            {"$set": {"status": 3, "modifiedTime": now, "cancelled": True}},
        )
        if not result.matched_count:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.post("/x{ndcId}/s/notice/{noticeId}/{action}")
@communities.post("/g/s/notice/{noticeId}/{action}")
async def notice_action(request: Request, noticeId: str, action: str, ndcId: int = 0):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if action not in ("accept", "decline"):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Notices")
        row = await table.find_one({"id": noticeId, "targetUid": uid})
        if not row:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if row.get("kind") == ROLE_INVITE_KIND and row.get("noticeType") == 3:
            from routers.acm_agent import respond

            return await respond(db, request, ndcId, row, action)
        desired = 2 if action == "accept" else 3
        if row.get("status") == desired:
            return Base.Answer(spent_time=timestamp() - t1)
        if row.get("kind") != ROLE_INVITE_KIND:
            # Non-role notices retain their existing acknowledgment behavior.
            result = await table.update_one(
                {"id": noticeId, "targetUid": uid}, {"$set": {"status": desired}}
            )
            if not result.matched_count:
                return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
            return Base.Answer(spent_time=timestamp() - t1)
        if row.get("status") != 1 or row.get("noticeType") not in (1, 2):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        now = now_iso()
        query = {
            "id": noticeId,
            "targetUid": uid,
            "kind": ROLE_INVITE_KIND,
            "status": 1,
        }
        if action == "decline":
            result = await table.update_one(
                query | _available_notice(now),
                {"$set": {"status": 3, "modifiedTime": now}},
            )
            if not result.matched_count:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            return Base.Answer(spent_time=timestamp() - t1)
        token = str(uuid4())
        until = (datetime.now(UTC) + timedelta(minutes=3)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        result = await table.update_one(
            query | _available_notice(now),
            {"$set": {"roleReviewToken": token, "roleReviewUntil": until}},
        )
        if not result.matched_count:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        lock = query | {"roleReviewToken": token}
        try:
            source = await _role_actor(db, ndcId, row["operatorUid"], row["noticeType"])
            target = await _role_target(db, ndcId, uid)
            if not source or not target or uid == source.get("agent"):
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            wanted = _role_for_notice(row["noticeType"])
            if target.get("role", 0) != wanted:
                result = await db.get(f"x{ndcId}", "Users").update_one(
                    {
                        "id": uid,
                        "role": row["previousRole"],
                        "status": {"$nin": [5, 9, 10, 11]},
                        "banned": {"$ne": True},
                    },
                    {"$set": {"role": wanted}},
                )
                if not result.matched_count:
                    return Errors.NotEnoughRights(
                        timestamp() - t1, lang=request.state.lang
                    )
                await Communities.invalidate_head_cache(ndcId)
            result = await table.update_one(
                lock,
                {
                    "$set": {"status": 2, "modifiedTime": now_iso()},
                    "$unset": {"roleReviewToken": "", "roleReviewUntil": ""},
                },
            )
            if not result.matched_count:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            return Base.Answer(spent_time=timestamp() - t1)
        finally:
            await table.update_one(
                lock, {"$unset": {"roleReviewToken": "", "roleReviewUntil": ""}}
            )
    finally:
        db.close()


# ------------------------------------------------------------------ community shared stickers section


async def _sticker_manager(request, ndcId, t1):
    uid = _uid(request)
    if not uid:
        return None, Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    if await staff_level(db, ndcId, uid) < 2:
        db.close()
        return None, Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    return db, None


@communities.post("/x{ndcId}/s/store/sections/{sectionId}/items/reorder")
async def shared_stickers_reorder(request: Request, sectionId: str, ndcId: int):
    t1 = timestamp()
    db, error = await _sticker_manager(request, ndcId, t1)
    if error:
        return error
    try:
        data = await _json(request)
        ids = request.query_params.get("objectIdList")
        order = data.get("objectIdList") or []
        if not order and ids:
            import json

            try:
                order = json.loads(ids)
            except ValueError:
                order = ids.split(",")
        order = [i for i in order if isinstance(i, str)][:500]
        table = db.get(table="StickerCollections")
        for position, collection_id in enumerate(order):
            await table.update_one(
                {"collectionId": collection_id, "isShared": True, "ndcId": ndcId},
                {"$set": {"sharedOrder": position}},
            )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.delete(
    "/x{ndcId}/s/store/sections/{sectionId}/items/target-object/{collectionId}"
)
async def shared_stickers_remove(
    request: Request, sectionId: str, collectionId: str, ndcId: int
):
    """Take a pack off the community's shared section; its owner keeps it."""
    t1 = timestamp()
    db, error = await _sticker_manager(request, ndcId, t1)
    if error:
        return error
    try:
        result = await db.get(table="StickerCollections").update_one(
            {"collectionId": collectionId, "isShared": True, "ndcId": ndcId},
            {
                "$set": {"isShared": False},
                "$unset": {"sharedOrder": "", "shareRequest": ""},
            },
        )
        if not result.matched_count:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


# ================================================================== ACM official listing review and
# global profile lookup (merged from the former gap_acm router)


STATUS_NONE, STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED = 0, 1, 2, 3
LISTING_ALERT = {
    "pt": "Comunidades do AltAmino aparecem no Discover automaticamente. A equipe pode tirar do Discover quem quebrar as diretrizes; se isso acontecer, envie um pedido de revisão aqui.",
    "es": "Las comunidades de AltAmino aparecen en Discover automáticamente. El equipo puede quitar las que incumplan las normas; si pasa, envía una solicitud de revisión aquí.",
    "en": "AltAmino communities show up in Discover automatically. The team can remove communities that break the guidelines; if that happens, send a review request here.",
    "fr": "Les communautés AltAmino apparaissent automatiquement dans Discover. L'équipe peut retirer du Discover celles qui enfreignent les règles ; si cela arrive, envoyez une demande de réexamen ici.",
}


async def _leader(db, request, ndcId, t1):
    uid = _uid(request)
    if not uid:
        return None, Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if await staff_level(db, ndcId, uid) < 2:
        return None, Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    return uid, None


@communities.get("/x{ndcId}/s/community/official-listing-alert")
async def listing_alert(request: Request, ndcId: int):
    t1 = timestamp()
    lang = (request.state.lang or "en")[:2]
    return Base.Answer(
        {
            "officialListingAlert": {
                "content": LISTING_ALERT.get(lang, LISTING_ALERT["en"])
            }
        },
        spent_time=timestamp() - t1,
    )


@communities.get("/x{ndcId}/s/community/review-request")
async def review_requests(
    request: Request, ndcId: int, start: int = 0, size: int = 25, status: str = "all"
):
    """Latest listing review request; a community that is listed and never asked counts as approved."""
    t1 = timestamp()
    db = await Database().init()
    try:
        uid, error = await _leader(db, request, ndcId, t1)
        if error:
            return error
        rows = [
            r
            async for r in db.get(table="CommunityReviewRequests")
            .find({"ndcId": ndcId}, {"_id": 0})
            .sort("createdTime", -1)
            .skip(max(start, 0))
            .limit(min(max(size, 1), 50))
        ]
        if not rows and start <= 0:
            community = (
                await db.get(table="Communities").find_one(
                    {"id": ndcId}, {"listedStatus": 1}
                )
                or {}
            )
            if community.get("listedStatus", 2) == 2:
                rows = [
                    {
                        "status": STATUS_APPROVED,
                        "responseMessage": "",
                        "createdTime": None,
                    }
                ]
        return Base.Answer(
            {
                "communityReviewRequestList": [
                    {
                        "status": r.get("status", STATUS_PENDING),
                        "responseMessage": r.get("responseMessage") or "",
                        "createdTime": r.get("createdTime"),
                    }
                    for r in rows
                ]
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@communities.post("/x{ndcId}/s/community/review-request")
async def submit_review_request(request: Request, ndcId: int):
    """Leader asks to be listed again. Stored as pending for the AltAmino team; a listed community is
    already in Discover, so its request is answered as approved right away."""
    t1 = timestamp()
    db = await Database().init()
    try:
        uid, error = await _leader(db, request, ndcId, t1)
        if error:
            return error
        table = db.get(table="CommunityReviewRequests")
        if await table.find_one({"ndcId": ndcId, "status": STATUS_PENDING}, {"_id": 1}):
            return Base.Answer(spent_time=timestamp() - t1)
        community = (
            await db.get(table="Communities").find_one(
                {"id": ndcId}, {"listedStatus": 1}
            )
            or {}
        )
        listed = community.get("listedStatus", 2) == 2
        await table.insert_one(
            {
                "ndcId": ndcId,
                "uid": uid,
                "createdTime": now_iso(),
                "status": STATUS_APPROVED if listed else STATUS_PENDING,
                "responseMessage": "",
            }
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@communities.get("/g/s/user-profile")
async def global_profiles(
    request: Request, type: str = "", q: str = "", start: int = 0, size: int = 25
):
    """Global variant of the member lookup by ids (type=uid, used by voice/video chat participants)."""
    from uuid import UUID

    t1 = timestamp()
    viewer = _uid(request)
    if not viewer:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if type != "uid":
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    ids = list(dict.fromkeys(p.strip() for p in (q or "").split(",") if p.strip()))
    try:
        if len(ids) > 100 or any(str(UUID(v)) != v.lower() for v in ids):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    except ValueError:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        users = [
            p
            for p in await gather_map(lambda u: profile(db, 0, u, viewer), ids)
            if p and p.get("status", 0) not in (9, 10)
        ]
        return Base.Answer(
            {"userProfileList": users, "userProfileCount": len(users)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()
