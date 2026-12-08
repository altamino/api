"""Staff-only Discover module editor; one revisioned document per language."""

import re

from fastapi import Request
from pymongo.errors import DuplicateKeyError

from helpers import discover_spotlight as spotlight
from helpers.community_ranking import public_filter
from helpers.config import Config
from helpers.database.mongo import Database
from helpers.discover_engine import (
    CHAT_MODES,
    COMM_MODES,
    LEGACY,
    TABLE,
    eligible_room,
    settings,
)
from objects import Base, Errors
from routers.altteam import COIN_ROLES, _staff
from routers.altteam import _audit_event as _audit
from routers.altteam import altteam as gap_altteam

BASE = "/g/s/altteam/discover/modules"


def invalid():
    return Errors.InvalidRequest()


@gap_altteam.get(BASE)
async def list_modules(request: Request, segment: str = "pt"):
    db = await Database().init()
    try:
        _, err = await _staff(request, db, COIN_ROLES)
        if err:
            return err
        if segment not in Config.LANG_SEGMENTS:
            return invalid()
        modules, revision = await settings(db, segment)
        return Base.Answer(dict(modules=modules, revision=revision, segment=segment))
    finally:
        db.close()


@gap_altteam.post(BASE)
async def save_modules(request: Request):
    db = await Database().init()
    try:
        actor, err = await _staff(request, db, COIN_ROLES)
        if err:
            return err
        data = request.state.json_body
        if not isinstance(data, dict):
            return invalid()
        lang = data.get("segment")
        rev = data.get("revision")
        items = data.get("modules")
        if (
            lang not in Config.LANG_SEGMENTS
            or type(rev) != int
            or rev < 0
            or not isinstance(items, list)
            or len(items) > 20
        ):
            return invalid()
        clean = []
        seen = set()
        for row in items:
            if not isinstance(row, dict):
                return invalid()
            k = row.get("key")
            mode = row.get("mode")
            title = row.get("title")
            enabled = row.get("enabled")
            pins = row.get("pinned", [])
            if (
                not isinstance(k, str)
                or not re.fullmatch(r"[a-z0-9_]{1,60}", k)
                or k in seen
            ):
                return invalid()
            if k in LEGACY:
                if mode != ("general" if k == "recommended" else k):
                    return invalid()
            elif mode not in (*COMM_MODES, *CHAT_MODES, *spotlight.MODES):
                return invalid()
            if (
                not isinstance(title, str)
                or len(title) > 80
                or (k not in LEGACY and not title.strip())
                or type(enabled) != bool
                or not isinstance(pins, list)
                or len(pins) > 30
            ):
                return invalid()
            seen.add(k)
            valid = []
            if mode == "manual_community":
                for ndc in pins:
                    if type(ndc) != int or ndc <= 0:
                        return invalid()
                    if not await db.get(table="Communities").find_one(
                        public_filter(lang) | {"id": ndc}, {"id": 1}
                    ):
                        return invalid()
                    if ndc not in valid:
                        valid.append(ndc)
            elif mode == "manual_chat":
                for p in pins:
                    if not isinstance(p, dict):
                        return invalid()
                    ndc = p.get("ndcId")
                    tid = p.get("threadId")
                    if not isinstance(tid, str) or not re.fullmatch(
                        r"[a-fA-F0-9-]{36}", tid
                    ):
                        return invalid()
                    room = await eligible_room(db, actor, lang, ndc, tid)
                    if not room or room[0].get("publishToGlobal") != 1:
                        return invalid()
                    ptr = {"ndcId": ndc, "threadId": tid}
                    if ptr not in valid:
                        valid.append(ptr)
            elif mode == "manual_post":
                for pin in pins:
                    if not isinstance(pin, dict):
                        return invalid()
                    ndc, bid = pin.get("ndcId"), pin.get("blogId")
                    starts, ends = pin.get("startsAt", 0), pin.get("endsAt", 0)
                    if (
                        type(starts) != int
                        or type(ends) != int
                        or starts < 0
                        or ends < 0
                        or (ends and ends <= starts)
                    ):
                        return invalid()
                    if not await spotlight.eligible(db, lang, ndc, bid, actor):
                        return invalid()
                    ptr = dict(ndcId=ndc, blogId=bid, startsAt=starts, endsAt=ends)
                    if not any(x["ndcId"] == ndc and x["blogId"] == bid for x in valid):
                        valid.append(ptr)
            elif pins:
                return invalid()
            clean.append(
                dict(
                    key=k, mode=mode, title=title.strip(), enabled=enabled, pinned=valid
                )
            )
        if not set(LEGACY).issubset(seen):
            return invalid()
        table = db.get(table=TABLE)
        try:
            result = await table.update_one(
                {"_id": lang, "revision": rev},
                {
                    "$set": {"modules": clean, "schemaVersion": 2},
                    "$inc": {"revision": 1},
                },
                upsert=rev == 0,
            )
        except DuplicateKeyError:
            return invalid()
        if not result.modified_count and result.upserted_id is None:
            return invalid()
        await _audit(
            db,
            actor,
            "discover_modules_update",
            segment=lang,
            revision=rev + 1,
            moduleCount=len(clean),
        )
        return Base.Answer({"modules": clean, "revision": rev + 1})
    finally:
        db.close()


@gap_altteam.get(BASE + "/candidates")
async def candidates(
    request: Request, segment: str, kind: str = "community", q: str = "", ndcId: int = 0
):
    db = await Database().init()
    try:
        actor, err = await _staff(request, db, COIN_ROLES)
        if err:
            return err
        if segment not in Config.LANG_SEGMENTS or kind not in (
            "community",
            "chat",
            "post",
        ):
            return invalid()
        rx = {"$regex": re.escape(q.strip()[:100]), "$options": "i"}
        if kind == "community":
            query = public_filter(segment)
            if q:
                query["$or"] = [{"name": rx}, {"aminoId": rx}] + (
                    [{"id": int(q)}] if q.isdigit() and len(q) < 11 else []
                )
            rows = (
                await db.get(table="Communities")
                .find(query, {"id": 1, "name": 1, "icon": 1, "membersCount": 1})
                .sort("membersCount", -1)
                .limit(50)
                .to_list(50)
            )
            return Base.Answer(
                {
                    "items": [
                        {
                            "ndcId": r["id"],
                            "title": r.get("name"),
                            "icon": r.get("icon"),
                            "members": r.get("membersCount", 0),
                        }
                        for r in rows
                    ]
                }
            )
        if kind == "post":
            rows = await spotlight.discover_candidates(
                db, segment, q=q.strip(), ndc=ndcId, auto=False
            )
            items = []
            for c, b in rows:
                if not await spotlight.eligible(db, segment, c["id"], b["id"], actor):
                    continue
                media = b.get("mediaList") or []
                icon = next(
                    (
                        m[1]
                        for m in media
                        if isinstance(m, list) and len(m) > 1 and isinstance(m[1], str)
                    ),
                    None,
                )
                items.append(
                    dict(
                        ndcId=c["id"],
                        blogId=b["id"],
                        title=b.get("title") or "Post",
                        community=c.get("name"),
                        icon=icon,
                        members=len(b.get("upvote") or []),
                        blogType=b.get("blogType"),
                    )
                )
                if len(items) >= 50:
                    break
            return Base.Answer({"items": items})
        query = public_filter(segment)
        if ndcId:
            query["id"] = ndcId
        comms = {
            r["id"]: r
            async for r in db.get(table="Communities").find(query, {"id": 1, "name": 1})
        }
        idx = (
            await db.get(table="GlobalPublishedChats")
            .find({"ndcId": {"$in": list(comms)}}, {"ndcId": 1, "threadId": 1})
            .sort("updatedAt", -1)
            .limit(300)
            .to_list(300)
        )
        rows = []
        for p in idx:
            ndc, tid = p.get("ndcId"), p.get("threadId")
            found = await eligible_room(db, actor, segment, ndc, tid)
            if not found or found[0].get("publishToGlobal") != 1:
                continue
            room, comm = found
            title = room.get("title") or room.get("name") or "Chat"
            if q and q.casefold() not in str(title).casefold() and q != tid:
                continue
            rows.append(
                dict(
                    ndcId=ndc,
                    threadId=tid,
                    title=title,
                    community=comm.get("name"),
                    icon=room.get("icon"),
                    members=len(room.get("memberList") or []),
                )
            )
            if len(rows) >= 50:
                break
        return Base.Answer({"items": rows})
    finally:
        db.close()
