"""Google Play financial reconciliation; read-only against customer entitlements.

GooglePlayBillingEvents is the audit trail. GooglePlayBillingChecks is the worker state.
No automatic debit, suspension, refund, or modification of the user's entitlement here.
"""

import asyncio
import hashlib
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from helpers.database.mongo import Database
from helpers import google_play as play
from helpers.billing_wallet_ops import reverse_void
from helpers.billing_entitlements import sync_entitlement

log = logging.getLogger(__name__)
INTERVAL = 300
LOOKBACK = 29 * 86400
REASONS = {
    0: "other",
    1: "remorse",
    2: "not_received",
    3: "defective",
    4: "accidental_purchase",
    5: "fraud",
    6: "friendly_fraud",
    7: "chargeback",
    8: "unacknowledged_purchase",
}
SOURCES = {0: "user", 1: "developer", 2: "google"}


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def digest(*values):
    return hashlib.sha256("|".join(str(v or "") for v in values).encode()).hexdigest()


def void_event(item):
    reason = REASONS.get(item.get("voidedReason"), "unknown")
    return {
        "_id": digest(
            "void",
            item.get("purchaseToken"),
            item.get("orderId"),
            item.get("voidedTimeMillis"),
            item.get("voidedQuantity"),
            item.get("voidedReason"),
        ),
        "kind": "voided_purchase",
        "reason": reason,
        "source": SOURCES.get(item.get("voidedSource"), "unknown"),
        "orderId": item.get("orderId"),
        "tokenHash": digest(item.get("purchaseToken")),
        "voidedTimeMillis": item.get("voidedTimeMillis"),
        "purchaseTimeMillis": item.get("purchaseTimeMillis"),
        "quantity": item.get("voidedQuantity"),
        "partial": bool(item.get("voidedQuantity")),
        "severity": "high"
        if reason in ("fraud", "friendly_fraud", "chargeback")
        else "info",
    }


async def event(db, row, **current):
    eid = row["_id"]
    fresh = {k: v for k, v in row.items() if k != "_id" and k not in current}
    fresh["firstSeenAt"] = now()
    fresh["reviewStatus"] = "open"
    result = await db.get(table="GooglePlayBillingEvents").update_one(
        {"_id": eid},
        {"$setOnInsert": fresh, "$set": {"lastSeenAt": now(), **current}},
        upsert=True,
    )
    return result.upserted_id is not None


async def match_void(db, item):
    token = item.get("purchaseToken")
    if not isinstance(token, str) or not token:
        return
    coin = await db.get(table="GooglePlayPurchases").find_one({"purchaseToken": token})
    sub = await db.get(table="GooglePlaySubscriptions").find_one(
        {"purchaseToken": token}
    )
    row = coin or sub or {}
    data = void_event(item)
    linked = bool(coin or sub)
    if coin:
        expected = coin.get("orderId")
        if expected and item.get("orderId") and expected != item["orderId"]:
            linked = False
    new = await event(
        db,
        data,
        linked=linked,
        uid=row.get("uid") if linked else None,
        productId=(row.get("sku") or row.get("productId")) if linked else None,
        productType="coins" if coin else "subscription" if sub else "unknown",
        originalCoins=coin.get("coins") if coin and linked else None,
        test=bool(row.get("test")) if "test" in row else None,
        purchaseStatus=(row.get("status") or row.get("state")) if linked else None,
    )
    if coin and linked:
        action = await reverse_void(db, item, coin, data["_id"])
        await db.get(table="GooglePlayBillingEvents").update_one(
            {"_id": data["_id"]}, {"$set": {"reconciliation": action}}
        )
    if new:
        log.info(
            "billing void detected reason=%s linked=%s severity=%s",
            data["reason"],
            linked,
            data["severity"],
        )


async def poll_voids(db):
    checks = db.get(table="GooglePlayBillingChecks")
    cursor = await checks.find_one({"_id": "voidCursor"}) or {}
    end = int(time.time() * 1000)
    start = max(end - LOOKBACK * 1000, int(cursor.get("endMillis", 0)) - 86400 * 1000)
    page = None
    count = 0
    seen = set()
    while True:
        query = {
            "type": 1,
            "includeQuantityBasedPartialRefund": "true",
            "maxResults": 100,
        }
        if page:
            query["token"] = page
        else:
            query.update(startTime=start, endTime=end)
        response = await play._call(
            "GET", "purchases/voidedpurchases?" + urlencode(query)
        )
        for item in response.get("voidedPurchases", []):
            await match_void(db, item)
            count += 1
        page = (response.get("tokenPagination") or {}).get("nextPageToken")
        if not page:
            break
        if page in seen:
            raise RuntimeError("repeated void page")
        seen.add(page)
    await checks.update_one(
        {"_id": "voidCursor"},
        {"$set": {"endMillis": end, "lastSuccessAt": now(), "eventsScanned": count}},
        upsert=True,
    )
    return count


async def poll_subscriptions(db):
    subs = db.get(table="GooglePlaySubscriptions")
    cutoff = now() - timedelta(minutes=5)
    rows = (
        await subs.find(
            {
                "purchaseToken": {"$type": "string"},
                "$or": [
                    {"auditCheckedAt": {"$exists": False}},
                    {"auditCheckedAt": {"$lte": cutoff}},
                ],
                "auditTerminal": {"$ne": True},
            }
        )
        .sort("auditCheckedAt", 1)
        .limit(50)
        .to_list(50)
    )
    for row in rows:
        token = row["purchaseToken"]
        try:
            raw = await play.get_subscription(token)
            info = play.subscription_summary(raw)
            state = info["state"] or "UNKNOWN"
            current = {
                "state": state,
                "expiresAt": info["expiresAt"],
                "autoRenew": info["autoRenew"],
                "acknowledged": info["acknowledged"],
                "orderId": info["orderId"],
                "test": "testPurchase" in raw,
            }
            previous = row.get("auditState")
            if previous != current:
                await event(
                    db,
                    {
                        "_id": digest(
                            "sub",
                            token,
                            state,
                            info["orderId"],
                            info["expiresAt"],
                            info["autoRenew"],
                            info["acknowledged"],
                        ),
                        "kind": "subscription_state",
                        "reason": state,
                        "tokenHash": digest(token),
                        "productId": info["productId"],
                        "uid": row.get("uid"),
                        "orderId": info["orderId"],
                        "severity": "warning"
                        if state
                        in (
                            "SUBSCRIPTION_STATE_ON_HOLD",
                            "SUBSCRIPTION_STATE_EXPIRED",
                            "SUBSCRIPTION_STATE_PAUSED",
                            "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED",
                        )
                        else "info",
                        "state": state,
                        "previousState": (previous or {}).get("state"),
                        "expiresAt": info["expiresAt"],
                        "autoRenew": info["autoRenew"],
                        "acknowledged": info["acknowledged"],
                        "test": current["test"],
                    },
                )
            user = await db.get(table="Users").find_one(
                {"id": row.get("uid")},
                {"id": 1, "aminoPlus": 1, "isPaidSubscriber": 1, "adminPlus": 1},
            )
            plan = (user or {}).get("aminoPlus") or {}
            # A cancelled renewal is still entitled until its paid period expires.
            entitled = state in (
                "SUBSCRIPTION_STATE_ACTIVE",
                "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
                "SUBSCRIPTION_STATE_CANCELED",
            ) and bool(info["expiresAt"] and info["expiresAt"] > now())
            from helpers.admin_plus import admin_active

            effective = entitled or admin_active(user or {})
            if (
                plan.get("purchaseToken") == token
                and bool((user or {}).get("isPaidSubscriber")) != effective
            ):
                await event(
                    db,
                    {
                        "_id": digest(
                            "entitlement", token, state, info["expiresAt"], entitled
                        ),
                        "kind": "entitlement_mismatch",
                        "reason": "subscription_entitlement",
                        "uid": row.get("uid"),
                        "tokenHash": digest(token),
                        "severity": "warning",
                        "state": state,
                        "expectedEntitlement": effective,
                        "test": current["test"],
                    },
                )
            if user and plan.get("purchaseToken") == token:
                await sync_entitlement(db, user, token, info)
            await subs.update_one(
                {"_id": row["_id"]},
                {
                    "$set": {
                        "auditState": current,
                        "auditCheckedAt": now(),
                        "auditTerminal": state
                        in (
                            "SUBSCRIPTION_STATE_EXPIRED",
                            "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED",
                        ),
                    }
                },
            )
        except Exception as exc:
            # Retain known state on API failures, retry in future. Do not log purchase token.
            await subs.update_one(
                {"_id": row["_id"]},
                {"$set": {"auditCheckedAt": now(), "auditErrorAt": now()}},
            )
            log.warning("billing subscription audit failed type=%s", type(exc).__name__)
    return len(rows)


async def poll_coin_states(db):
    purchases = db.get(table="GooglePlayPurchases")
    current = now()
    recent = (current - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = (
        await purchases.find(
            {
                "purchaseToken": {"$type": "string"},
                "$and": [
                    {
                        "$or": [
                            {"createdTime": {"$gte": recent}},
                            {
                                "status": {
                                    "$in": ["pending", "crediting", "crediting_v2"]
                                }
                            },
                        ]
                    },
                    {
                        "$or": [
                            {"auditCheckedAt": {"$exists": False}},
                            {"auditCheckedAt": {"$lte": current - timedelta(hours=1)}},
                        ]
                    },
                ],
            }
        )
        .sort("auditCheckedAt", 1)
        .limit(40)
        .to_list(40)
    )
    for row in rows:
        token = row["purchaseToken"]
        try:
            info = await play.get_product_purchase(row["sku"], token)
            state = info.get("purchaseState")
            status = {
                "purchaseState": state,
                "consumptionState": info.get("consumptionState"),
                "acknowledgementState": info.get("acknowledgementState"),
                "quantity": info.get("quantity", 1),
                "test": info.get("purchaseType") == 0,
            }
            problems = []
            if state == 1:
                problems.append("purchase_canceled")
            elif state == 2:
                problems.append("purchase_pending")
            if row.get("status") == "credited" and state != 0:
                problems.append("credited_not_purchased")
            if info.get("obfuscatedExternalAccountId") not in (None, row.get("uid")):
                problems.append("account_mismatch")
            if (
                row.get("orderId")
                and info.get("orderId")
                and row["orderId"] != info["orderId"]
            ):
                problems.append("order_mismatch")
            if status["quantity"] != 1:
                problems.append("quantity_review")
            if row.get("status") == "credited" and status["consumptionState"] != 1:
                problems.append("credited_not_consumed")
            if (
                row.get("status") not in ("credited", "reversed")
                and status["consumptionState"] == 1
            ):
                problems.append("consumed_not_credited")
            for reason in problems:
                await event(
                    db,
                    {
                        "_id": digest("coin-state", token, reason),
                        "kind": "purchase_anomaly",
                        "reason": reason,
                        "uid": row.get("uid"),
                        "productId": row.get("sku"),
                        "orderId": row.get("orderId"),
                        "tokenHash": digest(token),
                        "test": status["test"],
                        "severity": "high"
                        if reason
                        in (
                            "account_mismatch",
                            "order_mismatch",
                            "consumed_not_credited",
                            "credited_not_purchased",
                        )
                        else "warning",
                    },
                    purchaseStatus=row.get("status"),
                    googleState=status,
                )
            await purchases.update_one(
                {"_id": row["_id"]},
                {
                    "$set": {"auditState": status, "auditCheckedAt": now()},
                    "$unset": {"auditErrorAt": ""},
                },
            )
        except Exception as exc:
            await purchases.update_one(
                {"_id": row["_id"]},
                {"$set": {"auditCheckedAt": now(), "auditErrorAt": now()}},
            )
            log.warning("billing coin audit failed type=%s", type(exc).__name__)
    return len(rows)


async def poll_credit_anomalies(db):
    purchases = db.get(table="GooglePlayPurchases")
    cutoff = (now() - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    async for row in purchases.find(
        {
            "status": {"$in": ["pending", "crediting", "crediting_v2"]},
            "createdTime": {"$lte": cutoff},
        }
    ).limit(100):
        await event(
            db,
            {
                "_id": digest("credit-stuck", row.get("purchaseToken")),
                "kind": "credit_anomaly",
                "reason": "stuck_credit",
                "uid": row.get("uid"),
                "productId": row.get("sku"),
                "orderId": row.get("orderId"),
                "severity": "warning",
                "tokenHash": digest(row.get("purchaseToken")),
                "test": row.get("test"),
            },
            purchaseStatus=row.get("status"),
        )
    async for row in purchases.aggregate(
        [
            {
                "$match": {
                    "orderId": {"$type": "string", "$ne": ""},
                    "status": "credited",
                }
            },
            {"$group": {"_id": "$orderId", "count": {"$sum": 1}}},
            {"$match": {"count": {"$gt": 1}}},
            {"$limit": 100},
        ]
    ):
        await event(
            db,
            {
                "_id": digest("duplicate-order", row["_id"]),
                "kind": "credit_anomaly",
                "reason": "duplicate_order",
                "orderId": row["_id"],
                "severity": "high",
            },
            count=row["count"],
        )


async def sweep_once():
    if not play.configured():
        return
    db = await Database().init()
    checks = db.get(table="GooglePlayBillingChecks")
    owner = uuid.uuid4().hex
    try:
        try:
            lock = await checks.find_one_and_update(
                {"_id": "lease", "expiresAt": {"$lte": now()}},
                {"$set": {"owner": owner, "expiresAt": now() + timedelta(minutes=15)}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            return
        if not lock or lock.get("owner") != owner:
            return
        outcomes = {}
        try:
            for name, fn in (
                ("voids", poll_voids),
                ("subscriptions", poll_subscriptions),
                ("coins", poll_coin_states),
                ("credits", poll_credit_anomalies),
            ):
                try:
                    result = await asyncio.wait_for(fn(db), timeout=150)
                    outcomes[name] = {"ok": True, "count": result}
                except Exception as exc:
                    outcomes[name] = {"ok": False, "error": type(exc).__name__}
                    log.warning("billing audit %s failed: %s", name, type(exc).__name__)
            await checks.update_one(
                {"_id": "status"},
                {"$set": {"lastRunAt": now(), "outcomes": outcomes}},
                upsert=True,
            )
        finally:
            await checks.update_one(
                {"_id": "lease", "owner": owner}, {"$set": {"expiresAt": now()}}
            )
    finally:
        db.close()


async def billing_audit_loop():
    await asyncio.sleep(5)
    while True:
        try:
            await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("billing audit sweep failed: %s", type(exc).__name__)
        await asyncio.sleep(INTERVAL)
