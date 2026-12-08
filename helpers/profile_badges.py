"""Global cosmetic profile badges. No role, verification or store entitlement changes.

Selections are retained when A+ expires; only their public projection is disabled.
No catalog item or award is implicitly created for existing users.
"""

from datetime import UTC, datetime
import re
import unicodedata
from urllib.parse import urlsplit


def now_utc():
    return datetime.now(UTC)


def as_utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(value):
    value = as_utc(value)
    return value.isoformat().replace("+00:00", "Z") if value else None


def plus_active(user, now=None):
    from helpers.admin_plus import active, dt

    return active(user or {}, dt(now))


def _badge_plus(user, now=None):
    """Custom badges: Amino+, unless the team opened the feature (plus_switch "profile_badge")."""
    from helpers import plus_switch

    return plus_active(user, now) if plus_switch.plus_only("profile_badge") else True


def media_url(value):
    if not isinstance(value, str) or len(value) > 1000:
        return False
    try:
        parts = urlsplit(value)
        return (
            parts.scheme == "https"
            and parts.hostname == "media.altamino.top"
            and parts.port in (None, 443)
            and not parts.username
            and not parts.password
            and bool(parts.path)
            and not parts.fragment
        )
    except ValueError:
        return False


def emoji_value(value):
    """Accept one emoji sequence, including ZWJ families/flags/keycaps.

    Deliberately accepts the emoji grammar rather than ordinary Unicode text. This
    avoids treating words, arbitrary controls or multiple adjacent emoji as a badge.
    """
    if not isinstance(value, str) or not 1 <= len(value) <= 32:
        return False
    if re.fullmatch(r"[0-9#*]\ufe0f?\u20e3", value):
        return True
    points = [ord(c) for c in value]
    if len(points) == 2 and all(0x1F1E6 <= c <= 0x1F1FF for c in points):
        return True
    # Emoji tag sequences: black flag followed by tag letters and cancel tag.
    if points[0] == 0x1F3F4 and len(points) >= 3 and points[-1] == 0xE007F:
        return all(0xE0020 <= c <= 0xE007E for c in points[1:-1])
    groups = value.split("\u200d")
    for group in groups:
        if not group:
            return False
        codes = [ord(c) for c in group]
        base = codes.pop(0)
        if not (
            0x1F000 <= base <= 0x1FAFF
            or 0x2600 <= base <= 0x27BF
            or base
            in (
                0x00A9,
                0x00AE,
                0x203C,
                0x2049,
                0x2122,
                0x2139,
                0x2194,
                0x2195,
                0x2196,
                0x2197,
                0x2198,
                0x2199,
                0x21A9,
                0x21AA,
                0x231A,
                0x231B,
                0x2328,
                0x23CF,
                0x23E9,
                0x23EA,
                0x23EB,
                0x23EC,
                0x23ED,
                0x23EE,
                0x23EF,
                0x23F0,
                0x23F1,
                0x23F2,
                0x23F3,
                0x23F8,
                0x23F9,
                0x23FA,
                0x24C2,
                0x25AA,
                0x25AB,
                0x25B6,
                0x25C0,
                0x25FB,
                0x25FC,
                0x25FD,
                0x25FE,
                0x2934,
                0x2935,
                0x2B05,
                0x2B06,
                0x2B07,
                0x2B1B,
                0x2B1C,
                0x2B50,
                0x2B55,
                0x3030,
                0x303D,
                0x3297,
                0x3299,
            )
        ):
            return False
        if 0x1F1E6 <= base <= 0x1F1FF or 0x1F3FB <= base <= 0x1F3FF:
            return False
        if codes and codes[0] == 0xFE0F:
            codes.pop(0)
        if codes and 0x1F3FB <= codes[0] <= 0x1F3FF:
            codes.pop(0)
        if codes or unicodedata.category(chr(base)).startswith("C"):
            return False
    return True


def label(item, lang="en"):
    labels = item.get("label") or {}
    if isinstance(labels, str):
        return labels[:80]
    return labels.get((lang or "en")[:2]) or labels.get("en") or item.get("badgeId", "")


def public_award(item, lang="en"):
    return {
        "kind": "awarded",
        "badgeId": item["badgeId"],
        "icon": item["icon"],
        "label": label(item, lang),
        "sourceKind": item.get("sourceKind", "official"),
    }


def effective_badge(user, catalog, grants, lang="en", now=None):
    """Pure projection; validated snapshots are saved only by select_badge()."""
    if not user or user.get("status", 0) in (5, 9, 10):
        return None
    selected = user.get("profileBadgeSelection") or {}
    owned = {g["badgeId"] for g in grants if not g.get("revokedAt")}

    def awarded(badge_id):
        item = catalog.get(badge_id)
        if (
            badge_id in owned
            and item
            and item.get("status", 0) == 0
            and media_url(item.get("icon"))
        ):
            return public_award(item, lang)
        return None

    kind = selected.get("kind")
    if kind == "awarded":
        return awarded(selected.get("badgeId"))
    if kind == "none" or not kind:
        return None
    if kind in ("emoji", "sticker") and _badge_plus(user, now):
        result = {"kind": kind, "label": selected.get("label", "")}
        if kind == "emoji":
            if not emoji_value(selected.get("value")):
                return None
            result["value"] = selected["value"]
        else:
            if not media_url(selected.get("icon")):
                return None
            result.update(icon=selected["icon"], stickerId=selected.get("stickerId"))
        plan = user.get("aminoPlus") or {}
        if plan.get("source") == "coins":
            result["expiresAt"] = iso(plan.get("expiresAt"))
            result["fallbackBadge"] = awarded(user.get("lastAwardedProfileBadgeId"))
        return result
    return awarded(user.get("lastAwardedProfileBadgeId"))


async def ensure_indexes(db):
    await db.get(table="ProfileBadgeCatalog").create_index("badgeId", unique=True)
    await db.get(table="UserProfileBadgeGrants").create_index(
        [("uid", 1), ("badgeId", 1)], unique=True
    )


async def project_profiles(db, profiles, lang="en", ndc_id=0, *, projection=None):
    """Batch global reads for embedded authors; never trust xN.Users for entitlement."""
    uids = list({p.get("uid") for p in profiles if isinstance(p.get("uid"), str)})
    if not uids:
        return profiles
    if projection is None:
        users = {
            u["id"]: u
            async for u in db.get(table="Users").find(
                {"id": {"$in": uids}},
                {
                    "id": 1,
                    "status": 1,
                    "isPaidSubscriber": 1,
                    "aminoPlus": 1,
                    "adminPlus": 1,
                    "profileBadgeSelection": 1,
                    "lastAwardedProfileBadgeId": 1,
                },
            )
        }
    else:
        users = {
            uid: projection.global_users[uid]
            for uid in uids
            if uid in projection.global_users
        }
    if ndc_id:
        if projection is None:
            local = {
                u["id"]: u
                async for u in db.get(f"x{ndc_id}", "Users").find(
                    {"id": {"$in": uids}, "status": {"$nin": [5, 9, 10]}},
                    {
                        "id": 1,
                        "profileBadgeSelection": 1,
                        "lastAwardedProfileBadgeId": 1,
                    },
                )
            }
        else:
            local = projection.local(
                ndc_id, lambda row: row.get("status", 0) not in (5, 9, 10)
            )
        users = {
            uid: dict(
                user,
                **{
                    k: local[uid][k]
                    for k in ("profileBadgeSelection", "lastAwardedProfileBadgeId")
                    if k in local.get(uid, {})
                },
            )
            for uid, user in users.items()
        }
    users = await validate_selected_stickers(db, users)
    by_uid = {}
    badge_ids = set()
    async for grant in db.get(table="UserProfileBadgeGrants").find(
        {"uid": {"$in": uids}, "revokedAt": None}
    ):
        by_uid.setdefault(grant["uid"], []).append(grant)
        badge_ids.add(grant["badgeId"])
    catalog = {
        b["badgeId"]: b
        async for b in db.get(table="ProfileBadgeCatalog").find(
            {"badgeId": {"$in": list(badge_ids)}, "status": 0}
        )
    }
    return [
        dict(
            p,
            extensions=dict(
                p.get("extensions") or {},
                profileBadgeScope=ndc_id or 0,
                profileBadge=effective_badge(
                    users.get(p.get("uid")), catalog, by_uid.get(p.get("uid"), []), lang
                ),
            ),
        )
        for p in profiles
    ]


async def project_payload(db, payload, lang="en", ndc_id=None, *, projection=None):
    """Enrich a JSON payload in place, including nested message authors and profiles.

    Call before Base.Answer/WS serialization. Does not touch raw account records.
    """
    profiles = []

    def visit(node):
        if isinstance(node, dict):
            if isinstance(node.get("uid"), str) and "nickname" in node:
                profiles.append(node)
            for key, child in node.items():
                if key not in ("extensions", "badgeState"):
                    visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    shared_profiles = getattr(projection, "badge_nodes", None)
    if shared_profiles is None:
        visit(payload)
    else:
        profiles = shared_profiles
    if profiles:
        projected = await project_profiles(
            db, profiles, lang, ndc_id, projection=projection
        )
        for original, result in zip(profiles, projected):
            original["extensions"] = result["extensions"]
        from helpers.cosmetics import project_profiles as project_cosmetics

        await project_cosmetics(db, profiles, ndc_id, projection=projection)
    return payload


def ownership_active(owned):
    info = (owned or {}).get("ownershipInfo") or {}
    expiry = as_utc(info.get("expiredTime"))
    return bool(
        owned
        and info.get("ownershipStatus", 1) == 1
        and not (info.get("expiredTime") and not expiry)
        and (not expiry or expiry > now_utc())
    )


def sticker_snapshot(collection, sticker_id):
    sticker = next(
        (
            s
            for s in collection.get("stickerList") or []
            if s.get("stickerId") == sticker_id and s.get("status", 0) == 0
        ),
        None,
    )
    if not sticker:
        return None
    icon = (
        sticker.get("smallIconV2")
        or sticker.get("smallIcon")
        or sticker.get("iconV2")
        or sticker.get("icon")
    )
    if not media_url(icon):
        return None
    return {
        "kind": "sticker",
        "stickerId": sticker_id,
        "icon": icon,
        "label": str(sticker.get("name") or "Sticker")[:80],
    }


async def validate_selected_stickers(db, users):
    """Revalidate saved cosmetics against current pack/ownership state, in two batched reads.

    Never modify the saved selection; unavailable/deleted/revoked packs fall back
    at projection time and may become usable again if access is restored.
    """
    selected = {
        uid: (u.get("profileBadgeSelection") or {}).get("stickerId")
        for uid, u in users.items()
        if (u.get("profileBadgeSelection") or {}).get("kind") == "sticker"
        and _badge_plus(u)
    }
    if not selected:
        return users
    ids = [sid for sid in set(selected.values()) if isinstance(sid, str)]
    collections = [
        c
        async for c in db.get(table="StickerCollections").find(
            {"status": 0, "stickerList.stickerId": {"$in": ids}}
        )
    ]
    collection_ids = [c["collectionId"] for c in collections if c.get("collectionId")]
    ownership = {
        (o["uid"], o["objectId"]): o
        async for o in db.get(table="UserStoreItems").find(
            {
                "uid": {"$in": list(selected)},
                "objectType": 114,
                "objectId": {"$in": collection_ids},
            }
        )
    }
    result = dict(users)
    for uid, sid in selected.items():
        snapshot = None
        for coll in collections:
            if coll.get("creatorId") == uid or ownership_active(
                ownership.get((uid, coll.get("collectionId")))
            ):
                snapshot = sticker_snapshot(coll, sid)
                if snapshot:
                    break
        result[uid] = dict(
            users[uid], profileBadgeSelection=snapshot or {"kind": "unavailable"}
        )
    return result


async def owned_sticker(db, uid, sticker_id):
    """A global cosmetic requires owned packs; community sharing alone is insufficient."""
    if not isinstance(sticker_id, str) or not 1 <= len(sticker_id) <= 160:
        return None
    collection = await db.get(table="StickerCollections").find_one(
        {"stickerList.stickerId": sticker_id, "status": 0}
    )
    if not collection:
        return None
    if collection.get("creatorId") != uid:
        owned = await db.get(table="UserStoreItems").find_one(
            {"uid": uid, "objectType": 114, "objectId": collection["collectionId"]}
        )
        if not ownership_active(owned):
            return None
    return sticker_snapshot(collection, sticker_id)


async def state(db, uid, lang="en", ndc_id=0):
    user = await db.get(table="Users").find_one({"id": uid}) or {}
    if ndc_id:
        from helpers.cosmetics import is_member

        if not await is_member(db, ndc_id, uid):
            raise LookupError("member")
        local = await db.get(f"x{ndc_id}", "Users").find_one({"id": uid}) or {}
        user = dict(
            user,
            **{
                k: local[k]
                for k in ("profileBadgeSelection", "lastAwardedProfileBadgeId")
                if k in local
            },
        )
    effective_user = (await validate_selected_stickers(db, {uid: user}))[uid]
    grants = [
        g
        async for g in db.get(table="UserProfileBadgeGrants").find(
            {"uid": uid, "revokedAt": None}
        )
    ]
    owned_ids = {g["badgeId"] for g in grants}
    catalog = {
        b["badgeId"]: b
        async for b in db.get(table="ProfileBadgeCatalog").find({"status": 0})
    }
    granted = [
        public_award(b, lang)
        for bid, b in catalog.items()
        if bid in owned_ids and media_url(b.get("icon"))
    ]
    stickers = []
    if _badge_plus(user):
        ownership = [
            o
            async for o in db.get(table="UserStoreItems").find(
                {"uid": uid, "objectType": 114}
            )
        ]
        ids = {
            o["objectId"]
            for o in ownership
            if o.get("objectId")
            and (o.get("ownershipInfo") or {}).get("ownershipStatus", 1) == 1
            and (
                not (o.get("ownershipInfo") or {}).get("expiredTime")
                or (
                    as_utc((o.get("ownershipInfo") or {}).get("expiredTime"))
                    is not None
                    and as_utc((o.get("ownershipInfo") or {}).get("expiredTime"))
                    > now_utc()
                )
            )
        }
        async for coll in db.get(table="StickerCollections").find(
            {
                "status": 0,
                "$or": [{"creatorId": uid}, {"collectionId": {"$in": list(ids)}}],
            }
        ):
            for sticker in coll.get("stickerList") or []:
                icon = (
                    sticker.get("smallIconV2")
                    or sticker.get("smallIcon")
                    or sticker.get("iconV2")
                    or sticker.get("icon")
                )
                if sticker.get("status", 0) == 0 and media_url(icon):
                    stickers.append(
                        {
                            "kind": "sticker",
                            "stickerId": sticker.get("stickerId"),
                            "icon": icon,
                            "label": str(sticker.get("name") or "Sticker")[:80],
                        }
                    )
                if len(stickers) >= 300:
                    break
            if len(stickers) >= 300:
                break
    return {
        "ndcId": ndc_id,
        "selection": (local.get("profileBadgeSelection") or {"kind": "inherit"})
        if ndc_id
        else (user.get("profileBadgeSelection") or {"kind": "none"}),
        "effectiveBadge": effective_badge(effective_user, catalog, grants, lang),
        "canUseCustom": _badge_plus(user),
        "grantedBadges": granted,
        "stickers": stickers,
        "catalog": [
            dict(public_award(b, lang), owned=bid in owned_ids)
            for bid, b in catalog.items()
            if media_url(b.get("icon"))
        ],
    }


async def select_badge(db, uid, data, ndc_id=0):
    if not isinstance(data, dict):
        raise ValueError("body")
    data = dict(data)
    apply_all = data.pop("applyToAll", False)
    if type(apply_all) is not bool or (apply_all and ndc_id):
        raise ValueError("scope")
    user = await db.get(table="Users").find_one({"id": uid})
    if not user or user.get("status", 0) in (5, 9, 10):
        raise PermissionError("account")
    if ndc_id:
        from helpers.cosmetics import is_member

        if not await is_member(db, ndc_id, uid):
            raise LookupError("member")
        if data.get("kind") == "inherit":
            await db.get(f"x{ndc_id}", "Users").update_one(
                {"id": uid},
                {
                    "$unset": {
                        "profileBadgeSelection": "",
                        "lastAwardedProfileBadgeId": "",
                    }
                },
            )
            return
    user = await db.get(table="Users").find_one({"id": uid})
    if not user or user.get("status", 0) in (5, 9, 10):
        raise PermissionError("account")
    kind = data.get("kind")
    selected = {"kind": kind}
    changes = {}
    if kind == "awarded":
        badge_id = data.get("badgeId")
        if not isinstance(badge_id, str) or not 1 <= len(badge_id) <= 100:
            raise ValueError("badgeId")
        grant = await db.get(table="UserProfileBadgeGrants").find_one(
            {"uid": uid, "badgeId": badge_id, "revokedAt": None}
        )
        badge = await db.get(table="ProfileBadgeCatalog").find_one(
            {"badgeId": badge_id, "status": 0}
        )
        if not grant or not badge or not media_url(badge.get("icon")):
            raise PermissionError("badge not granted")
        selected["badgeId"] = badge_id
        changes["lastAwardedProfileBadgeId"] = badge_id
    elif kind in ("emoji", "sticker"):
        if not _badge_plus(user):
            raise PermissionError("A+ required")
        if kind == "emoji":
            value = data.get("value")
            if not emoji_value(value):
                raise ValueError("emoji")
            selected.update(value=value, label=value)
        else:
            selected = await owned_sticker(db, uid, data.get("stickerId"))
            if not selected:
                raise PermissionError("sticker not owned")
    elif kind != "none":
        raise ValueError("kind")
    changes.update(profileBadgeSelection=selected, profileBadgeModifiedAt=now_utc())
    table = db.get(f"x{ndc_id}", "Users") if ndc_id else db.get(table="Users")
    await table.update_one({"id": uid}, {"$set": changes})
    if apply_all:
        for cid in sorted(
            {c for c in user.get("communityList", []) if type(c) is int and c > 0}
        ):
            await db.get(f"x{cid}", "Users").update_one(
                {"id": uid, "status": {"$nin": [5, 9, 10]}}, {"$set": changes}
            )
