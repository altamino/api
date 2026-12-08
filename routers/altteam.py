import hashlib
import io
import json
import os
import re
import secrets
import time
import uuid
import zipfile
from asyncio import to_thread as asyncio_thread
from datetime import UTC, datetime
from string import ascii_letters, digits
from time import time as timestamp
from uuid import uuid4

import aiohttp
from fastapi import APIRouter, Request

from helpers.aquarium import Blake
from helpers.config import Config
from helpers.database.models import Global, MH_Item, ModelFabric
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from helpers.functions import is_app_link
from helpers.generator import Generator
from helpers.processors.email import EmailProcessor
from helpers.processors.session import SessionProcessor
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors, Links
from objects.types import UserRole, UserStatus
from objects.types.store import DiscountStatus, RestrictType, StoreItemType


def _iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


altteam = APIRouter()
altteam.route_class = CachableRoute


async def _audit(
    db,
    actor_uid,
    actor_role,
    object_id,
    object_type,
    operation,
    *,
    status=None,
    reason="",
):
    """Best-effort moderation-journal entry for a global-staff action."""
    try:
        extra = {"additionalValue": status} if status is not None else {}
        await db.get("x0", "ModerationHistory").insert_one(
            ModelFabric.Construct(
                MH_Item,
                operation=operation,
                reason=reason,
                badgeColor="success" if status == 0 else "warning",
                modLevel=UserRole.staff_rank(actor_role),
                objectId=str(object_id),
                objectType=object_type,
                authorId=actor_uid,
                **extra,
            )
        )
    except Exception:
        # The journal must never break the action itself.
        pass


# ------------------------------------------------------------------ staff helpers shared with admin modules

COIN_ROLES = (UserRole.AltAminoAdmin, UserRole.AltAminoStaff)
MAX_COIN_CHANGE = 100000
_STARTED = time.time()


def _now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(doc):
    """Badge rows keep datetime values; answer them as ISO text."""
    return {
        k: (v.strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(v, datetime) else v)
        for k, v in doc.items()
    }


async def _staff(request, db, roles=None):
    """(uid, role) of a valid global staff session, else (None, error answer)."""
    t1 = timestamp()
    session = request.state.session
    if not session.get("validsession"):
        return None, Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    uid = session["uid"]
    row = await db.get(table="Users").find_one({"id": uid}, {"role": 1, "status": 1})
    role = (row or {}).get("role", 0)
    if (
        not row
        or row.get("status", 0) in (9, 10)
        or not UserRole.is_global_staff(role)
        or (roles and role not in roles)
    ):
        return None, Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    return uid, None


async def _audit_event(db, actor, action, target=None, **details):
    """Best-effort entry in the AltTeam audit log (distinct from the moderation journal)."""
    await db.get(table="AltTeamAudit").insert_one(
        {
            "id": str(uuid4()),
            "actorUid": actor,
            "action": action,
            "targetUid": target,
            "details": details,
            "createdTime": _now(),
            "seq": time.time_ns(),
        }
    )


# ------------------------------------------------------------------ coins


@altteam.get("/g/s/altteam/user-profile/{userId}/wallet")
async def user_wallet(request: Request, userId: str, size: int = 30):
    t1 = timestamp()
    db = await Database().init()
    _, error = await _staff(request, db)
    if error:
        return error
    row = await db.get(table="Users").find_one(
        {"id": userId}, {"coins": 1, "nickname": 1, "icon": 1}
    )
    if not row:
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    size = size if 0 < size <= 100 else 30
    history = [
        h
        async for h in db.get(table="CoinHistory")
        .find({"uid": userId}, {"_id": 0})
        .sort("seq", -1)
        .limit(size)
    ]
    return Base.Answer(
        {
            "uid": userId,
            "nickname": row.get("nickname"),
            "icon": row.get("icon"),
            "totalCoins": round(float(row.get("coins") or 0), 2),
            "coinHistoryList": history,
        },
        spent_time=timestamp() - t1,
    )


@altteam.post("/g/s/altteam/user-profile/{userId}/coins")
async def change_coins(request: Request, userId: str):
    """{"amount": int (negative removes), "reason": str}. Never leaves a negative balance."""
    from helpers import coin_ledger

    t1 = timestamp()
    db = await Database().init()
    actor, error = await _staff(request, db, COIN_ROLES)
    if error:
        return error
    try:
        data = request.state.json_body
        amount = data.get("amount")
        reason = (data.get("reason") or "").strip()
        if (
            type(amount) is not int
            or amount == 0
            or abs(amount) > MAX_COIN_CHANGE
            or not 3 <= len(reason) <= 200
        ):
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    users = db.get(table="Users")
    if not await users.find_one({"id": userId}, {"_id": 1}):
        return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)
    if amount > 0:
        await users.update_one({"id": userId}, {"$inc": {"coins": amount}})
    elif not await coin_ledger.debit(db, userId, -amount):
        return Errors.NotEnoughCoins(timestamp() - t1, lang=request.state.lang)
    await coin_ledger.record(
        db,
        userId,
        amount,
        "staff_grant" if amount > 0 else "staff_remove",
        0,
        actorUid=actor,
        note=reason,
    )
    await _audit_event(db, actor, "coins", userId, amount=amount, reason=reason)
    row = await users.find_one({"id": userId}, {"coins": 1})
    return Base.Answer(
        {"uid": userId, "totalCoins": round(float(row.get("coins") or 0), 2)},
        spent_time=timestamp() - t1,
    )


@altteam.get("/g/s/altteam/audit")
async def audit_log(request: Request, start: int = 0, size: int = 30, action: str = ""):
    t1 = timestamp()
    db = await Database().init()
    _, error = await _staff(request, db)
    if error:
        return error
    size = size if 0 < size <= 100 else 30
    query = {"action": action} if action else {}
    rows = [
        r
        async for r in db.get(table="AltTeamAudit")
        .find(query, {"_id": 0})
        .sort("seq", -1)
        .skip(max(start, 0))
        .limit(size)
    ]
    names = {}
    ids = {r["actorUid"] for r in rows} | {
        r["targetUid"] for r in rows if r.get("targetUid")
    }
    async for u in db.get(table="Users").find(
        {"id": {"$in": list(ids)}}, {"id": 1, "nickname": 1}
    ):
        names[u["id"]] = u.get("nickname")
    for r in rows:
        r["actorNickname"] = names.get(r["actorUid"])
        r["targetNickname"] = names.get(r.get("targetUid"))
    return Base.Answer({"auditList": rows}, spent_time=timestamp() - t1)


# ------------------------------------------------------------------ profile badges (lists for the admin screens)


@altteam.get("/g/s/altteam/profile-badge/catalog")
async def badge_catalog(request: Request):
    """Every catalog badge, active (status 0) and hidden (status 1), plus how many people hold it."""
    t1 = timestamp()
    db = await Database().init()
    _, error = await _staff(request, db)
    if error:
        return error
    rows = [
        r
        async for r in db.get(table="ProfileBadgeCatalog")
        .find({}, {"_id": 0})
        .sort("createdAt", -1)
    ]
    counts = {}
    async for g in db.get(table="UserProfileBadgeGrants").aggregate(
        [
            {"$match": {"revokedAt": None}},
            {"$group": {"_id": "$badgeId", "n": {"$sum": 1}}},
        ]
    ):
        counts[g["_id"]] = g["n"]
    for r in rows:
        r["holders"] = counts.get(r["badgeId"], 0)
    return Base.Answer(
        {"badgeList": [_json(r) for r in rows]}, spent_time=timestamp() - t1
    )


@altteam.get("/g/s/altteam/user-profile/{userId}/badges")
async def user_badges(request: Request, userId: str):
    """Official/event badges this person currently holds (revoked ones left out)."""
    t1 = timestamp()
    db = await Database().init()
    _, error = await _staff(request, db)
    if error:
        return error
    grants = [
        g
        async for g in db.get(table="UserProfileBadgeGrants").find(
            {"uid": userId, "revokedAt": None},
            {"_id": 0, "badgeId": 1, "grantedAt": 1, "grantedBy": 1, "reason": 1},
        )
    ]
    return Base.Answer(
        {"uid": userId, "grantList": [_json(g) for g in grants]},
        spent_time=timestamp() - t1,
    )


# ------------------------------------------------------------------ server status


def _meminfo():
    info = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    info[key] = int(value.split()[0]) // 1024
    except OSError:
        pass
    return info


@altteam.get("/g/s/altteam/server/status")
async def server_status(request: Request):
    """Read-only health numbers for the team (no hostnames, addresses or secrets)."""
    t1 = timestamp()
    db = await Database().init()
    _, error = await _staff(request, db)
    if error:
        return error
    try:
        load = [float(x) for x in open("/proc/loadavg").read().split()[:3]]
    except OSError:
        load = []
    mem = _meminfo()
    mongo = {}
    try:
        st = await db.get(table="Users").database.client.admin.command("serverStatus")
        cache = st.get("wiredTiger", {}).get("cache", {})
        mongo = {
            "uptimeSeconds": int(st.get("uptime", 0)),
            "connections": st.get("connections", {}).get("current"),
            "cacheMB": round(cache.get("bytes currently in the cache", 0) / 2**20),
            "cacheMaxMB": round(cache.get("maximum bytes configured", 0) / 2**20),
            "residentMB": st.get("mem", {}).get("resident"),
            "ops": {
                k: st.get("opcounters", {}).get(k)
                for k in ("query", "insert", "update", "delete")
            },
        }
    except Exception as e:
        mongo = {"error": type(e).__name__}
    try:
        online = len(await _connected_uids())
    except Exception:
        online = None
    return Base.Answer(
        {
            "serverStatus": {
                "loadAverage": load,
                "cpus": os.cpu_count(),
                "memoryMB": {
                    "total": mem.get("MemTotal"),
                    "available": mem.get("MemAvailable"),
                },
                "mongo": mongo,
                "onlineUsers": online,
                "apiUptimeSeconds": int(time.time() - _STARTED),
                "checkedTime": _now(),
            }
        },
        spent_time=timestamp() - t1,
    )


@altteam.get("/g/s/altteam/version")
async def get_altteam_version(request: Request):
    t1 = timestamp()
    latest_version = "1.2.0"
    current_version = request.query_params.get("version")
    altTeamPage = "https://altamino.top/altapp"
    return Base.Answer(
        {
            "currentVersion": current_version,
            "latestVersion": latest_version,
            "downloadPage": altTeamPage,
        },
        spent_time=timestamp() - t1,
    )


@altteam.get("/g/s/altteam")
async def get_altamino_team(request: Request):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")
        local_table = db.get(database="x0", table="Users")

        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        global_cursor = sensitive_table.find(
            {"role": {"$in": UserRole.GODS}},
            {
                "_id": 0,
                "id": 1,
                "role": 1,
                "tagList": 1,
                "aminoId": 1,
                "telegramId": 1,
                "isTeamMember": 1,
                "isVerified": 1,
            },
        )
        global_members = await global_cursor.to_list(length=None)
        if not global_members:
            return Base.Answer({"userProfileList": []}, spent_time=timestamp() - t1)

        global_ids = [m["id"] for m in global_members]

        local_cursor = local_table.find(
            {"id": {"$in": global_ids}},
            {
                "_id": 0,
                "id": 1,
                "nickname": 1,
                "icon": 1,
                "reputation": 1,
                "createdTime": 1,
                "modifiedTime": 1,
                "extensions": 1,
            },
        )
        local_profiles = await local_cursor.to_list(length=None)
        local_by_uid = {p["id"]: p for p in local_profiles}
        team_list = []
        for g in global_members:
            profile = local_by_uid.get(g["id"])
            if not profile:
                continue

            merged = dict(profile)
            merged["uid"] = g["id"]
            merged["role"] = g.get("role", 0)
            merged["extensions"]["tagList"] = g.get("tagList", [])
            merged["aminoId"] = g.get("aminoId")
            merged["telegramId"] = g.get("telegramId")
            merged["extensions"]["isMemberOfTeamAmino"] = g.get("isTeamMember", False)
            merged["isNicknameVerified"] = bool(g.get("isVerified", False))
            team_list.append(merged)
        return Base.Answer({"userProfileList": team_list}, spent_time=timestamp() - t1)
    finally:
        db.close()


async def _connected_uids() -> list[str]:
    r = get_redis()
    now = timestamp()
    await r.zremrangebyscore("ws:connected", "-inf", now)
    members = await r.zrangebyscore("ws:connected", now, "+inf")
    uids = set()
    for m in members:
        if isinstance(m, bytes):
            m = m.decode()
        uids.add(m.rpartition(":")[0])
    return sorted(uids)


@altteam.get("/g/s/altteam/online")
async def admin_online_users(request: Request, start: int = 0, size: int = 25):
    t1 = timestamp()
    uids = await _connected_uids()
    total = len(uids)
    page = uids[start : start + size]
    trigger_uid = request.state.session.get("uid")

    db = await Database().init()
    sensitive_table = db.get(table="Users")
    user = await sensitive_table.find_one({"id": trigger_uid})
    if not user or not UserRole.is_global_staff(user.get("role", 0)):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    try:
        g_table = db.get(table="Users")
        profile_table = db.get("x0", "Users")

        global_rows = {r["id"]: r async for r in g_table.find({"id": {"$in": page}})}
        profile_rows = {
            r["id"]: r async for r in profile_table.find({"id": {"$in": page}})
        }
    finally:
        db.close()

    users = []
    for uid in page:
        g = global_rows.get(uid, {})
        p = profile_rows.get(uid, {})
        users.append(
            {
                "uid": uid,
                "nickname": p.get("nickname") or g.get("nickname"),
                "icon": p.get("icon") or g.get("icon"),
                "aminoId": g.get("aminoId") or p.get("aminoId"),
                "role": g.get("role", 0),
                "status": g.get("status", 0),
            }
        )

    return Base.Answer(
        {"usersCount": total, "userList": users}, spent_time=timestamp() - t1
    )


@altteam.get("/g/s/altteam/{userId}")
async def get_altamino_team_member(request: Request, userId: str):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")
        local_table = db.get(database="x0", table="Users")

        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        global_member = await sensitive_table.find_one(
            {"id": userId, "role": {"$in": UserRole.GODS}},
            {
                "_id": 0,
                "id": 1,
                "role": 1,
                "tagList": 1,
                "aminoId": 1,
                "telegramId": 1,
                "isTeamMember": 1,
                "isVerified": 1,
            },
        )
        if not global_member:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        local_profile = await local_table.find_one(
            {"id": userId},
            {
                "_id": 0,
                "id": 1,
                "nickname": 1,
                "icon": 1,
                "reputation": 1,
                "createdTime": 1,
                "modifiedTime": 1,
                "extensions": 1,
            },
        )
        if not local_profile:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        merged = dict(local_profile)
        merged["uid"] = global_member["id"]
        merged["role"] = global_member.get("role", 0)
        merged["extensions"]["tagList"] = global_member.get("tagList", [])
        merged["aminoId"] = global_member.get("aminoId")
        merged["telegramId"] = global_member.get("telegramId")
        merged["extensions"]["isMemberOfTeamAmino"] = global_member.get(
            "isTeamMember", False
        )
        merged["isNicknameVerified"] = bool(global_member.get("isVerified", False))

        return Base.Answer({"userProfile": merged}, spent_time=timestamp() - t1)
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@altteam.post("/g/s/altteam/telegram/link")
async def link_telegram(request: Request, body: dict):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    telegram_id = body.get("telegramId")
    amino_id = body.get("aminoId")

    if not trigger_uid or telegram_id is None:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if not isinstance(telegram_id, int):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if amino_id is not None and not isinstance(amino_id, str):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")

        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or user.get("role", 0) != UserRole.System:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        target_query = {"aminoId": amino_id} if amino_id else {"id": trigger_uid}

        await sensitive_table.update_one(
            target_query, {"$set": {"telegramId": telegram_id}}
        )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/telegram/unlink")
async def unlink_telegram(request: Request, body: dict = None):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")

    body = body or {}
    amino_id = body.get("aminoId")

    if not trigger_uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    if amino_id is not None and not isinstance(amino_id, str):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")

        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or user.get("role", 0) != UserRole.System:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        target_query = {"aminoId": amino_id} if amino_id else {"id": trigger_uid}

        await sensitive_table.update_one(target_query, {"$unset": {"telegramId": ""}})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/{userId}/edit")
async def edit_altteam_member(request: Request, userId: str, body: dict):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")

    if not trigger_uid:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")

        trigger_user = await sensitive_table.find_one({"id": trigger_uid})
        if not trigger_user or trigger_user.get("role", 0) != UserRole.AltAminoStaff:
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        target_user = await sensitive_table.find_one({"id": userId})
        if not target_user:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        update_fields = {}

        new_role = body.get("role")
        is_verified = body.get("isVerified")
        new_tags = body.get("tagList")
        altteam_status = body.get("isMemberOfTeamAmino")

        if new_role is not None:
            if (
                target_user.get("role", 0) == UserRole.AltAminoStaff
                or userId == trigger_uid
            ):
                return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
            if not UserRole.is_valid_role(new_role):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            # Service/system roles (feed, system, undocumented 250/251) are not
            # granted through this API.
            if new_role in (250, 251, 253, 254):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

            update_fields["role"] = new_role

        if new_tags is not None:
            if not isinstance(new_tags, list) or not all(
                isinstance(t, str) for t in new_tags
            ):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            update_fields["tagList"] = new_tags

        if altteam_status is not None:
            if type(altteam_status) is not bool:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            update_fields["isTeamMember"] = altteam_status

        if is_verified is not None:
            if type(is_verified) is not bool:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            update_fields["isVerified"] = is_verified

        if update_fields:
            await sensitive_table.update_one({"id": userId}, {"$set": update_fields})
            await _audit(
                db,
                trigger_uid,
                trigger_user.get("role", 0),
                userId,
                0,
                110,
                reason="team member edit",
            )

        return Base.Answer(spent_time=timestamp() - t1)
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@altteam.post("/g/s/altteam/reset-password")
async def support_reset_password(request: Request, ndcId: int = 0):
    t1 = timestamp()
    if not Config.ENABLE_EMAIL:
        return Errors.PathUnderMaintenance(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")
        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        try:
            data = request.state.json_body
            email = (data.get("email") or data.get("identity") or "").lower().strip()
        except Exception:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        if not email or not await EmailProcessor.Validate(email):
            return Errors.InvalidEmail(timestamp() - t1, lang=request.state.lang)

        table = db.get(table="Users")
        target_user = await table.find_one(
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}}
        )
        if not target_user:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        # Only outranked targets may be acted on; never yourself.
        if target_user["id"] == trigger_uid or not UserRole.can_act_on(
            user.get("role", 0), target_user.get("role", 0)
        ):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        secret = "".join(secrets.choice(ascii_letters + digits) for _ in range(12))
        updateSecret = Blake(
            data=f"0 {secret}",
            key=Config.PASSWORD_SALT,
            digest_size=64,
        ).hash

        html = """<h3>Your AltAmino password has been reset by support.</h3><p>Your new password is:</p><h2>{{ PASSWORD }}</h2><p>Please log in using this password and change it as soon as possible in your account settings.</p><p>If you did not request this, please contact us immediately.</p><br><p>Thanks,<br>Team AltAmino</p>"""
        text = "Your AltAmino password has been reset by support. Your new temporary password is: {{ PASSWORD }}. Please log in and change it as soon as possible in your account settings. If you did not request this, please contact us immediately."

        html = html.replace("{{ PASSWORD }}", secret)
        text = text.replace("{{ PASSWORD }}", secret)
        subject = "Your AltAmino password has been reset"

        receiver_email = target_user.get("email", email)

        try:
            sent = await asyncio_thread(
                EmailProcessor.SendEmail,
                receiver=receiver_email,
                subject=subject,
                html=html,
                text=text,
            )
        except Exception as e:
            print(e)
            return Errors.MailError(timestamp() - t1, lang=request.state.lang)
        if not sent:
            # Do not change the password if the new one could not be delivered.
            return Errors.MailError(timestamp() - t1, lang=request.state.lang)

        _result = await table.update_one(
            {"id": target_user["id"]}, {"$set": {"passwordHash": updateSecret}}
        )
        if _result.matched_count <= 0:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        # Verify password was updated successfully in DB
        updated_user = await table.find_one({"id": target_user["id"]})
        if not updated_user or updated_user.get("passwordHash") != updateSecret:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        # End all active sessions for the user so they must log in with the new password
        await SessionProcessor.EndAllByUser(target_user["id"])

        await _audit(
            db,
            trigger_uid,
            user.get("role", 0),
            target_user["id"],
            0,
            110,
            reason="password reset by support",
        )

        return Base.Answer(
            {},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@altteam.post("/g/s/altteam/user-profile/{userId}/status")
async def set_user_status(request: Request, userId: str):
    t1 = timestamp()
    if not Config.ENABLE_EMAIL:
        return Errors.PathUnderMaintenance(timestamp() - t1, lang=request.state.lang)
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    sensitive_table = db.get(table="Users")
    user = await sensitive_table.find_one({"id": trigger_uid})
    if not user or not UserRole.is_global_staff(user.get("role", 0)):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
    try:
        data = request.state.json_body
        status = data.get("status", 0)
        if type(status) is not int or not UserStatus.is_valid_status(status):
            raise Exception
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    table = db.get(table="Users")
    target = await table.find_one({"id": userId})
    if not target:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)

    # Only outranked targets may be acted on; never yourself.
    if userId == trigger_uid or not UserRole.can_act_on(
        user.get("role", 0), target.get("role", 0)
    ):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    await table.update_one({"id": userId}, {"$set": {"status": status}})
    if status == 9:
        await SessionProcessor.EndAllByUser(userId)
        from helpers.processors.push import PushProcessor

        await PushProcessor.RemoveAllForUser(userId)
    from helpers.processors.account import invalidate as invalidate_account

    await invalidate_account(userId)
    await _audit(
        db,
        trigger_uid,
        user.get("role", 0),
        userId,
        0,
        110,
        status=status,
        reason="status change",
    )
    db.close()

    return Base.Answer(
        {},
        spent_time=timestamp() - t1,
    )


@altteam.get("/g/s/altteam/user-profile/{userId}/communities")
async def get_user_communities(request: Request, userId: str):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        sensitive_table = db.get(table="Users")
        user = await sensitive_table.find_one({"id": trigger_uid})
        if not user or not UserRole.is_global_staff(user.get("role", 0)):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        target = await sensitive_table.find_one(
            {"id": userId}, {"communityList": 1, "nickname": 1, "icon": 1}
        )
        if not target:
            return Errors.AccountNotExist(timestamp() - t1, lang=request.state.lang)

        community_ids = target.get("communityList", [])

        communities_table = db.get(table="Communities")
        links_table = db.get(table="Links")
        result = []

        async for item in communities_table.find({"id": {"$in": community_ids}}):
            ndcId = item["id"]
            ndc_users_table = db.get(f"x{ndcId}", "Users")
            ndc_profile = await ndc_users_table.find_one({"id": userId})

            link = await links_table.find_one(
                {"objectId": userId, "objectType": 0, "ndcId": int(ndcId)}
            )

            if link is None and ndc_profile:
                link = ModelFabric.Construct(
                    Global.Links,
                    code=Generator.RealString(8),
                    targetCode=1,
                    objectId=userId,
                    objectType=0,
                    ndcId=int(ndcId),
                )
                await links_table.insert_one(link)

            if link:
                link_data = Links.User(link)
            else:
                link_data = None

            result.append(
                {
                    "ndcId": item.get("id"),
                    "endpoint": item.get("aminoId"),
                    "name": item.get("name"),
                    "icon": item.get("icon"),
                    "userProfile": {
                        "nickname": ndc_profile.get("nickname")
                        if ndc_profile
                        else target.get("nickname"),
                        "icon": ndc_profile.get("icon")
                        if ndc_profile
                        else target.get("icon"),
                        "role": ndc_profile.get("role", 0) if ndc_profile else 0,
                        "linkData": link_data,
                    },
                }
            )

        return Base.Answer(
            {
                "communityList": result,
                "communityCount": len(result),
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


async def _fetch_resource_config(resource_url: str) -> tuple[str, dict] | None:
    """
    Скачивает zip по resourceUrl, считает md5 всего архива и читает config.json из корня.
    Возвращает (md5_hex, config_dict) либо None, если скачать/распарсить не удалось.
    """
    try:
        if not is_app_link(resource_url):
            raise Exception("Not trusted link")
        else:
            async with aiohttp.ClientSession() as session:
                async with session.get(resource_url) as resp:
                    if resp.status != 200:
                        return None
                    raw = await resp.read()
    except Exception as e:
        print(e)
        return None

    md5_hex = hashlib.md5(raw).hexdigest()

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            with zf.open("config.json") as f:
                config = json.loads(f.read().decode("utf-8"))
    except (
        zipfile.BadZipFile,
        KeyError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as e:
        print("zip/json error:", e)
        return None

    if not isinstance(config, dict):
        return None
    return md5_hex, config


def _s3_put_zip(raw: bytes) -> str:
    from random import choice

    from boto3 import resource

    s3 = resource(
        service_name=Config.S3_SERVICE_NAME,
        aws_access_key_id=Config.S3_ACCESS_KEY,
        aws_secret_access_key=Config.S3_SECRET_ACCESS_KEY,
        endpoint_url=Config.S3_ENDPOINT_URL,
    )
    key = (
        Config.S3_STORE_FOLDER
        + "".join(choice(ascii_letters + digits) for _ in range(64))
        + ".zip"
    )
    s3.Bucket(Config.S3_BUCKET_NAME).put_object(
        Key=key, Body=raw, ContentType="application/zip"
    )
    return Config.MEDIA_BASE_URL + key


async def _align_resource_id(
    resource_url: str, object_id: str, version: int | None = None
):
    """The app looks the item up by config.json "id": make it the store id. Returns (url, md5, config) or None."""
    try:
        if not is_app_link(resource_url):
            return None
        async with aiohttp.ClientSession() as session:
            async with session.get(resource_url) as resp:
                if resp.status != 200:
                    return None
                raw = await resp.read()
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            config = json.loads(zf.read("config.json").decode("utf-8"))
            if not isinstance(config, dict):
                return None
            if config.get("id") == object_id and (
                version is None or config.get("version") == version
            ):
                return resource_url, hashlib.md5(raw).hexdigest(), config
            config["id"] = object_id
            if version is not None:
                config["version"] = version
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
                for info in zf.infolist():
                    data = (
                        json.dumps(config, ensure_ascii=False, indent=2).encode("utf-8")
                        if info.filename == "config.json"
                        else zf.read(info.filename)
                    )
                    new.writestr(info, data)
        fixed = out.getvalue()
        url = await asyncio_thread(_s3_put_zip, fixed)
        return url, hashlib.md5(fixed).hexdigest(), config
    except Exception as e:
        print("align resource id:", e)
        return None


def _discount_fields(price, status, percent) -> dict:
    """AltTeam gives a percent; the app shows discountValue as the Amino+ price in coins."""
    try:
        price = int(price or 0)
        percent = int(percent or 0)
    except (TypeError, ValueError):
        price, percent = 0, 0
    if status != DiscountStatus.AMINO_PLUS or price <= 0 or not 1 <= percent <= 99:
        return {
            "discountStatus": DiscountStatus.OFF,
            "discountPercent": 0,
            "discountValue": 0,
        }
    return {
        "discountStatus": DiscountStatus.AMINO_PLUS,
        "discountPercent": percent,
        "discountValue": max(0, round(price * (100 - percent) / 100)),
    }


async def _apply_discount(table, key: str, object_id: str, changes: dict):
    """Edit: recompute the A+ price whenever the price or the discount changes."""
    if not {"price", "discountStatus", "discountValue"} & changes.keys():
        return
    cur = (
        await table.find_one(
            {key: object_id},
            {"price": 1, "discountStatus": 1, "discountPercent": 1, "discountValue": 1},
        )
        or {}
    )
    percent = (
        changes["discountValue"]
        if "discountValue" in changes
        else cur.get("discountPercent", cur.get("discountValue"))
    )
    status = changes.get("discountStatus", cur.get("discountStatus", 0))
    changes.update(
        _discount_fields(changes.get("price", cur.get("price", 0)), status, percent)
    )


def _for_altteam(doc: dict) -> dict:
    """AltTeam edits the percent."""
    if "discountPercent" in doc:
        doc["discountValue"] = doc["discountPercent"]
    return doc


async def _require_global_staff(db, trigger_uid: str) -> bool:
    user = await db.get(table="Users").find_one({"id": trigger_uid})
    return bool(user and UserRole.is_global_staff(user.get("role", 0)))


async def _purge_ownership(db, object_type: int, object_id: str, worn_field: str):
    await db.get(table="UserStoreItems").delete_many(
        {"objectType": object_type, "objectId": object_id}
    )
    await db.get(table="Users").update_many(
        {worn_field: object_id}, {"$set": {worn_field: None}}
    )


#  Avatar Frames


@altteam.post("/g/s/altteam/altstore/avatar-frame")
async def create_frame(request: Request):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        try:
            data = request.state.json_body
            resource_url = data["resourceUrl"]
        except Exception:
            print("data error")
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        fetched = await _fetch_resource_config(resource_url)
        if fetched is None:
            print("fetched none")
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        md5_hex, config = fetched

        frame_id = str(uuid.uuid4())
        aligned = await _align_resource_id(resource_url, frame_id)
        if aligned is None:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        resource_url, md5_hex, config = aligned
        doc = {
            "frameId": frame_id,
            "name": config.get("name"),
            "version": config.get("version"),
            "resourceUrl": resource_url,
            "md5": md5_hex,
            "icon": data.get("icon"),
            "frameType": data.get("frameType", 1),
            "description": data.get("description", ""),
            "price": data.get("price", 0),
            "restrictType": data.get("restrictType")
            or (RestrictType.COIN if data.get("price", 0) else RestrictType.FREE),
            **_discount_fields(
                data.get("price", 0),
                data.get("discountStatus", DiscountStatus.OFF),
                data.get("discountValue", 0),
            ),
            "availableDuration": data.get("availableDuration", 0),
            "status": 0,
            "uid": trigger_uid,
            "createdTime": _iso(),
            "modifiedTime": _iso(),
            "extensions": {},
            "availableNdcIds": data.get("availableNdcIds", []),
        }

        if not doc["name"]:
            print("no name")
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        frames = db.get(table="AvatarFrames")
        await frames.insert_one(doc)
        doc.pop("_id", None)

        return Base.Answer(
            {"frameId": frame_id, "avatarFrame": doc}, spent_time=timestamp() - t1
        )
    finally:
        db.close()


@altteam.post("/g/s/altteam/altstore/avatar-frame/{frameId}/edit")
async def edit_frame(request: Request, frameId: str):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        try:
            data = request.state.json_body
        except Exception:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        allowed = {
            "resourceUrl",
            "icon",
            "frameType",
            "description",
            "price",
            "restrictType",
            "discountStatus",
            "discountValue",
            "availableDuration",
            "md5",
            "status",
        }
        changes = {k: v for k, v in data.items() if k in allowed and v is not None}
        if not changes:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        changes["modifiedTime"] = _iso()
        frames = db.get(table="AvatarFrames")
        match = {"frameId": frameId}
        if "resourceUrl" in changes:
            current = await frames.find_one(match, {"version": 1, "resourceUrl": 1})
            if current is None:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            version = max(0, int(current.get("version") or 0)) + 1
            aligned = await _align_resource_id(changes["resourceUrl"], frameId, version)
            if (
                aligned is None
                or not isinstance(aligned[2].get("name"), str)
                or not aligned[2]["name"].strip()
            ):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            changes["resourceUrl"], changes["md5"], cfg = aligned
            changes["version"] = version
            changes["name"] = cfg["name"]
            match.update(
                {
                    "version": current.get("version"),
                    "resourceUrl": current.get("resourceUrl"),
                }
            )

        await _apply_discount(frames, "frameId", frameId, changes)
        result = await frames.update_one(match, {"$set": changes})
        if result.matched_count == 0:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/altstore/avatar-frame/{frameId}/delete")
async def delete_frame(request: Request, frameId: str):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        frames = db.get(table="AvatarFrames")
        result = await frames.delete_one({"frameId": frameId})
        if result.deleted_count == 0:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        # снести владение и снять у всех, кто носит
        await _purge_ownership(db, StoreItemType.AvatarFrame, frameId, "frameId")

        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.get("/g/s/altteam/altstore/avatar-frame")
async def list_frames(request: Request):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        frames = db.get(table="AvatarFrames")
        docs = [
            _for_altteam(d)
            for d in await frames.find({}, {"_id": 0}).to_list(length=None)
        ]

        return Base.Answer({"avatarFrameList": docs}, spent_time=timestamp() - t1)
    finally:
        db.close()


#  Chat Bubbles


@altteam.post("/g/s/altteam/altstore/chat-bubble")
async def create_bubble(request: Request):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        try:
            data = request.state.json_body
            resource_url = data["resourceUrl"]
        except Exception:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        fetched = await _fetch_resource_config(resource_url)
        if fetched is None:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        md5_hex, config = fetched

        bubble_id = str(uuid.uuid4())
        aligned = await _align_resource_id(resource_url, bubble_id)
        if aligned is None:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        resource_url, md5_hex, config = aligned
        doc = {
            "bubbleId": bubble_id,
            "name": config.get("name"),
            "version": config.get("version"),
            "bubbleType": config.get("bubbleType"),
            "templateId": config.get("templateId"),
            "coverImage": config.get("coverImage"),
            "config": config,
            "resourceUrl": resource_url,
            "md5": md5_hex,
            "backgroundImage": data.get("backgroundImage"),
            "bannerImage": data.get("bannerImage"),
            "price": data.get("price", 0),
            "restrictType": data.get("restrictType")
            or (RestrictType.COIN if data.get("price", 0) else RestrictType.FREE),
            **_discount_fields(
                data.get("price", 0),
                data.get("discountStatus", DiscountStatus.OFF),
                data.get("discountValue", 0),
            ),
            "availableDuration": data.get("availableDuration", 0),
            "status": 0,
            "deletable": True,
            "uid": trigger_uid,
            "createdTime": _iso(),
            "modifiedTime": _iso(),
            "extensions": {},
            "availableNdcIds": data.get("availableNdcIds", []),
        }

        if not doc["name"]:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        bubbles = db.get(table="ChatBubbles")
        await bubbles.insert_one(doc)
        doc.pop("_id", None)

        return Base.Answer(
            {"bubbleId": bubble_id, "chatBubble": doc}, spent_time=timestamp() - t1
        )
    finally:
        db.close()


@altteam.post("/g/s/altteam/altstore/chat-bubble/{bubbleId}/edit")
async def edit_bubble(request: Request, bubbleId: str):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        try:
            data = request.state.json_body
        except Exception:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        allowed = {
            "name",
            "resourceUrl",
            "coverImage",
            "backgroundImage",
            "bannerImage",
            "bubbleType",
            "config",
            "templateId",
            "price",
            "restrictType",
            "discountStatus",
            "discountValue",
            "availableDuration",
            "md5",
            "status",
            "deletable",
        }
        changes = {k: v for k, v in data.items() if k in allowed and v is not None}
        if not changes:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        changes["modifiedTime"] = _iso()
        bubbles = db.get(table="ChatBubbles")
        match = {"bubbleId": bubbleId}
        if "resourceUrl" in changes:
            current = await bubbles.find_one(match, {"version": 1, "resourceUrl": 1})
            if current is None:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            version = max(0, int(current.get("version") or 0)) + 1
            aligned = await _align_resource_id(
                changes["resourceUrl"], bubbleId, version
            )
            if (
                aligned is None
                or not isinstance(aligned[2].get("name"), str)
                or not aligned[2]["name"].strip()
            ):
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            changes["resourceUrl"], changes["md5"], changes["config"] = aligned
            cfg = changes["config"]
            changes["version"] = version
            changes["name"] = cfg["name"]
            for key in ("templateId", "bubbleType", "coverImage"):
                if key in cfg:
                    changes[key] = cfg[key]
            match.update(
                {
                    "version": current.get("version"),
                    "resourceUrl": current.get("resourceUrl"),
                }
            )

        await _apply_discount(bubbles, "bubbleId", bubbleId, changes)
        result = await bubbles.update_one(match, {"$set": changes})
        if result.matched_count == 0:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/altstore/chat-bubble/{bubbleId}/delete")
async def delete_bubble(request: Request, bubbleId: str):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        bubbles = db.get(table="ChatBubbles")
        result = await bubbles.delete_one({"bubbleId": bubbleId})
        if result.deleted_count == 0:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

        # снести владение и снять у всех, кто носит
        await _purge_ownership(db, StoreItemType.ChatBubble, bubbleId, "bubbleId")

        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.get("/g/s/altteam/altstore/chat-bubble")
async def list_bubbles(request: Request):
    t1 = timestamp()
    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    try:
        if not await _require_global_staff(db, trigger_uid):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

        bubbles = db.get(table="ChatBubbles")
        docs = [
            _for_altteam(d)
            for d in await bubbles.find({}, {"_id": 0}).to_list(length=None)
        ]

        return Base.Answer({"chatBubbleList": docs}, spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/mod/{t}/{action}/{objId}")
async def disable_toggle(request: Request, t: str, action: str, objId: str):
    t1 = timestamp()

    _t = {"user": "Users", "community": "Communities"}
    print(f"t: {t}, action: {action}, objId: {objId}")

    if t not in _t or action not in ("disable", "enable"):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    trigger_uid = request.state.session.get("uid")
    db = await Database().init()
    sensitive_table = db.get(table="Users")
    user = await sensitive_table.find_one({"id": trigger_uid})
    if not user or not UserRole.is_global_staff(user.get("role", 0)):
        db.close()
        return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    table = db.get(table=_t[t])
    try:
        objId = int(objId)
    except ValueError:
        pass

    if t == "user":
        target = await sensitive_table.find_one({"id": objId})
        if not target:
            db.close()
            return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
        if objId == trigger_uid or not UserRole.can_act_on(
            user.get("role", 0), target.get("role", 0)
        ):
            db.close()
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)

    new_status = 9 if action == "disable" else 0
    result = await table.update_one(
        {"id": objId},
        {"$set": {"status": new_status}},
    )
    if result.matched_count == 0:
        db.close()
        return Errors.DataNotExist(timestamp() - t1, lang=request.state.lang)
    if t == "user":
        if action == "disable":
            await SessionProcessor.EndAllByUser(objId)
            from helpers.processors.push import PushProcessor

            await PushProcessor.RemoveAllForUser(objId)
        from helpers.processors.account import invalidate as invalidate_account

        await invalidate_account(objId)
        await _audit(
            db,
            trigger_uid,
            user.get("role", 0),
            objId,
            0,
            110,
            status=new_status,
            reason=f"user {action}d",
        )
    db.close()
    return Base.Answer(
        {},
        spent_time=timestamp() - t1,
    )


# discover (TODO)

DISCOVER_BANNERS = "DiscoverBanners"


async def _is_staff(request: Request, db) -> bool:
    uid = request.state.session.get("uid")
    user = await db.get(table="Users").find_one({"id": uid})
    return bool(user and UserRole.is_global_staff(user.get("role", 0)))


def _banner_out(b: dict) -> dict:
    return {
        "id": b["id"],
        "imageUrl": b.get("imageUrl", ""),
        "landingUrl": b.get("landingUrl", ""),
        "deepLink": b.get("deepLink", ""),
        "segment": b.get("segment") or "all",
        "enabled": b.get("enabled", True),
        "order": b.get("order", 0),
    }


def _community_out(c: dict) -> dict:
    return {
        "ndcId": c.get("id"),
        "name": c.get("name"),
        "aminoId": c.get("aminoId"),
        "icon": c.get("icon"),
        "isSelected": bool(c.get("isSelected", False)),
        "primaryLanguage": c.get("lang", "en"),
        "lang": c.get("lang", "en"),
    }


@altteam.get("/g/s/altteam/discover/banners")
async def discover_banners_list(request: Request, segment: str | None = None):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table=DISCOVER_BANNERS)
        if segment is not None and segment not in ["all", *Config.LANG_SEGMENTS]:
            return Errors.InvalidRequest()
        query = (
            {}
            if segment is None
            else {"segment": {"$in": ["all", None]}}
            if segment == "all"
            else {"segment": segment}
        )
        items = await table.find(query).sort([("order", 1), ("id", 1)]).to_list(None)
        return Base.Answer(
            {"bannerList": [_banner_out(b) for b in items]},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@altteam.post("/g/s/altteam/discover/banners/create")
async def discover_banner_create(request: Request):
    t1 = timestamp()
    body = request.state.json_body
    image_url = str(body.get("imageUrl", "")).strip()
    landing_url = str(body.get("landingUrl", "")).strip()
    deep_link = str(body.get("deepLink", "")).strip()
    segment = str(body.get("segment", "all")).strip()
    if segment not in ["all", *Config.LANG_SEGMENTS]:
        return Errors.InvalidRequest()
    if not image_url.startswith(("http://", "https://")):
        return Errors.InvalidRequest()

    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table=DISCOVER_BANNERS)
        scope = (
            {"segment": {"$in": ["all", None]}}
            if segment == "all"
            else {"segment": segment}
        )
        last = await table.find_one(scope, sort=[("order", -1)])
        doc = {
            "id": str(uuid.uuid4()),
            "imageUrl": image_url,
            "landingUrl": landing_url,
            "segment": segment,
            "deepLink": deep_link,
            "enabled": True,
            "order": (last.get("order", 0) + 1) if last else 0,
        }
        await table.insert_one(doc)
        return Base.Answer({"banner": _banner_out(doc)}, spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/discover/banners/reorder")
async def discover_banners_reorder(request: Request):
    t1 = timestamp()
    body = request.state.json_body
    ids = body.get("ids")
    segment = body.get("segment")
    if (
        not isinstance(ids, list)
        or len(ids) > 1000
        or any(not isinstance(x, str) for x in ids)
        or len(set(ids)) != len(ids)
    ):
        return Errors.InvalidRequest()
    if segment is not None and segment not in ["all", *Config.LANG_SEGMENTS]:
        return Errors.InvalidRequest()

    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table=DISCOVER_BANNERS)
        scope = (
            {}
            if segment is None
            else {"segment": {"$in": ["all", None]}}
            if segment == "all"
            else {"segment": segment}
        )
        if await table.count_documents(scope | {"id": {"$in": ids}}) != len(ids):
            return Errors.InvalidRequest()
        if segment is not None and await table.count_documents(scope) != len(ids):
            return Errors.InvalidRequest()
        for i, banner_id in enumerate(ids):
            await table.update_one(scope | {"id": banner_id}, {"$set": {"order": i}})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/discover/banners/{banner_id}/edit")
async def discover_banner_edit(request: Request, banner_id: str):
    t1 = timestamp()
    body = request.state.json_body
    updates = {}
    if "imageUrl" in body:
        url = str(body["imageUrl"]).strip()
        if not url.startswith(("http://", "https://")):
            return Errors.InvalidRequest()
        updates["imageUrl"] = url
    if "landingUrl" in body:
        updates["landingUrl"] = str(body["landingUrl"]).strip()
    if "enabled" in body:
        updates["enabled"] = bool(body["enabled"])
    if "deepLink" in body:
        updates["deepLink"] = str(body.get("deepLink", "")).strip()
    if "segment" in body:
        segment = str(body.get("segment", "all")).strip()
        if segment not in ["all", *Config.LANG_SEGMENTS]:
            return Errors.InvalidRequest()
        updates["segment"] = segment
    if not updates:
        return Errors.InvalidRequest()

    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table=DISCOVER_BANNERS)
        existing = await table.find_one({"id": banner_id})
        if not existing:
            return Errors.DataNotExist()
        if "segment" in updates and updates["segment"] != (
            existing.get("segment") or "all"
        ):
            scope = (
                {"segment": {"$in": ["all", None]}}
                if updates["segment"] == "all"
                else {"segment": updates["segment"]}
            )
            last = await table.find_one(scope, sort=[("order", -1)])
            updates["order"] = (last.get("order", 0) + 1) if last else 0
        res = await table.update_one({"id": banner_id}, {"$set": updates})
        if res.matched_count == 0:
            return Errors.DataNotExist()
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/discover/banners/{banner_id}/delete")
async def discover_banner_delete(request: Request, banner_id: str):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await db.get(table=DISCOVER_BANNERS).delete_one({"id": banner_id})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.get("/g/s/altteam/discover/picks")
async def discover_picks_list(request: Request, segment: str | None = None):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table="Communities")
        if segment is not None and segment not in Config.LANG_SEGMENTS:
            return Errors.InvalidRequest()
        query = {"isSelected": True}
        if segment is not None:
            query["lang"] = segment
        items = [c async for c in table.find(query).sort([("pickOrder", 1), ("id", 1)])]
        return Base.Answer(
            {"communityList": [_community_out(c) for c in items]},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@altteam.get("/g/s/altteam/discover/communities/search")
async def discover_communities_search(
    request: Request,
    query: str = "",
    start: int = 0,
    size: int = 20,
    segment: str | None = None,
):
    t1 = timestamp()
    q = query.strip()
    if not q:
        return Errors.InvalidRequest()
    size = max(1, min(size, 50))
    rx = {"$regex": re.escape(q), "$options": "i"}

    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table="Communities")
        flt = {"$or": [{"name": rx}, {"aminoId": rx}]}
        if q.isdigit():
            flt["$or"].append({"id": int(q)})
        if segment is not None:
            if segment not in Config.LANG_SEGMENTS:
                return Errors.InvalidRequest()
            from helpers.community_ranking import public_filter

            flt.update(public_filter(segment))
        else:
            flt["hidden"] = {"$ne": True}
        items = [
            c
            async for c in table.find(flt).sort("id", 1).skip(max(0, start)).limit(size)
        ]
        return Base.Answer(
            {"communityList": [_community_out(c) for c in items]},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@altteam.post("/g/s/altteam/discover/picks/reorder")
async def discover_picks_reorder(request: Request):
    t1 = timestamp()
    body = request.state.json_body
    picks = body.get("picks")
    segment = body.get("segment")
    if segment is not None and segment not in Config.LANG_SEGMENTS:
        return Errors.InvalidRequest()
    if not isinstance(picks, list) or len(picks) > 1000:
        return Errors.InvalidRequest()
    try:
        ids = [int(x) for x in picks]
    except (TypeError, ValueError):
        return Errors.InvalidRequest()

    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table="Communities")
        if len(set(ids)) != len(ids):
            return Errors.InvalidRequest()
        query = {"isSelected": True, "id": {"$in": ids}}
        if segment is not None:
            query["lang"] = segment
        if await table.count_documents(query) != len(ids):
            return Errors.InvalidRequest()
        for i, ndc_id in enumerate(ids):
            target = {"id": ndc_id, "isSelected": True}
            if segment is not None:
                target["lang"] = segment
            await table.update_one(target, {"$set": {"pickOrder": i}})
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


@altteam.post("/g/s/altteam/discover/picks/{ndc_id}/set")
async def discover_pick_set(request: Request, ndc_id: int):
    t1 = timestamp()
    body = request.state.json_body
    selected = bool(body.get("selected", True))
    segment = body.get("segment")
    if segment is not None and segment not in Config.LANG_SEGMENTS:
        return Errors.InvalidRequest()

    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get(table="Communities")
        target = {"id": ndc_id}
        if segment is not None:
            target["lang"] = segment
        community = await table.find_one(target)
        if not community:
            return Errors.DataNotExist()
        if selected:
            if segment is not None:
                from helpers.community_ranking import public_filter

                if not await table.find_one(public_filter(segment) | {"id": ndc_id}):
                    return Errors.InvalidRequest()
            if community.get("isSelected") is True:
                return Base.Answer(spent_time=timestamp() - t1)
            query = {
                "isSelected": True,
                "pickOrder": {"$exists": True},
                "lang": community.get("lang", "en"),
            }
            last = await table.find_one(
                query,
                sort=[("pickOrder", -1)],
            )
            order = (last.get("pickOrder", 0) + 1) if last else 0
            await table.update_one(
                target, {"$set": {"isSelected": True, "pickOrder": order}}
            )
        else:
            await table.update_one(
                target,
                {"$set": {"isSelected": False}, "$unset": {"pickOrder": ""}},
            )
        return Base.Answer(spent_time=timestamp() - t1)
    finally:
        db.close()


# Staff-only growth analytics. Counts are retained global account records, not community profiles.
def _growth_day(value):
    return value.strftime("%Y-%m-%dT00:00:00Z")


def _growth_milestones(daily, total):
    targets = [100, 250, 500, 1000, 2500, 5000]
    targets += list(range(10000, max(10000, ((total // 10000) + 1) * 10000) + 1, 10000))
    targets = sorted(set(targets))
    results = []
    running = 0
    pos = 0
    for day, count in sorted(daily.items()):
        running += count
        while pos < len(targets) and running >= targets[pos]:
            results.append({"target": targets[pos], "reachedDate": day})
            pos += 1
    return results[-8:], next((n for n in targets if n > total), targets[-1] + 10000)


@altteam.get("/g/s/altteam/growth/overview")
async def growth_overview(request: Request):
    from collections import Counter
    from datetime import timedelta

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        now = datetime.now(UTC)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        table = db.get(table="Users")
        # Aggregate only dates, language and status; no private account information is read.
        rows = await table.aggregate(
            [
                {
                    "$project": {
                        "date": {
                            "$dateToString": {
                                "format": "%Y-%m-%d",
                                "date": {
                                    "$convert": {
                                        "input": "$createdTime",
                                        "to": "date",
                                        "onError": None,
                                        "onNull": None,
                                    }
                                },
                                "timezone": "UTC",
                            }
                        },
                        "lang": {"$ifNull": ["$lang", "unknown"]},
                        "status": {"$ifNull": ["$status", 0]},
                    }
                },
                {
                    "$group": {
                        "_id": {"date": "$date", "lang": "$lang", "status": "$status"},
                        "count": {"$sum": 1},
                    }
                },
            ]
        ).to_list(None)
        daily, languages, recent_languages = Counter(), Counter(), Counter()
        total = disabled = 0
        cutoff30 = (today - timedelta(days=29)).date().isoformat()
        today_key = today.date().isoformat()
        for row in rows:
            key, count = row["_id"], row["count"]
            total += count
            if key["status"] in (5, 9, 10):
                disabled += count
            lang = key["lang"] if isinstance(key["lang"], str) else "unknown"
            languages[lang] += count
            day = key.get("date")
            if day and day <= today_key:
                daily[day] += count
                if day >= cutoff30:
                    recent_languages[lang] += count

        def days(n, offset=0):
            return [
                (today - timedelta(days=i + offset)).date().isoformat()
                for i in range(n)
            ]

        def count_days(n, offset=0):
            return sum(daily[d] for d in days(n, offset))

        history = [{"date": d, "count": daily[d]} for d in reversed(days(30))]
        best = max(daily, key=lambda d: (daily[d], d)) if daily else None
        month = Counter()
        for day, count in daily.items():
            month[day[:7]] += count
        best_month = max(month, key=lambda d: (month[d], d)) if month else None
        streak = 0
        for d in days(len(daily) + 1, 0 if daily[today_key] else 1):
            if not daily[d]:
                break
            streak += 1
        milestones, next_target = _growth_milestones(daily, total)
        # Rolling 24 hours differs from UTC calendar today.
        rolling = await table.count_documents(
            {
                "createdTime": {
                    "$gte": (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "$lte": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            }
        )
        return Base.Answer(
            {
                "growth": {
                    "asOf": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "timezone": "UTC",
                    "total": total,
                    "enabled": total - disabled,
                    "disabled": disabled,
                    "today": daily[today_key],
                    "yesterday": count_days(1, 1),
                    "last24h": rolling,
                    "last7d": count_days(7),
                    "previous7d": count_days(7, 7),
                    "last30d": count_days(30),
                    "previous30d": count_days(30, 30),
                    "average7d": round(count_days(7) / 7, 1),
                    "streak": streak,
                    "bestDay": {"date": best, "count": daily[best]} if best else None,
                    "bestMonth": {"date": best_month, "count": month[best_month]}
                    if best_month
                    else None,
                    "firstDate": min(daily) if daily else None,
                    "history": history,
                    "milestones": milestones,
                    "nextMilestone": next_target,
                    "languages": [
                        {
                            "language": lang,
                            "total": count,
                            "recent": recent_languages[lang],
                        }
                        for lang, count in languages.most_common()
                    ],
                    "datedAccounts": sum(daily.values()),
                }
            },
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@altteam.get("/g/s/altteam/growth/users")
async def growth_users(
    request: Request,
    days: int = 7,
    language: str | None = None,
    size: int = 30,
    beforeTime: str | None = None,
    beforeUid: str | None = None,
):
    from datetime import timedelta

    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    if days not in (0, 1, 7, 30) or not 1 <= size <= 100:
        return Errors.InvalidRequest()
    if language is not None and (
        not isinstance(language, str)
        or not re.fullmatch(r"[a-zA-Z0-9-]{1,20}", language)
    ):
        return Errors.InvalidRequest()
    if bool(beforeTime) != bool(beforeUid):
        return Errors.InvalidRequest()
    if beforeTime and (
        not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", beforeTime)
        or not re.fullmatch(r"[0-9a-fA-F-]{36}", beforeUid)
    ):
        return Errors.InvalidRequest()
    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        now = datetime.now(UTC)
        query = {
            "createdTime": {
                "$type": "string",
                "$lte": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        }
        if days:
            query["createdTime"]["$gte"] = _growth_day(now - timedelta(days=days - 1))
        if language == "unknown":
            query["lang"] = {"$in": [None, "unknown"]}
        elif language:
            query["lang"] = language
        table = db.get(table="Users")
        total = await table.count_documents(query)
        page_query = dict(query)
        if beforeTime:
            page_query["$or"] = [
                {"createdTime": {"$lt": beforeTime}},
                {"createdTime": beforeTime, "id": {"$lt": beforeUid}},
            ]
        rows = (
            await table.find(
                page_query,
                {
                    "_id": 0,
                    "id": 1,
                    "createdTime": 1,
                    "lang": 1,
                    "aminoId": 1,
                    "status": 1,
                    "nickname": 1,
                    "icon": 1,
                },
            )
            .sort([("createdTime", -1), ("id", -1)])
            .limit(size + 1)
            .to_list(size + 1)
        )
        has_more = len(rows) > size
        rows = rows[:size]
        ids = [r["id"] for r in rows]
        profiles = {
            r["id"]: r
            async for r in db.get("x0", "Users").find(
                {"id": {"$in": ids}},
                {"_id": 0, "id": 1, "nickname": 1, "icon": 1, "aminoId": 1},
            )
        }
        users = []
        for r in rows:
            p = profiles.get(r["id"], {})
            users.append(
                {
                    "uid": r["id"],
                    "nickname": p.get("nickname") or r.get("nickname"),
                    "icon": p.get("icon") or r.get("icon"),
                    "aminoId": r.get("aminoId") or p.get("aminoId"),
                    "createdTime": r["createdTime"],
                    "language": r.get("lang") or "unknown",
                    "status": r.get("status", 0),
                }
            )
        cursor = (
            {"beforeTime": rows[-1]["createdTime"], "beforeUid": rows[-1]["id"]}
            if has_more
            else None
        )
        return Base.Answer(
            {"usersCount": total, "userList": users, "nextCursor": cursor},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@altteam.post("/g/s/altteam/announcement/{blog_id}/segment")
async def set_announcement_segment(request: Request, blog_id: str):
    t1 = timestamp()
    if not request.state.session.get("validsession"):
        return Errors.InvalidSession()
    from helpers.community_discovery import normalize_segment

    body = request.state.json_body
    value = body.get("segment")
    segment = "all" if value == "all" else normalize_segment(value)
    if not segment:
        return Errors.InvalidRequest()
    db = await Database().init()
    try:
        if not await _is_staff(request, db):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        table = db.get("x0", "Blogs")
        result = await table.update_one(
            {"id": blog_id, "blogType": 0, "status": {"$in": [0, None]}},
            {"$set": {"announcementSegment": segment}},
        )
        if not result.matched_count:
            return Errors.DataNotExist()
        return Base.Answer(
            {"announcementSegment": segment}, spent_time=timestamp() - t1
        )
    finally:
        db.close()
