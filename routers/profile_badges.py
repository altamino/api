"""Profile cosmetic selection and global-staff-only official award management."""

import re
from uuid import uuid4

from fastapi import APIRouter, Request

from helpers import profile_badges as badges
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from objects.types import UserRole

profile_badges = APIRouter(route_class=CachableRoute)


async def _staff(db, uid):
    actor = await db.get(table="Users").find_one({"id": uid}, {"role": 1, "status": 1})
    return bool(
        actor
        and actor.get("status", 0) not in (5, 9, 10)
        and UserRole.is_global_staff(actor.get("role", 0))
    )


@profile_badges.get("/g/s/profile-badge/me")
@profile_badges.get("/x{ndcId}/s/profile-badge/me")
@profile_badges.get("/g/s/profile-badge/catalog")
@profile_badges.get("/x{ndcId}/s/profile-badge/catalog")
@validauth_required
async def get_badges(request: Request, ndcId: int = 0):
    db = await Database().init()
    try:
        return Base.Answer(
            {
                "badgeState": await badges.state(
                    db, request.state.session["uid"], request.state.lang, ndcId
                )
            }
        )
    except LookupError:
        return Errors.UserNotJoined(lang=request.state.lang)
    finally:
        db.close()


@profile_badges.post("/g/s/profile-badge/select")
@profile_badges.post("/x{ndcId}/s/profile-badge/select")
@validauth_required
async def select(request: Request, ndcId: int = 0):
    db = await Database().init()
    try:
        data = request.state.json_body
        if not isinstance(data, dict):
            raise ValueError("body")
        uid = request.state.session["uid"]
        await badges.select_badge(db, uid, data, ndcId)
        return Base.Answer(
            {"badgeState": await badges.state(db, uid, request.state.lang, ndcId)}
        )
    except PermissionError:
        return Errors.NotEnoughRights(lang=request.state.lang)
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    except LookupError:
        return Errors.UserNotJoined(lang=request.state.lang)
    finally:
        db.close()


@profile_badges.post("/g/s/admin/profile-badge/catalog")
@validauth_required
async def save_catalog(request: Request):
    db = await Database().init()
    try:
        actor = request.state.session["uid"]
        if not await _staff(db, actor):
            return Errors.NotEnoughRights(lang=request.state.lang)
        data = request.state.json_body
        if not isinstance(data, dict):
            raise ValueError("body")
        badge_id = data.get("badgeId") or str(uuid4())
        labels = data.get("label")
        source = data.get("sourceKind")
        if (
            not isinstance(badge_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", badge_id)
            or source not in ("official", "event")
            or not isinstance(labels, dict)
            or not labels.get("en")
            or any(k not in ("pt", "es", "en", "fr") for k in labels)
            or any(
                not isinstance(v, str) or not 1 <= len(v.strip()) <= 80
                for v in labels.values()
            )
            or type(data.get("status", 0)) is not int
            or data.get("status", 0) not in (0, 1)
        ):
            raise ValueError("catalog")
        icon = data.get("icon")
        sticker_id = data.get("stickerId")
        if sticker_id:
            if not isinstance(sticker_id, str) or len(sticker_id) > 160:
                raise ValueError("sticker")
            collection = await db.get(table="StickerCollections").find_one(
                {"collectionType": 1, "status": 0, "stickerList.stickerId": sticker_id}
            )
            sticker = next(
                (
                    s
                    for s in (collection or {}).get("stickerList", [])
                    if s.get("stickerId") == sticker_id and s.get("status", 0) == 0
                ),
                None,
            )
            if not sticker:
                raise ValueError("official sticker")
            icon = (
                sticker.get("smallIconV2")
                or sticker.get("smallIcon")
                or sticker.get("iconV2")
                or sticker.get("icon")
            )
        if not badges.media_url(icon):
            raise ValueError("icon")
        event = data.get("eventId")
        if event is not None and (not isinstance(event, str) or len(event) > 120):
            raise ValueError("eventId")
        await badges.ensure_indexes(db)
        now = badges.now_utc()
        fields = {
            "label": {k: v.strip() for k, v in labels.items()},
            "icon": icon,
            "stickerId": sticker_id,
            "sourceKind": source,
            "eventId": event,
            "status": data.get("status", 0),
            "modifiedAt": now,
            "modifiedBy": actor,
        }
        await db.get(table="ProfileBadgeCatalog").update_one(
            {"badgeId": badge_id},
            {"$set": fields, "$setOnInsert": {"badgeId": badge_id, "createdAt": now}},
            upsert=True,
        )
        await db.get(table="ProfileBadgeAudit").insert_one(
            {
                "operation": "catalog",
                "badgeId": badge_id,
                "actorUid": actor,
                "createdAt": now,
            }
        )
        return Base.Answer({"badgeId": badge_id})
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()


@profile_badges.post("/g/s/admin/profile-badge/grant")
@profile_badges.post("/g/s/admin/profile-badge/revoke")
@validauth_required
async def grant(request: Request):
    db = await Database().init()
    try:
        actor = request.state.session["uid"]
        if not await _staff(db, actor):
            return Errors.NotEnoughRights(lang=request.state.lang)
        data = request.state.json_body
        if not isinstance(data, dict):
            raise ValueError("body")
        uid, badge_id, reason = data.get("uid"), data.get("badgeId"), data.get("reason")
        if any(
            not isinstance(v, str) or not 1 <= len(v.strip()) <= limit
            for v, limit in ((uid, 100), (badge_id, 100), (reason, 500))
        ):
            raise ValueError("grant")
        if not await db.get(table="Users").find_one({"id": uid}, {"_id": 1}):
            return Errors.AccountNotExist(lang=request.state.lang)
        if not await db.get(table="ProfileBadgeCatalog").find_one(
            {"badgeId": badge_id}, {"_id": 1}
        ):
            raise ValueError("badgeId")
        await badges.ensure_indexes(db)
        now = badges.now_utc()
        revoke = request.url.path.endswith("/revoke")
        query = {"uid": uid, "badgeId": badge_id}
        if revoke:
            result = await db.get(table="UserProfileBadgeGrants").update_one(
                dict(query, revokedAt=None),
                {
                    "$set": {
                        "revokedAt": now,
                        "revokedBy": actor,
                        "revokeReason": reason,
                    }
                },
            )
        else:
            # An already-active grant is unchanged; revoked awards may be granted again.
            existing = await db.get(table="UserProfileBadgeGrants").find_one(query)
            if existing and not existing.get("revokedAt"):
                return Base.Answer({"changed": False})
            result = await db.get(table="UserProfileBadgeGrants").update_one(
                query,
                {
                    "$set": {
                        "grantedAt": now,
                        "grantedBy": actor,
                        "reason": reason,
                        "revokedAt": None,
                    },
                    "$setOnInsert": query,
                },
                upsert=True,
            )
        changed = bool(
            result.modified_count or (getattr(result, "upserted_id", None) is not None)
        )
        if changed:
            await db.get(table="ProfileBadgeAudit").insert_one(
                {
                    "operation": "revoke" if revoke else "grant",
                    "uid": uid,
                    "badgeId": badge_id,
                    "actorUid": actor,
                    "reason": reason,
                    "createdAt": now,
                }
            )
        return Base.Answer({"changed": changed})
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()
