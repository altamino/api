"""Name color / profile effect (global, effect per community) and the name colors leaders attach to titles."""

from fastapi import APIRouter, Request

from helpers import cosmetics, profile_effects
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

cosmetics_router = APIRouter(route_class=CachableRoute)


async def _body(request):
    data = request.state.json_body
    if not isinstance(data, dict):
        raise ValueError("body")
    return data


@cosmetics_router.get("/g/s/cosmetics/me")
@cosmetics_router.get("/x{ndcId}/s/cosmetics/me")
@validauth_required
async def my_cosmetics(request: Request, ndcId: int = 0):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        if ndcId and not await cosmetics.is_member(db, ndcId, uid):
            return Errors.UserNotJoined(lang=request.state.lang)
        return Base.Answer(
            {"cosmetics": await cosmetics.state(db, uid, request.state.lang, ndcId)}
        )
    finally:
        db.close()


@cosmetics_router.post("/g/s/cosmetics/me")
@cosmetics_router.post("/x{ndcId}/s/cosmetics/me")
@validauth_required
async def save_my_cosmetics(request: Request, ndcId: int = 0):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        data = await _body(request)
        data.pop("timestamp", None)  # every signed request from the app carries it
        await cosmetics.save_personal(db, uid, data, ndcId)
        return Base.Answer(
            {"cosmetics": await cosmetics.state(db, uid, request.state.lang, ndcId)}
        )
    except LookupError:
        return Errors.UserNotJoined(lang=request.state.lang)
    except PermissionError:
        return Errors.NotEnoughRights(lang=request.state.lang)
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()


@cosmetics_router.post("/g/s/cosmetics/effects/{effectId}/purchase")
@cosmetics_router.post("/x{ndcId}/s/cosmetics/effects/{effectId}/purchase")
@validauth_required
async def buy_effect(request: Request, effectId: str, ndcId: int = 0):
    """Buys a store profile effect with coins (global wallet). Already owned = no charge."""
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        await profile_effects.purchase(db, uid, effectId)
        return Base.Answer(
            {"cosmetics": await cosmetics.state(db, uid, request.state.lang, ndcId)}
        )
    except LookupError:
        return Errors.InvalidRequest(lang=request.state.lang)
    except ValueError:
        return Errors.NotEnoughCoins(lang=request.state.lang)
    finally:
        db.close()


@cosmetics_router.get("/x{ndcId}/s/title-name-color")
@validauth_required
async def title_name_colors(request: Request, ndcId: int):
    """Name colors carried by titles in this community (any member can read; leaders see canManage)."""
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        manager = await cosmetics.is_manager(db, ndcId, uid)
        if not manager and not await cosmetics.is_member(db, ndcId, uid):
            return Errors.UserNotJoined(lang=request.state.lang)
        styles = await cosmetics.title_styles(db, ndcId)
        return Base.Answer(
            {
                "titleList": [dict(v, title=k) for k, v in sorted(styles.items())],
                "canManage": manager,
            }
        )
    finally:
        db.close()


@cosmetics_router.post("/x{ndcId}/s/title-name-color")
@validauth_required
async def save_title_name_color(request: Request, ndcId: int):
    """Leaders/agents (and global staff): {"title": "...", "nameStyle": {"colors": [...]}} or nameStyle null."""
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        if not await cosmetics.is_manager(db, ndcId, uid):
            return Errors.NotEnoughRights(lang=request.state.lang)
        data = await _body(request)
        if "nameStyle" not in data:
            raise ValueError("nameStyle")
        await cosmetics.set_title_style(
            db, ndcId, uid, data.get("title"), data["nameStyle"]
        )
        styles = await cosmetics.title_styles(db, ndcId)
        return Base.Answer(
            {
                "titleList": [dict(v, title=k) for k, v in sorted(styles.items())],
                "canManage": True,
            }
        )
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()


@cosmetics_router.get("/x{ndcId}/s/profile-note")
@validauth_required
async def my_note(request: Request, ndcId: int):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        if not await cosmetics.is_member(db, ndcId, uid):
            return Errors.UserNotJoined(lang=request.state.lang)
        return Base.Answer({"note": await cosmetics.get_note(db, ndcId, uid)})
    finally:
        db.close()


@cosmetics_router.post("/x{ndcId}/s/profile-note")
@validauth_required
async def save_note(request: Request, ndcId: int):
    """{"note": {"text": "...", "border": "gold" | "none"}} or {"note": null} to remove it."""
    db = await Database().init()
    try:
        data = await _body(request)
        if "note" not in data:
            raise ValueError("note")
        return Base.Answer(
            {
                "note": await cosmetics.set_note(
                    db, ndcId, request.state.session["uid"], data["note"]
                )
            }
        )
    except LookupError:
        return Errors.UserNotJoined(lang=request.state.lang)
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()
