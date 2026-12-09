"""Optional authenticated Cloud Pub/Sub pull for Play RTDN; no public webhook."""

import asyncio
import base64
import json
import logging
import os
import re
import time

import httpx
from google.auth import crypt, jwt

from helpers import google_play as play
from helpers.billing_audit import digest, event, now, sweep_once
from helpers.database.mongo import Database

log = logging.getLogger(__name__)
SUB = os.environ.get("GOOGLE_PLAY_RTDN_SUBSCRIPTION", "")
TOKEN = {"value": None, "expires": 0}


async def access():
    if TOKEN["value"] and TOKEN["expires"] > time.time() + 60:
        return TOKEN["value"]
    with open(play.KEY_FILE, encoding="utf-8") as f:
        info = json.load(f)
    t = int(time.time())
    signed = jwt.encode(
        crypt.RSASigner.from_service_account_info(info),
        {
            "iss": info["client_email"],
            "scope": "https://www.googleapis.com/auth/pubsub",
            "aud": info["token_uri"],
            "iat": t,
            "exp": t + 3600,
        },
    )
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(
            info["token_uri"],
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": signed.decode() if isinstance(signed, bytes) else signed,
            },
        )
        r.raise_for_status()
    body = r.json()
    TOKEN.update(value=body["access_token"], expires=t + int(body["expires_in"]))
    return TOKEN["value"]


async def process(db, wrapped):
    message = wrapped.get("message") or {}
    data = json.loads(base64.b64decode(message["data"], validate=True))
    if data.get("packageName") != play.PACKAGE:
        return
    kind = next(
        (
            k
            for k in (
                "subscriptionNotification",
                "oneTimeProductNotification",
                "voidedPurchaseNotification",
                "testNotification",
                "pendingRefundReviewNotification",
            )
            if k in data
        ),
        "unknown",
    )
    payload = data.get(kind) or {}
    token = payload.get("purchaseToken")
    await event(
        db,
        {
            "_id": digest("rtdn", message.get("messageId")),
            "kind": "rtdn",
            "reason": kind,
            "notificationType": payload.get("notificationType"),
            "orderId": payload.get("orderId"),
            "tokenHash": digest(token) if token else None,
            "severity": "info",
        },
    )
    # mark matching purchases for audit; the Google API stays authoritative
    if isinstance(token, str) and token:
        for table in ("GooglePlayPurchases", "GooglePlaySubscriptions"):
            await db.get(table=table).update_one(
                {"purchaseToken": token},
                {"$unset": {"auditCheckedAt": "", "auditTerminal": ""}},
            )


async def rtdn_loop():
    if not re.fullmatch(
        r"projects/[A-Za-z0-9_.:-]+/subscriptions/[A-Za-z0-9_.~-]+", SUB
    ):
        return
    url = "https://pubsub.googleapis.com/v1/" + SUB
    while True:
        db = await Database().init()
        checks = db.get(table="GooglePlayBillingChecks")
        try:
            headers = {"Authorization": "Bearer " + await access()}
            async with httpx.AsyncClient(timeout=35) as c:
                r = await c.post(
                    url + ":pull", headers=headers, json={"maxMessages": 20}
                )
                r.raise_for_status()
                ack = []
                for m in r.json().get("receivedMessages", []):
                    await process(db, m)
                    ack.append(m["ackId"])
                if ack:
                    r = await c.post(
                        url + ":acknowledge", headers=headers, json={"ackIds": ack}
                    )
                    r.raise_for_status()
            await checks.update_one(
                {"_id": "rtdnStatus"},
                {
                    "$set": {
                        "enabled": True,
                        "lastSuccessAt": now(),
                        "lastCount": len(ack),
                    }
                },
                upsert=True,
            )
            if ack:
                await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await checks.update_one(
                {"_id": "rtdnStatus"},
                {
                    "$set": {
                        "enabled": True,
                        "lastErrorAt": now(),
                        "error": type(exc).__name__,
                    }
                },
                upsert=True,
            )
            log.warning("RTDN pull failed: %s", type(exc).__name__)
            await asyncio.sleep(30)
        finally:
            db.close()
        await asyncio.sleep(3)
