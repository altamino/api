"""Roleplay personas (one library per user, each usable everywhere or in one community, optional character wiki),
usable in direct messages and in group chats with RPG mode on.

A message sent "as" a persona keeps the real author uid; the app only names a personaId and the
server writes the trusted snapshot {personaId, name, icon}. Anything the client puts under
altaminoPersona is discarded first, so a forged name or icon can never reach other members.
"""

from datetime import datetime, timezone
from uuid import uuid4

from helpers.profile_badges import media_url
from objects.types import UserRole

PERSONA_KEY = "altaminoPersona"
RPG_KEY = "altaminoRpgMode"
MAX_PERSONAS = 20
MAX_ATTRIBUTES = 12
INACTIVE_STATUS = (5, 9, 10)


def now_utc():
    return datetime.now(timezone.utc)


def text(value, low, high, field, multiline=False):
    if not isinstance(value, str):
        raise ValueError(field)
    value = value.strip()
    if not low <= len(value) <= high or (not multiline and "\n" in value):
        raise ValueError(field)
    return value


def clean(data):
    # every signed request from the app also carries "timestamp"
    if not isinstance(data, dict) or set(data) - {
        "name",
        "icon",
        "bio",
        "attributes",
        "wiki",
        "timestamp",
    }:
        raise ValueError("persona")
    fields = {"name": text(data.get("name"), 1, 40, "name")}
    icon = data.get("icon")
    if icon in (None, ""):
        fields["icon"] = None
    elif media_url(icon):
        fields["icon"] = icon
    else:
        raise ValueError("icon")
    bio = data.get("bio")
    fields["bio"] = (
        "" if bio in (None, "") else text(bio, 1, 500, "bio", multiline=True)
    )
    attributes = data.get("attributes") or []
    if not isinstance(attributes, list) or len(attributes) > MAX_ATTRIBUTES:
        raise ValueError("attributes")
    fields["attributes"] = []
    for item in attributes:
        if not isinstance(item, dict) or set(item) - {"name", "value"}:
            raise ValueError("attribute")
        fields["attributes"].append(
            {
                "name": text(item.get("name"), 1, 24, "attribute"),
                "value": text(item.get("value"), 1, 64, "attribute"),
            }
        )
    return fields


def public(persona):
    return {
        "personaId": persona["personaId"],
        "uid": persona["uid"],
        "name": persona["name"],
        "icon": persona.get("icon"),
        "bio": persona.get("bio", ""),
        "attributes": persona.get("attributes") or [],
        "ndcId": persona.get("ndcId", 0),
        "wiki": persona.get("wiki"),
    }


async def wiki_link(db, uid, value):
    """{"ndcId": n, "itemId": id} of a live wiki in a community the author belongs to (title kept as a snapshot)."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"ndcId", "itemId"}:
        raise ValueError("wiki")
    ndc, item_id = value.get("ndcId"), value.get("itemId")
    if (
        type(ndc) is not int
        or ndc <= 0
        or not isinstance(item_id, str)
        or not 1 <= len(item_id) <= 64
    ):
        raise ValueError("wiki")
    if not await is_member(db, ndc, uid):
        raise PermissionError("member")
    item = await db.get(f"x{ndc}", "Blogs").find_one(
        {"id": item_id, "blogType": 2, "status": 0}, {"title": 1}
    )
    if not item:
        raise LookupError("wiki")
    return {
        "ndcId": ndc,
        "itemId": item_id,
        "title": str(item.get("title") or "")[:120],
    }


def table(db):
    # one library per user; ndcId 0 = usable in every community, otherwise only in that community
    return db.get(table="ChatPersonas")


async def is_member(db, ndc_id, uid):
    local = await db.get(f"x{ndc_id}", "Users").find_one({"id": uid}, {"status": 1})
    return bool(local) and local.get("status", 0) not in INACTIVE_STATUS


async def is_local_admin(db, ndc_id, uid):
    user = await db.get(table="Users").find_one({"id": uid}, {"role": 1})
    if user and UserRole.is_global_staff(user.get("role", 0)):
        return True
    local = await db.get(f"x{ndc_id}", "Users").find_one({"id": uid}, {"role": 1})
    return bool(local) and UserRole.is_local_admin(local.get("role", 0))


def usable_in(ndc_id):
    return {"ndcId": {"$in": [0, ndc_id]}} if ndc_id else {}


async def mine(db, uid, ndc_id=0):
    """ndc_id=0 lists the whole library (global profile); otherwise what can be used in that community."""
    query = dict({"uid": uid, "status": 0}, **usable_in(ndc_id))
    return [public(p) async for p in table(db).find(query).sort("createdAt", 1)]


async def one(db, persona_id, ndc_id=0):
    persona = await table(db).find_one(
        dict({"personaId": persona_id, "status": 0}, **usable_in(ndc_id))
    )
    return public(persona) if persona else None


async def scope(db, uid, data, default):
    value = data.get("ndcId", default)
    if type(value) is not int or value < 0:
        raise ValueError("ndcId")
    if value and not await is_member(db, value, uid):
        raise PermissionError("member")
    return value


async def save(db, uid, persona_id, data, default_scope=0):
    fields = clean({k: v for k, v in data.items() if k not in ("ndcId", "wiki")})
    if persona_id is None or "wiki" in data:
        fields["wiki"] = await wiki_link(db, uid, data.get("wiki"))
    if persona_id is None or "ndcId" in data:
        fields["ndcId"] = await scope(db, uid, data, default_scope)
    now = now_utc()
    if persona_id is None:
        if await table(db).count_documents({"uid": uid, "status": 0}) >= MAX_PERSONAS:
            raise OverflowError("personas")
        persona_id = str(uuid4())
        await table(db).insert_one(
            dict(
                fields,
                personaId=persona_id,
                uid=uid,
                status=0,
                createdAt=now,
                modifiedAt=now,
            )
        )
    else:
        result = await table(db).update_one(
            {"personaId": persona_id, "uid": uid, "status": 0},
            {"$set": dict(fields, modifiedAt=now)},
        )
        if not result.matched_count:
            raise LookupError("persona")
    return persona_id


async def delete(db, uid, persona_id, ndc_id=0):
    persona = await table(db).find_one(
        {"personaId": persona_id, "status": 0}, {"uid": 1, "ndcId": 1}
    )
    if not persona:
        raise LookupError("persona")
    # owners delete their own; community leaders only personas limited to their community
    if persona["uid"] != uid and not (
        ndc_id
        and persona.get("ndcId") == ndc_id
        and await is_local_admin(db, ndc_id, uid)
    ):
        raise PermissionError("persona")
    await table(db).update_one(
        {"personaId": persona_id},
        {"$set": {"status": 1, "modifiedAt": now_utc(), "deletedBy": uid}},
    )


async def set_rpg_mode(db, ndc_id, uid, chat_id, enabled):
    if type(enabled) is not bool:
        raise ValueError("enabled")
    chats = db.get(f"x{ndc_id}", "Chats")
    chat = await chats.find_one(
        {"id": chat_id}, {"hostId": 1, "cohostsIds": 1, "memberList": 1}
    )
    if not chat:
        raise LookupError("chat")
    staff = [chat.get("hostId")] + list(chat.get("cohostsIds") or [])
    if uid not in staff and not await is_local_admin(db, ndc_id, uid):
        raise PermissionError("rpg")
    # stored next to isViewMode; objects/chats.py exposes it as extensions.altaminoRpgMode
    await chats.update_one({"id": chat_id}, {"$set": {RPG_KEY: enabled}})
    return enabled


async def attach_persona(db, ndc_id, chat_info, uid, extensions):
    """Called on send: replace any client-supplied persona with the trusted snapshot, or drop it.
    Allowed in direct messages (chatType 0) and in group chats with RPG mode on."""
    request = extensions.pop(PERSONA_KEY, None)
    if request is None:
        return extensions
    if chat_info.get("chatType") != 0 and chat_info.get(RPG_KEY) is not True:
        return extensions  # group chat without RPG mode: send as the real profile
    persona_id = request.get("personaId") if isinstance(request, dict) else None
    if not isinstance(persona_id, str) or len(persona_id) > 64:
        return extensions
    # global chats: only personas meant for every community
    where = usable_in(ndc_id) if ndc_id else {"ndcId": 0}
    persona = await table(db).find_one(
        dict({"personaId": persona_id, "uid": uid, "status": 0}, **where)
    )
    if persona:
        snapshot = {
            "personaId": persona["personaId"],
            "name": persona["name"],
            "icon": persona.get("icon"),
        }
        if persona.get("wiki"):
            snapshot["wiki"] = {
                "ndcId": persona["wiki"]["ndcId"],
                "itemId": persona["wiki"]["itemId"],
            }
        extensions[PERSONA_KEY] = snapshot
    return extensions
