"""Private Project Team console. All permissions are checked against the live account."""

import re
import secrets
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import Request
from pymongo.errors import DuplicateKeyError

from helpers.adminWS import send_ws_message
from helpers.config import Config
from helpers.database.models import Community, MH_Item, ModelFabric
from helpers.database.mongo import Database
from helpers.database.redis import get as get_redis
from objects import Base, Chat, Errors
from routers.altteam import altteam as gap_altteam

PREFIX = "/g/s/altteam/project"
ROLE = 555
MAX_CHATS = 10
MAX_RECIPIENTS = 1000
ACTIVE = {"status": 0, "banned": {"$ne": True}}
PUBLIC = {"chatType": 2, "fansOnly": {"$ne": True}}
COL = "ProjectTeamOperations"


def answer(**data):
    return Base.Answer({**data, "note": data})


def denied(request):
    return Errors.NotEnoughRights(lang=request.state.lang)


def bad(request):
    return Errors.InvalidRequest(lang=request.state.lang)


async def owner(db, request):
    session = request.state.session
    if not session.get("validsession"):
        return None
    uid = session.get("uid")
    if not uid:
        return None
    return await db.get(table="Users").find_one(
        {"id": uid, "role": ROLE, **ACTIVE}, {"id": 1, "role": 1, "nickname": 1}
    )


def identifier(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("invalid id")
    return value


def scope(value):
    if type(value) is not int or not 1 <= value <= 2147483647:
        raise ValueError("invalid scope")
    return value


def text(value, limit, minimum=1):
    if not isinstance(value, str):
        raise ValueError("invalid text")
    value = value.strip()
    if not minimum <= len(value) <= limit or any(
        ord(c) < 32 and c not in "\n\t" for c in value
    ):
        raise ValueError("invalid text")
    return value


async def body(request):
    if len(await request.body()) > 16384:
        raise ValueError("oversized")
    value = request.state.json_body
    if not isinstance(value, dict):
        raise ValueError("invalid body")
    return value


def link(value):
    value = text(value, 1024)
    u = urlsplit(value)
    if (
        u.scheme not in ("https", "ndc")
        or not u.hostname
        or u.username
        or u.password
        or any(c.isspace() for c in value)
    ):
        raise ValueError("invalid link")
    return value


async def community(db, ndc):
    return await db.get(table="Communities").find_one(
        {"id": ndc, "status": 0}, {"id": 1, "name": 1}
    )


def chat_card(row, ndc):
    return {
        "ndcId": ndc,
        "threadId": row["id"],
        "title": row.get("title") or row["id"],
        "memberCount": len(row.get("memberList") or []),
        "locked": bool(row.get("isViewMode")),
        "status": row.get("status", 0),
        "featured": bool(row.get("featuredType")),
        "slowSeconds": row.get("projectSlowSeconds", 0),
        "mediaLocked": row.get("projectMediaLocked") is True,
        "membersCanInvite": row.get("canMembersInvite", True),
        "announcement": row.get("announcement") or "",
        "pinAnnouncement": row.get("pinAnnouncement", False),
        "hostId": row.get("hostId", ""),
        "description": row.get("description") or "",
    }


@gap_altteam.get(PREFIX + "/access")
async def project_access(request: Request):
    db = await Database().init()
    try:
        actor = await owner(db, request)
        return answer(
            allowed=bool(actor),
            role=ROLE if actor else 0,
            maxChats=MAX_CHATS,
            maxRecipients=MAX_RECIPIENTS,
        )
    finally:
        db.close()


@gap_altteam.post(PREFIX + "/communities")
async def project_communities(request: Request):
    db = await Database().init()
    try:
        if not await owner(db, request):
            return denied(request)
        try:
            q = text((await body(request)).get("q", ""), 80, 0)
        except (ValueError, TypeError):
            return bad(request)
        query = {"status": 0}
        if q.isdecimal() and len(q) <= 10:
            query["id"] = int(q)
        elif q:
            query["name"] = {"$regex": re.escape(q), "$options": "i"}
        rows = [
            dict(ndcId=r["id"], name=r.get("name") or str(r["id"]))
            async for r in db.get(table="Communities")
            .find(query, {"id": 1, "name": 1})
            .sort("id", -1)
            .limit(50)
        ]
        return answer(communities=rows)
    finally:
        db.close()


@gap_altteam.post(PREFIX + "/chats")
async def project_chats(request: Request):
    db = await Database().init()
    try:
        if not await owner(db, request):
            return denied(request)
        try:
            data = await body(request)
            ndc = scope(data.get("ndcId"))
            q = text(data.get("q", ""), 80, 0)
        except (ValueError, TypeError):
            return bad(request)
        if not await community(db, ndc):
            return Errors.DataNotExist(lang=request.state.lang)
        query = {**PUBLIC, "status": {"$in": [0, 9]}}
        if q:
            try:
                query["id"] = identifier(q)
            except ValueError:
                query["title"] = {"$regex": re.escape(q), "$options": "i"}
        rows = [
            chat_card(r, ndc)
            async for r in db.get(f"x{ndc}", "Chats")
            .find(
                query,
                {
                    "id": 1,
                    "title": 1,
                    "memberList": 1,
                    "isViewMode": 1,
                    "status": 1,
                    "featuredType": 1,
                    "projectSlowSeconds": 1,
                    "projectMediaLocked": 1,
                    "canMembersInvite": 1,
                    "announcement": 1,
                    "pinAnnouncement": 1,
                    "hostId": 1,
                    "description": 1,
                },
            )
            .sort("lastMessageTimestamp", -1)
            .limit(50)
        ]
        return answer(chats=rows)
    finally:
        db.close()


def composition(data):
    style = data.get("style")
    if style not in (
        "official",
        "embed",
        "dice",
        "coin",
        "oracle",
        "message",
        "random",
        "choice",
        "rps",
        "topic",
        "challenge",
        "celebrate",
        "welcome",
        "reminder",
    ):
        raise ValueError("invalid style")
    lang = data.get("language", "en")
    if style == "dice":
        sides = data.get("sides", 6)
        if type(sides) is not int or sides not in (4, 6, 8, 10, 12, 20, 100):
            raise ValueError("invalid dice")
        return f"🎲 d{sides}: {secrets.randbelow(sides) + 1}", {}
    if style == "coin":
        return "🪙 " + secrets.choice(
            ("Cara", "Coroa") if lang == "pt" else ("Heads", "Tails")
        ), {}
    if style == "oracle":
        question = text(data.get("message"), 160)
        choices = (
            ("Sim", "Não", "Talvez", "Pergunte novamente mais tarde")
            if lang == "pt"
            else ("Yes", "No", "Maybe", "Ask again later")
        )
        return "🔮 " + question + " — " + secrets.choice(choices), {}
    if style == "random":
        low, high = data.get("low"), data.get("high")
        if (
            type(low) is not int
            or type(high) is not int
            or not -1000000 <= low <= high <= 1000000
        ):
            raise ValueError("range")
        return f"🎯 {low}–{high}: {low + secrets.randbelow(high - low + 1)}", {}
    if style == "choice":
        options = data.get("options")
        if not isinstance(options, list) or not 2 <= len(options) <= 20:
            raise ValueError("options")
        options = list(dict.fromkeys(text(x, 80) for x in options))
        if len(options) < 2:
            raise ValueError("options")
        return "🎡 " + secrets.choice(options), {}
    if style == "rps":
        return "✊ " + secrets.choice(
            ("Pedra", "Papel", "Tesoura")
            if lang == "pt"
            else ("Rock", "Paper", "Scissors")
        ), {}
    if style in ("topic", "challenge"):
        prompts = {
            "topic": (
                (
                    "Qual jogo marcou sua infância?",
                    "Qual música você recomenda?",
                    "Qual seria seu poder de super-herói?",
                    "Qual filme merece uma continuação?",
                    "Que habilidade você gostaria de aprender?",
                ),
                (
                    "What game defined your childhood?",
                    "What song would you recommend?",
                    "What superpower would you choose?",
                    "What movie deserves a sequel?",
                    "What skill would you like to learn?",
                ),
            ),
            "challenge": (
                (
                    "Descreva seu dia com três emojis.",
                    "Invente um título de filme para este chat.",
                    "Conte uma curiosidade interessante.",
                    "Crie um personagem em uma frase.",
                ),
                (
                    "Describe your day in three emojis.",
                    "Invent a movie title for this chat.",
                    "Share an interesting fact.",
                    "Create a character in one sentence.",
                ),
            ),
        }
        return ("💬 " if style == "topic" else "✨ ") + secrets.choice(
            prompts[style][0 if lang == "pt" else 1]
        ), {}
    if style in ("celebrate", "welcome", "reminder"):
        return {"celebrate": "🎉 ", "welcome": "👋 ", "reminder": "📌 "}[style] + text(
            data.get("message"), 300
        ), {}
    content = text(data.get("message"), 500 if style == "official" else 1400)
    ext = {}
    if style == "embed":
        title = text(data.get("title"), 100)
        url = link(data.get("link"))
        cover = Config.API_BASE_URL.rstrip("/") + "/static/project/embed-cover.png"
        ext["linkSnippetList"] = [
            {
                "title": title,
                "body": content,
                "link": url,
                "deepLink": None,
                "source": "AltAmino",
                "favicon": None,
                "mediaList": [[100, cover, None]],
            }
        ]
        # Native getFirstLinkSnippet requires a non-null first media URL.
        # Keep content readable for clients without rich cards.
        content = title + "\n" + content + "\n" + url
    if len(content) > 2000:
        raise ValueError("message too long")
    return content, ext


async def targets(db, data):
    ndc = scope(data.get("ndcId"))
    if not await community(db, ndc):
        raise ValueError("community unavailable")
    ids = data.get("threadIds")
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_CHATS:
        raise ValueError("invalid selection")
    ids = list(dict.fromkeys(identifier(v) for v in ids))
    if len(ids) != len(data["threadIds"]):
        raise ValueError("duplicate target")
    rows = [
        r
        async for r in db.get(f"x{ndc}", "Chats").find(
            {"id": {"$in": ids}, **PUBLIC, "status": 0}
        )
    ]
    if len(rows) != len(ids):
        raise ValueError("unavailable chat")
    if sum(len(set(r.get("memberList") or [])) for r in rows) > MAX_RECIPIENTS:
        raise ValueError("recipient limit")
    return ndc, rows


@gap_altteam.post(PREFIX + "/preview")
async def project_preview(request: Request):
    db = await Database().init()
    try:
        actor = await owner(db, request)
        if not actor:
            return denied(request)
        try:
            data = await body(request)
            ndc, rows = await targets(db, data)
            content, ext = composition(data)
        except (ValueError, TypeError, AttributeError):
            return bad(request)
        token = str(uuid4())
        # A short-lived confirmed plan; actual targets revalidated on send.
        await get_redis().set(
            "project:preview:" + token,
            __import__("json").dumps(
                {
                    "actor": actor["id"],
                    "ndcId": ndc,
                    "threadIds": [r["id"] for r in rows],
                    "content": content,
                    "extensions": ext,
                    "style": data["style"],
                }
            ),
            ex=180,
        )
        return answer(
            previewId=token,
            message=content,
            style=data["style"],
            extensions=ext,
            chats=[chat_card(r, ndc) for r in rows],
            recipients=sum(len(set(r.get("memberList") or [])) for r in rows),
            expiresIn=180,
        )
    finally:
        db.close()


async def dispatch_message(
    db, actor, ndc, row, content, extensions, operation_id, style="message"
):
    tid = row["id"]
    msg_id = str(uuid5(NAMESPACE_URL, "altamino-project:" + operation_id + ":" + tid))
    msg = ModelFabric.Construct(
        Community.Message,
        messageId=msg_id,
        authorId=actor,
        messageType=0 if style in ("message", "embed") else 200,
        content=content,
        extensions=extensions,
    )
    msg["projectTeamMessage"] = True
    table = db.get(f"x{ndc}", "_Chat:" + tid)
    # Deterministic _id makes retrying a request safe even without a unique messageId index.
    msg["_id"] = msg_id
    try:
        await table.insert_one(msg)
    except DuplicateKeyError:
        return "already-stored"
    await db.get(f"x{ndc}", "Chats").update_one(
        {
            "id": tid,
            "status": 0,
            **PUBLIC,
            "$or": [
                {"lastMessageTimestamp": {"$lte": msg["timestamp"]}},
                {"lastMessageTimestamp": {"$exists": False}},
            ],
        },
        {"$set": {"lastMessageTimestamp": msg["timestamp"], "lastMessageId": msg_id}},
    )
    dto = await Chat.LongMessage(
        msg,
        tid,
        db.get(f"x{ndc}", "Users"),
        ndcId=ndc,
        global_user=db.get(table="Users"),
    )
    members = list(dict.fromkeys(row.get("memberList") or []))
    if members:
        await send_ws_message(
            {
                "t": 1000,
                "o": {
                    "ndcId": ndc,
                    "chatMessage": dto,
                    "alertOption": 1,
                    "membershipStatus": 1,
                },
            },
            members,
        )
    return "sent"


@gap_altteam.post(PREFIX + "/send")
async def project_send(request: Request):
    import json

    db = await Database().init()
    try:
        actor = await owner(db, request)
        if not actor:
            return denied(request)
        try:
            token = identifier((await body(request)).get("previewId"))
        except (ValueError, TypeError):
            return bad(request)
        col = db.get(table=COL)
        previous = await col.find_one({"_id": token, "actorUid": actor["id"]})
        if previous:
            return answer(state=previous["state"], results=previous.get("results", []))
        redis = get_redis()
        raw = await redis.get("project:preview:" + token)
        if not raw:
            return bad(request)
        plan = json.loads(raw)
        if plan["actor"] != actor["id"]:
            return denied(request)
        try:
            ndc, rows = await targets(db, plan)
        except ValueError:
            return bad(request)
        if not await redis.set("project:send-rate:" + actor["id"], "1", ex=30, nx=True):
            return Base.Answer(
                api_status_code=219,
                api_message="Please wait 30 seconds",
                html_status_code=429,
            )
        try:
            await col.insert_one(
                {
                    "_id": token,
                    "actorUid": actor["id"],
                    "action": "send",
                    "ndcId": ndc,
                    "threadIds": plan["threadIds"],
                    "style": plan["style"],
                    "state": "running",
                    "createdAt": datetime.now(timezone.utc),
                    "results": [],
                }
            )
        except DuplicateKeyError:
            return bad(request)
        await redis.delete("project:preview:" + token)
        results = []
        remaining = MAX_RECIPIENTS
        for row in rows:
            if not await owner(db, request):
                results.append({"threadId": row["id"], "state": "access-revoked"})
                break
            try:
                # Recheck state immediately before delivery.
                current = await db.get(f"x{ndc}", "Chats").find_one(
                    {"id": row["id"], "status": 0, **PUBLIC}
                )
                if not current or len(set(current.get("memberList") or [])) > remaining:
                    raise ValueError("target changed")
                remaining -= len(set(current.get("memberList") or []))
                outcome = await dispatch_message(
                    db,
                    actor["id"],
                    ndc,
                    current,
                    plan["content"],
                    plan["extensions"],
                    token,
                    plan["style"],
                )
            except Exception as error:
                outcome = "failed-or-stored"
                import logging

                logging.getLogger(__name__).warning(
                    "Project message error: %s", type(error).__name__
                )
            results.append({"threadId": row["id"], "state": outcome})
            await col.update_one({"_id": token}, {"$set": {"results": results}})
        state = (
            "complete"
            if len(results) == len(rows)
            and all(r["state"] in ("sent", "already-stored") for r in results)
            else "partial"
        )
        await col.update_one(
            {"_id": token}, {"$set": {"state": state, "results": results}}
        )
        return answer(state=state, results=results)
    finally:
        db.close()


@gap_altteam.post(PREFIX + "/moderate")
async def project_moderate(request: Request):
    db = await Database().init()
    try:
        actor = await owner(db, request)
        if not actor:
            return denied(request)
        try:
            data = await body(request)
            ndc = scope(data.get("ndcId"))
            tid = identifier(data.get("threadId"))
            op = identifier(data.get("requestId"))
            action = data.get("action")
            reason = text(data.get("reason"), 200, 3)
            if action not in (
                "lock",
                "unlock",
                "hide",
                "unhide",
                "feature",
                "unfeature",
                "slow",
                "media-lock",
                "media-unlock",
                "invite-lock",
                "invite-unlock",
                "pin",
                "unpin",
            ):
                raise ValueError
            seconds = data.get("seconds", 0)
            if action == "slow" and (
                type(seconds) is not int or seconds not in (0, 5, 10, 15, 30, 60, 120)
            ):
                raise ValueError
            announcement = (
                text(data.get("announcement"), 500) if action == "pin" else None
            )
        except (ValueError, TypeError):
            return bad(request)
        if not await community(db, ndc):
            return bad(request)
        table = db.get(f"x{ndc}", "Chats")
        row = await table.find_one({"id": tid, **PUBLIC, "status": {"$in": [0, 9]}})
        if not row:
            return Errors.DataNotExist(lang=request.state.lang)
        col = db.get(table=COL)
        previous = await col.find_one({"_id": op, "actorUid": actor["id"]})
        if previous:
            return answer(state=previous["state"])
        try:
            await col.insert_one(
                {
                    "_id": op,
                    "actorUid": actor["id"],
                    "action": action,
                    "ndcId": ndc,
                    "threadId": tid,
                    "reason": reason,
                    "seconds": seconds if action == "slow" else None,
                    "announcement": announcement,
                    "createdAt": datetime.now(timezone.utc),
                    "state": "running",
                }
            )
        except DuplicateKeyError:
            return bad(request)
        update = {
            "lock": {"isViewMode": True},
            "unlock": {"isViewMode": False},
            "hide": {"status": 9},
            "unhide": {"status": 0},
            "feature": {
                "featuredType": 1,
                "featuredTime": int(datetime.now(timezone.utc).timestamp() * 1000),
                "featuredDuration": 3600,
                "featuredBy": actor["id"],
            },
            "unfeature": {"featuredType": 0},
            "slow": {"projectSlowSeconds": seconds},
            "media-lock": {"projectMediaLocked": True},
            "media-unlock": {"projectMediaLocked": False},
            "invite-lock": {"canMembersInvite": False},
            "invite-unlock": {"canMembersInvite": True},
            "pin": {"announcement": announcement, "pinAnnouncement": True},
            "unpin": {"pinAnnouncement": False},
        }[action]
        result = await table.update_one(
            {"id": tid, **PUBLIC, "status": {"$in": [0, 9]}}, {"$set": update}
        )
        state = "complete" if result.matched_count else "partial"
        if result.matched_count and action in (
            "hide",
            "unhide",
            "feature",
            "unfeature",
        ):
            operation = (
                110
                if action in ("hide", "unhide")
                else 114
                if action == "feature"
                else 116
            )
            await db.get(f"x{ndc}", "ModerationHistory").insert_one(
                ModelFabric.Construct(
                    MH_Item,
                    operation=operation,
                    reason=reason,
                    modLevel=3,
                    objectId=tid,
                    objectType=12,
                    authorId=actor["id"],
                    badgeColor="danger" if action == "hide" else "success",
                )
            )
        await col.update_one({"_id": op}, {"$set": {"state": state}})
        return answer(
            state=state,
            chat=chat_card({**row, **update}, ndc) if result.matched_count else None,
        )
    finally:
        db.close()


@gap_altteam.get(PREFIX + "/history")
async def project_history(request: Request):
    db = await Database().init()
    try:
        actor = await owner(db, request)
        if not actor:
            return denied(request)
        rows = [
            {
                "action": r["action"],
                "ndcId": r["ndcId"],
                "state": r["state"],
                "createdTime": r["createdAt"].isoformat(),
            }
            async for r in db.get(table=COL)
            .find({"actorUid": actor["id"]})
            .sort("createdAt", -1)
            .limit(30)
        ]
        return answer(history=rows)
    finally:
        db.close()


# Additional tools remain scoped to public chats, with explicit actor audit.
async def scoped_chat(db, data):
    ndc = scope(data.get("ndcId"))
    tid = identifier(data.get("threadId"))
    if not await community(db, ndc):
        raise ValueError("community")
    row = await db.get(f"x{ndc}", "Chats").find_one({"id": tid, **PUBLIC, "status": 0})
    if not row:
        raise ValueError("chat")
    return ndc, tid, row


@gap_altteam.post(PREFIX + "/members")
async def project_members(request: Request):
    db = await Database().init()
    try:
        if not await owner(db, request):
            return denied(request)
        try:
            data = await body(request)
            ndc, tid, row = await scoped_chat(db, data)
            q = text(data.get("q", ""), 80, 0)
        except (ValueError, TypeError, AttributeError):
            return bad(request)
        query = {
            "id": {"$in": row.get("memberList", [])},
            "status": {"$nin": [5, 9, 10]},
        }
        if q:
            try:
                query = {
                    "id": {
                        "$in": [identifier(q)] if q in row.get("memberList", []) else []
                    },
                    "status": {"$nin": [5, 9, 10]},
                }
            except ValueError:
                query["nickname"] = {"$regex": re.escape(q), "$options": "i"}
        result = []
        now = int(datetime.now(timezone.utc).timestamp())
        async for m in (
            db.get(f"x{ndc}", "Users")
            .find(query, {"id": 1, "nickname": 1, "role": 1})
            .sort("nickname", 1)
            .limit(50)
        ):
            uid = m["id"]
            result.append(
                {
                    "uid": uid,
                    "nickname": m.get("nickname") or uid,
                    "role": m.get("role", 0),
                    "organizer": uid
                    in [row.get("hostId")] + (row.get("cohostsIds") or []),
                    "timeoutUntil": max(
                        0, int((row.get("projectTimeouts") or {}).get(uid, 0))
                    ),
                    "timeoutRemaining": max(
                        0, int((row.get("projectTimeouts") or {}).get(uid, 0)) - now
                    ),
                }
            )
        return answer(members=result)
    finally:
        db.close()


@gap_altteam.post(PREFIX + "/member-timeout")
async def project_member_timeout(request: Request):
    from routers.moderation_tools import check_rights

    db = await Database().init()
    try:
        actor = await owner(db, request)
        if not actor:
            return denied(request)
        try:
            data = await body(request)
            ndc, tid, row = await scoped_chat(db, data)
            uid = identifier(data.get("uid"))
            op = identifier(data.get("requestId"))
            seconds = data.get("seconds")
            if type(seconds) is not int or seconds not in (
                0,
                60,
                300,
                600,
                1800,
                3600,
                86400,
            ):
                raise ValueError("duration")
            reason = text(data.get("reason"), 200, 3)
        except (ValueError, TypeError, AttributeError):
            return bad(request)
        col = db.get(table=COL)
        old = await col.find_one({"_id": op, "actorUid": actor["id"]})
        if old:
            return answer(state=old["state"])
        if uid not in row.get("memberList", []) or uid == actor["id"]:
            return bad(request)
        allowed, level = await check_rights(db, uid, ndc)
        if level >= 3 or uid in [row.get("hostId")] + (row.get("cohostsIds") or []):
            return denied(request)
        if not await get_redis().set(
            "project:member-rate:" + actor["id"], "1", ex=2, nx=True
        ):
            return Errors.TooManyRequest(lang=request.state.lang)
        now = int(datetime.now(timezone.utc).timestamp())
        until = now + seconds if seconds else 0
        try:
            await col.insert_one(
                {
                    "_id": op,
                    "actorUid": actor["id"],
                    "action": "chat-timeout" if seconds else "chat-timeout-remove",
                    "ndcId": ndc,
                    "threadId": tid,
                    "targetUid": uid,
                    "seconds": seconds,
                    "reason": reason,
                    "createdAt": datetime.now(timezone.utc),
                    "state": "running",
                }
            )
        except DuplicateKeyError:
            return bad(request)
        key = "projectTimeouts." + uid
        update = {"$set": {key: until}} if seconds else {"$unset": {key: ""}}
        table = db.get(f"x{ndc}", "Chats")
        # Compare membership and organizer roles again when mutating.
        result = await table.update_one(
            {
                "id": tid,
                **PUBLIC,
                "status": 0,
                "memberList": uid,
                "hostId": {"$ne": uid},
                "cohostsIds": {"$ne": uid},
            },
            update,
        )
        state = "complete" if result.matched_count else "partial"
        await col.update_one({"_id": op}, {"$set": {"state": state}})
        return answer(state=state, timeoutUntil=until)
    finally:
        db.close()


@gap_altteam.post(PREFIX + "/edit-chat")
async def project_edit_chat(request: Request):
    db = await Database().init()
    try:
        actor = await owner(db, request)
        if not actor:
            return denied(request)
        try:
            data = await body(request)
            ndc, tid, row = await scoped_chat(db, data)
            op = identifier(data.get("requestId"))
            reason = text(data.get("reason"), 200, 3)
            title = text(data.get("title"), 100)
            description = text(data.get("description", ""), 2000, 0)
        except (ValueError, TypeError, AttributeError):
            return bad(request)
        col = db.get(table=COL)
        old = await col.find_one({"_id": op, "actorUid": actor["id"]})
        if old:
            return answer(state=old["state"])
        try:
            await col.insert_one(
                {
                    "_id": op,
                    "actorUid": actor["id"],
                    "action": "edit-chat",
                    "ndcId": ndc,
                    "threadId": tid,
                    "reason": reason,
                    "before": {
                        "title": row.get("title"),
                        "description": row.get("description"),
                    },
                    "createdAt": datetime.now(timezone.utc),
                    "state": "running",
                }
            )
        except DuplicateKeyError:
            return bad(request)
        result = await db.get(f"x{ndc}", "Chats").update_one(
            {"id": tid, **PUBLIC, "status": 0},
            {
                "$set": {
                    "title": title,
                    "description": description,
                    "modifiedTime": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                }
            },
        )
        state = "complete" if result.matched_count else "partial"
        await col.update_one({"_id": op}, {"$set": {"state": state}})
        return answer(state=state)
    finally:
        db.close()
