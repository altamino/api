"""Self-service email recovery, isolated from legacy security codes."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from html import escape
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from helpers.aquarium import Blake
from helpers.config import Config
from helpers.database.mongo import Database
from helpers.database.redis import get as redis
from helpers.functions import get_hashed_ip
from helpers.imageTools import ImageTools
from helpers.processors.email import EmailProcessor
from helpers.processors.session import SessionProcessor

static_things = APIRouter()
log = logging.getLogger(__name__)
TTL = 600
EMAIL = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
}
LIMIT = """
local n=redis.call('INCR',KEYS[1])
if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end
return n<=tonumber(ARGV[2]) and 1 or 0
"""
CONSUME = """
local v=redis.call('GET',KEYS[1])
if not v then return nil end
local obj=cjson.decode(v)
if obj.digest==ARGV[1] then
 redis.call('DEL',KEYS[1])
 return v
end
obj.attempts=obj.attempts+1
local ttl=redis.call('PTTL',KEYS[1])
if obj.attempts>=5 or ttl<=0 then redis.call('DEL',KEYS[1])
else redis.call('PSETEX',KEYS[1],ttl,cjson.encode(obj)) end
return nil
"""


def digest(*parts):
    key = Config.PASSWORD_SALT
    if isinstance(key, str):
        key = key.encode()
    return hmac.new(
        key, json.dumps(parts, separators=(",", ":")).encode(), hashlib.sha256
    ).hexdigest()


class FormError(ValueError):
    pass


def form_token(action):
    stamp = str(int(time.time()))
    nonce = secrets.token_urlsafe(16)
    return stamp + "." + nonce + "." + digest("recovery-form", action, stamp, nonce)


def valid_form_token(token, action):
    if not isinstance(token, str) or not re.fullmatch(
        r"[0-9]{1,12}\.[A-Za-z0-9_-]{22}\.[a-f0-9]{64}", token
    ):
        return False
    stamp, nonce, mac = token.split(".")
    if not 0 <= time.time() - int(stamp) <= 1800:
        return False
    return hmac.compare_digest(mac, digest("recovery-form", action, stamp, nonce))


CAPTCHA_TTL = 300


def captcha_answer(token):
    return f"{int(digest('recovery-captcha-answer', token), 16) % 1000000:06d}"


def captcha_image(token):
    image, _, _ = ImageTools.generate_captcha(
        captcha_answer(token), bg_color=(240, 243, 247), text_color=(25, 34, 45)
    )
    return base64.b64encode(image.getvalue()).decode("ascii")


def valid_captcha_token(token):
    return (
        valid_form_token(token, "captcha")
        and time.time() - int(token.split(".")[0]) <= CAPTCHA_TTL
    )


async def check_captcha(data):
    token, answer = data.get("captchaToken"), data.get("captcha")
    if not valid_captcha_token(token):
        return False
    if not isinstance(answer, str) or not re.fullmatch(r"[0-9]{6}", answer.strip()):
        return False
    # A challenge is usable for one attempt, including an incorrect guess.
    # Stateless generation avoids storing challenges for every page view.
    if not await redis().set(
        "recovery:captcha-used:" + digest("captcha-use", token),
        "1",
        nx=True,
        ex=CAPTCHA_TTL + 10,
    ):
        return False
    return hmac.compare_digest(captcha_answer(token), answer.strip())


def render(request, step=1, code="", status=200, handle=""):
    lang = getattr(request.state, "recovery_lang", "")
    if lang not in ("pt", "en", "es", "fr"):
        lang = request.headers.get("accept-language", "en").lower()[:2]
    if lang not in ("pt", "en", "es", "fr"):
        lang = "en"
    words = {
        "pt": [
            "Recuperar senha",
            "E-mail vinculado à conta",
            "Enviar código",
            "Crie sua nova senha",
            "Se houver uma conta vinculada, confira seu e-mail e spam. O código vence em 10 minutos.",
            "Código de 6 dígitos",
            "Nova senha",
            "Confirme sua senha",
            "Redefinir senha",
            "Voltar / solicitar outro código",
            "Senha redefinida!",
            "Volte ao Altamino e entre com sua nova senha.",
            "Informe um e-mail válido.",
            "Código inválido, expirado ou já usado.",
            "Escolha uma senha de 8 a 128 caracteres.",
            "Muitas tentativas. Aguarde e tente novamente.",
            "Serviço indisponível. Tente novamente.",
            "As senhas não coincidem.",
        ],
        "en": [
            "Reset password",
            "Account email",
            "Send code",
            "Choose a new password",
            "If the account exists, check your email and spam. The code expires in 10 minutes.",
            "6-digit code",
            "New password",
            "Confirm password",
            "Reset password",
            "Back / request another code",
            "Password reset!",
            "Return to Altamino and sign in with your new password.",
            "Enter a valid email.",
            "Invalid, expired or used code.",
            "Choose a password of 8 to 128 characters.",
            "Too many attempts. Please wait.",
            "Service unavailable. Try again.",
            "Passwords do not match.",
        ],
        "es": [
            "Recuperar contraseña",
            "Correo vinculado a la cuenta",
            "Enviar código",
            "Elige una nueva contraseña",
            "Si existe la cuenta, revisa tu correo y spam. El código caduca en 10 minutos.",
            "Código de 6 dígitos",
            "Nueva contraseña",
            "Confirma la contraseña",
            "Restablecer contraseña",
            "Volver / solicitar otro código",
            "¡Contraseña restablecida!",
            "Vuelve a Altamino e inicia sesión con tu nueva contraseña.",
            "Introduce un correo válido.",
            "Código inválido, caducado o utilizado.",
            "Elige una contraseña de 8 a 128 caracteres.",
            "Demasiados intentos. Espera.",
            "Servicio no disponible. Inténtalo otra vez.",
            "Las contraseñas no coinciden.",
        ],
        "fr": [
            "Réinitialiser le mot de passe",
            "E-mail associé au compte",
            "Envoyer le code",
            "Choisissez un nouveau mot de passe",
            "Si le compte existe, vérifiez votre e-mail et vos spams. Le code expire dans 10 minutes.",
            "Code à 6 chiffres",
            "Nouveau mot de passe",
            "Confirmez le mot de passe",
            "Réinitialiser le mot de passe",
            "Retour / demander un autre code",
            "Mot de passe réinitialisé !",
            "Revenez sur Altamino et connectez-vous avec votre nouveau mot de passe.",
            "Saisissez un e-mail valide.",
            "Code invalide, expiré ou déjà utilisé.",
            "Choisissez un mot de passe de 8 à 128 caractères.",
            "Trop de tentatives. Veuillez patienter.",
            "Service indisponible. Réessayez.",
            "Les mots de passe ne correspondent pas.",
        ],
    }[lang]
    w = [escape(x) for x in words]
    errors = dict(
        zip(
            (
                "invalid_email",
                "invalid_code",
                "invalid_password",
                "rate_limit",
                "unavailable",
                "mismatch",
            ),
            w[12:],
        )
    )
    common = '<input type="hidden" name="lang" value="' + lang + '">'
    errors["invalid_request"] = {
        "pt": "Reabra a página de recuperação e tente novamente.",
        "en": "Reopen the recovery page and try again.",
        "es": "Vuelve a abrir la página de recuperación e inténtalo otra vez.",
        "fr": "Rouvrez la page de récupération et réessayez.",
    }[lang]
    errors["invalid_captcha"] = {
        "pt": "CAPTCHA incorreto ou expirado. Digite os números da nova imagem.",
        "en": "Incorrect or expired CAPTCHA. Enter the numbers in the new image.",
        "es": "CAPTCHA incorrecto o caducado. Escribe los números de la nueva imagen.",
        "fr": "CAPTCHA incorrect ou expiré. Saisissez les chiffres de la nouvelle image.",
    }[lang]
    action = "complete" if step == 2 else "request"
    common += (
        '<input type="hidden" name="formToken" value="' + form_token(action) + '">'
    )
    if step == 2 and re.fullmatch(r"[A-Za-z0-9_-]{43}", handle):
        content = f'<h1>{w[3]}</h1><p>{w[4]}</p><form method="post" action="/static/reset-password/complete">{common}<input type="hidden" name="challenge" value="{handle}"><label>{w[5]}<input name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{{6}}" maxlength="6" required></label><label>{w[6]}<input type="password" name="password" autocomplete="new-password" minlength="8" maxlength="128" required></label><label>{w[7]}<input type="password" name="confirm" autocomplete="new-password" minlength="8" maxlength="128" required></label><button type="submit">{w[8]}</button></form><a href="/static/?lang={lang}">{w[9]}</a>'
    elif step == 3:
        content = f"<h1>{w[10]}</h1><p>{w[11]}</p>"
    else:
        ct = form_token("captcha")
        image = captcha_image(ct)
        label = {
            "pt": "Verificação de segurança",
            "en": "Security verification",
            "es": "Verificación de seguridad",
            "fr": "Vérification de sécurité",
        }[lang]
        hint = {
            "pt": "Digite os 6 números da imagem.",
            "en": "Enter the 6 numbers in the image.",
            "es": "Escribe los 6 números de la imagen.",
            "fr": "Saisissez les 6 chiffres de l'image.",
        }[lang]
        refresh = {
            "pt": "Trocar imagem",
            "en": "New image",
            "es": "Cambiar imagen",
            "fr": "Nouvelle image",
        }[lang]
        email = escape(getattr(request.state, "recovery_email", ""), quote=True)
        content = f'<h1>{w[0]}</h1><form method="post" action="/static/reset-password/request">{common}<label>{w[1]}<input id="email" name="email" type="email" autocomplete="email" maxlength="254" value="{email}" required></label><div class="captcha"><label for="captcha">{label}</label><img class="captcha-image" src="data:image/jpeg;base64,{image}" alt="{label}" width="500" height="100"><small>{hint}</small><a href="/static/?lang={lang}">{refresh}</a><input type="hidden" name="captchaToken" value="{ct}"><input id="captcha" name="captcha" type="text" inputmode="numeric" autocomplete="off" maxlength="6" pattern="[0-9]{{6}}" required></div><button type="submit">{w[2]}</button></form>'
    page = Path("/app/templates/change_password.html").read_text(encoding="utf-8")
    page = (
        page.replace("{{LANG}}", lang)
        .replace("{{CONTENT}}", content)
        .replace("{{MESSAGE}}", errors.get(code, ""))
    )
    return HTMLResponse(page, status_code=status, headers=HEADERS)


def result(request, code, status=200, **kw):
    if getattr(request.state, "recovery_form", False):
        handle = kw.get("challenge", getattr(request.state, "recovery_handle", ""))
        step = 3 if code == "changed" else 2 if handle else 1
        return render(request, step, code, status, handle)
    return JSONResponse({"result": code, **kw}, status_code=status, headers=HEADERS)


async def allowed(key, seconds, limit):
    return bool(await redis().eval(LIMIT, 1, "recovery:limit:" + key, seconds, limit))


async def body(request):
    ct = request.headers.get("content-type", "").split(";")[0].strip().lower()
    request.state.recovery_form = ct == "application/x-www-form-urlencoded"
    if ct not in ("application/json", "application/x-www-form-urlencoded"):
        raise FormError()
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise FormError()
    origin = request.headers.get("origin")
    if origin and origin not in ("https://service.altamino.top", "null"):
        raise FormError()
    if origin == "null" and not request.state.recovery_form:
        raise FormError()
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 4096:
            raise ValueError()
    if request.state.recovery_form:
        fields = parse_qs(
            data.decode("utf-8"),
            keep_blank_values=True,
            max_num_fields=8,
            strict_parsing=True,
        )
        if any(len(v) != 1 for v in fields.values()):
            raise ValueError()
        obj = {k: v[0] for k, v in fields.items()}
        request.state.recovery_lang = obj.get("lang", "")
        if not valid_form_token(
            obj.get("formToken"), request.url.path.rsplit("/", 1)[-1]
        ):
            raise FormError()
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", obj.get("challenge", "")):
            request.state.recovery_handle = obj["challenge"]
    else:
        obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError()
    return obj


@static_things.get("/static")
@static_things.get("/static/")
@static_things.get("/reset-password")
async def static_catcher(request: Request):
    request.state.recovery_lang = request.query_params.get("lang", "")
    return render(request)


@static_things.post("/static/reset-password/request")
async def request_reset(request: Request):
    try:
        data = await body(request)
        email = data.get("email")
        if not isinstance(email, str):
            raise ValueError()
        email = email.strip().lower()
        if len(email) > 254 or not EMAIL.fullmatch(email):
            raise ValueError()
    except FormError:
        log.info("Password recovery form rejected (request metadata or expired form)")
        return result(request, "invalid_request", 400)
    except (ValueError, TypeError, UnicodeError):
        return result(request, "invalid_email", 400)
    if not Config.ENABLE_EMAIL:
        return result(request, "unavailable", 503)
    try:
        ip = digest("ip", get_hashed_ip(request))
        request.state.recovery_email = email
        if not await allowed("captcha:" + ip, 3600, 60):
            return result(request, "rate_limit", 429)
        if not await check_captcha(data):
            return result(request, "invalid_captcha", 400)
        ek = digest("email", email)
        if not await allowed("ip:" + ip, 3600, 20):
            return result(request, "rate_limit", 429)
        if not await allowed("email:" + ek, 3600, 5):
            return result(request, "rate_limit", 429)
        if not await redis().set("recovery:cooldown:" + ek, "1", nx=True, ex=60):
            return result(request, "rate_limit", 429)
        handle = secrets.token_urlsafe(32)
        # Never reveal whether this address belongs to an account.
        db = await Database().init()
        try:
            rows = (
                await db.get(table="Users")
                .find(
                    {
                        "email": {
                            "$regex": "^" + re.escape(email) + "$",
                            "$options": "i",
                        }
                    },
                    {"id": 1, "email": 1, "passwordHash": 1, "status": 1},
                )
                .limit(2)
                .to_list(length=2)
            )
        finally:
            db.close()
        if (
            len(rows) == 1
            and rows[0].get("status", 0) not in (5, 9, 10)
            and isinstance(rows[0].get("passwordHash"), str)
        ):
            row = rows[0]
            code = f"{secrets.randbelow(1000000):06d}"
            rec = {
                "uid": row["id"],
                "email": row["email"],
                "version": digest("password", row["passwordHash"]),
                "digest": digest("code", handle, code),
                "attempts": 0,
            }
            sent = await asyncio.to_thread(
                EmailProcessor.SendEmail,
                receiver=row["email"],
                subject="Altamino - Password recovery",
                html=f"<h2>Altamino</h2><p>Your password recovery code / Seu codigo de recuperacao / Tu codigo de recuperacion:</p><h1>{code}</h1><p>Valid for 10 minutes. Never share this code. If you did not request it, ignore this email.</p>",
                text=f"Altamino recovery code: {code}. Valid for 10 minutes. Never share this code.",
            )
            if sent:
                await redis().set(
                    "recovery:challenge:" + handle, json.dumps(rec), ex=TTL
                )
            else:
                log.warning("Password recovery email delivery failed")
        return result(request, "sent", challenge=handle)
    except Exception:
        log.warning("Password recovery request unavailable")
        return result(request, "unavailable", 503)


@static_things.post("/static/reset-password/complete")
async def complete_reset(request: Request):
    try:
        data = await body(request)
        handle, code, password = (
            data.get("challenge"),
            data.get("code"),
            data.get("password"),
        )
        if not all(isinstance(v, str) for v in (handle, code, password)):
            raise ValueError()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", handle) or not re.fullmatch(
            r"[0-9]{6}", code
        ):
            raise ValueError()
        if getattr(request.state, "recovery_form", False) and password != data.get(
            "confirm"
        ):
            return result(request, "mismatch", 400)
        if (
            not 8 <= len(password) <= 128
            or not password.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in password)
        ):
            return result(request, "invalid_password", 400)
    except FormError:
        return result(request, "invalid_request", 400)
    except (ValueError, TypeError, UnicodeError):
        return result(request, "invalid_code", 400)
    if not Config.ENABLE_EMAIL:
        return result(request, "unavailable", 503)
    try:
        if not await allowed(
            "complete:" + digest("ip", get_hashed_ip(request)), 600, 50
        ):
            return result(request, "rate_limit", 429)
        raw = await redis().eval(
            CONSUME, 1, "recovery:challenge:" + handle, digest("code", handle, code)
        )
        if not raw:
            return result(request, "invalid_code", 400)
        rec = json.loads(raw)
        db = await Database().init()
        try:
            users = db.get(table="Users")
            query = {
                "id": rec["uid"],
                "email": rec["email"],
                "status": {"$nin": [5, 9, 10]},
            }
            row = await users.find_one(query, {"passwordHash": 1})
            if not row or not hmac.compare_digest(
                rec["version"], digest("password", row.get("passwordHash"))
            ):
                return result(request, "invalid_code", 400)
            query["passwordHash"] = row["passwordHash"]
            new_hash = Blake(
                data="0 " + password, key=Config.PASSWORD_SALT, digest_size=64
            ).hash
            updated = await users.update_one(
                query, {"$set": {"passwordHash": new_hash}}
            )
            if updated.matched_count != 1:
                return result(request, "invalid_code", 400)
        finally:
            db.close()
        try:
            await SessionProcessor.EndAllByUser(rec["uid"])
        except Exception:
            log.error("Password changed; session revocation failed")
        return result(request, "changed")
    except Exception:
        log.warning("Password recovery completion unavailable")
        return result(request, "unavailable", 503)


@static_things.get("/static/billing/coins_{amount}.png", include_in_schema=False)
async def billing_coin_icon(amount: int):
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    if amount not in (100, 300, 700, 1500, 3500):
        raise HTTPException(status_code=404)
    return FileResponse(
        f"/app/billing-icons/coins_{amount}.png",
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


# Public base prices only; no account or purchase information.
_billing_price_cache = {}
_billing_price_updated = 0.0
_billing_price_lock = asyncio.Lock()


@static_things.get("/static/billing/prices/{country}", include_in_schema=False)
async def billing_catalog_prices(country: str):
    from helpers import google_play as play

    country = country.upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        return JSONResponse({"prices": {}}, status_code=400)
    global _billing_price_cache, _billing_price_updated
    async with _billing_price_lock:
        if time.monotonic() - _billing_price_updated >= 60 or not _billing_price_cache:
            try:
                coins, subs = await asyncio.gather(
                    play._call("GET", "oneTimeProducts"),
                    play._call("GET", "subscriptions"),
                )
                table = {}
                for p in coins.get("oneTimeProducts", []):
                    sku = p.get("productId")
                    if sku not in play.COINS_BY_SKU:
                        continue
                    for opt in p.get("purchaseOptions", []):
                        if (
                            opt.get("state") != "ACTIVE"
                            or opt.get("purchaseOptionId") != "buy"
                        ):
                            continue
                        for cfg in opt.get("regionalPricingAndAvailabilityConfigs", []):
                            if cfg.get("availability") == "AVAILABLE" and cfg.get(
                                "price"
                            ):
                                table.setdefault(cfg["regionCode"], {})[sku] = {
                                    "option": "buy",
                                    "price": cfg["price"],
                                }
                expected = {
                    "altamino.aminoplus.1m": "monthly",
                    "altamino.aminoplus.3m": "quarterly",
                    "altamino.aminoplus.12m": "yearly",
                }
                for p in subs.get("subscriptions", []):
                    sku = p.get("productId")
                    if sku not in expected:
                        continue
                    for plan in p.get("basePlans", []):
                        if (
                            plan.get("state") != "ACTIVE"
                            or plan.get("basePlanId") != expected[sku]
                        ):
                            continue
                        for cfg in plan.get("regionalConfigs", []):
                            if cfg.get("newSubscriberAvailability") and cfg.get(
                                "price"
                            ):
                                table.setdefault(cfg["regionCode"], {})[sku] = {
                                    "option": plan["basePlanId"],
                                    "price": cfg["price"],
                                }
                _billing_price_cache = table
                _billing_price_updated = time.monotonic()
            except Exception:
                # Never publish an expired cached price as current.
                return JSONResponse(
                    {"prices": {}},
                    status_code=503,
                    headers={"Cache-Control": "no-store"},
                )
    return JSONResponse(
        {"prices": _billing_price_cache.get(country, {})},
        headers={"Cache-Control": "no-store"},
    )


@static_things.get("/static/billing/history/{name}.png", include_in_schema=False)
async def billing_history_icon(name: str):
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    if name not in ("refund", "chargeback", "spent", "bonus", "plus"):
        raise HTTPException(status_code=404)
    return FileResponse(
        f"/app/billing-history-icons/{name}.png",
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


# Public, immutable cover for native Project Team link snippets.
from functools import lru_cache


@lru_cache(maxsize=1)
def _project_cover():
    from io import BytesIO

    from PIL import Image, ImageDraw

    image = Image.new("RGB", (480, 270), "#19252d")
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((166, 62, 314, 210), radius=34, fill="#16a89d")
    d.polygon(
        [
            (240, 88),
            (282, 105),
            (277, 151),
            (264, 172),
            (240, 189),
            (216, 172),
            (203, 151),
            (198, 105),
        ],
        fill="#ffffff",
    )
    d.line([(218, 135), (234, 151), (263, 119)], fill="#16a89d", width=9, joint="curve")
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


@static_things.get("/static/project/embed-cover.png", include_in_schema=False)
async def project_embed_cover():
    from fastapi.responses import Response

    return Response(
        _project_cover(),
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )
