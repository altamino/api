"""Roleplay personas (from the global or a community profile) and chat RPG mode."""

from fastapi import APIRouter, Request

from helpers import chat_persona as personas
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors

chat_persona = APIRouter(route_class=CachableRoute)


async def _body(request):
    data = request.state.json_body
    if not isinstance(data, dict):
        raise ValueError("body")
    return data


@chat_persona.get("/g/s/chat-persona")
@chat_persona.get("/x{ndcId}/s/chat-persona")
@validauth_required
async def my_personas(request: Request, ndcId: int = 0):
    """Global: the whole library. Community: the ones usable there (everywhere + this community)."""
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        if ndcId and not await personas.is_member(db, ndcId, uid):
            return Errors.UserNotJoined(lang=request.state.lang)
        return Base.Answer(
            {
                "personaList": await personas.mine(db, uid, ndcId),
                "limit": personas.MAX_PERSONAS,
            }
        )
    finally:
        db.close()


@chat_persona.get("/g/s/chat-persona/{personaId}")
@chat_persona.get("/x{ndcId}/s/chat-persona/{personaId}")
@validauth_required
async def get_persona(request: Request, personaId: str, ndcId: int = 0):
    db = await Database().init()
    try:
        if ndcId and not await personas.is_member(
            db, ndcId, request.state.session["uid"]
        ):
            return Errors.UserNotJoined(lang=request.state.lang)
        persona = await personas.one(db, personaId, ndcId)
        return (
            Base.Answer({"persona": persona})
            if persona
            else Errors.DataNotExist(lang=request.state.lang)
        )
    finally:
        db.close()


@chat_persona.post("/g/s/chat-persona")
@chat_persona.post("/g/s/chat-persona/{personaId}")
@chat_persona.post("/x{ndcId}/s/chat-persona")
@chat_persona.post("/x{ndcId}/s/chat-persona/{personaId}")
@validauth_required
async def save_persona(request: Request, personaId: str = None, ndcId: int = 0):
    """Body may carry "ndcId": 0 = every community, or one community the author belongs to (default 0)."""
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        if ndcId and not await personas.is_member(db, ndcId, uid):
            return Errors.UserNotJoined(lang=request.state.lang)
        persona_id = await personas.save(db, uid, personaId, await _body(request))
        return Base.Answer(
            {
                "persona": await personas.one(db, persona_id),
                "personaList": await personas.mine(db, uid, ndcId),
            }
        )
    except LookupError:
        return Errors.DataNotExist(lang=request.state.lang)
    except PermissionError:
        return Errors.UserNotJoined(lang=request.state.lang)
    except OverflowError:
        return Errors.TooManyRequest(lang=request.state.lang)
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()


@chat_persona.delete("/g/s/chat-persona/{personaId}")
@chat_persona.delete("/x{ndcId}/s/chat-persona/{personaId}")
@validauth_required
async def delete_persona(request: Request, personaId: str, ndcId: int = 0):
    db = await Database().init()
    try:
        uid = request.state.session["uid"]
        await personas.delete(db, uid, personaId, ndcId)
        return Base.Answer({"personaList": await personas.mine(db, uid, ndcId)})
    except LookupError:
        return Errors.DataNotExist(lang=request.state.lang)
    except PermissionError:
        return Errors.NotEnoughRights(lang=request.state.lang)
    finally:
        db.close()


@chat_persona.post("/x{ndcId}/s/chat/thread/{chatId}/rpg-mode")
@validauth_required
async def rpg_mode(request: Request, ndcId: int, chatId: str):
    db = await Database().init()
    try:
        enabled = await personas.set_rpg_mode(
            db,
            ndcId,
            request.state.session["uid"],
            chatId,
            (await _body(request)).get("enabled"),
        )
        return Base.Answer({"threadId": chatId, "rpgMode": enabled})
    except LookupError:
        return Errors.DataNotExist(lang=request.state.lang)
    except PermissionError:
        return Errors.NotEnoughRights(lang=request.state.lang)
    except (ValueError, TypeError):
        return Errors.InvalidRequest(lang=request.state.lang)
    finally:
        db.close()
