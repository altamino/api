"""Community moods: a system emoji ("e/<hex of its UTF-8>", drawn by the app) or a sticker from a pack the member
may use: bought in the store or their own custom pack (same rule as sticker profile badges). Amino's built-in
mood stickers are gone from the app. A sticker mood keeps a copy of the sticker (ids + images) so profiles can
show it without another lookup.
"""

from helpers.profile_badges import media_url, ownership_active
from objects.user import MOOD_STICKER


async def sticker_mood(db, uid, sticker_id):
    """The sticker as the app reads it, or None when the member can't use it."""
    if not isinstance(sticker_id, str) or not 1 <= len(sticker_id) <= 160:
        return None
    collection = await db.get(table="StickerCollections").find_one(
        {"stickerList.stickerId": sticker_id, "status": 0}
    )
    if not collection:
        return None
    if collection.get("creatorId") != uid:
        owned = await db.get(table="UserStoreItems").find_one(
            {"uid": uid, "objectType": 114, "objectId": collection.get("collectionId")}
        )
        if not ownership_active(owned):
            return None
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
    icon = sticker.get("iconV2") or sticker.get("icon")
    small = sticker.get("smallIconV2") or sticker.get("smallIcon") or icon
    medium = sticker.get("mediumIconV2") or sticker.get("thumbnail") or icon
    if not (media_url(icon) and media_url(small) and media_url(medium)):
        return None
    return {
        "stickerId": sticker_id,
        "name": str(sticker.get("name") or "")[:80],
        "stickerCollectionId": collection.get("collectionId"),
        "status": 0,
        "iconV2": icon,
        "smallIconV2": small,
        "mediumIconV2": medium,
    }


async def resolve(db, uid, sticker_id):
    """(moodStickerId, stored copy or None) to save, or None if the id is not a usable mood."""
    if isinstance(sticker_id, str) and MOOD_STICKER.fullmatch(sticker_id):
        return sticker_id, None
    sticker = await sticker_mood(db, uid, sticker_id)
    return (sticker_id, sticker) if sticker else None
