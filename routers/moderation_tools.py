from datetime import datetime
from time import time as timestamp
from uuid import uuid4

from fastapi import APIRouter, Request

from helpers.database.models import MH_Item, ModelFabric
from helpers.database.mongo import Database
from helpers.decorators.validauth import validauth_required
from helpers.functions import (
    parse_page_token,
)
from helpers.i18n import i18n
from helpers.processors.session import SessionProcessor
from helpers.routers.cachable import CachableRoute
from objects import Base, Blog, Chat, Errors, ModHistory, User
from objects.types import UserRole

moderation_tools = APIRouter()
moderation_tools.route_class = CachableRoute


MOD_LEVELS = {
    100: 2,  # leader
    101: 1,  # curator
    102: 2,  # agent
    200: 3,
    201: 3,
    555: 3,
    254: 3,
}

# Minimum moderator level per user-profile operation. As in Amino, curators (level 1) may
# hide/unhide regular members; anything else on profiles stays with leaders (level 2+).
USER_OP_MIN_LEVEL = {18: 1, 19: 1}
# Warnings and strikes (/notice) are curator tools too; bans stay with leaders.
NOTICE_MIN_LEVEL = 1


async def _log_operation(
    history,
    operation,
    badge,
    reason,
    mod_level,
    object_id,
    object_type,
    author_id,
    **extra,
):
    await history.insert_one(
        ModelFabric.Construct(
            MH_Item,
            operation=operation,
            badgeColor=badge,
            reason=reason,
            modLevel=mod_level,
            objectId=object_id,
            objectType=object_type,
            authorId=author_id,
            **extra,
        )
    )


async def check_rights(
    db, uid: str, ndcId: int = 0, no_curators: bool = False, only_gods: bool = False
) -> tuple[bool, int]:
    # Only role/status are read, so project them: user docs carry the whole
    # following/whoFollows arrays and this runs on every staff-rights check.
    g_user = await db.get(table="Users").find_one({"id": uid}, {"role": 1, "status": 1})
    g_role = g_user.get("role", 0) if g_user else 0

    # A banned/disabled/deleted account has no rights anywhere.
    if not g_user or g_user.get("status", 0) in (9, 10):
        return False, 0

    # Глобальный админ платформы может всё и в любом сообществе
    if UserRole.is_global_staff(g_role):
        return True, 3

    if only_gods:
        return False, 0

    user = await db.get(f"x{ndcId}", table="Users").find_one(
        {"id": uid}, {"role": 1, "status": 1}
    )
    if user is None:
        return False, 0
    if user.get("status", 0) in (9, 10):
        return False, 0

    role = user.get("role", 0)
    if no_curators and role == UserRole.Curator:
        return False, 0

    return UserRole.is_privileged_role(role), MOD_LEVELS.get(role, 0)


# MODERATION HISTORY
# f"/x{self.comId}/s/admin/operation?objectId={userId}&objectType=0&pagingType=t&size={size}",
@moderation_tools.get("/g/s/admin/operation")
@moderation_tools.get("/x{ndcId}/s/admin/operation")
@validauth_required
async def moderation_history(
    request: Request,
    ndcId: int = 0,
    objectId: str = "",
    objectType: int = 0,
    size: int = 25,
    pageToken: str | None = None,
    operatorUid: str | None = None,
    start: int = 0,
):
    t1 = timestamp()
    uid = request.state.session["uid"]

    db = await Database().init()
    can_do, modLevel = await check_rights(db, uid, ndcId, only_gods=(ndcId == 0))
    if not can_do:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    start = max(0, parse_page_token(pageToken, start))
    size = size if 0 < size < 101 else 25

    table = db.get(f"x{ndcId}", "ModerationHistory")

    query = {}
    if objectId:
        query.update({"objectId": objectId, "objectType": objectType})
    if operatorUid is not None:
        from uuid import UUID

        try:
            if str(UUID(operatorUid)) != operatorUid.lower():
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
        # ACM sends the selected staff member as operatorUid; history stores authorId.
        query["authorId"] = operatorUid.lower()

    history = (
        await table.find(query)
        .sort([("createdTime", -1), ("_id", -1)])
        .skip(start)
        .limit(size + 1)
        .to_list(length=size + 1)
    )

    more = len(history) > size
    history = history[:size]
    author_ids = list(set([h["authorId"] for h in history if "authorId" in h]))

    # Map: objectType -> set of objectIds
    objects_by_type = {}
    for h in history:
        ot = h["objectType"]
        oid = h["objectId"]
        if ot not in objects_by_type:
            objects_by_type[ot] = set()
        objects_by_type[ot].add(oid)

    # Bulk fetch users (authors and potentially moderated users)
    user_ids_to_fetch = set(author_ids)
    if 0 in objects_by_type:
        user_ids_to_fetch.update(objects_by_type[0])

    user_table = db.get(f"x{ndcId}", "Users")
    users = await user_table.find({"id": {"$in": list(user_ids_to_fetch)}}).to_list(
        length=None
    )
    user_map = {u["id"]: User.GetUserInfo(u, ndcId=ndcId) for u in users}

    object_maps = {}
    for ot, ids in objects_by_type.items():
        if ot == 0:
            object_maps[ot] = {uid: user_map.get(uid) for uid in ids}
            continue
        elif ot == 1:
            table_name = "Blogs"
        elif ot == 12:
            table_name = "Chats"
        else:
            continue

        table = db.get(f"x{ndcId}", table_name)
        objs = await table.find({"id": {"$in": list(ids)}}).to_list(length=None)

        processed_objs = {}
        for o in objs:
            if ot == 1:
                processed_objs[o["id"]] = await Blog.Info(o, db, ndcId=ndcId)
            elif ot == 12:
                processed_objs[o["id"]] = await Chat.Info(o, db, ndcId=ndcId)
        object_maps[ot] = processed_objs

    loc = "g" if ndcId == 0 else f"x{ndcId}"
    admin_log_list = []
    for h in history:
        author = user_map.get(h.get("authorId"))
        ot = h["objectType"]
        oid = h["objectId"]
        ot_linkmap = {
            0: "user-profile",
            1: "blog",
            12: "chat-thread",
        }
        internal_link = f"ndc://{loc}/{ot_linkmap[ot]}/{oid}"
        h["objectUrl"] = internal_link
        punished = object_maps.get(ot, {}).get(oid)
        admin_log_list.append(
            ModHistory.Item(ndcId, h, author, punished, lang=request.state.lang)
        )

    db.close()

    from helpers.functions import str2b85

    return Base.Answer(
        {
            "adminLogList": admin_log_list,
            "paging": {
                "nextPageToken": str2b85(str(start + size)) if more else None,
                "prevPageToken": str2b85(str(max(0, start - size))) if start else None,
            },
        },
        spent_time=timestamp() - t1,
    )


@moderation_tools.post("/g/s/user-profile/{uid}/ban")
@moderation_tools.post("/x{ndcId}/s/user-profile/{uid}/ban")
@moderation_tools.post("/g/s/user-profile/{uid}/unban")
@moderation_tools.post("/x{ndcId}/s/user-profile/{uid}/unban")
@validauth_required
async def ban_user_toggle(request: Request, uid: str, ndcId: int = 0):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)

    try:
        data = request.state.json_body
        raw_reason = data.get("note", {}).get("content", "")
        reason = raw_reason if isinstance(raw_reason, str) else ""
    except Exception:
        reason = ""

    db = await Database().init()
    can_do, hammerModLevel = await check_rights(
        db, request.state.session["uid"], ndcId, only_gods=(ndcId == 0)
    )
    if not can_do:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    is_unban = "unban" in request.url.path
    status = 0 if is_unban else 9

    if is_unban:
        # Only a banned (or pending) account may be restored; never resurrect a
        # deleted/disabled one by writing status 0 over it.
        current_table = (
            db.get(table="Users") if ndcId == 0 else db.get(f"x{ndcId}", "Users")
        )
        current = await current_table.find_one({"id": uid}, {"status": 1})
        if not current or current.get("status", 0) not in (5, 9):
            db.close()
            return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    can_do2, victimModLevel = await check_rights(db, uid, ndcId)
    if victimModLevel >= hammerModLevel or hammerModLevel < 2:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    table = db.get(f"x{ndcId}", "Users") if ndcId != 0 else db.get(table="Users")
    await table.update_one({"id": uid}, {"$set": {"status": status}})

    history = db.get(f"x{ndcId}", "ModerationHistory")
    await history.insert_one(
        ModelFabric.Construct(
            MH_Item,
            operation=110,
            additionalValue=status,
            badgeColor="success" if status == 0 else "danger",
            reason=reason,
            modLevel=hammerModLevel,
            objectId=uid,
            objectType=0,
            authorId=request.state.session["uid"],
        )
    )
    if ndcId == 0:
        from helpers.processors.account import invalidate as invalidate_account

        await invalidate_account(uid)
        await SessionProcessor.EndAllByUser(uid)
        if not is_unban:
            from helpers.processors.push import PushProcessor

            await PushProcessor.RemoveAllForUser(uid)
    elif not is_unban:
        try:
            await _remove_banned_member(
                db, ndcId, uid, request.state.session["uid"], reason
            )
        except Exception as e:
            print(f"ban cleanup x{ndcId} {uid}: {e!r}")

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


_BAN_TEXT = {
    "pt": (
        "Você foi banido(a) de {name}",
        "A comunidade {name} foi removida da sua lista de comunidades.",
        "Motivo: {reason}",
    ),
    "es": (
        "Fuiste baneado(a) de {name}",
        "La comunidad {name} se quitó de tu lista de comunidades.",
        "Motivo: {reason}",
    ),
    "ru": (
        "Вы забанены в сообществе {name}",
        "Сообщество {name} убрано из вашего списка сообществ.",
        "Причина: {reason}",
    ),
    "en": (
        "You were banned from {name}",
        "The community {name} was removed from your community list.",
        "Reason: {reason}",
    ),
    "fr": (
        "Vous avez été banni de {name}",
        "La communauté {name} a été retirée de votre liste de communautés.",
        "Motif : {reason}",
    ),
}


async def _remove_banned_member(db, ndcId: int, uid: str, operator: str, reason: str):
    """Community ban: the community leaves the member's list (they stay status 9 there, so they can't rejoin)
    and they get a global system notice saying where and why."""
    communities = db.get(table="Communities")
    community = await communities.find_one({"id": ndcId}, {"name": 1, "agent": 1})
    if not community or community.get("agent") == uid:
        return
    await communities.update_one(
        {"id": ndcId},
        [
            {
                "$set": {
                    "memberList": {
                        "$setDifference": [{"$ifNull": ["$memberList", []]}, [uid]]
                    }
                }
            },
            {"$set": {"membersCount": {"$size": "$memberList"}}},
        ],
    )
    users = db.get(table="Users")
    await users.update_one({"id": uid}, {"$pull": {"communityList": ndcId}})
    account = await users.find_one({"id": uid}, {"lang": 1}) or {}
    lang = str(account.get("lang") or "en").split("-")[0].lower()
    title, body, why = _BAN_TEXT.get(lang, _BAN_TEXT["en"])
    name = community.get("name") or f"x{ndcId}"
    content = body.format(name=name)
    if reason and reason.strip() and reason.strip() != "No reason provided.":
        content += "\n" + why.format(reason=reason.strip()[:500])
    await db.get("x0", "Notices").insert_one(
        {
            "id": str(uuid4()),
            "uid": uid,
            "triggerId": operator,
            "title": title.format(name=name)[:120],
            "content": content,
            "attachedObject": {
                "objectType": 16,
                "objectId": str(ndcId),
                "ndcId": ndcId,
            },
            "penaltyType": 0,
            "penaltyValue": 0,
            "noticeType": 7,
            "ndcId": 0,
            "createdTime": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )


@moderation_tools.post("/x{ndcId}/s/{object_type}/{object_id}/admin")
@moderation_tools.post("/x{ndcId}/s/chat/{object_type}/{object_id}/admin")
@moderation_tools.post("/g/s/{object_type}/{object_id}/admin")
@moderation_tools.post("/g/s/chat/{object_type}/{object_id}/admin")
@validauth_required
async def admin_action(
    request: Request, object_type: str, object_id: str, ndcId: int = 0
):
    t1 = timestamp()
    if not request.state.session["validsession"]:
        return Errors.InvalidSession(timestamp() - t1, lang=request.state.lang)
    data = request.state.json_body
    db = await Database().init()
    can_do, modLevel = await check_rights(
        db, request.state.session["uid"], ndcId, only_gods=(ndcId == 0)
    )
    if not can_do:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    table_map = {
        "blog": ("Blogs", 1),
        "item": ("Blogs", 1),
        "post": ("Blogs", 1),
        "blogs": ("Blogs", 1),
        "wiki": ("Blogs", 1),
        "quiz": ("Blogs", 1),
        "poll": ("Blogs", 1),
        "story": ("Blogs", 1),
        "image": ("Blogs", 1),
        "thread": ("Chats", 12),
        "chat": ("Chats", 12),
        "chats": ("Chats", 12),
        "chat-thread": ("Chats", 12),
        "chat/thread": ("Chats", 12),
        "user-profile": ("Users", 0),
        "user": ("Users", 0),
        "users": ("Users", 0),
        "member": ("Users", 0),
    }
    table_name, oT = table_map.get(object_type, (None, None))
    if not table_name:
        db.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    operation = data["adminOpName"]
    value = data.get("adminOpValue")
    raw_reason = data.get("adminOpNote", {}).get("content", "")
    reason = raw_reason if isinstance(raw_reason, str) else ""
    table = db.get(f"x{ndcId}", table_name)
    history = db.get(f"x{ndcId}", "ModerationHistory")

    print(f"Admin action: {object_type} ({table_name}) - {operation} - {value}")

    if table_name == "Users" and operation not in (114, 116):
        badgeColor = "default"
        # The target's rank is the one held in this community, not in the global scope.
        _, victimModLevel = await check_rights(db, object_id, ndcId)
        if operation != 207:
            if victimModLevel >= modLevel or modLevel < USER_OP_MIN_LEVEL.get(
                operation, 2
            ):
                db.close()
                return Errors.NotEnoughRights(
                    spent_time=timestamp() - t1, lang=request.state.lang
                )

        if operation == 18:
            badgeColor = "danger"
            await table.update_one(
                {"id": object_id},
                {"$set": {"extensions.hideUserProfile": True}},
            )
        elif operation == 19:
            badgeColor = "success"
            await table.update_one(
                {"id": object_id},
                {"$set": {"extensions.hideUserProfile": False}},
            )
        elif operation == 207:
            if ndcId == 0:
                db.close()
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            titles = value.get("titles", []) if isinstance(value, dict) else []
            await table.update_one({"id": object_id}, {"$set": {"titles": titles}})
        else:
            db.close()
            return Errors.UnimplementedPath()

        await history.insert_one(
            ModelFabric.Construct(
                MH_Item,
                operation=operation,
                badgeColor=badgeColor,
                reason=reason,
                modLevel=modLevel,
                objectId=object_id,
                objectType=oT,
                authorId=request.state.session["uid"],
            )
        )

    else:
        if operation == 110:
            if value == 0:
                status = 0
            elif value == 9:
                status = 9
            else:
                db.close()
                return Errors.UnimplementedPath()

            await table.update_one({"id": object_id}, {"$set": {"status": status}})
            await history.insert_one(
                ModelFabric.Construct(
                    MH_Item,
                    operation=110,
                    additionalValue=status,
                    badgeColor="success" if status == 0 else "danger",
                    reason=reason,
                    modLevel=modLevel,
                    objectId=object_id,
                    objectType=oT,
                    authorId=request.state.session["uid"],
                )
            )
        elif operation == 114:
            featuredType = value.get("featuredType")
            featuredDuration = value.get("featuredDuration")
            if featuredType not in (0, 1, 2):
                db.close()
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            now_ms = int(timestamp() * 1000)
            featured_until = None
            if featuredType == 1:
                # A non-numeric or absurd duration used to break the whole feed.
                if type(featuredDuration) not in (int, float) or featuredDuration <= 0:
                    db.close()
                    return Errors.InvalidRequest(
                        timestamp() - t1, lang=request.state.lang
                    )
                featuredDuration = int(min(featuredDuration, 30 * 24 * 60 * 60))
                featured_until = now_ms + featuredDuration * 1000
            await table.update_one(
                {"id": object_id},
                {
                    "$set": {
                        "featuredTime": now_ms,
                        "featuredUntil": featured_until,
                        "featuredDuration": featuredDuration,
                        "featuredType": featuredType,
                        "featuredBy": request.state.session["uid"],
                    }
                },
            )
            await history.insert_one(
                ModelFabric.Construct(
                    MH_Item,
                    operation=operation,
                    badgeColor="success",
                    reason=reason,
                    modLevel=modLevel,
                    objectId=object_id,
                    objectType=oT,
                    authorId=request.state.session["uid"],
                )
            )
        elif operation == 116:  # remove from featured (posts, wikis, chats, members)
            await table.update_one(
                {"id": object_id},
                {"$set": {"featuredType": 0}, "$unset": {"featuredDuration": ""}},
            )
            await _log_operation(
                history,
                operation,
                "default",
                reason,
                modLevel,
                object_id,
                oT,
                request.state.session["uid"],
            )
        elif operation == 103 and table_name == "Blogs":  # change post category
            if not isinstance(value, str) or not value:
                db.close()
                return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)
            await table.update_one({"id": object_id}, {"$set": {"categoryId": value}})
            await _log_operation(
                history,
                operation,
                "default",
                reason,
                modLevel,
                object_id,
                oT,
                request.state.session["uid"],
            )
        elif operation in (240, 241) and table_name == "Blogs":  # best quizzes on/off
            await table.update_one(
                {"id": object_id},
                {"$set": {"extensions.quizInBestQuizzes": operation == 240}},
            )
            await _log_operation(
                history,
                operation,
                "success" if operation == 240 else "default",
                reason,
                modLevel,
                object_id,
                oT,
                request.state.session["uid"],
            )
        else:
            db.close()
            return Errors.UnimplementedPath()

    db.close()
    return Base.Answer(spent_time=timestamp() - t1)


@moderation_tools.post("/x{ndcId}/s/notice")
@moderation_tools.post("/g/s/notice")
@validauth_required
async def send_notice(request: Request, ndcId: int = 0):
    t1 = timestamp()
    uid = request.state.session["uid"]
    data = request.state.json_body

    db = await Database().init()
    can_do, modLevel = await check_rights(db, uid, ndcId, only_gods=(ndcId == 0))
    if not can_do:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    try:
        target_uid = data["uid"]
        title = data["title"]
        content = data["content"]
        if (
            not isinstance(target_uid, str)
            or not isinstance(title, str)
            or not isinstance(content, str)
        ):
            raise ValueError
        penalty_type = data.get("penaltyType", 0)  # 0 = warning, 1 = strike
        penalty_value = data.get("penaltyValue", 0)  # seconds for strike
        notice_type = data.get("noticeType", 7)  # 4 = strike, 7 = warning
        attached_object = data.get("attachedObject", {})
    except (KeyError, ValueError, TypeError):
        db.close()
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    _, victimModLevel = await check_rights(db, target_uid, ndcId)
    if victimModLevel >= modLevel or modLevel < NOTICE_MIN_LEVEL:
        db.close()
        return Errors.NotEnoughRights(
            spent_time=timestamp() - t1, lang=request.state.lang
        )

    notice = {
        "id": str(uuid4()),
        "uid": target_uid,
        "triggerId": uid,
        "title": title,
        "content": content,
        "attachedObject": attached_object,
        "penaltyType": penalty_type,
        "penaltyValue": penalty_value,
        "noticeType": notice_type,
        "ndcId": ndcId,
        "createdTime": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    table = db.get(f"x{ndcId}", "Notices")
    await table.insert_one(notice)

    op = 267
    timeouts = [
        1 * 60 * 60,
        2 * 60 * 60,
        3 * 60 * 60,
        4 * 60 * 60,
        6 * 60 * 60,
        8 * 60 * 60,
        12 * 60 * 60,
        24 * 60 * 60,
        48 * 60 * 60,
        72 * 60 * 60,
    ]
    if penalty_type == 1 and penalty_value in timeouts:
        op = 205

        table = db.get(f"x{ndcId}", "Users")
        await table.update_one(
            {"id": target_uid},
            {"$set": {"timeout_until": int(timestamp()) + penalty_value}},
        )

    history = db.get(f"x{ndcId}", "ModerationHistory")
    await history.insert_one(
        ModelFabric.Construct(
            MH_Item,
            operation=op,
            badgeColor="warning",
            reason=content,
            modLevel=modLevel,
            objectId=target_uid,
            objectType=0,
            timeout=penalty_value,
            authorId=request.state.session["uid"],
        )
    )

    db.close()
    return Base.Answer({}, spent_time=timestamp() - t1)


@moderation_tools.get("/x{ndcId}/s/notice/message-template/{template_type}")
@moderation_tools.get("/g/s/notice/message-template/{template_type}")
async def get_notice_templates(request: Request, template_type: str, ndcId: int = 0):
    t1 = timestamp()

    if template_type not in ["strike", "warning"]:
        return Errors.InvalidRequest(timestamp() - t1, lang=request.state.lang)

    templates = i18n.get(f"mod.templates.{template_type}", lang=request.state.lang)

    return Base.Answer(
        {"messageTemplateList": templates},
        spent_time=timestamp() - t1,
    )
