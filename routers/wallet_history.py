from time import time as timestamp

from fastapi import APIRouter, Request
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from helpers import google_play
from helpers.billing_wallet_ops import apply_wallet
from helpers.community_access import page, paging
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.fan_access import utcnow
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

wallet_history = APIRouter()
wallet_history.route_class = CachableRoute

# reason -> (sourceType, {lang: description})
REASONS = {
    "tip_sent": (
        3,
        {
            "en": "Coins sent as a tip",
            "pt": "Moedas enviadas como gorjeta",
            "es": "Monedas enviadas como propina",
            "fr": "Pièces envoyées en pourboire",
        },
    ),
    "tip_received": (
        4,
        {
            "en": "Coins received as a tip",
            "pt": "Moedas recebidas de gorjeta",
            "es": "Monedas recibidas como propina",
            "fr": "Pièces reçues en pourboire",
        },
    ),
    "daily_reward": (
        1,
        {
            "en": "Daily check-in reward",
            "pt": "Recompensa do check-in diário",
            "es": "Recompensa del check-in diario",
            "fr": "Récompense de connexion quotidienne",
        },
    ),
    "lottery_reward": (
        6,
        {
            "en": "Lucky Draw reward",
            "pt": "Prêmio do sorteio diário",
            "es": "Premio del sorteo diario",
            "fr": "Récompense du tirage au sort",
        },
    ),
    "checkin_repair": (
        2,
        {
            "en": "Check-in streak repair",
            "pt": "Reparo da sequência de check-in",
            "es": "Reparación de la racha de check-in",
            "fr": "Réparation de la série de connexions",
        },
    ),
    "active_time_reward": (
        1,
        {
            "en": "Reward for time online",
            "pt": "Recompensa por tempo online",
            "es": "Recompensa por tiempo en línea",
            "fr": "Récompense pour le temps passé en ligne",
        },
    ),
    "store_purchase": (
        7,
        {
            "en": "Store purchase",
            "pt": "Compra na loja",
            "es": "Compra en la tienda",
            "fr": "Achat en boutique",
        },
    ),
    "fan_subscription": (
        16,
        {
            "en": "Fan club subscription",
            "pt": "Assinatura de fã-clube",
            "es": "Suscripción al club de fans",
            "fr": "Abonnement au fan club",
        },
    ),
    "fan_income": (
        16,
        {
            "en": "Fan club income",
            "pt": "Ganhos do fã-clube",
            "es": "Ingresos del club de fans",
            "fr": "Revenus du fan club",
        },
    ),
    "amino_plus_subscription": (
        0,
        {
            "en": "Amino+ membership",
            "pt": "Assinatura Amino+",
            "es": "Membresía Amino+",
            "fr": "Abonnement Amino+",
        },
    ),
}
REASONS.update(
    {
        "google_play_coins": (
            0,
            {
                "pt": "Compra Google Play",
                "en": "Google Play purchase",
                "es": "Compra Google Play",
                "fr": "Achat Google Play",
            },
        ),
        "google_play_refund": (
            0,
            {
                "pt": "Estorno Google Play",
                "en": "Google Play refund",
                "es": "Reembolso Google Play",
                "fr": "Remboursement Google Play",
            },
        ),
        "google_play_chargeback": (
            0,
            {
                "pt": "Chargeback Google Play",
                "en": "Google Play chargeback",
                "es": "Contracargo Google Play",
                "fr": "Rétrofacturation Google Play",
            },
        ),
        "staff_grant": (
            0,
            {
                "pt": "Crédito administrativo",
                "en": "Staff credit",
                "es": "Crédito administrativo",
                "fr": "Crédit de l'équipe",
            },
        ),
        "staff_remove": (
            0,
            {
                "pt": "Ajuste administrativo",
                "en": "Staff adjustment",
                "es": "Ajuste administrativo",
                "fr": "Ajustement de l'équipe",
            },
        ),
    }
)
ASSET = "https://service.altamino.top/static/billing/"
PACKS = (100, 300, 700, 1500, 3500)


def presentation(row, lang, void_reason=None):
    reason = row.get("reason")
    amount = float(row.get("amount", 0))
    ext = row.get("ext") or {}
    if reason == "google_play_refund" and void_reason == "chargeback":
        reason = "google_play_chargeback"
    source_type, texts = REASONS.get(reason, DEFAULT)
    title = texts.get(lang, texts["en"])
    subtitle = str(ext.get("title") or "")[:120]
    icon = None
    if reason in ("google_play_coins", "google_play_refund", "google_play_chargeback"):
        n = abs(amount)
        pack = int(n) if n.is_integer() else n
        units = ({"pt": "moedas", "en": "coins", "es": "monedas", "fr": "pièces"})[lang]
        action = {
            "google_play_coins": {
                "pt": "Compra confirmada",
                "en": "Purchase confirmed",
                "es": "Compra confirmada",
                "fr": "Achat confirmé",
            },
            "google_play_refund": {
                "pt": "Compra revertida",
                "en": "Purchase reversed",
                "es": "Compra revertida",
                "fr": "Achat annulé",
            },
            "google_play_chargeback": {
                "pt": "Pagamento contestado",
                "en": "Payment disputed",
                "es": "Pago disputado",
                "fr": "Paiement contesté",
            },
        }[reason][lang]
        subtitle = f"{pack} {units} • {action}"
        icon = (
            (f"coins_{pack}.png" if pack in PACKS else "history/bonus.png")
            if reason == "google_play_coins"
            else (
                "history/chargeback.png"
                if reason == "google_play_chargeback"
                else "history/refund.png"
            )
        )
    elif reason == "amino_plus_subscription":
        icon = "history/plus.png"
    elif reason in (
        "daily_reward",
        "lottery_reward",
        "active_time_reward",
        "staff_grant",
        "tip_received",
        "fan_income",
    ):
        icon = "history/bonus.png"
    elif amount < 0:
        icon = "history/spent.png"
    elif amount > 0:
        icon = "history/bonus.png"
    return source_type, title, subtitle, ASSET + icon if icon else None


DEFAULT = (
    0,
    {
        "en": "Coin transaction",
        "pt": "Movimentação de moedas",
        "es": "Movimiento de monedas",
        "fr": "Transaction de pièces",
    },
)


def _lang(request: Request) -> str:
    lang = (getattr(request.state, "lang", "en") or "en").lower()
    if lang.startswith("pt"):
        return "pt"
    if lang.startswith("es"):
        return "es"
    if lang.startswith("fr"):
        return "fr"
    return "en"


@wallet_history.get("/g/s/wallet/coin/history")
@validauth_required
async def coin_history(
    request: Request, start: int = 0, size: int = 25, pageToken: str | None = None
):
    t1 = timestamp()
    uid = request.state.session["uid"]
    start, size = page(start, size, pageToken)
    lang = _lang(request)

    db = await Database().init()
    try:
        table = db.get(table="CoinHistory")
        total = await table.count_documents({"uid": uid})
        rows = [
            row
            async for row in table.find({"uid": uid})
            .sort([("seq", DESCENDING)])
            .skip(start)
            .limit(size)
        ]
        # Only link refunds by their exact token digest, not amount or approximate time.
        keys = [
            str(row.get("id", "")).removeprefix("play_reversal_")
            for row in rows
            if row.get("reason") == "google_play_refund"
            and str(row.get("id", "")).startswith("play_reversal_")
        ]
        voids = {}
        if keys:
            async for ev in db.get(table="GooglePlayBillingEvents").find(
                {
                    "uid": uid,
                    "linked": True,
                    "kind": "voided_purchase",
                    "tokenHash": {"$in": keys},
                },
                {"tokenHash": 1, "reason": 1},
            ):
                key = ev["tokenHash"]
                if key not in voids or ev.get("reason") == "chargeback":
                    voids[key] = ev.get("reason")
    finally:
        db.close()

    items = []
    for row in rows:
        source_type, title, subtitle, icon = presentation(
            row, lang, voids.get(str(row.get("id", "")).removeprefix("play_reversal_"))
        )
        amount = float(row.get("amount", 0))
        ext = row.get("ext") or {}
        items.append(
            {
                "uid": uid,
                "sourceType": source_type,
                "createdTime": row.get("createdTime"),
                "changedCoins": int(round(amount)),
                "originCoinsFloat": amount,
                "taxCoinsFloat": 0.0,
                "bonusCoinsFloat": 0.0,
                "totalCoins": int(row.get("balanceAfter", 0)),
                "extData": {
                    "description": title,
                    "subtitle": subtitle,
                    "icon": icon,
                    "objectDeeplinkUrl": None,
                },
            }
        )
    return Base.Answer(
        {
            "coinHistoryList": items,
            "allItemCount": total,
            "paging": paging(start, size, items),
        },
        spent_time=timestamp() - t1,
    )


# ================================================================== coins bought on Google Play (merged from the
# former gap_billing router). paymentType 4 = IabPurchaseManager in the 3.4 client.

PLAY_PAYMENT = 4
_indexed = False


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def coin_products() -> list:
    if not google_play.configured():
        return []
    return [
        {
            "title": f"{p['coins']} Amino Coins",
            "description": f"{p['coins']} Amino Coins",
            "numberOfCoins": p["coins"],
            "numberOfMonths": 0,
            "price": 0,
            "dollarPrice": None,
            "skuList": [p["sku"]],
            "suggested": bool(p.get("suggested")),
            "badge": "",
            "icon": "https://service.altamino.top/static/billing/coins_%s.png"
            % p["coins"],
            "savePercent": 0,
            "canAutoRenew": False,
        }
        for p in google_play.COIN_PACKS
    ]


def _wallet(user: dict) -> dict:
    coins = round(float((user or {}).get("coins", 0.0)), 2)
    return {
        "businessCoinsEnabled": False,
        "newUserCoupon": None,
        "adsFlags": 2147483647,
        "adsVideoStats": {
            "canWatchVideo": False,
            "canEarnedCoins": 0,
            "canNotWatchVideoReason": None,
            "watchVideoMaxCount": 0,
            "nextWatchVideoInterval": 0,
            "watchedVideoCount": 0,
        },
        "totalCoins": int(coins),
        "totalCoinsFloat": coins,
        "adsEnabled": False,
        "totalBusinessCoins": 0,
        "totalBusinessCoinsFloat": 0,
    }


def _failed(request: Request, t1: float):
    messages = {
        "pt": "Não deu pra confirmar a compra com a Google Play. Nada foi cobrado em dobro; tente de novo.",
        "es": "No se pudo confirmar la compra con Google Play. Inténtalo de nuevo.",
        "ru": "Не удалось подтвердить покупку в Google Play. Попробуйте ещё раз.",
        "en": "Couldn't confirm the purchase with Google Play. Please try again.",
        "fr": "Impossible de confirmer l'achat avec Google Play. Rien n'a été débité deux fois ; réessayez.",
    }
    return Errors.Custom(
        103,
        messages.get((request.state.lang or "en")[:2], messages["en"]),
        spent_time=timestamp() - t1,
        lang=request.state.lang,
    )


@wallet_history.get("/g/s/wallet/product")
@wallet_history.get("/x{ndcId}/s/wallet/product")
@wallet_history.get("/g/s/wallet/product/master")
@wallet_history.get("/x{ndcId}/s/wallet/product/master")
async def wallet_products(
    request: Request, ndcId: int = 0, paymentType: int = PLAY_PAYMENT
):
    t1 = timestamp()
    items = coin_products() if int(paymentType) == PLAY_PAYMENT else []
    return Base.Answer(
        {"productList": items, "allItemCount": len(items)}, spent_time=timestamp() - t1
    )


@wallet_history.post("/g/s/wallet/product/purchase")
@wallet_history.post("/x{ndcId}/s/wallet/product/purchase")
@validauth_required
async def wallet_purchase(request: Request, ndcId: int = 0):
    global _indexed
    t1 = timestamp()
    uid = request.state.session["uid"]
    try:
        data = request.state.json_body
        if int(data.get("paymentType", PLAY_PAYMENT)) != PLAY_PAYMENT:
            raise ValueError("paymentType")
        sku = data.get("sku")
        coins = google_play.COINS_BY_SKU[sku]
        ctx = google_play.parse_context(data.get("paymentContext"))
        if ctx.get("productId") not in (None, sku):
            raise ValueError("productId")
        token = ctx.get("purchaseToken") or ctx.get("token")
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        users, purchases = db.get(table="Users"), db.get(table="GooglePlayPurchases")
        if not _indexed:
            await purchases.create_index("purchaseToken", unique=True)
            _indexed = True
        done = await purchases.find_one({"purchaseToken": token})
        if done:
            if done.get("uid") != uid:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            if done.get("status") in ("reversed", "crediting"):
                return _failed(request, t1)
            if done.get("sku") != sku:
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            if (
                done.get("status") == "credited"
            ):  # the phone retries until it can consume: answer OK again
                return Base.Answer(
                    {"wallet": _wallet(await users.find_one({"id": uid}))},
                    spent_time=timestamp() - t1,
                )
        try:
            info = await google_play.get_product_purchase(sku, token)
        except Exception as e:
            print(f"google play coins check uid={uid} sku={sku}: {e!r}")
            return _failed(request, t1)
        # purchaseState 0 = purchased; the account tag (if the app set it) must be this account
        if info.get("purchaseState") != 0 or info.get(
            "obfuscatedExternalAccountId"
        ) not in (None, uid):
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        row = {
            "purchaseToken": token,
            "uid": uid,
            "sku": sku,
            "coins": coins,
            "orderId": info.get("orderId"),
            "test": info.get("purchaseType") == 0,
            "status": "pending",
            "createdTime": _iso(utcnow()),
        }
        if info.get("quantity", 1) != 1:
            return _failed(request, t1)
        if not done:
            try:
                await purchases.insert_one(row)
            except DuplicateKeyError:
                pass
        current = await purchases.find_one({"purchaseToken": token})
        if not current or current.get("uid") != uid or current.get("sku") != sku:
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        if current.get("status") == "credited":
            return Base.Answer(
                {"wallet": _wallet(await users.find_one({"id": uid}))},
                spent_time=timestamp() - t1,
            )
        if current.get("status") not in ("pending", "crediting_v2"):
            return _failed(request, t1)
        await purchases.update_one(
            {"purchaseToken": token, "uid": uid, "status": "pending"},
            {"$set": {"status": "crediting_v2"}},
        )
        current = await purchases.find_one({"purchaseToken": token})
        if current.get("status") == "crediting_v2":
            if not await apply_wallet(db, uid, token, "credit", coins):
                return _failed(request, t1)
            await purchases.update_one(
                {"purchaseToken": token, "uid": uid, "status": "crediting_v2"},
                {"$set": {"status": "credited", "creditedTime": _iso(utcnow())}},
            )
        final = await purchases.find_one({"purchaseToken": token})
        if not final or final.get("status") != "credited":
            return _failed(request, t1)
        return Base.Answer(
            {"wallet": _wallet(await users.find_one({"id": uid}))},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()
