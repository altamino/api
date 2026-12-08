"""Amino+ switches (helpers/plus_switch.py): the team locks/unlocks each A+ feature, live, without an app update.

GET  /g/s/altteam/plus-features                 -> {featureList: [{key, name, plusOnly, default}]}   (global staff)
POST /g/s/altteam/plus-features  {key, plusOnly} -> sets one switch (global staff, audited)
GET  /g/s/plus-features                          -> {features: {key: plusOnly}}  (for the apps)
"""

from time import time as timestamp

from fastapi import APIRouter, Request

from helpers import plus_switch
from helpers.database.mongo import Database
from helpers.routers.cachable import CachableRoute
from objects import Base, Errors
from routers.altteam import _audit_event as _audit
from routers.altteam import _now, _staff

plus_switches = APIRouter()
plus_switches.route_class = CachableRoute


@plus_switches.get("/g/s/altteam/plus-features")
async def list_switches(request: Request):
    t1 = timestamp()
    db = await Database().init()
    try:
        uid, err = await _staff(request, db)
        if err:
            return err
        return Base.Answer(
            {"featureList": await plus_switch.listing(request.state.lang)},
            spent_time=timestamp() - t1,
        )
    finally:
        db.close()


@plus_switches.post("/g/s/altteam/plus-features")
async def set_switch(request: Request):
    t1 = timestamp()
    try:
        data = request.state.json_body
        key, value = data["key"], data["plusOnly"]
        if key not in plus_switch.FEATURES or not isinstance(value, bool):
            raise ValueError
    except Exception:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        uid, err = await _staff(request, db)
        if err:
            return err
        await db.get(table=plus_switch.TABLE).update_one(
            {"key": key},
            {
                "$set": {
                    "key": key,
                    "plusOnly": value,
                    "modifiedTime": _now(),
                    "modifiedBy": uid,
                }
            },
            upsert=True,
        )
        await _audit(db, uid, "plus_feature", None, key=key, plusOnly=value)
    finally:
        db.close()
    return Base.Answer(
        {"featureList": await plus_switch.listing(request.state.lang)},
        spent_time=timestamp() - t1,
    )


@plus_switches.get("/g/s/plus-features/me")
async def my_access(request: Request):
    """What the signed-in user may use now: {access: {feature: bool}} (free feature or has Amino+)."""
    t1 = timestamp()
    session = request.state.session
    if not session.get("validsession"):
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    db = await Database().init()
    try:
        user = (
            await db.get(table="Users").find_one(
                {"id": session["uid"]}, plus_switch.PLUS_FIELDS
            )
            or {}
        )
    finally:
        db.close()
    access = {k: await plus_switch.allowed(user, k) for k in plus_switch.FEATURES}
    return Base.Answer(
        {"access": access, "note": {"access": access}}, spent_time=timestamp() - t1
    )


@plus_switches.get("/g/s/plus-features")
async def public_switches(request: Request):
    t1 = timestamp()
    await plus_switch.reload()
    return Base.Answer(
        {"features": {k: plus_switch.plus_only(k) for k in plus_switch.FEATURES}},
        spent_time=timestamp() - t1,
    )
