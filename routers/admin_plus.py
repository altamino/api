"""Staff-only admin grants; no writes to Google billing records or balances."""

from uuid import UUID

from fastapi import Request

from helpers import admin_plus as plus
from helpers.database.mongo import Database
from objects import Base, Errors
from routers.altteam import COIN_ROLES, _staff
from routers.altteam import _audit_event as _audit
from routers.altteam import altteam as gap_altteam

PATH = "/g/s/altteam/user-profile/{userId}/amino-plus"


async def notify(db, uid, action):
    from uuid import uuid4

    from httpx import AsyncClient

    from helpers.processors.push import ACCOUNT, PushProcessor
    from objects.push import Push

    if ACCOUNT is None:
        return
    user = await db.get(table="Users").find_one(
        {"id": uid, "pushSettings.pushEnabled": {"$ne": False}}, {"id": 1}
    )
    if not user:
        return
    auth = await PushProcessor.Token()
    if not auth:
        return
    async with AsyncClient(timeout=8) as client:
        async for d in (
            db.get(table="Devices")
            .find(
                {"uid": uid, "systemPushEnabled": True}, {"deviceToken": 1, "locale": 1}
            )
            .limit(20)
        ):
            token = d.get("deviceToken")
            if not token:
                continue
            lang = str(d.get("locale") or "en")[:2]
            messages = {
                "pt": "Seu beneficio Amino+ foi atualizado pela equipe.",
                "es": "Tu beneficio Amino+ fue actualizado por el equipo.",
                "en": "Your Amino+ benefit was updated by the team.",
                "fr": "Votre avantage Amino+ a été mis à jour par l'équipe.",
            }
            payload = Push.Payload(
                0,
                str(uuid4()),
                "AltAmino",
                messages.get(lang, messages["en"]),
                ndcId=0,
                picType=2,
            )
            await PushProcessor.Send(client, auth, token, payload)


async def answer(db, user, start=0, size=30):
    out = plus.view(user)
    rows = (
        await db.get(table="AltTeamAudit")
        .find(
            {"targetUid": user["id"], "action": "amino_plus_grant"},
            {"_id": 0, "details": 1, "actorUid": 1, "createdTime": 1},
        )
        .sort("seq", -1)
        .skip(start)
        .limit(size)
        .to_list(size)
    )
    # Atomic recent records also survive failure between the update and the secondary audit write.
    if start == 0:
        merged = {h["requestId"]: h for h in user.get("adminPlusHistory", [])}
        for r in rows:
            h = r.get("details", {}).get("change")
            if h and h.get("requestId"):
                merged[h["requestId"]] = h
        out["history"] = sorted(
            merged.values(), key=lambda h: h.get("at", ""), reverse=True
        )[:size]
    else:
        out["history"] = [
            r["details"]["change"] for r in rows if r.get("details", {}).get("change")
        ]
    return Base.Answer(out)


@gap_altteam.get(PATH)
async def get_admin_plus(request: Request, userId: str, start: int = 0, size: int = 30):
    db = await Database().init()
    try:
        _, err = await _staff(request, db, COIN_ROLES)
        if err:
            return err
        user = await db.get(table="Users").find_one({"id": userId})
        if not user:
            return Errors.AccountNotExist()
        user = await plus.expire(db, user)
        return await answer(db, user, max(0, start), max(1, min(100, size)))
    finally:
        db.close()


@gap_altteam.post(PATH)
async def set_admin_plus(request: Request, userId: str):
    db = await Database().init()
    try:
        actor, err = await _staff(request, db, COIN_ROLES)
        if err:
            return err
        try:
            data = request.state.json_body
            action = data["action"]
            days = data.get("days", 0)
            reason = data["reason"].strip()
            rev = data["revision"]
            rid = data["requestId"]
            if (
                action not in ("grant", "extend", "lifetime", "revoke")
                or type(rev) != int
                or rev < 0
                or not 3 <= len(reason) <= 200
                or str(UUID(rid)) != rid.lower()
            ):
                raise ValueError
            if action in ("grant", "extend") and (
                type(days) != int or not 1 <= days <= 36500
            ):
                raise ValueError
            if action in ("lifetime", "revoke"):
                days = 0
        except (ValueError, TypeError, KeyError, AttributeError):
            return Errors.InvalidRequest()
        user = await db.get(table="Users").find_one(
            {"id": userId, "status": {"$nin": [5, 9, 10, 11]}, "banned": {"$ne": True}}
        )
        if not user:
            return Errors.AccountNotExist()
        user, h = await plus.change(
            db, userId, user, actor, action, days, reason, rev, rid.lower()
        )
        if not user:
            return Errors.InvalidRequest()
        if h:
            try:
                await _audit(db, actor, "amino_plus_grant", target=userId, change=h)
            except Exception:
                plus.log.exception(
                    "secondary Amino+ audit failed; atomic recent record retained"
                )
            try:
                await notify(db, userId, action)
            except Exception:
                plus.log.warning("Amino+ push unavailable")
        return await answer(db, user)
    finally:
        db.close()
