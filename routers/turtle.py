import logging

from cloudstile import AsyncTurnstile
from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

from helpers.config import Config
from helpers.decorators.turtlelimit import CAPTCHA_TTL
from helpers.processors.cache import CacheProcessor
from objects.turtle import TurtleAnswers

turtle = APIRouter()
turnstile = AsyncTurnstile(Config.TURNSTILE_TOKEN)
templates = Jinja2Templates(directory="templates")
logger = logging.getLogger(__name__)

# only this path segment is interpolated; anything else is rejected
ALLOWED_WHY = {None, "email"}


# serve the captcha page
@turtle.get("/turtle/hello")
@turtle.get("/turtle/hello/{why}")
async def turnstile_page(
    request: Request, inspector: str | None = None, why: str | None = None
):
    if why not in ALLOWED_WHY:
        return templates.TemplateResponse(request=request, name="error.html")
    if inspector:
        return templates.TemplateResponse(
            request=request,
            name="captcha.html",
            context={"inspector": inspector, "why": f"/{why}" if why else ""},
        )
    return templates.TemplateResponse(request=request, name="error.html")


# validate the captcha
@turtle.post("/turtle/validate")
@turtle.post("/turtle/validate/{why}")
async def turnstile_validation(request: Request, why: str | None = None):
    try:
        data = await request.json()
        token = data["turtle"]
        inspector = data["inspector"]
        if not isinstance(token, str) or not isinstance(inspector, str):
            return TurtleAnswers.ERR("Invalid captcha request.")
    except Exception:
        return TurtleAnswers.ERR("Invalid captcha request.")

    try:
        response = await turnstile.validate(token)
    except Exception:
        logger.warning("turnstile: siteverify request failed", exc_info=True)
        return TurtleAnswers.ERR("Captcha verification is unavailable.")
    # a rejected token must not pass just because cdata matches
    if not getattr(response, "success", False) or response.cdata != inspector:
        # log the cause; otherwise every failure looks the same
        logger.warning(
            "turnstile: token rejected (inspector=%s, success=%s, cdata=%r, errors=%s)",
            inspector,
            getattr(response, "success", None),
            getattr(response, "cdata", None),
            getattr(response, "error_codes", None),
        )
        return TurtleAnswers.ERR("Captcha verification failed.")

    # Turnstile already proved the token and that it was minted for this exact
    # inspector (cdata), so the inspector is trustworthy. Clearing a case that
    # is already gone (expired, or solved twice) must be a no-op, not an error;
    # otherwise a slow or duplicate solve leaves the client stuck on the
    # "captcha does not work" page until the cooldown expires.
    if why == "email":
        await CacheProcessor.Update(
            inspector, value="OK", prefix="turtlelimiter:", expiring_after=CAPTCHA_TTL
        )
    else:
        await CacheProcessor.Delete(inspector, prefix="turtlelimiter:")

    return TurtleAnswers.OK()
