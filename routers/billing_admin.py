"""Finance admin read-only routes, restricted to Admin/Staff."""

import re
from datetime import datetime

from fastapi import Request

from helpers.database.mongo import Database
from objects import Base, Errors
from routers.altteam import COIN_ROLES, _staff
from routers.altteam import _audit_event as _audit
from routers.altteam import altteam as gap_altteam


def serial(v):
    if isinstance(v, datetime):
        return v.isoformat() + "Z"
    if isinstance(v, dict):
        return {k: serial(x) for k, x in v.items()}
    if isinstance(v, list):
        return [serial(x) for x in v]
    return v


@gap_altteam.get("/g/s/altteam/billing/overview")
async def billing_overview(request: Request):
    db = await Database().init()
    _, err = await _staff(request, db, COIN_ROLES)
    if err:
        return err
    e = db.get(table="GooglePlayBillingEvents")
    p = db.get(table="GooglePlayPurchases")
    s = db.get(table="GooglePlaySubscriptions")
    u = db.get(table="Users")
    checks = db.get(table="GooglePlayBillingChecks")
    debts = await u.aggregate(
        [
            {"$match": {"coins": {"$lt": 0}}},
            {
                "$group": {
                    "_id": None,
                    "count": {"$sum": 1},
                    "total": {"$sum": "$coins"},
                }
            },
        ]
    ).to_list(1)
    return Base.Answer(
        serial(
            {
                "purchases": await p.count_documents({}),
                "credited": await p.count_documents({"status": "credited"}),
                "reversed": await p.count_documents({"status": "reversed"}),
                "subscriptions": await s.count_documents({}),
                "chargebacks": await e.count_documents({"reason": "chargeback"}),
                "voids": await e.count_documents({"kind": "voided_purchase"}),
                "openHigh": await e.count_documents(
                    {"severity": "high", "reviewStatus": "open"}
                ),
                "debtAccounts": debts[0]["count"] if debts else 0,
                "debtCoins": -debts[0]["total"] if debts else 0,
                "worker": await checks.find_one({"_id": "status"}, {"_id": 0}),
                "rtdn": await checks.find_one({"_id": "rtdnStatus"}, {"_id": 0}),
            }
        )
    )


@gap_altteam.get("/g/s/altteam/billing/events")
async def billing_events(
    request: Request,
    start: int = 0,
    size: int = 30,
    kind: str = "",
    severity: str = "",
    reviewStatus: str = "",
):
    db = await Database().init()
    _, err = await _staff(request, db, COIN_ROLES)
    if err:
        return err
    q = {}
    if kind in (
        "voided_purchase",
        "subscription_state",
        "entitlement_mismatch",
        "credit_anomaly",
        "purchase_anomaly",
    ):
        q["kind"] = kind
    if severity in ("high", "warning", "info"):
        q["severity"] = severity
    if reviewStatus in ("open", "reviewed"):
        q["reviewStatus"] = reviewStatus
    c = db.get(table="GooglePlayBillingEvents")
    rows = (
        await c.find(q, {"tokenHash": 0})
        .sort([("firstSeenAt", -1), ("_id", -1)])
        .skip(max(0, min(start, 10000)))
        .limit(max(1, min(size, 100)))
        .to_list(100)
    )
    for row in rows:
        row["eventId"] = row.pop("_id")
    return Base.Answer(serial({"eventList": rows, "total": await c.count_documents(q)}))


@gap_altteam.get("/g/s/altteam/billing/purchases")
async def billing_purchases(
    request: Request, start: int = 0, size: int = 30, kind: str = "coins"
):
    db = await Database().init()
    _, err = await _staff(request, db, COIN_ROLES)
    if err:
        return err
    c = db.get(
        table="GooglePlaySubscriptions"
        if kind == "subscriptions"
        else "GooglePlayPurchases"
    )
    rows = (
        await c.find({}, {"_id": 0, "purchaseToken": 0})
        .sort("createdTime", -1)
        .skip(max(0, min(start, 10000)))
        .limit(max(1, min(size, 100)))
        .to_list(100)
    )
    return Base.Answer(
        serial({"purchaseList": rows, "total": await c.count_documents({})})
    )


@gap_altteam.post("/g/s/altteam/billing/events/{eventId}/review")
async def billing_review(request: Request, eventId: str):
    db = await Database().init()
    actor, err = await _staff(request, db, COIN_ROLES)
    if err:
        return err
    if not re.fullmatch("[a-f0-9]{64}", eventId):
        return Errors.InvalidRequest(0, lang=request.state.lang)
    data = request.state.json_body
    note = (
        (data.get("note") or "").strip()
        if isinstance(data, dict) and isinstance(data.get("note"), str)
        else ""
    )
    if not 3 <= len(note) <= 500:
        return Errors.InvalidRequest(0, lang=request.state.lang)
    result = await db.get(table="GooglePlayBillingEvents").update_one(
        {"_id": eventId, "reviewStatus": "open"},
        {
            "$set": {
                "reviewStatus": "reviewed",
                "reviewNote": note,
                "reviewedBy": actor,
                "reviewedAt": datetime.utcnow(),
            }
        },
    )
    if result.modified_count:
        await _audit(db, actor, "billing_event_review", eventId=eventId, note=note)
    return Base.Answer({"updated": bool(result.modified_count)})
