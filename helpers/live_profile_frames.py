"""Frame projections shared within one live-profile response only."""

from helpers import plus_frames
from helpers.store import apply_ownership, build_avatar_frame_icon
from services.store import StoreService
from objects.types.store import StoreItemType


async def attach_frames(db, ndc_id, rows):
    for offset in range(0, len(rows), 128):
        chunk = rows[offset : offset + 128]
        frame_ids = list({r.get("frameId") for r in chunk if r.get("frameId")})
        frames = {}
        if frame_ids:
            async for frame in db.get(table="AvatarFrames").find(
                {"frameId": {"$in": frame_ids}}, {"_id": 0}
            ):
                frames.setdefault(frame["frameId"], frame)
        owners = {}
        if frames:
            async for own in db.get(table="UserStoreItems").find(
                {
                    "uid": {"$in": list({r["id"] for r in chunk})},
                    "objectType": StoreItemType.AvatarFrame,
                    "objectId": {"$in": list(frames)},
                },
                {"_id": 0},
            ):
                owners[(own["uid"], own["objectId"])] = own
        for row in chunk:
            frame_id = row.get("frameId")
            frame = frames.get(frame_id)
            if frame is None:
                row["iconFrame"] = None
                continue
            own = owners.get((row["id"], frame_id))
            own_map = {frame_id: own} if own is not None else {}
            if frame_id == plus_frames.INVISIBLE_FRAME_ID:
                # Retain the original fresh A+ entitlement check and fallback.
                own_map = await StoreService(db, row["id"], ndc_id)._with_plus_frame(
                    own_map
                )
            row["iconFrame"] = build_avatar_frame_icon(
                apply_ownership(frame, "frameId", own_map)
            )
    return rows
