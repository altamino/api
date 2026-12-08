"""Administrative Amino+ is independent of paid subscription state."""

from datetime import datetime, timezone, timedelta
import logging
from uuid import uuid4

log = logging.getLogger(__name__)
PAID_SOURCES = ("google", "google_expired", "coins", "coins_expired")


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(v):
    return v.isoformat(timespec="seconds") + "Z" if isinstance(v, datetime) else None


def dt(v):
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).replace(tzinfo=None) if v.tzinfo else v
    return None


def legacy(user):
    return (
        "adminPlus" not in user
        and bool(user.get("isPaidSubscriber"))
        and (user.get("aminoPlus") or {}).get("source") not in PAID_SOURCES
    )


def grant(user):
    return user.get("adminPlus") or (
        {"status": "active", "lifetime": True, "legacy": True} if legacy(user) else {}
    )


def admin_active(user, at=None):
    g = grant(user or {})
    expiry = dt(g.get("expiresAt"))
    return g.get("status") == "active" and (
        g.get("lifetime") is True or bool(expiry and expiry > (at or now()))
    )


def paid_active(user, at=None):
    p = (user or {}).get("aminoPlus") or {}
    expiry = dt(p.get("expiresAt"))
    return p.get("source") in ("google", "coins") and bool(
        expiry and expiry > (at or now())
    )


def active(user, at=None):
    return admin_active(user, at) or paid_active(user, at)


def admin_expr(at):
    return {
        "$and": [
            {"$eq": ["$adminPlus.status", "active"]},
            {
                "$or": [
                    {"$eq": ["$adminPlus.lifetime", True]},
                    {"$gt": ["$adminPlus.expiresAt", at]},
                ]
            },
        ]
    }


def paid_expr(at):
    return {
        "$and": [
            {"$in": [{"$ifNull": ["$aminoPlus.source", ""]}, ["google", "coins"]]},
            {"$gt": ["$aminoPlus.expiresAt", at]},
        ]
    }


def effective_expr(at):
    return {"$or": [admin_expr(at), paid_expr(at)]}


def literal(value):
    return {"$literal": value}


def migrate_expr():
    # Preserve older manual memberships before a paid purchase overwrites the old plan.
    return {
        "$cond": [
            {"$eq": [{"$type": "$adminPlus"}, "missing"]},
            {
                "$cond": [
                    {
                        "$and": [
                            {"$eq": ["$isPaidSubscriber", True]},
                            {
                                "$not": [
                                    {
                                        "$in": [
                                            {"$ifNull": ["$aminoPlus.source", ""]},
                                            list(PAID_SOURCES),
                                        ]
                                    }
                                ]
                            },
                        ]
                    },
                    {"status": "active", "lifetime": True, "legacy": True},
                    "$$REMOVE",
                ]
            },
            "$adminPlus",
        ]
    }


async def cleanup(db, uid):
    from helpers import plus_frames

    row = await db.get(table="Users").find_one({"id": uid}, {"isPaidSubscriber": 1})
    if row and not row.get("isPaidSubscriber"):
        try:
            await plus_frames.take_off(db, uid)
        except Exception:
            log.exception("Amino+ frame cleanup failed")


async def expire(db, user):
    g = user.get("adminPlus") or {}
    at = now()
    if (
        g.get("status") != "active"
        or g.get("lifetime")
        or not dt(g.get("expiresAt"))
        or g["expiresAt"] > at
    ):
        return user
    result = await db.get(table="Users").update_one(
        {
            "id": user["id"],
            "adminPlus.status": "active",
            "adminPlus.expiresAt": g["expiresAt"],
            "adminPlus.lifetime": {"$ne": True},
        },
        [
            {"$set": {"adminPlus.status": "expired", "adminPlus.endedAt": at}},
            {"$set": {"isPaidSubscriber": effective_expr(at)}},
        ],
    )
    if result.modified_count:
        await cleanup(db, user["id"])
    return await db.get(table="Users").find_one({"id": user["id"]}) or user


async def sweep(db):
    at = now()
    async for u in (
        db.get(table="Users")
        .find(
            {
                "adminPlus.status": "active",
                "adminPlus.lifetime": {"$ne": True},
                "adminPlus.expiresAt": {"$lte": at},
            }
        )
        .limit(500)
    ):
        await expire(db, u)


def view(user):
    g = grant(user)
    p = user.get("aminoPlus") or {}
    return {
        "active": active(user),
        "adminActive": admin_active(user),
        "paidActive": paid_active(user),
        "grant": {
            "status": g.get("status", "none"),
            "lifetime": bool(g.get("lifetime")),
            "legacy": bool(g.get("legacy")),
            "expiresAt": iso(g.get("expiresAt")),
            "reason": g.get("reason"),
            "actorUid": g.get("actorUid"),
            "updatedAt": iso(g.get("updatedAt")),
        },
        "paid": {
            "source": p.get("source"),
            "expiresAt": iso(p.get("expiresAt")),
            "autoRenew": bool(p.get("autoRenew")),
        },
        "revision": int(user.get("adminPlusRevision", 0)),
    }


async def change(db, uid, user, actor, action, days, reason, rev, request_id):
    at = now()
    g = grant(user)
    if any(h.get("requestId") == request_id for h in user.get("adminPlusHistory", [])):
        return user, None
    if int(user.get("adminPlusRevision", 0)) != rev:
        return None, None
    if action == "revoke":
        if not admin_active(user, at):
            return None, None
        new = {**g, "status": "revoked", "endedAt": at}
    elif action == "lifetime":
        new = {"status": "active", "lifetime": True, "expiresAt": None}
    else:
        if action == "extend" and admin_active(user, at) and g.get("lifetime"):
            return None, None
        base = (
            max(at, dt(g.get("expiresAt")) or at)
            if action == "extend" and admin_active(user, at)
            else at
        )
        new = {
            "status": "active",
            "lifetime": False,
            "expiresAt": base + timedelta(days=days),
        }
    new.update(actorUid=actor, reason=reason, updatedAt=at)
    h = {
        "requestId": request_id,
        "actorUid": actor,
        "action": action,
        "reason": reason,
        "at": iso(at),
        "days": days,
        "before": {
            "active": admin_active(user, at),
            "lifetime": bool(g.get("lifetime")),
            "expiresAt": iso(g.get("expiresAt")),
        },
        "after": {
            "status": new["status"],
            "lifetime": bool(new.get("lifetime")),
            "expiresAt": iso(new.get("expiresAt")),
        },
    }
    cond = {"id": uid, "status": {"$nin": [5, 9, 10, 11]}, "banned": {"$ne": True}}
    cond["$or"] = [{"adminPlusRevision": rev}] + (
        [{"adminPlusRevision": {"$exists": False}}] if rev == 0 else []
    )
    result = await db.get(table="Users").update_one(
        cond,
        [
            {
                "$set": {
                    "adminPlus": literal(new),
                    "adminPlusRevision": {
                        "$add": [{"$ifNull": ["$adminPlusRevision", 0]}, 1]
                    },
                    "adminPlusHistory": {
                        "$slice": [
                            {
                                "$concatArrays": [
                                    {"$ifNull": ["$adminPlusHistory", []]},
                                    literal([h]),
                                ]
                            },
                            -100,
                        ]
                    },
                }
            },
            {"$set": {"isPaidSubscriber": effective_expr(at)}},
        ],
    )
    if not result.modified_count:
        return None, None
    if action == "revoke":
        await cleanup(db, uid)
    return await db.get(table="Users").find_one({"id": uid}), h
