"""Atomic wallet operations for Google Play. Standalone Mongo compatible."""

import hashlib
from datetime import datetime, timezone
from pymongo import ReturnDocument


def token_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def apply_wallet(db, uid, token, kind, amount):
    """One operation per token+kind; mutation and marker share one atomic document."""
    assert kind in ("credit", "reversal") and isinstance(amount, int)
    key = token_key(token)
    field = "playWalletOps." + kind + "_" + key
    users = db.get(table="Users")
    doc = await users.find_one_and_update(
        {"id": uid, field: {"$exists": False}},
        [
            {
                "$set": {
                    "coins": {"$add": [{"$ifNull": ["$coins", 0]}, amount]},
                    field: {
                        "amount": amount,
                        "at": iso(),
                        "balanceAfter": {"$add": [{"$ifNull": ["$coins", 0]}, amount]},
                    },
                }
            }
        ],
        return_document=ReturnDocument.AFTER,
        projection={"coins": 1, field: 1},
    )
    if doc is None:
        doc = await users.find_one(
            {"id": uid, field: {"$exists": True}}, {"coins": 1, field: 1}
        )
    if doc is None:
        return False
    mark = doc["playWalletOps"][kind + "_" + key]
    if mark["amount"] != amount:
        raise RuntimeError("wallet operation mismatch")
    # Retry-safe history entry. No purchase tokens in the history.
    eid = "play_" + kind + "_" + key
    await db.get(table="CoinHistory").update_one(
        {"_id": eid},
        {
            "$setOnInsert": {
                "id": eid,
                "uid": uid,
                "ndcId": 0,
                "amount": amount,
                "reason": "google_play_coins"
                if kind == "credit"
                else "google_play_refund",
                "balanceAfter": mark["balanceAfter"],
                "createdTime": mark["at"],
                "seq": int(
                    datetime.fromisoformat(
                        mark["at"].replace("Z", "+00:00")
                    ).timestamp()
                    * 1e9
                ),
                "ext": {"source": "google_play"},
            }
        },
        upsert=True,
    )
    return True


async def reverse_void(db, item, coin, event_id):
    if not coin or coin.get("status") not in ("credited", "reversed"):
        return "not_credited"
    # Full reversal only; legacy purchase rows granted one pack regardless of quantity.
    # Partial refunds need verified quantity accounting, not guessed proportional deductions.
    if item.get("voidedQuantity") is not None:
        return "partial_review"
    if not coin.get("orderId") or coin["orderId"] != item.get("orderId"):
        return "order_review"
    if type(coin.get("coins")) is not int or coin["coins"] <= 0 or not coin.get("uid"):
        return "invalid_credit_review"
    if coin.get("status") == "reversed":
        return "already_reversed"
    if not await apply_wallet(
        db, coin["uid"], coin["purchaseToken"], "reversal", -coin["coins"]
    ):
        return "account_missing_review"
    await db.get(table="GooglePlayPurchases").update_one(
        {"_id": coin["_id"], "status": "credited"},
        {
            "$set": {
                "status": "reversed",
                "reversedTime": iso(),
                "reversalEvent": event_id,
                "reversedCoins": coin["coins"],
            }
        },
    )
    return "reversed"
