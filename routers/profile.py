import random
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from re import escape as regex_escape
from time import time as timestamp
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Request
from pymongo import DESCENDING, ReturnDocument

from helpers import coin_ledger, linked_communities, moods, plus_switch, profile_visits
from helpers.adminWS import ApiBroadcastType
from helpers.adminWS import send_ws_message as send_admin_ws
from helpers.checkins import (
    CHECKIN_COIN_REWARDS,
    CHECKIN_COIN_WEIGHTS,
    LOTTERY_REWARDS,
    LOTTERY_WEIGHTS,
    MAX_HISTORY_DAYS,
    REPAIR_COIN_COST,
    REPAIR_METHOD_AMINOPLUS,
    REPAIR_METHOD_COIN,
    REPAIR_WINDOW_SIZE,
    build_checkin_history_obj,
    build_history_b64,
    build_reminder_result,
    compute_broken_streaks,
    compute_streak,
    date_str,
    earned_rep,
    get_tz,
    has_check_in_today,
    iso_to_unix,
    server_today,
)
from helpers.community_access import profile
from helpers.config import Config
from helpers.constraint_decorator import not_banned, not_blocked
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.decorators.turtlelimit import TurtleTime, turtlelimiter
from helpers.decorators.validauth import validauth_required
from helpers.follow_state import project_profile, project_profiles
from helpers.functions import calculate_page_tokens, is_app_link, parse_page_token
from helpers.notification import create_notification
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors, MediaList, User
from objects.types import NotificationType, OnlineStatus, UserRole
from services.store import StoreService

profile_methods = APIRouter()
profile_methods.route_class = CachableRoute


def _sanitize_nickname(value: str) -> str:
    """Drop control/invisible formatting characters (zero-width joiner/non-joiner
    stay, they are part of emoji and many scripts)."""
    out = []
    for ch in value:
        category = unicodedata.category(ch)
        if category in ("Cc", "Cs", "Co"):
            continue
        if category == "Cf" and ch not in ("\u200c", "\u200d"):
            continue
        out.append(ch)
    return "".join(out)


@profile_methods.post("/g/s/account/change-amino-id")
@turtlelimiter(limit=1, period=TurtleTime.minute, tag="amino-id-change")
async def change_aminoId(request: Request):
    t1 = timestamp()

    data = request.state.json_body
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    uid = request.state.session["uid"]

    if not isinstance(data, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    aminoId = data.get("aminoId")
    if not isinstance(aminoId, str):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    aminoId = aminoId.strip()
    # The same alphabet/length the registration generator produces; a value that
    # becomes /u/<aminoId> must not carry separators or invisible characters.
    if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", aminoId):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    try:
        table = db.get(table="Users")

        possible_find = await table.find_one(
            {
                "id": {"$ne": uid},
                "aminoId": {
                    "$regex": "^" + regex_escape(aminoId) + "$",
                    "$options": "i",
                },
            }
        )
        if possible_find:
            return Errors.AminoIdWasTaken()

        await table.update_one({"id": uid}, {"$set": {"aminoId": aminoId}})
        # /u/<aminoId> resolves through the Links row first, so a rename has to
        # move the code too; otherwise the old code keeps pointing here and the
        # next owner of the name is shadowed.
        await db.get(table="Links").update_many(
            {"objectId": uid, "objectType": 0, "ndcId": 0},
            {"$set": {"code": aminoId}},
        )
    finally:
        db.close()

    return Base.Answer(spent_time=timestamp() - t1)


@profile_methods.get("/g/s/user-profile/search")
@profile_methods.get("/x{ndcId}/s/user-profile/search")
async def user_search(
    request: Request,
    q: str = "",
    size: int = 25,
    pageToken: str | None = None,
    ndcId: int = 0,
):
    t1 = timestamp()

    q_stripped = q.strip()
    if q_stripped == "":
        return Base.Answer(
            {"userProfileList": [], "paging": {}, "userProfileCount": 0},
            spent_time=timestamp() - t1,
        )

    size = size if 0 < size < 101 else 25
    start = parse_page_token(pageToken, 0)

    try:
        db = await Database().init()
        g_users = db.get(table="Users")
        xndc_users = db.get(f"x{ndcId}", "Users")

        nickname_query = regex_escape(q_stripped)
        query = {"nickname": {"$regex": nickname_query, "$options": "i"}}

        users = [
            item
            async for item in xndc_users.find(query)
            .skip(start)
            .limit(size)
            .sort("timestamp", DESCENDING)
        ]

        if ndcId == 0:
            query = {"aminoId": {"$regex": nickname_query, "$options": "i"}}

            temp = [
                item["id"]
                async for item in g_users.find(query)
                .skip(start)
                .limit(size)
                .sort("timestamp", DESCENDING)
            ]

            users += [
                item
                async for item in xndc_users.find({"id": {"$in": temp}})
                .skip(start)
                .limit(size)
                .sort("timestamp", DESCENDING)
            ]

        seen = set()
        unique_users = []
        for item in users:
            if item["id"] not in seen:
                seen.add(item["id"])
                unique_users.append(item)

        userProfileList = []
        for item in unique_users:
            g_row = await g_users.find_one({"id": item["id"]})
            merged = (g_row or {}) | item
            if g_row.get("status") != 0:
                merged["status"] = g_row.get("status", 0)

            async with await StoreService.create(item["id"], ndcId) as svc:
                merged["iconFrame"] = await svc.frame_icon(merged.get("frameId"))

            userProfileList.append(
                User.GetUserInfo(
                    merged, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
                )
            )

        userProfileList = await project_profiles(
            db, ndcId, request.state.session.get("uid"), userProfileList
        )
        if userProfileList:
            return Base.Answer(
                {
                    "userProfileList": userProfileList,
                    "paging": calculate_page_tokens(start, size, userProfileList),
                    "userProfileCount": await xndc_users.count_documents(query),
                },
                spent_time=timestamp() - t1,
            )
        else:
            return Base.Answer(
                {"userProfileList": [], "paging": {}, "userProfileCount": 0},
                spent_time=timestamp() - t1,
            )
    finally:
        db.close()


@profile_methods.get("/g/s/user-profile/reminder-stat")
@profile_methods.get("/x{ndcId}/s/user-profile/reminder-stat")
async def reminder_stat(request: Request, ndcId: int = 0):
    t1 = timestamp()
    me = (
        request.state.session.get("uid")
        if request.state.session.get("validsession")
        else None
    )
    if not me:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        total, unread = await profile_visits.counts(db, ndcId, me)
        return Base.Answer(
            {"visitorsCount": total, "unreadVisitorsCount": unread},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@profile_methods.get("/g/s/account/affiliations")
async def affiliations_config(request: Request):
    if not request.state.session["validsession"]:
        return Errors.InvalidSession()

    trigger_uid = request.state.session["uid"]
    db = await Database().init()
    table = db.get(table="Users")

    info = await table.find_one({"id": trigger_uid})
    if info is None:
        return Errors.AccountNotExist()

    return Base.Answer({"affiliations": info.get("communityList", [])})


@profile_methods.get("/x{ndcId}/s/user-profile/recommended")
async def get_recommended_profiles(request: Request, ndcId: int):
    return Base.Answer({"userProfileList": []})


@profile_methods.get("/g/s/reminder/check")
@profile_methods.get("/x{ndcId}/s/reminder/check")
@validauth_required
async def reminder_configs(
    request: Request,
    ndcId: int = 0,
    ndcIds: str = "",
    ignoreUnreadChatThreadsCount: bool = False,
):
    t1 = timestamp()
    trigger_uid = request.state.session["uid"]

    today = server_today()

    chunks: list[int] = []
    if ndcIds:
        for c in ndcIds.split(","):
            c = c.strip()
            if c:
                try:
                    chunks.append(int(c))
                except ValueError:
                    pass

    db = await Database().init()
    try:
        if ndcId:
            row = await db.get(f"x{ndcId}", table="Users").find_one({"id": trigger_uid})
        else:
            row = await db.get(table="Users").find_one({"id": trigger_uid})
        main_result = build_reminder_result(row, today)

        per_community = {}
        for cid in chunks:
            c_row = await db.get(f"x{cid}", table="Users").find_one({"id": trigger_uid})
            per_community[str(cid)] = build_reminder_result(c_row, today)
    finally:
        db.close()

    return Base.Answer(
        {
            "reminderCheckResult": main_result,
            "treatedNdcIds": chunks,
            "reminderCheckResultInCommunities": per_community,
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/x{ndcId}/s/check-in/stats/{userId}")
async def check_in_stats(
    request: Request,
    ndcId: int,
    userId: str,
    timezone: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    table = db.get(f"x{ndcId}", table="Users")
    row = await table.find_one(
        {"id": userId}, {"_id": 0, "createdTime": 1, "checkInHistory": 1}
    )
    db.close()

    if row is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    history = row.get("checkInHistory", {}) or {}
    today = server_today()

    return Base.Answer(
        {
            "consecutiveCheckInDays": compute_streak(history, today),
            "brokenStreaks": compute_broken_streaks(history, row, today),
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/x{ndcId}/s/check-in/history")
async def check_in_history(
    request: Request,
    startTime: int,
    ndcId: int,
    stopTime: int | None = None,
    timezone: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(f"x{ndcId}", table="Users")
    row = await table.find_one({"id": trigger_uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    db.close()

    if not stopTime:
        stopTime = int(timestamp())
    # Bound the window so a client cannot ask for an enormous range.
    startTime = max(startTime, stopTime - MAX_HISTORY_DAYS * 86400)
    start_dt = datetime.fromtimestamp(startTime, UTC)
    stop_dt = datetime.fromtimestamp(stopTime, UTC)

    history = row.get("checkInHistory", {}) or {}
    today = server_today()

    return Base.Answer(
        {
            "checkInHistory": {
                "joinedTime": iso_to_unix(row.get("createdTime")),
                "startTime": startTime,
                "stopTime": stopTime,
                "consecutiveCheckInDays": compute_streak(history, today),
                "hasCheckInToday": has_check_in_today(history, today),
                "hasAnyCheckIn": bool(history),
                "history": build_history_b64(history, start_dt, stop_dt),
                "streakRepairCoinCost": REPAIR_COIN_COST,
                "streakRepairWindowSize": REPAIR_WINDOW_SIZE,
            },
            "brokenStreaks": compute_broken_streaks(history, row, today),
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/x{ndcId}/s/community/general-check")
@profile_methods.post("/x{ndcId}/s/community/general-check")
async def community_general_check(request: Request, ndcId: int):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session["uid"]

    today = server_today()
    today_str = date_str(today)

    db = await Database().init()
    try:
        com_table = db.get(table="Communities")
        community = await com_table.find_one({"id": ndcId})
        if community is None:
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

        table = db.get(f"x{ndcId}", table="Users")
        global_table = db.get(table="Users")
        row = await table.find_one({"id": trigger_uid})
        gl_row = await global_table.find_one({"id": trigger_uid})
        from helpers.community_access import pending_staff_counts

        staff_counts = (
            await pending_staff_counts(db, ndcId, trigger_uid) if row else None
        )
    finally:
        db.close()

    if row is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    if row.get("status", 0) == 9:
        return Errors.UserBanned(timestamp() - t1, lang=request.state.lang)

    history = row.get("checkInHistory", {}) or {}
    checked_in_today = has_check_in_today(history, today)

    async with await StoreService.create(trigger_uid, ndcId) as svc:
        row["iconFrame"] = await svc.frame_icon(row.get("frameId"))

    return Base.Answer(
        {
            "hasCheckInToday": checked_in_today,
            "consecutiveCheckInDays": compute_streak(history, today),
            "canPlayLottery": gl_row.get("lastLotteryDate") != today_str,
            "userProfile": User.GetUserInfo(
                row, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            ),
            "notificationsCount": 0,
            "noticesCount": 0,
            "hasPendingReviewRequest": False,
            "promotion": None,
            "communityMembershipRequestStatus": 0,
            "communityGeneralCheckResult": staff_counts,
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/x{ndcId}/s/user-profile/{userId}/achievements")
async def get_user_achievements(request: Request, userId: str, ndcId: int):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    table = db.get(f"x{ndcId}", table="Users")
    row = await table.find_one({"id": userId})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    blogs_table = db.get(f"x{ndcId}", table="Blogs")
    blogs_count = await blogs_table.count_documents({"authorId": userId, "status": 0})
    db.close()

    # The counters are reset lazily when a new chunk arrives; an inactive member
    # would otherwise keep showing yesterday's / last week's totals.
    now = datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    week = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    seconds_24h = (
        int((row.get("minutesPerDay") or 0) * 60)
        if row.get("lastActiveDay") == today
        else 0
    )
    seconds_7d = (
        int((row.get("minutesPerWeek") or 0) * 60)
        if row.get("lastActiveWeek") == week
        else 0
    )

    return Base.Answer(
        {
            "achievements": {
                "numberOfPostsCreated": blogs_count,
                "numberOfMembersCount": len(row.get("whoFollows", [])),
                "secondsSpentOfLast24Hours": seconds_24h,
                "secondsSpentOfLast7Days": seconds_7d,
            }
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.post("/g/s/wallet/daily-reward")
@profile_methods.post("/x{ndcId}/s/check-in")
@not_banned()
async def claim_daily_reward(request: Request, ndcId: int = 0):
    # Thin HTTP wrapper: route + ban check. Bulk check-in calls the core
    # directly below (it already verified the account once for the whole batch).
    return await _claim_daily_reward(request, ndcId)


async def _claim_daily_reward(
    request: Request, ndcId: int = 0, *, skip_member_check: bool = False
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session["uid"]

    tz = await get_tz(request)  # only used for the history object
    now_local = server_today()
    today_str = date_str(now_local)

    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", table="Users")
        global_table = db.get(table="Users")

        row = await table.find_one({"id": trigger_uid})
        if row is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        if ndcId and not skip_member_check:
            from helpers.community_access import is_member

            if not await is_member(db, ndcId, trigger_uid):
                return Errors.Forbidden(timestamp() - t1, lang=request.state.lang)

        if (row.get("checkInHistory", {}) or {}).get(today_str):
            return Errors.AlreadyClaimed(timestamp() - t1, lang=request.state.lang)

        coins = round(
            random.choices(CHECKIN_COIN_REWARDS, CHECKIN_COIN_WEIGHTS, k=1)[0], 2
        )

        result = await table.update_one(
            {"id": trigger_uid, f"checkInHistory.{today_str}": {"$ne": 1}},
            {"$set": {f"checkInHistory.{today_str}": 1}},
        )
        if result.modified_count == 0:
            return Errors.AlreadyClaimed(timestamp() - t1, lang=request.state.lang)

        updated_row = await table.find_one({"id": trigger_uid})
        history = updated_row.get("checkInHistory", {}) or {}
        streak = compute_streak(history, now_local)
        rep = earned_rep(streak)

        await table.update_one(
            {"id": trigger_uid},
            {
                "$inc": {"reputation": rep},
                "$set": {
                    "consecutiveDaysOfCheckIns": streak,
                    "lastCheckInDate": today_str,
                },
            },
        )

        # Coins are granted once per real (server) day per account, regardless of
        # how many communities the account checks into.
        coin_res = await global_table.update_one(
            {"id": trigger_uid, "lastDailyClaimDate": {"$ne": today_str}},
            {"$set": {"lastDailyClaimDate": today_str}, "$inc": {"coins": coins}},
        )
        coins_granted = coins if coin_res.modified_count == 1 else 0.0
        if coins_granted:
            await coin_ledger.record(
                db, trigger_uid, coins_granted, "daily_reward", ndcId
            )

        global_row = await global_table.find_one({"id": trigger_uid})
    finally:
        db.close()

    updated_coins = round(float((global_row or {}).get("coins", 0.0)), 2)

    return Base.Answer(
        {
            "claimedCoins": coins_granted,
            "totalCoins": int(updated_coins),
            "totalCoinsFloat": updated_coins,
            "consecutiveCheckInDays": streak,
            "canPlayLottery": (global_row or {}).get("lastLotteryDate") != today_str,
            "earnedReputationPoint": rep,
            "additionalReputationPoint": 0,
            "checkInHistory": build_checkin_history_obj(updated_row, tz),
            "userProfile": User.GetUserInfo(
                updated_row, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            ),
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.post("/g/s/check-in/lottery")
@profile_methods.post("/x{ndcId}/s/check-in/lottery")
@turtlelimiter(limit=5, period=TurtleTime.minute, tag="lottery")
@not_banned()
async def claim_daily_lottery(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session["uid"]

    now_local = server_today()
    today_str = date_str(now_local)

    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", table="Users")
        global_table = db.get(table="Users")

        row = await table.find_one({"id": trigger_uid})
        if row is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        gl_row = await global_table.find_one({"id": trigger_uid})
        if gl_row is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        if not (row.get("checkInHistory", {}) or {}).get(today_str):
            return Errors.LotteryNotAvailable(timestamp() - t1, lang=request.state.lang)

        if gl_row.get("lastLotteryDate") == today_str:
            return Errors.LotteryPlayed(timestamp() - t1, lang=request.state.lang)

        award = round(random.choices(LOTTERY_REWARDS, LOTTERY_WEIGHTS, k=1)[0], 2)

        result = await global_table.update_one(
            {"id": trigger_uid, "lastLotteryDate": {"$ne": today_str}},
            {"$set": {"lastLotteryDate": today_str}},
        )
        if result.modified_count == 0:
            return Errors.LotteryPlayed(timestamp() - t1, lang=request.state.lang)

        await global_table.update_one({"id": trigger_uid}, {"$inc": {"coins": award}})
        await coin_ledger.record(db, trigger_uid, award, "lottery_reward", ndcId)

        updated_row = await table.find_one({"id": trigger_uid})
    finally:
        db.close()

    return Base.Answer(
        {
            "lotteryLog": {
                "awardValue": int(award),
                "awardType": 1,
                "parentId": None,
                "parentType": 0,
                "objectId": str(uuid4()),
                "objectType": 0,
                "createdTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "refObject": None,
            },
            "userProfile": User.GetUserInfo(
                updated_row, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            ),
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.post("/g/s/check-in/repair")
@profile_methods.post("/x{ndcId}/s/check-in/repair")
@validauth_required
async def check_in_repair(request: Request, ndcId: int = 0):
    t1 = timestamp()
    trigger_uid = request.state.session["uid"]

    try:
        body = request.state.json_body
    except Exception:
        body = {}
    repair_method = int(body.get("repairMethod", REPAIR_METHOD_COIN))
    tz = await get_tz(request)  # only used for the history object
    now_local = server_today()

    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", table="Users")
        global_table = db.get(table="Users")

        row = await table.find_one({"id": trigger_uid})
        if row is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        global_row = await global_table.find_one({"id": trigger_uid}) or {}
        history = row.get("checkInHistory", {}) or {}
        joined = None
        joined_unix = iso_to_unix(row.get("createdTime"))
        if joined_unix:
            joined = datetime.fromtimestamp(joined_unix, UTC).date()

        missed = []
        for i in range(1, REPAIR_WINDOW_SIZE + 1):
            day = now_local - timedelta(days=i)
            if joined and day.date() < joined:
                break
            day_str = date_str(day)
            if not history.get(day_str):
                missed.append(day_str)

        if not missed:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        repair_day = missed[0]

        if repair_method == REPAIR_METHOD_COIN:
            cost = REPAIR_COIN_COST
            balance = round(float(global_row.get("coins", 0.0)), 2)
            if balance < cost:
                return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)

            res = await global_table.update_one(
                {"id": trigger_uid, "coins": {"$gte": cost}},
                {"$inc": {"coins": -cost}},
            )
            if res.modified_count == 0:
                return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)
            await coin_ledger.record(db, trigger_uid, -cost, "checkin_repair", ndcId)

        elif repair_method == REPAIR_METHOD_AMINOPLUS:
            from helpers import plus_switch

            if not global_row.get(
                "isPaidSubscriber"
            ) and await plus_switch.plus_only_now("streak_repair"):
                return plus_switch.required_answer(
                    timestamp() - t1, lang=request.state.lang
                )

            last_free = global_row.get("lastFreeStreakRepair")
            if last_free:
                last_dt = datetime.fromisoformat(last_free.replace("Z", "+00:00"))
                if (datetime.now(UTC) - last_dt) < timedelta(days=30):
                    return Errors.RepairAlreadyUsed(
                        timestamp() - t1, lang=request.state.lang
                    )

            await global_table.update_one(
                {"id": trigger_uid},
                {
                    "$set": {
                        "lastFreeStreakRepair": datetime.now(UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                    }
                },
            )
        else:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        await table.update_one(
            {"id": trigger_uid},
            {"$set": {f"checkInHistory.{repair_day}": 1}},
        )

        updated_row = await table.find_one({"id": trigger_uid})
        repaired_history = updated_row.get("checkInHistory", {}) or {}
        repaired_streak = compute_streak(repaired_history, now_local)
        await table.update_one(
            {"id": trigger_uid},
            {
                "$set": {
                    "consecutiveDaysOfCheckIns": repaired_streak,
                    "lastCheckInDate": date_str(now_local),
                }
            },
        )
    finally:
        db.close()

    return Base.Answer(
        {"checkInHistory": build_checkin_history_obj(updated_row, tz)},
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/g/s/user-profile/{uid}/joined")
@profile_methods.get("/x{ndcId}/s/user-profile/{uid}/joined")
async def get_user_following(
    uid: str, request: Request, ndcId: int = 0, start: int = 0, size: int = 25
):
    t1 = timestamp()

    start = max(0, start)
    size = size if 0 < size <= 100 else 25
    db = await Database().init()
    xndcid_table = db.get(f"x{ndcId}", "Users")
    row = await xndcid_table.find_one({"id": uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist()
    following = row["following"][start : start + size]

    following_list = []
    for item in following:
        user = await xndcid_table.find_one({"id": item})
        if user is None:
            continue
        async with await StoreService.create(item, ndcId) as svc:
            user["iconFrame"] = await svc.frame_icon(user.get("frameId"))

        following_list.append(
            User.GetUserInfo(
                user, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            )
        )

    following_list = await project_profiles(
        db, ndcId, request.state.session.get("uid"), following_list
    )
    db.close()
    return Base.Answer({"userProfileList": following_list}, spent_time=timestamp() - t1)


@profile_methods.get("/g/s/user-profile/{uid}/member")
@profile_methods.get("/x{ndcId}/s/user-profile/{uid}/member")
async def get_user_followers(
    uid: str, request: Request, ndcId: int = 0, start: int = 0, size: int = 25
):
    t1 = timestamp()

    db = await Database().init()
    xndcid_table = db.get(f"x{ndcId}", "Users")
    row = await xndcid_table.find_one({"id": uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist()
    followers = [
        p["id"]
        async for p in xndcid_table.find(
            {"following": uid, "status": {"$nin": [5, 9, 10]}}, {"id": 1}
        )
        .sort("_id", 1)
        .skip(max(0, start))
        .limit(max(1, min(size, 100)))
    ]
    followers_list = []
    for item in followers:
        user = await xndcid_table.find_one({"id": item})
        if user is None:
            continue
        async with await StoreService.create(item, ndcId) as svc:
            user["iconFrame"] = await svc.frame_icon(user.get("frameId"))

        followers_list.append(
            User.GetUserInfo(
                user, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            )
        )

    followers_list = await project_profiles(
        db, ndcId, request.state.session.get("uid"), followers_list
    )
    db.close()
    return Base.Answer({"userProfileList": followers_list}, spent_time=timestamp() - t1)


@profile_methods.post("/g/s/user-profile/{uid}/member")
@profile_methods.post("/x{ndcId}/s/user-profile/{uid}/member")
@not_blocked("uid")
@turtlelimiter(limit=20, period=TurtleTime.minute, tag="follow")
async def follow_user(uid: str, request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    actor = request.state.session["uid"]
    if actor == uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Users")
        valid = {"$nin": [5, 9, 10]}
        target = await table.find_one({"id": uid, "status": valid})
        if not target:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
        # Outgoing edge is authoritative. Atomic addToSet prevents duplicate edges
        # and lets only the first concurrent/retried request create an alert.
        before = await table.find_one_and_update(
            {"id": actor, "status": valid},
            {"$addToSet": {"following": uid}},
            return_document=ReturnDocument.BEFORE,
        )
        if not before:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await table.update_one({"id": uid}, {"$addToSet": {"whoFollows": actor}})
        if uid not in (before.get("following") or []):
            await create_notification(
                db, ndcId, uid, actor, NotificationType.USER_MEMBERSHIP
            )
            fresh = await table.find_one({"id": actor})
            async with await StoreService.create(actor, ndcId) as svc:
                fresh["iconFrame"] = await svc.frame_icon(fresh.get("frameId"))
            inviter = await project_profile(
                db, ndcId, uid, User.GetUserInfo(fresh, triggerUserId=uid, ndcId=ndcId)
            )
            # Persist the existing native follower push before completing the request.
            await send_admin_ws(
                {"ndcId": ndcId, "user": inviter},
                [uid],
                ApiBroadcastType.NewFollowerPush,
            )
        profile = await project_profile(
            db, ndcId, actor, User.GetUserInfo(target, triggerUserId=actor, ndcId=ndcId)
        )
        return Base.Answer({"userProfile": profile}, spent_time=timestamp() - t1)
    finally:
        db.close()


@profile_methods.delete("/g/s/user-profile/{uid}/member/{inited_uid}")
@profile_methods.delete("/x{ndcId}/s/user-profile/{uid}/member/{inited_uid}")
@turtlelimiter(limit=20, period=TurtleTime.minute, tag="follow")
async def unfollow_user(uid: str, inited_uid: str, request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    actor = request.state.session["uid"]
    if actor not in (uid, inited_uid) or uid == inited_uid:
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        table = db.get(f"x{ndcId}", "Users")
        caller = await table.find_one({"id": actor, "status": {"$nin": [5, 9, 10]}})
        if not caller:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await table.update_one({"id": inited_uid}, {"$pull": {"following": uid}})
        await table.update_one({"id": uid}, {"$pull": {"whoFollows": inited_uid}})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


async def _get_push_settings_table(db, ndcId: int):
    if ndcId == 0:
        return db.get(table="Users")
    return db.get(f"x{ndcId}", table="Users")


@profile_methods.get("/x{ndcId}/s/user-profile/push")
@profile_methods.get("/g/s/user-profile/push")
async def get_user_profile_push(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = await _get_push_settings_table(db, ndcId)

    row = await table.find_one({"id": trigger_uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    push_settings = row.get("pushSettings", {})
    db.close()

    return Base.Answer(
        {
            "pushEnabled": push_settings.get("pushEnabled", True),
            "pushExtensions": {
                "communityActivitiesEnabled": push_settings.get(
                    "pushExtensions", {}
                ).get("communityActivitiesEnabled", True),
                "communityBroadcastsEnabled": push_settings.get(
                    "pushExtensions", {}
                ).get("communityBroadcastsEnabled", True),
            },
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.post("/x{ndcId}/s/user-profile/push")
@profile_methods.post("/g/s/user-profile/push")
async def set_user_profile_push(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    body = request.state.json_body
    push_enabled = bool(body.get("pushEnabled", True))
    push_extensions_in = body.get("pushExtensions") or {}
    if not isinstance(push_extensions_in, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    push_extensions = {
        "communityActivitiesEnabled": bool(
            push_extensions_in.get("communityActivitiesEnabled", True)
        ),
        "communityBroadcastsEnabled": bool(
            push_extensions_in.get("communityBroadcastsEnabled", True)
        ),
    }

    db = await Database().init()
    table = await _get_push_settings_table(db, ndcId)

    row = await table.find_one({"id": trigger_uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    push_settings = {
        "pushEnabled": push_enabled,
        "pushExtensions": push_extensions,
    }

    await table.update_one(
        {"id": trigger_uid},
        {"$set": {"pushSettings": push_settings}},
    )

    db.close()

    return Base.Answer(
        {
            "pushEnabled": push_enabled,
            "pushExtensions": push_extensions,
        },
        spent_time=timestamp() - t1,
    )


async def _get_online_uids(ndcId: int) -> list[str]:
    redis = get_redis()
    pattern = f"x{ndcId}:online:*"
    uids = []
    async for key in redis.scan_iter(pattern, count=2048):
        # key format is x{ndcId}:online:{uid}
        uids.append(key.split(":")[-1])
    return uids


async def _is_online(ndcId: int, uid: str) -> bool:
    """Global scope (ndcId=0) means online in any community, not just x0."""
    redis = get_redis()
    if ndcId:
        return bool(await redis.exists(f"x{ndcId}:online:{uid}"))
    async for _ in redis.scan_iter(match=f"x*:online:{uid}", count=1024):
        return True
    return False


@profile_methods.get("/g/s/user-profile/{uid}")
@profile_methods.get("/x{ndcId}/s/user-profile/{uid}")
@not_blocked("uid")
async def get_user_info(uid: str, request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session["uid"]
    db = await Database().init()
    try:
        g_table = db.get(table="Users")
        table = db.get(database=f"x{ndcId}", table="Users")
        row2 = await table.find_one({"id": uid})
        if row2 is None:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
        comments_table = db.get(f"x{ndcId}", "Comments")
        row2["commentsCount"] = await comments_table.count_documents(
            {"rootId": f"profile:{uid}"}
        )

        global_row = await g_table.find_one({"id": uid})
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
            row2["isBot"] = global_row.get("isBot", False)

            if ndcId == 0:
                row2 = global_row | row2
                # Global role comes from the account, not the stale x0 profile.
                row2["role"] = global_row.get("role", 0)
        if await _is_online(ndcId, uid):
            row2["onlineStatus"] = row2.get("onlineStatus", OnlineStatus.ONLINE)
        else:
            row2["onlineStatus"] = OnlineStatus.OFFLINE

        async with await StoreService.create(trigger_uid, ndcId) as svc:
            row2["iconFrame"] = await svc.frame_icon(row2.get("frameId"))

        profile = await project_profile(
            db,
            ndcId,
            trigger_uid,
            User.GetUserInfo(
                row2,
                triggerUserId=trigger_uid,
                extensions=row2.get("extensions"),
                ndcId=ndcId,
            ),
        )
        if ndcId == 0 and isinstance(profile, dict):
            profile["linkedCommunityList"] = await linked_communities.profile_list(
                db, uid, trigger_uid
            )
        if isinstance(profile, dict):
            await profile_visits.record(db, ndcId, uid, trigger_uid)
            profile["visitorsCount"] = await profile_visits.total_count(db, ndcId, uid)
        if ndcId and isinstance(profile, dict):
            from helpers.profile_media_compat import compatible_profile

            profile = await compatible_profile(
                profile, request.headers.get("user-agent", "")
            )
        return Base.Answer({"userProfile": profile}, spent_time=timestamp() - t1)

    finally:
        db.close()


# ---------------------------------------------------------------- linked communities (global profile)


@profile_methods.get("/g/s/user-profile/{uid}/linked-community")
@not_blocked("uid")
async def linked_community_list(uid: str, request: Request):
    """{linkedCommunityList, unlinkedCommunityList}; the second one only for your own profile."""
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        if not await db.get(table="Users").find_one({"id": uid}, {"id": 1}):
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
        data = await linked_communities.listing(db, uid, request.state.session["uid"])
        return Base.Answer(data, spent_time=timestamp() - t1)
    finally:
        db.close()


@profile_methods.post("/g/s/user-profile/{uid}/linked-community/reorder")
async def linked_community_reorder(uid: str, request: Request):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if request.state.session["uid"] != uid:
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        await linked_communities.reorder(db, uid, (data or {}).get("ndcIds"))
        return Base.Answer(spent_time=timestamp() - t1)
    except ValueError:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@profile_methods.post("/g/s/user-profile/{uid}/linked-community/{ndc}")
@profile_methods.delete("/g/s/user-profile/{uid}/linked-community/{ndc}")
async def linked_community_change(uid: str, ndc: int, request: Request):
    """POST links one of your joined communities to your global profile; DELETE unlinks it."""
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if request.state.session["uid"] != uid:
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        if request.method == "DELETE":
            await linked_communities.unlink(db, uid, ndc)
        else:
            await linked_communities.link(db, uid, ndc)
        return Base.Answer(spent_time=timestamp() - t1)
    except LookupError:
        return Errors.UserNotJoined(lang=request.state.lang)
    except ValueError:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@profile_methods.post("/g/s/user-profile/{uid}")
@profile_methods.post("/x{ndcId}/s/user-profile/{uid}")
@profile_methods.post("/g/s/account/{uid}")
@profile_methods.post("/x{ndcId}/s/account/{uid}")
@not_banned()
async def edit_user_info(
    uid,
    request: Request,
    ndcId: int = 0,
):
    t1 = timestamp()
    data = request.state.json_body

    if not isinstance(data, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    lang = None

    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    if trigger_uid != uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    preparedQueries = {"modifiedTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}

    if isinstance(data.get("nickname"), str):
        nickname = _sanitize_nickname(data["nickname"]).strip()
        if not nickname:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        preparedQueries.update({"nickname": nickname[:64]})

    if isinstance(data.get("content"), str):
        preparedQueries.update({"description": data["content"][:1000]})

    if isinstance(data.get("icon"), str):
        if is_app_link(data["icon"]):
            preparedQueries.update({"icon": data["icon"]})

    if "mediaList" in data and data.get("mediaList") is not None:
        raw_media = data["mediaList"]
        if not isinstance(raw_media, list):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        preparedQueries["mediaList"] = MediaList.List(raw_media[:50])

    extensions = data.get("extensions") or {}
    if not isinstance(extensions, dict):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    requested_bubble = None
    if extensions:
        if isinstance(extensions.get("defaultBubbleId"), str):
            requested_bubble = extensions["defaultBubbleId"]
        # An explicit content-language change is a global account preference, no
        # matter which route the client uses to save it.
        if "contentLanguage" in extensions:
            from helpers.community_discovery import normalize_segment

            selected = normalize_segment(extensions.get("contentLanguage"))
            if selected is not None:
                lang = {"lang": selected}
        style = extensions.get("style")
        if isinstance(style, dict):
            # background!
            # Partial style updates must not erase the other saved background field.
            if "backgroundColor" in style:
                background = style["backgroundColor"]
                if background is None or (
                    isinstance(background, str) and len(background) <= 32
                ):
                    preparedQueries["backgroundColor"] = background
            if "backgroundMediaList" in style:
                raw_background = style["backgroundMediaList"]
                if isinstance(raw_background, list):
                    preparedQueries["backgroundMediaList"] = MediaList.List(
                        raw_background[:50]
                    )
                elif raw_background is None:
                    preparedQueries["backgroundMediaList"] = None
                else:
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )

    if len(preparedQueries) == 0 and lang is None:
        return Base.Answer({"exceptions": "No data provided."})

    db = await Database().init()

    # A worn chat bubble must be owned (or be the default one); otherwise it is
    # silently ignored, so a paid bubble cannot be worn for free.
    if requested_bubble:
        from objects.types.store import StoreItemType
        from routers.store import DEFAULT_BUBBLE_ID

        if requested_bubble == DEFAULT_BUBBLE_ID:
            preparedQueries["bubbleId"] = requested_bubble
        else:
            owned = await db.get(table="UserStoreItems").find_one(
                {
                    "uid": uid,
                    "objectType": StoreItemType.ChatBubble,
                    "objectId": requested_bubble,
                },
                {"_id": 1},
            )
            if owned:
                preparedQueries["bubbleId"] = requested_bubble

    has_custom_titles = "customTitles" in extensions
    customTitles = None
    if has_custom_titles:
        # Validate the global profile too: otherwise any account could write
        # arbitrary titles that are then copied into every community on join.
        # members only reorder/recolor the titles leaders gave them; checked before anything is written
        from helpers.cosmetics import own_titles

        try:
            customTitles = await own_titles(db, ndcId, uid, extensions["customTitles"])
        except PermissionError:
            if ndcId:
                db.close()
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            # Global profile: never allow self-assigned titles, but do not fail the
            # whole edit for a client that echoes a stale list.
            has_custom_titles = False
        except (ValueError, TypeError):
            if ndcId:
                db.close()
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            has_custom_titles = False

    if len(preparedQueries) > 1:
        table = db.get(database=f"x{ndcId}", table="Users")
        await table.update_one({"id": uid}, {"$set": preparedQueries})

    if has_custom_titles:
        table = db.get(database=f"x{ndcId}", table="Users")
        await table.update_one(
            {"id": uid},
            {"$set": {"titles": customTitles}},
        )
    if lang:
        table = db.get(table="Users")
        await table.update_one({"id": uid}, {"$set": lang})

    table = db.get(database=f"x{ndcId}", table="Users")
    row2 = await table.find_one({"id": uid})
    if row2 is not None:
        global_user = (
            await db.get(table="Users").find_one({"id": uid}, {"lang": 1}) or {}
        )
        if "lang" in global_user:
            row2["lang"] = global_user["lang"]

    db.close()

    if row2 is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    async with await StoreService.create(uid, ndcId) as svc:
        row2["iconFrame"] = await svc.frame_icon(row2.get("frameId"))

    return Base.Answer(
        {
            "userProfile": User.GetUserInfo(
                row2, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            )
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/g/s/account")
@profile_methods.get("/x{ndcId}/s/account")
async def get_self_info(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(table="Users")
    row1 = await table.find_one({"id": uid})
    if row1 is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    table = db.get(database=f"x{ndcId}", table="Users")
    row2 = await table.find_one({"id": uid})
    if row2 is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    row = row1 | row2
    if "lang" in row1:
        row["lang"] = row1["lang"]
    db.close()
    async with await StoreService.create(row, ndcId) as svc:
        row["iconFrame"] = await svc.frame_icon(row.get("frameId"))

    return Base.Answer(
        {
            "userProfile": User.GetUserInfo(
                row, ndcId=ndcId, triggerUserId=request.state.session.get("uid")
            )
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/g/s/wallet")
@profile_methods.get("/x{ndcId}/s/wallet")
async def get_wallet_info(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(table="Users")
    row = await table.find_one({"id": trigger_uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    db.close()
    current_coins = round(float(row.get("coins", 0.0)), 2)
    return Base.Answer(
        {
            "wallet": {
                "businessCoinsEnabled": False,
                "newUserCoupon": None,
                "adsFlags": 2147483647,
                "adsVideoStats": {
                    "canWatchVideo": False,
                    "canEarnedCoins": 0,
                    "canNotWatchVideoReason": None,
                    "watchVideoMaxCount": 0,
                    "nextWatchVideoInterval": 0,
                    "watchedVideoCount": 0,
                },
                "totalCoins": int(current_coins),
                "totalCoinsFloat": current_coins,
                "adsEnabled": False,
                "totalBusinessCoins": 0,
                "totalBusinessCoinsFloat": 0,
            }
        },
        spent_time=timestamp() - t1,
    )


@profile_methods.get("/g/s/wallet/setting/ads")
async def get_wallet_ads_info(request: Request):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(table="Users")
    row = await table.find_one({"id": trigger_uid})
    if row is None:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    db.close()
    return Base.Answer(
        {"estimatedCoinsEarnedByAds": 0, "coinsEarnedByAds": {"total": 0, "weekly": 0}},
        spent_time=timestamp() - t1,
    )


@profile_methods.post("/g/s/user-profile/{uid}/online-status")
@profile_methods.post("/x{ndcId}/s/user-profile/{uid}/online-status")
async def online_status(
    uid: str,
    request: Request,
    ndcId: int = 0,
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    suid = request.state.session["uid"]
    if suid != uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    try:
        data = request.state.json_body
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    onlineStatus = data.get("onlineStatus")
    has_mood = "moodStickerId" in data
    if not (type(onlineStatus) is int and onlineStatus in (1, 2)) and not (
        has_mood and onlineStatus is None
    ):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    stickerId = data.get("moodStickerId")
    db = await Database().init()
    table = db.get(f"x{ndcId}", "Users")
    mood = None
    if has_mood and stickerId is not None:
        mood = await moods.resolve(
            db, uid, stickerId
        )  # system emoji, or a sticker from a pack this member may use
        if mood is None:
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if has_mood:
        if mood is None:
            await table.update_one(
                {"id": uid}, {"$unset": {"moodStickerId": "", "moodSticker": ""}}
            )
        elif mood[1] is None:
            await table.update_one(
                {"id": uid},
                {"$set": {"moodStickerId": mood[0]}, "$unset": {"moodSticker": ""}},
            )
        else:
            await table.update_one(
                {"id": uid},
                {"$set": {"moodStickerId": mood[0], "moodSticker": mood[1]}},
            )
    if onlineStatus in (1, 2):
        await table.update_one({"id": uid}, {"$set": {"onlineStatus": onlineStatus}})

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


async def _get_block_lists(table, trigger_uid: str) -> dict:
    row = await table.find_one({"id": trigger_uid})
    blocked_uid_list = row.get("blockedUidList", []) if row else []

    blocker_uid_list = [
        r["id"]
        async for r in table.find(
            {"blockedUidList": trigger_uid},
            {"id": 1},
        ).limit(2000)
    ]

    return {
        "blockedUidList": blocked_uid_list,
        "blockerUidList": blocker_uid_list,
    }


@profile_methods.get("/x{ndcId}/s/block/full-list")
@profile_methods.get("/g/s/block/full-list")
async def get_block_full_list(
    request: Request, start: int = 0, size: int = 25, ndcId: int = 0
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(table="Users")

    row = await table.find_one({"id": trigger_uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    result = await _get_block_lists(table, trigger_uid)
    db.close()

    result = {
        "blockedUidList": result["blockedUidList"][start : start + size],
        "blockerUidList": result["blockerUidList"][start : start + size],
    }

    return Base.Answer(result, spent_time=timestamp() - t1)


@profile_methods.get("/x{ndcId}/s/block")
@profile_methods.get("/g/s/block")
async def get_blocked_users(
    request: Request, start: int = 0, size: int = 25, ndcId: int = 0
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]
    ndcId = 0

    db = await Database().init()
    g_table = db.get(table="Users")
    local_table = db.get("x0", table="Users")

    row = await g_table.find_one({"id": trigger_uid})
    if row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    blocked_uids = row.get("blockedUidList", [])
    page = blocked_uids[start : start + size]

    user_profile_list = []

    for uid in page:
        row2 = await local_table.find_one({"id": uid})
        if row2 is None:
            continue

        global_row = await g_table.find_one({"id": uid})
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

            row2 = global_row | row2

        if await _is_online(ndcId, uid):
            row2["onlineStatus"] = row2.get("onlineStatus", OnlineStatus.ONLINE)
        else:
            row2["onlineStatus"] = OnlineStatus.OFFLINE

        async with await StoreService.create(uid, ndcId) as svc:
            row2["iconFrame"] = await svc.frame_icon(row2.get("frameId"))

        user_profile_list.append(
            User.GetUserInfo(
                row2,
                triggerUserId=trigger_uid,
                extensions=row2.get("extensions"),
                ndcId=ndcId,
            )
        )

    db.close()
    return Base.Answer(
        {"userProfileList": user_profile_list},
        spent_time=timestamp() - t1,
    )


@profile_methods.post("/x{ndcId}/s/block/{userId}")
@profile_methods.post("/g/s/block/{userId}")
async def block_user(request: Request, userId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    if userId == trigger_uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    table = db.get(table="Users")

    target_row = await table.find_one({"id": userId})
    if target_row is None:
        db.close()
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

    target_role = target_row.get("role", 0)
    if UserRole.is_global_staff(target_role):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    await table.update_one(
        {"id": trigger_uid}, {"$addToSet": {"blockedUidList": userId}}
    )

    result = await _get_block_lists(table, trigger_uid)
    db.close()
    return Base.Answer(result, spent_time=timestamp() - t1)


@profile_methods.delete("/x{ndcId}/s/block/{userId}")
@profile_methods.delete("/g/s/block/{userId}")
async def unblock_user(request: Request, userId: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session["uid"]

    db = await Database().init()
    table = db.get(table="Users")

    await table.update_one({"id": trigger_uid}, {"$pull": {"blockedUidList": userId}})

    result = await _get_block_lists(table, trigger_uid)
    db.close()
    return Base.Answer(result, spent_time=timestamp() - t1)


# ================================================================== profile visitors (merged from the former
# gap_visitors router)

GONE = [5, 9, 10, 11]
MEDIA_HOSTS = ("media.altamino.top", "static.altamino.top")


def _uid(request):
    session = request.state.session
    return session.get("uid") if session.get("validsession") else None


@profile_methods.get("/x{ndcId}/s/user-profile/{uid}/visitors")
@profile_methods.get("/g/s/user-profile/{uid}/visitors")
async def visitors(
    request: Request,
    uid: str,
    ndcId: int = 0,
    start: int = 0,
    size: int = 25,
    pageToken: str | None = None,
):
    t1 = timestamp()
    me = _uid(request)
    if not me:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    if me != uid:
        # only the owner sees who visited; anyone else gets an empty list instead of an error
        return Base.Answer(
            {
                "visitors": [],
                "visitorsCount": 0,
                "capacity": profile_visits.CAPACITY,
                "lastCheckTime": None,
                "paging": {},
            },
            spent_time=timestamp() - t1,
        )
    size = size if 0 < size <= 100 else 25
    start = parse_page_token(pageToken, start)
    db = await Database().init()
    try:
        rows, total, last_check = await profile_visits.listing(
            db, ndcId, me, start, size
        )
        items = []
        for row in rows:
            user = await profile(db, ndcId, row["visitor"], me)
            if user:
                items.append(
                    {
                        "profile": user,
                        "visitTime": profile_visits.iso(row["visitTime"]),
                        "ownerPrivacyMode": 1,
                        "visitorPrivacyMode": 1,
                    }
                )
        return Base.Answer(
            {
                "visitors": items,
                "visitorsCount": total,
                "capacity": profile_visits.CAPACITY,
                "lastCheckTime": profile_visits.iso(last_check),
                "paging": calculate_page_tokens(start, size, items),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@profile_methods.post("/x{ndcId}/s/user-profile/visitors/checked")
@profile_methods.post("/g/s/user-profile/visitors/checked")
async def visitors_checked(request: Request, ndcId: int = 0):
    t1 = timestamp()
    me = _uid(request)
    if not me:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        await profile_visits.mark_checked(db, ndcId, me)
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@profile_methods.get("/g/s/account/recent-visitors")
@profile_methods.get("/x{ndcId}/s/account/recent-visitors")
async def recent_visitors(
    request: Request, ndcId: int = 0, stoptime: str | None = None
):
    """'New visitors' screen: one row per community with unseen visitors, newest visitor shown."""
    t1 = timestamp()
    me = _uid(request)
    if not me:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        rows = await profile_visits.unseen_by_community(db, me)
        communities_by_id = {}
        ids = [r["ndcId"] for r in rows if r["ndcId"]]
        async for c in db.get(table="Communities").find(
            {"id": {"$in": ids}},
            {"_id": 0, "id": 1, "name": 1, "icon": 1, "aminoId": 1, "status": 1},
        ):
            communities_by_id[c["id"]] = {
                "ndcId": c["id"],
                "name": c.get("name"),
                "icon": c.get("icon"),
                "endpoint": c.get("aminoId"),
                "status": c.get("status", 0),
            }
        out, total = [], 0
        for r in rows:
            community = (
                communities_by_id.get(r["ndcId"])
                if r["ndcId"]
                else {"ndcId": 0, "name": "AltAmino", "icon": None, "status": 0}
            )
            if not community:
                continue
            user = await profile(db, r["ndcId"], r["latest"], me)
            out.append(
                {"community": community, "count": r["count"], "userProfile": user}
            )
            total += r["count"]
        return Base.Answer(
            {"communities": out, "sum": total, "paging": {}},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


# ================================================================== marriage, profile music/banner and global
# highlights (merged from the former gap_social router)

MAX_OUTGOING = 5
MAX_AUDIO = 15 * 1024 * 1024


def _now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lang(request):
    return request.state.lang


def _ans(payload, t1):
    """The app's AltApi keeps only a few known fields of an answer; "note" is one of them (a map), so the whole
    payload also goes there and the app reads json.note."""
    return Base.Answer({**payload, "note": payload}, spent_time=timestamp() - t1)


async def _marriage_profile(db, uid, viewer):
    p = await profile(db, 0, uid, viewer)
    if not p:
        return None
    return {
        k: p.get(k)
        for k in (
            "uid",
            "nickname",
            "icon",
            "status",
            "level",
            "role",
            "avatarFrame",
            "isNicknameVerified",
        )
    }


async def _active(db, uid):
    row = await db.get(table="Users").find_one({"id": uid}, {"status": 1, "banned": 1})
    return bool(row and row.get("status", 0) not in GONE and not row.get("banned"))


async def _marriage_of(db, uid):
    return await db.get(table="Marriages").find_one(
        {"uids": uid, "status": "active"}, {"_id": 0}
    )


@profile_methods.get("/g/s/marriage/user/{userId}")
async def marriage_of(request: Request, userId: str):
    t1 = timestamp()
    viewer = _uid(request)
    if not viewer:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    m = await _marriage_of(db, userId)
    if not m:
        return _ans({"marriage": None}, t1)
    partner = next(u for u in m["uids"] if u != userId)
    since = datetime.strptime(m["since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return _ans(
        {
            "marriage": {
                "id": m["id"],
                "since": m["since"],
                "daysTogether": max(0, (datetime.now(UTC) - since).days),
                "partner": await _marriage_profile(db, partner, viewer),
            }
        },
        t1,
    )


@profile_methods.get("/g/s/marriage/proposals")
async def proposals(request: Request):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    table = db.get(table="MarriageProposals")
    out = {}
    for key, field, other in (
        ("incoming", "toUid", "fromUid"),
        ("outgoing", "fromUid", "toUid"),
    ):
        rows = [
            r
            async for r in table.find({field: uid, "status": "pending"}, {"_id": 0})
            .sort("createdTime", -1)
            .limit(20)
        ]
        out[key] = [
            {
                "id": r["id"],
                "message": r.get("message", ""),
                "createdTime": r["createdTime"],
                "user": await _marriage_profile(db, r[other], uid),
            }
            for r in rows
        ]
    return _ans(out, t1)


@profile_methods.post("/g/s/marriage/proposal")
async def propose(request: Request):
    """{"uid": target, "message": optional, up to 140 chars}"""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
        target = data.get("uid")
        message = (data.get("message") or "").strip()
        if not isinstance(target, str) or target == uid or len(message) > 140:
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    if not await _active(db, uid) or not await _active(db, target):
        return Errors.AccountNotExist(timestamp() - t1, lang=_lang(request))
    if await _marriage_of(db, uid) or await _marriage_of(db, target):
        return Base.Answer(
            api_status_code=3001,
            html_status_code=400,
            api_message="Already married.",
            spent_time=timestamp() - t1,
        )
    blocked = await db.get(table="Users").find_one(
        {"id": target, "blockedUidList": uid}, {"_id": 1}
    )
    if blocked:
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    table = db.get(table="MarriageProposals")
    prev = await table.find_one(
        {"fromUid": uid, "toUid": target, "status": "pending"}, {"_id": 0}
    )
    if prev:
        return Base.Answer({"proposal": prev}, spent_time=timestamp() - t1)
    if (
        await table.count_documents({"fromUid": uid, "status": "pending"})
        >= MAX_OUTGOING
    ):
        return Base.Answer(
            api_status_code=3002,
            html_status_code=400,
            api_message="Too many pending proposals.",
            spent_time=timestamp() - t1,
        )
    row = {
        "id": str(uuid4()),
        "fromUid": uid,
        "toUid": target,
        "message": message,
        "status": "pending",
        "createdTime": _now(),
    }
    await table.insert_one(dict(row))
    return _ans({"proposal": row}, t1)


@profile_methods.post("/g/s/marriage/proposal/{proposalId}/{action}")
async def answer_proposal(request: Request, proposalId: str, action: str):
    """accept / decline (by the person asked), cancel (by who asked)."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    if action not in ("accept", "decline", "cancel"):
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    table = db.get(table="MarriageProposals")
    p = await table.find_one({"id": proposalId, "status": "pending"})
    if (
        not p
        or (action == "cancel" and p["fromUid"] != uid)
        or (action != "cancel" and p["toUid"] != uid)
    ):
        return Errors.DataNotExist(timestamp() - t1, lang=_lang(request))
    if action == "accept":
        if await _marriage_of(db, p["fromUid"]) or await _marriage_of(db, p["toUid"]):
            await table.update_one(
                {"id": proposalId},
                {"$set": {"status": "expired", "answeredTime": _now()}},
            )
            return Base.Answer(
                api_status_code=3001,
                html_status_code=400,
                api_message="Already married.",
                spent_time=timestamp() - t1,
            )
        pair = sorted([p["fromUid"], p["toUid"]])
        marriage = {
            "id": str(uuid4()),
            "uids": pair,
            "pairKey": ":".join(pair),
            "since": _now(),
            "status": "active",
        }
        await db.get(table="Marriages").insert_one(dict(marriage))
        # everyone's other pending proposals end here
        await table.update_many(
            {
                "status": "pending",
                "$or": [{"fromUid": {"$in": pair}}, {"toUid": {"$in": pair}}],
                "id": {"$ne": proposalId},
            },
            {"$set": {"status": "expired", "answeredTime": _now()}},
        )
    status = {"accept": "accepted", "decline": "declined", "cancel": "canceled"}[action]
    await table.update_one(
        {"id": proposalId}, {"$set": {"status": status, "answeredTime": _now()}}
    )
    return _ans({"status": status}, t1)


@profile_methods.post("/g/s/marriage/divorce")
async def divorce(request: Request):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    r = await db.get(table="Marriages").update_one(
        {"uids": uid, "status": "active"},
        {"$set": {"status": "ended", "endedTime": _now(), "endedBy": uid}},
    )
    if not r.modified_count:
        return Errors.DataNotExist(timestamp() - t1, lang=_lang(request))
    return Base.Answer(spent_time=timestamp() - t1)


def _is_gif(url) -> bool:
    return isinstance(url, str) and urlsplit(url).path.lower().endswith(".gif")


async def _plus_ok(db, uid, feature):
    if not await plus_switch.plus_only_now(feature):
        return True
    user = (
        await db.get(table="Users").find_one({"id": uid}, plus_switch.PLUS_FIELDS) or {}
    )
    return await plus_switch.allowed(user, feature)


def _banner_table(db, ndcId: int):
    """Each community keeps its own banner and music (like the rest of the community profile); 0 = global profile."""
    return db.get(f"x{ndcId}", "Users") if ndcId else db.get(table="Users")


@profile_methods.get("/g/s/user-profile/{userId}/music")
@profile_methods.get("/x{ndcId}/s/user-profile/{userId}/music")
async def get_music(request: Request, userId: str, ndcId: int = 0):
    t1 = timestamp()
    db = await Database().init()
    row = await _banner_table(db, ndcId).find_one(
        {"id": userId}, {"profileMusic": 1, "status": 1}
    )
    music = (
        (row or {}).get("profileMusic")
        if row and row.get("status", 0) not in GONE
        else None
    )
    if music and await plus_switch.plus_only_now("profile_music"):
        owner = (
            await db.get(table="Users").find_one(
                {"id": userId}, plus_switch.PLUS_FIELDS
            )
            or {}
        )
        if not await plus_switch.allowed(owner, "profile_music"):
            music = None
    return _ans({"music": music}, t1)


@profile_methods.get("/g/s/user-profile/{userId}/banner")
@profile_methods.get("/x{ndcId}/s/user-profile/{userId}/banner")
async def get_banner(request: Request, userId: str, ndcId: int = 0):
    t1 = timestamp()
    db = await Database().init()
    row = await _banner_table(db, ndcId).find_one(
        {"id": userId}, {"profileBanner": 1, "profileCardColor": 1, "status": 1}
    )
    visible = bool(row) and row.get("status", 0) not in GONE
    banner = row.get("profileBanner") if visible else None
    color = row.get("profileCardColor") if visible else None
    if (
        banner or color
    ):  # Amino+ switches: a locked feature isn't shown for members without A+
        owner = (
            await db.get(table="Users").find_one(
                {"id": userId}, plus_switch.PLUS_FIELDS
            )
            or {}
        )
        if (
            color
            and color.upper() not in CARD_PRESETS
            and not await plus_switch.allowed(owner, "card_color")
        ):
            color = None
        if banner and not await plus_switch.allowed(owner, "banner"):
            banner = None
    animated = bool(
        banner
        and _is_gif(banner.get("url"))
        and await plus_switch.allowed(owner, "banner_animated")
    )
    return _ans({"banner": banner, "cardColor": color, "animated": animated}, t1)


# ready-made card colors: free for everyone (free color / gradient = plus_switch "card_color")
CARD_PRESETS = [
    "#1E1E24",
    "#2C2F48",
    "#3A1C71",
    "#6A0DAD",
    "#8E44AD",
    "#C2185B",
    "#E91E63",
    "#FF6B9D",
    "#FF4D4D",
    "#FF8C42",
    "#FFD166",
    "#06D6A0",
    "#2E7D32",
    "#118AB2",
    "#4CC9F0",
    "#A0C4FF",
    "#CDB4DB",
    "#FFC8DD",
    "#6D4C41",
    "#607D8B",
]

_CARD_COLOR = re.compile(
    r"^#[0-9A-Fa-f]{6}(,#[0-9A-Fa-f]{6})?$"
)  # solid "#RRGGBB" or gradient "#RRGGBB,#RRGGBB"


@profile_methods.get("/g/s/user-profile/me/card-color/options")
@profile_methods.get("/x{ndcId}/s/user-profile/me/card-color/options")
async def card_color_options(request: Request, ndcId: int = 0):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    return _ans(
        {
            "presets": CARD_PRESETS,
            "customAllowed": await _plus_ok(db, uid, "card_color"),
        },
        t1,
    )


@profile_methods.post("/g/s/user-profile/me/card-color")
@profile_methods.post("/x{ndcId}/s/user-profile/me/card-color")
async def set_card_color(request: Request, ndcId: int = 0):
    """{"color": "#RRGGBB"} or a gradient "#RRGGBB,#RRGGBB" paints the mini-profile card; {"color": null} = default."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        color = (request.state.json_body).get("color")
        if color is not None and (
            not isinstance(color, str) or not _CARD_COLOR.match(color)
        ):
            raise ValueError
        color = color.upper() if color else None
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    if (
        color is not None
        and color not in CARD_PRESETS
        and not await _plus_ok(db, uid, "card_color")
    ):
        return plus_switch.required_answer(timestamp() - t1, lang=_lang(request))
    result = await _banner_table(db, ndcId).update_one(
        {"id": uid}, {"$set": {"profileCardColor": color}}
    )
    if not result.matched_count:
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    return _ans({"cardColor": color}, t1)


@profile_methods.post("/g/s/user-profile/me/banner")
@profile_methods.post("/x{ndcId}/s/user-profile/me/banner")
async def set_banner(request: Request, ndcId: int = 0):
    """{"url": an image uploaded through /g/s/media/upload} sets the banner shown behind the avatar."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        url = (request.state.json_body).get("url")
        if url is None:
            banner = None
        else:
            base = Config.MEDIA_BASE_URL
            if (
                not isinstance(url, str)
                or len(url) > 512
                or not base
                or not url.startswith(base)
                or ".." in url
            ):
                raise ValueError
            banner = {"url": url, "updatedTime": _now()}
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    if banner is not None and not await _plus_ok(db, uid, "banner"):
        return plus_switch.required_answer(timestamp() - t1, lang=_lang(request))
    if (
        banner is not None
        and _is_gif(banner["url"])
        and not await _plus_ok(db, uid, "banner_animated")
    ):
        return plus_switch.required_answer(timestamp() - t1, lang=_lang(request))
    result = await _banner_table(db, ndcId).update_one(
        {"id": uid}, {"$set": {"profileBanner": banner}}
    )
    if not result.matched_count:  # no profile in that community
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    return _ans({"banner": banner}, t1)


_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _music_kind(u):
    """('upload'|'youtube'|'spotify', ref) for supported links, else (None, None)."""
    host = (u.hostname or "").lower()
    if host in MEDIA_HOSTS and u.scheme == "https":
        return "upload", None
    if host in ("youtu.be",):
        vid = u.path.strip("/").split("/")[0]
        return ("youtube", vid) if _YT_ID.match(vid) else (None, None)
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        from urllib.parse import parse_qs

        vid = (parse_qs(u.query).get("v") or [""])[0]
        if not vid and u.path.startswith(("/shorts/", "/embed/", "/live/")):
            vid = u.path.split("/")[2] if len(u.path.split("/")) > 2 else ""
        return ("youtube", vid) if _YT_ID.match(vid) else (None, None)
    if host == "open.spotify.com" and re.match(
        r"^(/intl-[a-z-]+)?/(track|album|playlist|episode)/[A-Za-z0-9]+", u.path
    ):
        return "spotify", None
    return None, None


async def _music_meta(kind, ref, url):
    """Title / artist / cover from the provider's public oEmbed (no API key)."""
    import httpx

    endpoint = (
        "https://www.youtube.com/oembed"
        if kind == "youtube"
        else "https://open.spotify.com/oembed"
    )
    target = f"https://www.youtube.com/watch?v={ref}" if kind == "youtube" else url
    try:
        async with httpx.AsyncClient(
            timeout=6, headers={"User-Agent": "Mozilla/5.0"}
        ) as http:
            r = await http.get(endpoint, params={"url": target, "format": "json"})
            j = r.json() if r.status_code == 200 else {}
    except Exception:
        j = {}
    title = (j.get("title") or "").strip()
    artist = (j.get("author_name") or "").strip()
    if kind == "youtube" and artist.endswith(" - Topic"):
        artist = artist[:-8]
    cover = j.get("thumbnail_url") or (
        f"https://i.ytimg.com/vi/{ref}/hqdefault.jpg" if kind == "youtube" else None
    )
    return {"title": title[:80], "artist": artist[:80], "cover": cover}


AUDIUS = "https://api.audius.co"


def _audius_card(t):
    art = t.get("artwork") or {}
    return {
        "trackId": t["id"],
        "title": (t.get("title") or "")[:80],
        "artist": ((t.get("user") or {}).get("name") or "")[:80],
        "cover": art.get("480x480") or art.get("150x150"),
        "duration": t.get("duration") or 0,
    }


@profile_methods.get("/g/s/music/search")
async def music_search(request: Request, q: str = ""):
    """Audius search (open catalogue, plays directly): streamable tracks only."""
    import httpx

    t1 = timestamp()
    if not _uid(request):
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    q = q.strip()[:80]
    if not q:
        return _ans({"trackList": []}, t1)
    try:
        async with httpx.AsyncClient(
            timeout=8, headers={"User-Agent": "AltAmino"}
        ) as http:
            r = await http.get(
                AUDIUS + "/v1/tracks/search",
                params={"query": q, "app_name": "AltAmino"},
            )
            data = r.json().get("data") or []
    except Exception:
        data = []
    tracks = [_audius_card(t) for t in data if t.get("is_streamable")][:20]
    return _ans({"trackList": tracks}, t1)


async def _audius_track(track_id):
    import httpx

    if not re.fullmatch(r"[A-Za-z0-9]{1,32}", track_id or ""):
        return None
    async with httpx.AsyncClient(timeout=8, headers={"User-Agent": "AltAmino"}) as http:
        r = await http.get(
            AUDIUS + f"/v1/tracks/{track_id}", params={"app_name": "AltAmino"}
        )
        t = r.json().get("data") if r.status_code == 200 else None
    return t if t and t.get("is_streamable") else None


@profile_methods.post("/g/s/user-profile/me/music")
@profile_methods.post("/x{ndcId}/s/user-profile/me/music")
async def set_music(request: Request, ndcId: int = 0):
    """{"url": uploaded audio or https link, "title": str, "artist": str?}; {"url": null} removes it."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
        url = data.get("url")
        if data.get("source") == "audius":
            t = await _audius_track(str(data.get("trackId") or ""))
            if not t:
                raise ValueError
            card = _audius_card(t)
            music = {
                "kind": "audius",
                "url": f"{AUDIUS}/v1/tracks/{card['trackId']}/stream?app_name=AltAmino",
                "trackId": card["trackId"],
                "videoId": None,
                "title": card["title"] or "Música",
                "artist": card["artist"],
                "cover": card["cover"],
                "uploaded": False,
                "updatedTime": _now(),
            }
        elif url is None:
            music = None
        else:
            title = (data.get("title") or "").strip()[:80]
            artist = (data.get("artist") or "").strip()[:80]
            if not isinstance(url, str) or len(url) > 1024:
                raise ValueError
            url = url.strip()
            u = urlsplit(url if "://" in url else "https://" + url)
            if u.scheme not in ("https", "http") or not u.hostname:
                raise ValueError
            kind, ref = _music_kind(u)
            if not kind:
                raise ValueError
            meta = await _music_meta(kind, ref, url) if kind != "upload" else {}
            music = {
                "kind": kind,
                "url": url,
                "videoId": ref if kind == "youtube" else None,
                "title": title or meta.get("title") or "Música",
                "artist": artist or meta.get("artist") or "",
                "cover": meta.get("cover"),
                "uploaded": kind == "upload",
                "updatedTime": _now(),
            }
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    if music is not None and not await _plus_ok(db, uid, "profile_music"):
        return plus_switch.required_answer(timestamp() - t1, lang=_lang(request))
    result = await _banner_table(db, ndcId).update_one(
        {"id": uid}, {"$set": {"profileMusic": music}}
    )
    if not result.matched_count:  # no profile in that community
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    return _ans({"music": music}, t1)


CLIP_MIN_MS, CLIP_MAX_MS = 5000, 180000


@profile_methods.post("/g/s/user-profile/me/music/clip")
@profile_methods.post("/x{ndcId}/s/user-profile/me/music/clip")
async def set_music_clip(request: Request, ndcId: int = 0):
    """{"startMs": int, "endMs": int} plays only that part on loop; {"startMs": null} = whole song."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
        start, end = data.get("startMs"), data.get("endMs")
        if start is None:
            clip = None
        else:
            if (
                isinstance(start, bool)
                or isinstance(end, bool)
                or not isinstance(start, int)
                or not isinstance(end, int)
            ):
                raise ValueError
            if (
                start < 0
                or not CLIP_MIN_MS <= end - start <= CLIP_MAX_MS
                or end > 3 * 3600 * 1000
            ):
                raise ValueError
            clip = {"startMs": start, "endMs": end}
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    table = _banner_table(db, ndcId)
    result = await table.update_one(
        {"id": uid, "profileMusic.url": {"$exists": True}},
        {"$set": {"profileMusic.clip": clip}},
    )
    if not result.matched_count:
        return Errors.DataNotExist(timestamp() - t1, lang=_lang(request))
    row = await table.find_one({"id": uid}, {"profileMusic": 1})
    return _ans({"music": (row or {}).get("profileMusic")}, t1)


_AUTO = {"at": 0.0, "items": []}


def _cover(media):
    for m in media or []:
        if (
            isinstance(m, list)
            and len(m) > 1
            and isinstance(m[1], str)
            and m[1].startswith("http")
        ):
            return m[1]
    return None


async def _card(db, kind, ndc, oid, community=None):
    community = community or await db.get(table="Communities").find_one(
        {"id": ndc, "status": 0},
        {"_id": 0, "id": 1, "name": 1, "icon": 1, "joinType": 1, "listedStatus": 1},
    )
    if kind == "community":
        c = community
        return c and {
            "type": "community",
            "ndcId": ndc,
            "objectId": str(ndc),
            "title": c.get("name"),
            "image": c.get("icon"),
            "community": {"ndcId": ndc, "name": c.get("name"), "icon": c.get("icon")},
        }
    if not community:
        return None
    head = {
        "ndcId": ndc,
        "community": {
            "ndcId": ndc,
            "name": community.get("name"),
            "icon": community.get("icon"),
        },
    }
    if kind == "blog":
        b = await db.get(f"x{ndc}", "Blogs").find_one(
            {"id": oid, "status": 0},
            {"title": 1, "content": 1, "mediaList": 1, "upvote": 1, "blogType": 1},
        )
        return b and dict(
            head,
            type="blog",
            objectId=oid,
            title=b.get("title") or "",
            image=_cover(b.get("mediaList")),
            subtitle=re.sub(r"\[[^\]]*\]", "", b.get("content") or "")[:120],
            likes=len(b.get("upvote") or []),
        )
    if kind == "chat":
        c = await db.get(f"x{ndc}", "Chats").find_one(
            {"id": oid, "status": 0, "chatType": 2},
            {"title": 1, "icon": 1, "memberList": 1, "description": 1},
        )
        return c and dict(
            head,
            type="chat",
            objectId=oid,
            title=c.get("title") or "",
            image=c.get("icon"),
            subtitle=(c.get("description") or "")[:120],
            members=len(c.get("memberList") or []),
        )
    return None


async def _auto_items(db):
    """Popular content of the week from the biggest public communities; cached 10 min."""
    if timestamp() - _AUTO["at"] < 600:
        return _AUTO["items"]
    items = []
    week = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    comms = [
        c
        async for c in db.get(table="Communities")
        .find(
            {
                "status": 0,
                "joinType": 0,
                "listedStatus": {"$ne": 1},
                "membersCount": {"$gt": 5},
            },
            {"_id": 0, "id": 1, "name": 1, "icon": 1},
        )
        .sort("membersCount", -1)
        .limit(10)
    ]
    for c in comms:
        ndc = c["id"]
        blogs = [
            b
            async for b in db.get(f"x{ndc}", "Blogs").aggregate(
                [
                    {"$match": {"status": 0, "createdTime": {"$gte": week}}},
                    {
                        "$project": {
                            "id": 1,
                            "n": {"$size": {"$ifNull": ["$upvote", []]}},
                        }
                    },
                    {"$sort": {"n": -1}},
                    {"$limit": 2},
                ]
            )
        ]
        for b in blogs:
            card = await _card(db, "blog", ndc, b["id"], c)
            if card:
                items.append(card)
        chat = await db.get(f"x{ndc}", "Chats").find_one(
            {"status": 0, "chatType": 2}, {"id": 1}, sort=[("lastMessageTimestamp", -1)]
        )
        if chat:
            card = await _card(db, "chat", ndc, chat["id"], c)
            if card:
                items.append(card)
        card = await _card(db, "community", ndc, str(ndc), c)
        if card:
            items.append(card)
    # interleave kinds so the feed looks varied
    by_kind = {}
    for it in items:
        by_kind.setdefault(it["type"], []).append(it)
    mixed = []
    while any(by_kind.values()):
        for k in ("blog", "chat", "blog", "community"):
            if by_kind.get(k):
                mixed.append(by_kind[k].pop(0))
    _AUTO.update(at=timestamp(), items=mixed)
    return mixed


@profile_methods.get("/g/s/highlights")
async def highlights(request: Request, start: int = 0, size: int = 20):
    """Team picks first (with their note), then popular content. Items: type blog|chat|community."""
    t1 = timestamp()
    size = size if 0 < size <= 50 else 20
    db = await Database().init()
    picks = []
    async for h in (
        db.get(table="GlobalHighlights")
        .find({"status": 0}, {"_id": 0})
        .sort("order", 1)
        .limit(50)
    ):
        card = await _card(db, h["objectType"], h["ndcId"], h["objectId"])
        if card:
            picks.append(
                dict(card, highlightId=h["id"], note=h.get("note") or "", picked=True)
            )
    seen = {(c["type"], c["objectId"]) for c in picks}
    feed = picks + [
        c for c in await _auto_items(db) if (c["type"], c["objectId"]) not in seen
    ]
    page = feed[max(start, 0) : max(start, 0) + size]
    return _ans({"highlightList": page, "hasMore": start + size < len(feed)}, t1)


async def _highlights_staff(request, db):
    uid = _uid(request)
    row = (
        await db.get(table="Users").find_one({"id": uid}, {"role": 1, "status": 1})
        if uid
        else None
    )
    return (
        uid
        if row
        and row.get("status", 0) not in (9, 10)
        and UserRole.is_global_staff(row.get("role", 0))
        else None
    )


@profile_methods.post("/g/s/altteam/highlights")
async def add_highlight(request: Request):
    """{"ndcId": int, "objectType": blog|chat|community, "objectId": str, "note": str?}"""
    t1 = timestamp()
    db = await Database().init()
    actor = await _highlights_staff(request, db)
    if not actor:
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
        ndc, kind, oid = (
            data.get("ndcId"),
            data.get("objectType"),
            str(data.get("objectId") or ""),
        )
        note = (data.get("note") or "").strip()
        if (
            type(ndc) is not int
            or kind not in ("blog", "chat", "community")
            or not oid
            or len(note) > 140
        ):
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    if not await _card(db, kind, ndc, oid):
        return Errors.DataNotExist(timestamp() - t1, lang=_lang(request))
    table = db.get(table="GlobalHighlights")
    last = await table.find_one({"status": 0}, {"order": 1}, sort=[("order", -1)])
    row = {
        "id": str(uuid4()),
        "ndcId": ndc,
        "objectType": kind,
        "objectId": oid,
        "note": note,
        "status": 0,
        "order": (last or {}).get("order", 0) + 1,
        "addedBy": actor,
        "createdTime": _now(),
    }
    await table.insert_one(dict(row))
    return Base.Answer({"highlight": row}, spent_time=timestamp() - t1)


@profile_methods.post("/g/s/altteam/highlights/{highlightId}/delete")
async def remove_highlight(request: Request, highlightId: str):
    t1 = timestamp()
    db = await Database().init()
    if not await _highlights_staff(request, db):
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    r = await db.get(table="GlobalHighlights").update_one(
        {"id": highlightId, "status": 0}, {"$set": {"status": 1}}
    )
    return (
        Base.Answer(spent_time=timestamp() - t1)
        if r.modified_count
        else Errors.DataNotExist(timestamp() - t1, lang=_lang(request))
    )


@profile_methods.post("/g/s/altteam/highlights/reorder")
async def reorder_highlights(request: Request):
    """{"ids": [highlightId, ...]} in the new order."""
    t1 = timestamp()
    db = await Database().init()
    if not await _highlights_staff(request, db):
        return Errors.NotEnoughRights(timestamp() - t1, lang=_lang(request))
    try:
        ids = (request.state.json_body).get("ids")
        if (
            not isinstance(ids, list)
            or len(ids) > 50
            or not all(isinstance(i, str) for i in ids)
        ):
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    table = db.get(table="GlobalHighlights")
    for n, hid in enumerate(ids):
        await table.update_one({"id": hid}, {"$set": {"order": n}})
    return Base.Answer(spent_time=timestamp() - t1)


MUSIC_REPORT_REASONS = ("spam", "inappropriate", "copyright", "hate", "other")


@profile_methods.post("/g/s/user-profile/{userId}/music/report")
@profile_methods.post("/x{ndcId}/s/user-profile/{userId}/music/report")
async def report_music(request: Request, userId: str, ndcId: int = 0):
    """{"reason": spam|inappropriate|copyright|hate|other, "note": str?}. One open report per person and song."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
        reason = data.get("reason")
        note = (data.get("note") or "").strip()[:300]
        if reason not in MUSIC_REPORT_REASONS or userId == uid:
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    row = await _banner_table(db, ndcId).find_one({"id": userId}, {"profileMusic": 1})
    music = (row or {}).get("profileMusic")
    if not music:
        return Errors.DataNotExist(timestamp() - t1, lang=_lang(request))
    table = db.get(table="MusicReports")
    if not await table.find_one(
        {
            "reporterUid": uid,
            "targetUid": userId,
            "url": music.get("url"),
            "status": "open",
        },
        {"_id": 1},
    ):
        await table.insert_one(
            {
                "id": str(uuid4()),
                "reporterUid": uid,
                "targetUid": userId,
                "ndcId": ndcId,
                "url": music.get("url"),
                "music": music,
                "reason": reason,
                "note": note,
                "status": "open",
                "createdTime": _now(),
            }
        )
    return _ans({"reported": True}, t1)


@profile_methods.get("/g/s/music/youtube/{videoId}")
async def music_youtube(request: Request, videoId: str):
    """Profile music from YouTube: same download cache as chats (the PC worker fills it), answered in json.note."""
    from helpers import youtube_cache as yt

    t1 = timestamp()
    if not _uid(request):
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    if not yt.valid_id(videoId):
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    return _ans({"youtube": await yt.request_video(db, videoId)}, t1)


# ================================================================== onboarding persona (iOS and Android) and
# new-user coupons (merged from the former gap_ios router)

UUID_RE = re.compile(r"[0-9a-fA-F-]{36}")


def _ids(value, limit=100):
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if isinstance(v, (str, int)) and len(str(v)) <= 64][
        :limit
    ]


@profile_methods.get("/g/s/persona/profile/birthday")
async def get_birthday(request: Request):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    try:
        row = (
            await db.get(table="Users").find_one({"id": uid}, {"personaBirthday": 1})
            or {}
        )
        return Base.Answer(
            {"birthday": row.get("personaBirthday")}, spent_time=timestamp() - t1
        )
    finally:
        db.close()


@profile_methods.post("/g/s/persona/profile/birthday")
async def set_birthday(request: Request):
    """The iOS app asks once for the birth date (ndc_needsBirthDateUpdate); keep it, private to the account."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    kept = {
        k: data[k]
        for k in ("birthday", "dateOfBirth", "year", "month", "day")
        if k in data and isinstance(data[k], (int, str)) and len(str(data[k])) <= 20
    }
    if not kept:
        return Errors.InvalidRequest(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    try:
        await db.get(table="Users").update_one(
            {"id": uid}, {"$set": {"personaBirthday": kept}}
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@profile_methods.get("/g/s/persona/interests")
async def interests(request: Request):
    t1 = timestamp()
    return Base.Answer(
        {"sections": [], "pickedInterestList": []}, spent_time=timestamp() - t1
    )


async def _keep_list(request, key, field):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    ids = _ids(data.get(key) if isinstance(data, dict) else None)
    db = await Database().init()
    try:
        await db.get(table="Users").update_one({"id": uid}, {"$set": {field: ids}})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@profile_methods.post("/g/s/persona/interests")
async def pick_interests(request: Request):
    return await _keep_list(request, "interestIds", "personaInterests")


@profile_methods.delete("/g/s/persona/interests/{interestId}")
async def drop_interest(request: Request, interestId: str):
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    db = await Database().init()
    try:
        await db.get(table="Users").update_one(
            {"id": uid}, {"$pull": {"personaInterests": interestId}}
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@profile_methods.post("/g/s/persona/picked-topics")
async def pick_topics(request: Request):
    return await _keep_list(request, "pickedTopicIds", "personaTopics")


@profile_methods.post("/g/s/persona/onboarding-following")
async def onboarding_following(request: Request):
    """Follow the people picked at the end of onboarding (same rules as following from a profile)."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=_lang(request))
    try:
        data = request.state.json_body
    except Exception:
        data = {}
    targets = [
        t
        for t in _ids(
            data.get("followingUserIds") if isinstance(data, dict) else None, 50
        )
        if UUID_RE.fullmatch(t) and t != uid
    ]
    for target in dict.fromkeys(targets):
        try:
            await follow_user(uid=target, request=request, ndcId=0)
        except Exception as e:
            print("onboarding follow failed:", type(e).__name__)
    return Base.Answer(spent_time=timestamp() - t1)


@profile_methods.get("/x{ndcId}/s/coupon/new-user-coupon")
async def new_user_coupon(request: Request, ndcId: int):
    t1 = timestamp()
    return Base.Answer({"couponMappingList": []}, spent_time=timestamp() - t1)


@profile_methods.post("/x{ndcId}/s/coupon/new-user-coupon/claim")
@profile_methods.post("/g/s/coupon/new-user-coupon/claim")
async def claim_coupon(request: Request, ndcId: int = 0):
    """AltAmino has no new-user coupons (the list above is always empty)."""
    t1 = timestamp()
    return Errors.DataNotExist(timestamp() - t1, lang=_lang(request))


# ================================================================== account push settings (merged from the former
# gap_misc router)


@profile_methods.get("/g/s/account/push-settings")
async def account_push_settings(request: Request):
    """One row per joined community with its own push switch (the same flag /x{n}/s/user-profile/push edits)."""
    t1 = timestamp()
    uid = _uid(request)
    if not uid:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        user = (
            await db.get(table="Users").find_one({"id": uid}, {"communityList": 1})
            or {}
        )
        ndc_ids = [
            n for n in (user.get("communityList") or []) if isinstance(n, int) and n > 0
        ][:300]
        communities_by_id = {
            c["id"]: c
            async for c in db.get(table="Communities").find(
                {"id": {"$in": ndc_ids}, "status": {"$nin": [9, 10]}},
                {"id": 1, "name": 1, "icon": 1},
            )
        }
        settings = []
        for ndc in ndc_ids:
            community = communities_by_id.get(ndc)
            if not community:
                continue
            member = await db.get(f"x{ndc}", "Users").find_one(
                {"id": uid}, {"pushSettings": 1, "status": 1}
            )
            if not member or member.get("status", 0) in (5, 9, 10):
                continue
            settings.append(
                {
                    "ndc_id": ndc,
                    "name": community.get("name") or "",
                    "icon": community.get("icon"),
                    "pushEnabled": (member.get("pushSettings") or {}).get(
                        "pushEnabled", True
                    ),
                }
            )
        return Base.Answer({"pushSettings": settings}, spent_time=timestamp() - t1)
    finally:
        db.close()
