from cloudstile import AsyncTurnstile
from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

from helpers.config import Config
from helpers.processors.cache import CacheProcessor
from objects.turtle import TurtleAnswers

turtle = APIRouter()
turnstile = AsyncTurnstile(Config.TURNSTILE_TOKEN)
templates = Jinja2Templates(directory="templates")

# The only path segment ever interpolated into the captcha page. Anything else is
# rejected instead of being echoed into the JavaScript.
ALLOWED_WHY = {None, "email"}


# GET /turtle/hello - serve the captcha page
@turtle.get("/turtle/hello")
@turtle.get("/turtle/hello/{why}")
async def turnstile_page(request: Request, inspector: str = None, why: str = None):
    if why not in ALLOWED_WHY:
        return templates.TemplateResponse(request=request, name="error.html")
    if inspector:
        return templates.TemplateResponse(
            request=request,
            name="captcha.html",
            context={"inspector": inspector, "why": f"/{why}" if why else ""},
        )
    return templates.TemplateResponse(request=request, name="error.html")


# POST /turtle/validate - validate the captcha
@turtle.post("/turtle/validate")
@turtle.post("/turtle/validate/{why}")
async def turnstile_validation(request: Request, why: str = None):
    try:
        data = await request.json()
        token = data["turtle"]
        inspector = data["inspector"]
        if not isinstance(token, str) or not isinstance(inspector, str):
            raise ValueError
    except Exception:
        return TurtleAnswers.ERR("Invalid captcha request.")

    try:
        response = await turnstile.validate(token)
    except Exception:
        return TurtleAnswers.ERR("Captcha verification is unavailable.")
    # A rejected token must not pass just because cdata happens to match.
    if not getattr(response, "success", False) or response.cdata != inspector:
        return TurtleAnswers.ERR("Captcha verification failed.")

    cached = await CacheProcessor.Get(inspector, prefix="turtlelimiter:")
    if cached is None:
        return TurtleAnswers.ERR("This inspector is not working on this case.")

    if why == "email":
        await CacheProcessor.Update(
            inspector, value="OK", prefix="turtlelimiter:", expiring_after=300
        )
    else:
        await CacheProcessor.Delete(inspector, prefix="turtlelimiter:")

    return TurtleAnswers.OK()
