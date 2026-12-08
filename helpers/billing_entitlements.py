"""Reconcile only the entitlement represented by the currently linked Google token."""

from datetime import datetime, timezone
from helpers import plus_frames, admin_plus


def entitled(info, now):
    return info.get("state") in (
        "SUBSCRIPTION_STATE_ACTIVE",
        "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
        "SUBSCRIPTION_STATE_CANCELED",
    ) and bool(info.get("expiresAt") and info["expiresAt"] > now)


async def sync_entitlement(db, user, token, info):
    if not user:
        return False
    plan = user.get("aminoPlus") or {}
    if (
        plan.get("source") not in ("google", "google_expired")
        or plan.get("purchaseToken") != token
    ):
        return False
    if info.get("accountId") not in (None, user["id"]) or info.get(
        "productId"
    ) != plan.get("productId"):
        return False
    state = info.get("state")
    if state not in (
        "SUBSCRIPTION_STATE_ACTIVE",
        "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
        "SUBSCRIPTION_STATE_CANCELED",
        "SUBSCRIPTION_STATE_ON_HOLD",
        "SUBSCRIPTION_STATE_PAUSED",
        "SUBSCRIPTION_STATE_EXPIRED",
        "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED",
    ):
        return False
    current = datetime.now(timezone.utc).replace(tzinfo=None)
    active = entitled(info, current)
    fields = {
        "aminoPlus.state": state,
        "aminoPlus.autoRenew": bool(info.get("autoRenew")),
        "aminoPlus.source": "google" if active else "google_expired",
        "isPaidSubscriber": active,
    }
    if info.get("expiresAt"):
        fields["aminoPlus.expiresAt"] = info["expiresAt"]
    if info.get("orderId"):
        fields["aminoPlus.orderId"] = info["orderId"]
    if active and info.get("expiresAt") != plan.get("expiresAt"):
        fields["aminoPlus.lastRenewedAt"] = current
    result = await db.get(table="Users").update_one(
        {
            "id": user["id"],
            "aminoPlus.purchaseToken": token,
            "aminoPlus.source": plan["source"],
            "aminoPlus.expiresAt": plan.get("expiresAt"),
            "aminoPlus.state": plan.get("state"),
        },
        [
            {
                "$set": {
                    k: admin_plus.literal(v)
                    for k, v in fields.items()
                    if k != "isPaidSubscriber"
                }
            },
            {
                "$set": {
                    "isPaidSubscriber": {
                        "$or": [active, admin_plus.admin_expr(current)]
                    }
                }
            },
        ],
    )
    if result.modified_count and not active and user.get("isPaidSubscriber"):
        # Remove exclusive frame only after this exact entitlement was ended.
        latest = await db.get(table="Users").find_one(
            {"id": user["id"]}, {"isPaidSubscriber": 1, "aminoPlus": 1}
        )
        if (
            latest
            and not latest.get("isPaidSubscriber")
            and (latest.get("aminoPlus") or {}).get("purchaseToken") == token
        ):
            try:
                await plus_frames.take_off(db, user["id"])
            except Exception:
                pass
    return bool(result.modified_count)
