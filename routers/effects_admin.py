"""AltTeam profile-effects store (global staff only); no delete: hide with status 1 instead."""

from time import time as timestamp

from fastapi import APIRouter, Request

from helpers import profile_effects
from helpers.database.mongo import Database
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from objects.types import UserRole

effects_admin = APIRouter()
effects_admin.route_class = CachableRoute


async def _staff(db, uid):
    user = (
        await db.get(table="Users").find_one({"id": uid}, {"role": 1}) if uid else None
    )
    return bool(user and UserRole.is_global_staff(user.get("role", 0)))


async def _body(request):
    data = request.state.json_body
    if not isinstance(data, dict):
        raise ValueError("body")
    data.pop("timestamp", None)
    return data


@effects_admin.get("/g/s/altteam/altstore/profile-effect")
async def list_effects(request: Request):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _staff(db, request.state.session.get("uid")):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        return Base.Answer(
            {"profileEffectList": await profile_effects.staff_list(db)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@effects_admin.post("/g/s/altteam/altstore/profile-effect")
async def create_effect(request: Request):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _staff(db, request.state.session.get("uid")):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        effect = await profile_effects.staff_create(db, await _body(request))
        return Base.Answer({"profileEffect": effect}, spent_time=timestamp() - t1)
    except (ValueError, TypeError, LookupError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@effects_admin.post("/g/s/altteam/altstore/profile-effect/reorder")
async def reorder_effects(request: Request):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _staff(db, request.state.session.get("uid")):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await profile_effects.staff_reorder(db, (await _body(request)).get("ids"))
        return Base.Answer(spent_time=timestamp() - t1)
    except (ValueError, TypeError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()


@effects_admin.post("/g/s/altteam/altstore/profile-effect/{effectId}/edit")
async def edit_effect(request: Request, effectId: str):
    t1 = timestamp()
    db = await Database().init()
    try:
        if not await _staff(db, request.state.session.get("uid")):
            return Errors.NotEnoughRights(timestamp() - t1, lang=request.state.lang)
        await profile_effects.staff_edit(db, effectId, await _body(request))
        return Base.Answer(spent_time=timestamp() - t1)
    except (ValueError, TypeError, LookupError):
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    finally:
        db.close()
