"""Invisible profile frame that comes with Amino+.

Wearing any frame makes the app drop the gold Amino+ ring around the avatar, so a frame whose image is fully
transparent is how a member turns that ring off. Every Amino+ account owns it while the membership lasts
(no UserStoreItems row is written): it is listed first in "My Profile Frames", can be equipped, and is
kept out of the store catalog. When a coin membership ends it is taken off the profiles that wear it.
"""

from objects.types.store import StoreItemType

INVISIBLE_FRAME_ID = "9df31168-9453-4213-b234-f5413cb43353"


async def is_plus(db, uid: str) -> bool:
    user = await db.get(table="Users").find_one({"id": uid}, {"isPaidSubscriber": 1})
    return bool((user or {}).get("isPaidSubscriber"))


def ownership(uid: str) -> dict:
    """Shaped like a UserStoreItems row, never stored."""
    return {
        "uid": uid,
        "objectId": INVISIBLE_FRAME_ID,
        "objectType": StoreItemType.AvatarFrame,
        "isActivated": False,
        "ownershipInfo": {
            "createdTime": None,
            "expiredTime": None,
            "isAutoRenew": False,
            "ownershipStatus": 1,
        },
    }


async def take_off(db, uid: str) -> None:
    """Unequip the invisible frame everywhere this account wears it (global + its communities)."""
    users = db.get(table="Users")
    row = await users.find_one({"id": uid}, {"communityList": 1}) or {}
    await users.update_one(
        {"id": uid, "frameId": INVISIBLE_FRAME_ID}, {"$set": {"frameId": None}}
    )
    for ndc in row.get("communityList") or []:
        await db.get(f"x{ndc}", "Users").update_one(
            {"id": uid, "frameId": INVISIBLE_FRAME_ID}, {"$set": {"frameId": None}}
        )
