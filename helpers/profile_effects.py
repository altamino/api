"""Profile effects sold in the store: animations (animated WebP/GIF) that play over a profile when it opens.

The built-in particle effects (cosmetics.EFFECTS) are free and drawn by the app. Store effects are data:
ProfileEffectItems (global) = {effectId, name: {pt, es, en, fr}, url, previewUrl, price, status (0 on sale, 1 hidden),
order, createdTime}; bought ones live in UserProfileEffects = {uid, effectId, price, purchasedAt}.
A bought effect stays owned even if it leaves the store later.
"""

import re
from datetime import datetime, timezone

from helpers import coin_ledger

EFFECT_ID = re.compile(r"fx-[a-z0-9-]{2,40}")
ON_SALE, HIDDEN = 0, 1


def valid_id(effect_id):
    return isinstance(effect_id, str) and bool(EFFECT_ID.fullmatch(effect_id))


def _name(row, lang):
    names = row.get("name") or {}
    if isinstance(names, str):
        return names
    return names.get(lang) or names.get("en") or names.get("pt") or row["effectId"]


def public(row, lang="en", owned=False):
    return {
        "effectId": row["effectId"],
        "label": _name(row, lang),
        "kind": "animation",
        "url": row["url"],
        "previewUrl": row.get("previewUrl") or row["url"],
        "price": row.get("price", 0),
        "owned": bool(owned),
    }


async def owned_ids(db, uid):
    if not uid:
        return set()
    return {
        r["effectId"]
        async for r in db.get(table="UserProfileEffects").find(
            {"uid": uid}, {"effectId": 1}
        )
    }


async def catalog(db, uid, lang="en"):
    """On sale, plus anything this member already bought (even if it left the store)."""
    mine = await owned_ids(db, uid)
    rows = (
        db.get(table="ProfileEffectItems")
        .find({"$or": [{"status": ON_SALE}, {"effectId": {"$in": list(mine)}}]})
        .sort([("order", 1), ("createdTime", -1)])
    )
    return [public(r, lang, r["effectId"] in mine) async for r in rows]


async def get(db, effect_id):
    return (
        await db.get(table="ProfileEffectItems").find_one({"effectId": effect_id})
        if valid_id(effect_id)
        else None
    )


async def owns(db, uid, effect_id):
    return bool(
        await db.get(table="UserProfileEffects").find_one(
            {"uid": uid, "effectId": effect_id}, {"_id": 1}
        )
    )


async def by_ids(db, effect_ids):
    ids = [i for i in set(effect_ids) if valid_id(i)]
    if not ids:
        return {}
    return {
        r["effectId"]: r
        async for r in db.get(table="ProfileEffectItems").find(
            {"effectId": {"$in": ids}}
        )
    }


_indexed = False


async def purchase(db, uid, effect_id):
    """Coins out, effect in. Buying something already owned is a no-op. Raises LookupError / ValueError("coins")."""
    global _indexed
    if not _indexed:
        await ensure_indexes(db)
        _indexed = True
    item = await get(db, effect_id)
    if not item or item.get("status", ON_SALE) != ON_SALE:
        raise LookupError("effect")
    owned = db.get(table="UserProfileEffects")
    if await owned.find_one({"uid": uid, "effectId": effect_id}, {"_id": 1}):
        return item
    price = int(item.get("price") or 0)
    if price > 0:
        paid = await db.get(table="Users").update_one(
            {"id": uid, "coins": {"$gte": price}}, {"$inc": {"coins": -price}}
        )
        if paid.modified_count == 0:
            raise ValueError("coins")
    try:
        await owned.insert_one(
            {
                "uid": uid,
                "effectId": effect_id,
                "price": price,
                "purchasedAt": datetime.now(timezone.utc),
            }
        )
    except Exception:
        if (
            price > 0
        ):  # e.g. two taps at once: the unique index kept one; give the second payment back
            await db.get(table="Users").update_one(
                {"id": uid}, {"$inc": {"coins": price}}
            )
        if await owned.find_one({"uid": uid, "effectId": effect_id}, {"_id": 1}):
            return item
        raise
    if price > 0:
        await coin_ledger.record(
            db,
            uid,
            -price,
            "store_purchase",
            0,
            objectId=effect_id,
            title=_name(item, "pt"),
        )
    return item


async def ensure_indexes(db):
    await db.get(table="UserProfileEffects").create_index(
        [("uid", 1), ("effectId", 1)], unique=True
    )
    await db.get(table="ProfileEffectItems").create_index("effectId", unique=True)


# ---------------------------------------------------------------- staff (AltTeam store screen)

ART_PREFIX = "store-resources/effects/"
LANGS = ("pt", "es", "en", "fr")


def art_url(value):
    """Only animations uploaded through /media/upload/target/profile-effect."""
    from helpers.config import Config

    return (
        isinstance(value, str)
        and value.startswith(Config.MEDIA_BASE_URL + ART_PREFIX)
        and len(value) < 300
    )


def names(value):
    if not isinstance(value, dict) or set(value) - set(LANGS):
        raise ValueError("name")
    out = {
        k: " ".join(v.split())
        for k, v in value.items()
        if isinstance(v, str) and v.strip()
    }
    if not out or any(len(v) > 40 for v in out.values()):
        raise ValueError("name")
    return out


def _price(value):
    if type(value) is not int or not 0 <= value <= 100000:
        raise ValueError("price")
    return value


def _slug(text):
    import unicodedata

    plain = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    )
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:24] or "efeito"


def staff_view(row, sold):
    created = row.get("createdTime")
    return {
        "effectId": row["effectId"],
        "name": row.get("name") or {},
        "url": row.get("url"),
        "previewUrl": row.get("previewUrl"),
        "price": row.get("price", 0),
        "status": row.get("status", ON_SALE),
        "order": row.get("order", 100),
        "soldCount": sold,
        "createdTime": created.strftime("%Y-%m-%dT%H:%M:%SZ")
        if isinstance(created, datetime)
        else None,
    }


async def staff_list(db):
    sold = {
        r["_id"]: r["n"]
        async for r in db.get(table="UserProfileEffects").aggregate(
            [{"$group": {"_id": "$effectId", "n": {"$sum": 1}}}]
        )
    }
    rows = (
        db.get(table="ProfileEffectItems")
        .find({})
        .sort([("order", 1), ("createdTime", -1)])
    )
    return [staff_view(r, sold.get(r["effectId"], 0)) async for r in rows]


async def staff_create(db, data):
    await ensure_indexes(db)
    label = names(data.get("name"))
    if not art_url(data.get("url")) or (
        data.get("previewUrl") is not None and not art_url(data.get("previewUrl"))
    ):
        raise ValueError("url")
    effect_id = data.get("effectId")
    if effect_id is None:
        from uuid import uuid4

        effect_id = (
            "fx-"
            + _slug(label.get("pt") or label.get("en") or next(iter(label.values())))
            + "-"
            + uuid4().hex[:4]
        )
    if not valid_id(effect_id):
        raise ValueError("effectId")
    now = datetime.now(timezone.utc)
    row = {
        "effectId": effect_id,
        "name": label,
        "url": data["url"],
        "previewUrl": data.get("previewUrl"),
        "price": _price(data.get("price", 0)),
        "status": ON_SALE if data.get("status", ON_SALE) == ON_SALE else HIDDEN,
        "order": 100,
        "createdTime": now,
        "modifiedTime": now,
    }
    try:
        await db.get(table="ProfileEffectItems").insert_one(row)
    except Exception:
        raise LookupError("exists") from None
    return staff_view(row, 0)


async def staff_edit(db, effect_id, data):
    changes = {}
    if "name" in data:
        changes["name"] = names(data["name"])
    for key in ("url", "previewUrl"):
        if key in data:
            if data[key] is None and key == "previewUrl":
                changes[key] = None
            elif not art_url(data[key]):
                raise ValueError(key)
            else:
                changes[key] = data[key]
    if "price" in data:
        changes["price"] = _price(data["price"])
    if "status" in data:
        if data["status"] not in (ON_SALE, HIDDEN):
            raise ValueError("status")
        changes["status"] = data["status"]
    if "order" in data:
        if type(data["order"]) is not int or not 0 <= data["order"] <= 100000:
            raise ValueError("order")
        changes["order"] = data["order"]
    if not changes:
        raise ValueError("empty")
    changes["modifiedTime"] = datetime.now(timezone.utc)
    got = await db.get(table="ProfileEffectItems").update_one(
        {"effectId": effect_id}, {"$set": changes}
    )
    if not valid_id(effect_id) or got.matched_count == 0:
        raise LookupError("effect")


async def staff_reorder(db, ids):
    if (
        not isinstance(ids, list)
        or len(ids) > 500
        or len(set(ids)) != len(ids)
        or not all(valid_id(i) for i in ids)
    ):
        raise ValueError("ids")
    for position, effect_id in enumerate(ids):
        await db.get(table="ProfileEffectItems").update_one(
            {"effectId": effect_id}, {"$set": {"order": position}}
        )
