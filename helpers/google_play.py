"""Google Play purchases, checked server-side with the Android Publisher API.

The phone only hands over the purchase token; coins and Amino+ are granted from what Google answers
for that token, never from what the client says. Credentials: a service account JSON (linked to the
Play Console with "View financial data / manage orders") at GOOGLE_PLAY_SERVICE_ACCOUNT_FILE.
Without that file every Play purchase is refused and nothing is granted.
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger(__name__)

PACKAGE = os.environ.get("GOOGLE_PLAY_PACKAGE", "com.altamino.amino.master")
KEY_FILE = os.environ.get(
    "GOOGLE_PLAY_SERVICE_ACCOUNT_FILE", "/run/secrets/google-play.json"
)
API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"

# Coin packs (one-time products) and Amino+ plans (one subscription product per length).
COIN_PACKS = [
    {"sku": "altamino.coins.100", "coins": 100},
    {"sku": "altamino.coins.300", "coins": 300},
    {"sku": "altamino.coins.700", "coins": 700, "suggested": True},
    {"sku": "altamino.coins.1500", "coins": 1500},
    {"sku": "altamino.coins.3500", "coins": 3500},
]
PLUS_PLANS = [
    {"sku": "altamino.aminoplus.1m", "months": 1},
    {"sku": "altamino.aminoplus.3m", "months": 3, "suggested": True},
    {"sku": "altamino.aminoplus.12m", "months": 12},
]
COINS_BY_SKU = {p["sku"]: p["coins"] for p in COIN_PACKS}
MONTHS_BY_SKU = {p["sku"]: p["months"] for p in PLUS_PLANS}

_token = {"value": None, "exp": 0}


class PlayError(Exception):
    """Google refused or could not be reached; the purchase is not granted."""


def configured() -> bool:
    return os.path.isfile(KEY_FILE)


async def _access_token() -> str:
    if _token["value"] and _token["exp"] - 60 > time.time():
        return _token["value"]
    if not configured():
        raise PlayError("Google Play is not configured")
    from google.auth import crypt, jwt

    with open(KEY_FILE, encoding="utf-8") as f:
        info = json.load(f)
    signer = crypt.RSASigner.from_service_account_info(info)
    now = int(time.time())
    assertion = jwt.encode(
        signer,
        {
            "iss": info["client_email"],
            "scope": SCOPE,
            "aud": info["token_uri"],
            "iat": now,
            "exp": now + 3600,
        },
    )
    if isinstance(assertion, bytes):
        assertion = assertion.decode()
    async with httpx.AsyncClient(timeout=15) as http:
        r = await http.post(
            info["token_uri"],
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
    if r.status_code != 200:
        raise PlayError(f"token {r.status_code}")
    body = r.json()
    _token["value"], _token["exp"] = (
        body["access_token"],
        now + int(body.get("expires_in", 3600)),
    )
    return _token["value"]


async def _call(method: str, path: str) -> dict:
    token = await _access_token()
    async with httpx.AsyncClient(timeout=15) as http:
        r = await http.request(
            method,
            f"{API}/{PACKAGE}/{path}",
            headers={"Authorization": f"Bearer {token}"},
        )
    if r.status_code >= 400:
        raise PlayError(f"{method} {path.split('/tokens/')[0]} -> {r.status_code}")
    return r.json() if r.content else {}


async def get_product_purchase(sku: str, purchase_token: str) -> dict:
    return await _call("GET", f"purchases/products/{sku}/tokens/{purchase_token}")


async def get_subscription(purchase_token: str) -> dict:
    return await _call("GET", f"purchases/subscriptionsv2/tokens/{purchase_token}")


async def acknowledge_subscription(sku: str, purchase_token: str):
    await _call(
        "POST", f"purchases/subscriptions/{sku}/tokens/{purchase_token}:acknowledge"
    )


def parse_context(raw) -> dict:
    """The app sends Google's purchase JSON (originalJson) as paymentContext."""
    if isinstance(raw, str):
        raw = json.loads(raw) if len(raw) <= 8000 else None
    if not isinstance(raw, dict):
        raise ValueError("paymentContext")
    token = raw.get("purchaseToken") or raw.get("token")
    if not isinstance(token, str) or not 20 <= len(token) <= 2000:
        raise ValueError("purchaseToken")
    if raw.get("packageName") not in (None, PACKAGE):
        raise ValueError("packageName")
    return raw


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        return (
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
        )
    except ValueError:
        return None


ACTIVE_STATES = (
    "SUBSCRIPTION_STATE_ACTIVE",
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
    "SUBSCRIPTION_STATE_CANCELED",
)


def subscription_summary(sub: dict) -> dict:
    """What we keep from a subscriptionsv2 answer: state, product, expiry, auto-renew, owner tag."""
    items = sub.get("lineItems") or [{}]
    item = max(items, key=lambda i: i.get("expiryTime") or "")
    return {
        "state": sub.get("subscriptionState"),
        "active": sub.get("subscriptionState") in ACTIVE_STATES,
        "productId": item.get("productId"),
        "expiresAt": parse_time(item.get("expiryTime")),
        "autoRenew": bool((item.get("autoRenewingPlan") or {}).get("autoRenewEnabled")),
        "acknowledged": sub.get("acknowledgementState")
        == "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED",
        "accountId": (sub.get("externalAccountIdentifiers") or {}).get(
            "obfuscatedExternalAccountId"
        ),
        "orderId": sub.get("latestOrderId"),
    }


async def refresh_plus(db, user: dict) -> dict:
    from helpers.billing_entitlements import sync_entitlement

    plan = user.get("aminoPlus") or {}
    expires = plan.get("expiresAt")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if (
        plan.get("source") != "google"
        or not plan.get("purchaseToken")
        or (expires and expires > now)
    ):
        return user
    try:
        info = subscription_summary(await get_subscription(plan["purchaseToken"]))
        await sync_entitlement(db, user, plan["purchaseToken"], info)
    except Exception:
        log.warning("google subscription refresh unavailable")
    return await db.get(table="Users").find_one({"id": user["id"]}) or user
