"""Recipient-approved agent transfer with recoverable ownership journal."""

import asyncio
import logging
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request
from pymongo.errors import DuplicateKeyError

from helpers.community_access import now_iso
from helpers.database.mongo import Database
from helpers.database.redis import get as redis
from helpers.routers.cachable import CachableRoute
from objects import Base, Communities, Errors
from objects.types import UserRole

router = APIRouter(route_class=CachableRoute)
log = logging.getLogger(__name__)
KIND = "acm-role-invitation-v1"
LEASE = 120
RELEASE = """if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0"""


def actor(r):
    return r.state.session.get("uid") if r.state.session.get("validsession") else None


async def lock(ndc):
    key = f"acm:agent:lock:{ndc}"
    token = str(uuid4())
    return (key, token) if await redis().set(key, token, nx=True, ex=LEASE) else None


async def unlock(pair):
    if pair:
        await redis().eval(RELEASE, 1, *pair)


async def active(db, ndc, uid):
    a = await db.get(table="Users").find_one({"id": uid}, {"status": 1, "role": 1})
    if (
        not a
        or a.get("status", 0) in (5, 9, 10, 11)
        or UserRole.is_global_staff(a.get("role", 0))
    ):
        return None
    return await db.get(f"x{ndc}", "Users").find_one(
        {"id": uid, "status": {"$nin": [5, 9, 10, 11]}, "banned": {"$ne": True}}
    )


async def finish_transfer(db, ndc):
    """Caller holds the per-community lock. Journal survives process failure."""
    coms = db.get(table="Communities")
    users = db.get(f"x{ndc}", "Users")
    notices = db.get(f"x{ndc}", "Notices")
    com = await coms.find_one({"id": ndc, "agentTransfer": {"$exists": True}})
    if not com:
        return None
    j = com["agentTransfer"]
    old, new, nid = j["old"], j["new"], j["noticeId"]
    guard = {"id": ndc, "agentTransfer.noticeId": nid}
    a, b = await active(db, ndc, old), await active(db, ndc, new)
    if (
        not b
        or new not in (com.get("memberList") or [])
        or b.get("role") not in (UserRole.Leader, UserRole.Agent)
    ):
        # Recover the old owner only if still eligible; never elevate a banned user.
        if not a or a.get("role") not in (UserRole.Leader, UserRole.Agent):
            log.error("Agent transfer requires staff review for community %s", ndc)
            return False
        if com.get("agent") == new:
            await users.update_one(
                {"id": new, "role": UserRole.Agent}, {"$set": {"role": UserRole.Leader}}
            )
            if not (
                await coms.update_one(guard | {"agent": new}, {"$set": {"agent": old}})
            ).matched_count:
                return False
        elif com.get("agent") != old:
            return False
        if not (
            await users.update_one(
                {
                    "id": old,
                    "role": {"$in": [UserRole.Leader, UserRole.Agent]},
                    "status": {"$nin": [5, 9, 10, 11]},
                    "banned": {"$ne": True},
                },
                {"$set": {"role": UserRole.Agent}},
            )
        ).matched_count:
            return False
        await notices.update_one(
            {"id": nid, "kind": KIND, "noticeType": 3},
            {"$set": {"status": 3, "modifiedTime": now_iso()}},
        )
        await coms.update_one(guard | {"agent": old}, {"$unset": {"agentTransfer": ""}})
        return False
    if com.get("agent") == old:
        if not a or a.get("role") not in (UserRole.Agent, UserRole.Leader):
            return False
        if not (
            await users.update_one(
                {"id": old, "role": {"$in": [UserRole.Agent, UserRole.Leader]}},
                {"$set": {"role": UserRole.Leader}},
            )
        ).matched_count:
            return False
        if not (
            await coms.update_one(
                guard | {"agent": old, "status": 0, "memberList": new},
                {"$set": {"agent": new}},
            )
        ).matched_count:
            return False
    elif com.get("agent") != new:
        return False
    # No second agent role can be installed before the old one is demoted.
    if not (
        await users.update_one(
            {
                "id": new,
                "role": {"$in": [UserRole.Leader, UserRole.Agent]},
                "status": {"$nin": [5, 9, 10, 11]},
                "banned": {"$ne": True},
            },
            {"$set": {"role": UserRole.Agent}},
        )
    ).matched_count:
        return False
    await notices.update_one(
        {"id": nid, "kind": KIND, "noticeType": 3},
        {"$set": {"status": 2, "modifiedTime": now_iso()}},
    )
    await coms.update_one(guard | {"agent": new}, {"$unset": {"agentTransfer": ""}})
    return True


@router.post("/x{ndcId}/s/user-profile/{targetUid}/transfer-agent")
async def invite(request: Request, ndcId: int, targetUid: str):
    t = timestamp()
    uid = actor(request)
    if not uid:
        return Errors.InvalidSession(lang=request.state.lang)
    if uid == targetUid:
        return Errors.InvalidRequest(lang=request.state.lang)
    db = await Database().init()
    lease = None
    try:
        lease = await lock(ndcId)
        if not lease:
            return Errors.InvalidRequest(lang=request.state.lang)
        from routers.communities import _kindred_source

        com = await _kindred_source(db, ndcId, uid, write=True)
        target = await active(db, ndcId, targetUid)
        if (
            not com
            or com.get("agent") != uid
            or com.get("agentTransfer")
            or not target
            or target.get("role") != UserRole.Leader
            or targetUid not in (com.get("memberList") or [])
        ):
            return Errors.NotEnoughRights(lang=request.state.lang)
        table = db.get(f"x{ndcId}", "Notices")
        key = {"_id": "acm-agent-transfer"}
        prev = await table.find_one(key)
        if prev and prev.get("status") == 1:
            if prev.get("operatorUid") == uid and prev.get("targetUid") == targetUid:
                return Base.Answer({"noticeId": prev["id"]}, spent_time=timestamp() - t)
            return Errors.InvalidRequest(lang=request.state.lang)
        now = now_iso()
        row = key | {
            "id": str(uuid4()),
            "kind": KIND,
            "noticeType": 3,
            "type": 3,
            "ndcId": ndcId,
            "targetUid": targetUid,
            "uid": targetUid,
            "operatorUid": uid,
            "triggerId": uid,
            "status": 1,
            "createdTime": now,
            "modifiedTime": now,
            "title": "Agent transfer",
            "content": "",
            "penaltyType": 0,
            "penaltyValue": 0,
            "previousRole": UserRole.Leader,
        }
        if prev:
            if not (
                await table.replace_one(
                    key | {"id": prev["id"], "status": prev["status"]}, row
                )
            ).matched_count:
                return Errors.InvalidRequest(lang=request.state.lang)
        else:
            try:
                await table.insert_one(row)
            except DuplicateKeyError:
                return Errors.InvalidRequest(lang=request.state.lang)
        return Base.Answer({"noticeId": row["id"]}, spent_time=timestamp() - t)
    finally:
        try:
            await unlock(lease)
        finally:
            db.close()


async def respond(db, request, ndc, row, action):
    uid = actor(request)
    nid = row["id"]
    t = timestamp()
    if row.get("targetUid") != uid:
        return Errors.NotEnoughRights(lang=request.state.lang)
    lease = await lock(ndc)
    if not lease:
        return Errors.InvalidRequest(lang=request.state.lang)
    try:
        coms = db.get(table="Communities")
        table = db.get(f"x{ndc}", "Notices")
        com = await coms.find_one({"id": ndc, "status": 0})
        if not com:
            return Errors.DataNotExist(lang=request.state.lang)
        current = await table.find_one(
            {"id": nid, "kind": KIND, "noticeType": 3, "targetUid": uid}
        )
        if not current:
            return Errors.DataNotExist(lang=request.state.lang)
        desired = 2 if action == "accept" else 3
        if current["status"] == desired:
            return Base.Answer(spent_time=timestamp() - t)
        if current["status"] != 1:
            return Errors.InvalidRequest(lang=request.state.lang)
        if com.get("agentTransfer"):
            if com["agentTransfer"]["noticeId"] != nid or action != "accept":
                return Errors.InvalidRequest(lang=request.state.lang)
            success = await finish_transfer(db, ndc)
            await Communities.invalidate_head_cache(ndc)
            return (
                Base.Answer(spent_time=timestamp() - t)
                if success
                else Errors.InvalidRequest(lang=request.state.lang)
            )
        if action == "decline":
            result = await table.update_one(
                {"id": nid, "status": 1},
                {"$set": {"status": 3, "modifiedTime": now_iso()}},
            )
            return (
                Base.Answer(spent_time=timestamp() - t)
                if result.matched_count
                else Errors.InvalidRequest(lang=request.state.lang)
            )
        old = current["operatorUid"]
        a, b = await active(db, ndc, old), await active(db, ndc, uid)
        if (
            com.get("agent") != old
            or not a
            or a.get("role") != UserRole.Agent
            or not b
            or b.get("role") != UserRole.Leader
            or uid not in (com.get("memberList") or [])
        ):
            return Errors.NotEnoughRights(lang=request.state.lang)
        # Persist recipient authorization before changing either role.
        journal = {"old": old, "new": uid, "noticeId": nid, "acceptedTime": now_iso()}
        result = await coms.update_one(
            {
                "id": ndc,
                "agent": old,
                "status": 0,
                "memberList": uid,
                "agentTransfer": {"$exists": False},
            },
            {"$set": {"agentTransfer": journal}},
        )
        if not result.matched_count:
            return Errors.InvalidRequest(lang=request.state.lang)
        success = await finish_transfer(db, ndc)
        await Communities.invalidate_head_cache(ndc)
        return (
            Base.Answer(spent_time=timestamp() - t)
            if success
            else Errors.InvalidRequest(lang=request.state.lang)
        )
    finally:
        await unlock(lease)


async def cancel(db, request, ndc, row):
    uid = actor(request)
    lease = await lock(ndc)
    if not lease:
        return Errors.InvalidRequest(lang=request.state.lang)
    try:
        com = await db.get(table="Communities").find_one(
            {"id": ndc, "status": 0, "agent": uid, "agentTransfer": {"$exists": False}}
        )
        a = await active(db, ndc, uid)
        if not com or not a or a.get("role") != UserRole.Agent:
            return Errors.NotEnoughRights(lang=request.state.lang)
        result = await db.get(f"x{ndc}", "Notices").update_one(
            {
                "id": row["id"],
                "kind": KIND,
                "noticeType": 3,
                "status": 1,
                "operatorUid": uid,
            },
            {"$set": {"status": 3, "cancelled": True, "modifiedTime": now_iso()}},
        )
        return (
            Base.Answer()
            if result.matched_count
            else Errors.InvalidRequest(lang=request.state.lang)
        )
    finally:
        await unlock(lease)


async def transfer_loop():
    while True:
        try:
            db = await Database().init()
            try:
                rows = (
                    await db.get(table="Communities")
                    .find({"agentTransfer": {"$exists": True}}, {"id": 1})
                    .limit(20)
                    .to_list(20)
                )
                for row in rows:
                    lease = await lock(row["id"])
                    if lease:
                        try:
                            await finish_transfer(db, row["id"])
                            await Communities.invalidate_head_cache(row["id"])
                        finally:
                            await unlock(lease)
            finally:
                db.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Agent transfer recovery loop failed")
        await asyncio.sleep(30)


MESSAGES = {
    "pt": "Apenas administradores do AltAmino podem excluir comunidades.",
    "en": "Only AltAmino administrators can delete communities.",
    "es": "Solo los administradores de AltAmino pueden eliminar comunidades.",
    "ru": "Только администраторы AltAmino могут удалять сообщества.",
    "ar": "يمكن لمسؤولي AltAmino فقط حذف المجتمعات.",
    "fr": "Seuls les administrateurs AltAmino peuvent supprimer des communautés.",
}


@router.post("/g/s-x{ndcId}/community/delete-request")
@router.post("/x{ndcId}/s/community/delete-request")
async def deletion_disabled(request: Request, ndcId: int):
    if not actor(request):
        return Errors.InvalidSession(lang=request.state.lang)
    lang = (request.state.lang or "en").split("-")[0].lower()
    return Base.Answer(
        api_status_code=106,
        html_status_code=403,
        api_message=MESSAGES.get(lang, MESSAGES["en"]),
    )
