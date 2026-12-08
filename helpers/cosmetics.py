"""Name colors and profile effects.

Name color inside a community: explicit personal choice, then the first title color, then global.
An explicit none disables fallback; absent or inherit preserves the title/global choice. Outside communities only the global choice applies. The ready-made colors (the
app's palette) are free for everyone; any other color is a custom color and needs Amino+.
Effects: community choice, then global. The built-in particle effects are free; store effects (animations,
helpers/profile_effects.py) are bought with coins.
Members can't create or rename titles; they may reorder and recolor the ones they were given.
"""

import re
from datetime import datetime, timedelta, timezone

from helpers import profile_effects
from helpers.profile_badges import plus_active as _plus_active
from helpers import plus_switch


def plus_active(user, now=None):
    """Custom name colors: Amino+, unless the team opened the feature (plus_switch "name_style")."""
    return _plus_active(user, now) if plus_switch.plus_only("name_style") else True


from objects.types import UserRole

HEX = re.compile(r"#[0-9A-Fa-f]{6}")
INACTIVE_STATUS = (5, 9, 10)

EFFECTS = {
    "confetti": {"pt": "Confete", "es": "Confeti", "en": "Confetti", "fr": "Confettis"},
    "snow": {"pt": "Neve", "es": "Nieve", "en": "Snowfall", "fr": "Neige"},
    "sakura": {
        "pt": "Pétalas de sakura",
        "es": "Pétalos de sakura",
        "en": "Sakura petals",
        "fr": "Pétales de sakura",
    },
    "hearts": {"pt": "Corações", "es": "Corazones", "en": "Hearts", "fr": "Cœurs"},
    "stars": {
        "pt": "Chuva de estrelas",
        "es": "Lluvia de estrellas",
        "en": "Starfall",
        "fr": "Pluie d'étoiles",
    },
    "embers": {"pt": "Brasas", "es": "Brasas", "en": "Embers", "fr": "Braises"},
    "bubbles": {"pt": "Bolhas", "es": "Burbujas", "en": "Bubbles", "fr": "Bulles"},
    "sparkles": {
        "pt": "Brilhos",
        "es": "Destellos",
        "en": "Sparkles",
        "fr": "Étincelles",
    },
    "aurora": {"pt": "Aurora", "es": "Aurora", "en": "Aurora", "fr": "Aurore"},
    "pixels": {"pt": "Pixels", "es": "Píxeles", "en": "Pixels", "fr": "Pixels"},
}


# the app's ready-made name colors (ProfileStudio SOLID + GRADIENT): free for everyone
PRESET_STYLES = {
    ("#FF4D6D",),
    ("#FF8A3D",),
    ("#FFC233",),
    ("#9BE15D",),
    ("#2EC4B6",),
    ("#3DA5FF",),
    ("#5B6CFF",),
    ("#9B5DE5",),
    ("#F15BB5",),
    ("#FF4D6D", "#FFC233"),
    ("#00F5D4", "#3DA5FF"),
    ("#5B6CFF", "#F15BB5"),
    ("#2EC4B6", "#9B5DE5"),
    ("#FF5E3A", "#FFD166"),
    ("#FF006E", "#9B5DE5"),
}


def is_preset(value):
    return (
        isinstance(value, (list, tuple))
        and tuple(c.upper() for c in value if isinstance(c, str)) in PRESET_STYLES
    )


def now_utc():
    return datetime.now(timezone.utc)


def colors(value):
    """1 or 2 '#RRGGBB' colors (2 = gradient), normalized to upper case."""
    if not isinstance(value, list) or not 1 <= len(value) <= 2:
        raise ValueError("colors")
    if any(not isinstance(c, str) or not HEX.fullmatch(c) for c in value):
        raise ValueError("colors")
    return [c.upper() for c in value]


def effect_catalog(lang="en"):
    lang = lang if lang in ("pt", "es", "en", "fr") else "en"
    return [
        {"effectId": k, "label": v.get(lang) or v["en"]} for k, v in EFFECTS.items()
    ]


async def is_manager(db, ndc_id, uid):
    """Community leader/owner, or global staff: the same people who can give titles."""
    user = await db.get(table="Users").find_one({"id": uid}, {"role": 1, "status": 1})
    if not user or user.get("status", 0) in INACTIVE_STATUS:
        return False
    if UserRole.is_global_staff(user.get("role", 0)):
        return True
    local = await db.get(f"x{ndc_id}", "Users").find_one(
        {"id": uid}, {"role": 1, "status": 1}
    )
    return (
        bool(local)
        and local.get("status", 0) not in INACTIVE_STATUS
        and UserRole.is_local_admin(local.get("role", 0))
    )


async def is_member(db, ndc_id, uid):
    local = await db.get(f"x{ndc_id}", "Users").find_one(
        {"id": uid}, {"_id": 1, "status": 1}
    )
    return bool(local) and local.get("status", 0) not in INACTIVE_STATUS


def _style(value):
    return (
        {"colors": list(value["colors"])}
        if isinstance(value, dict) and value.get("colors")
        else None
    )


def _effect(value):
    """Built-in effects only (store effects are resolved with their item, see _shown_effect)."""
    return (
        {"effectId": value["effectId"]}
        if isinstance(value, dict) and value.get("effectId") in EFFECTS
        else None
    )


def _effect_id(value):
    if not isinstance(value, dict):
        return None
    effect_id = value.get("effectId")
    return (
        effect_id
        if effect_id in EFFECTS or profile_effects.valid_id(effect_id)
        else None
    )


def _shown_effect(value, items):
    """Public DTO for a saved effect: built-in -> {effectId}; store -> {effectId, kind, url} while the item exists."""
    effect_id = _effect_id(value)
    if effect_id in EFFECTS:
        return {"effectId": effect_id}
    item = items.get(effect_id) if effect_id else None
    return (
        {"effectId": effect_id, "kind": "animation", "url": item["url"]}
        if item
        else None
    )


# ---------------------------------------------------------------- personal (Amino+) choices


async def state(db, uid, lang="en", ndc_id=0):
    """Independent local choices; absent local choices inherit title/global appearance."""
    user = (
        await db.get(table="Users").find_one(
            {"id": uid},
            {
                "isPaidSubscriber": 1,
                "aminoPlus": 1,
                "adminPlus": 1,
                "altaminoNameStyle": 1,
                "altaminoProfileEffect": 1,
            },
        )
        or {}
    )
    store = await profile_effects.catalog(db, uid, lang)
    items = {e["effectId"]: e for e in store}
    out = {
        "plus": plus_active(user),
        "scope": ndc_id or 0,
        "effectCatalog": effect_catalog(lang),
        "storeEffects": store,
        "presetsFree": True,
        "effectsFree": True,
    }
    global_choice = {
        "nameStyle": _style(user.get("altaminoNameStyle")),
        "profileEffect": _shown_effect(user.get("altaminoProfileEffect"), items),
    }
    if not ndc_id:
        out.update(global_choice)
        return out
    local = (
        await db.get(f"x{ndc_id}", "Users").find_one(
            {"id": uid},
            {
                "altaminoProfileEffect": 1,
                "altaminoNameStyle": 1,
                "altaminoNameStyleMode": 1,
                "altaminoProfileEffectMode": 1,
                "titles": 1,
            },
        )
        or {}
    )
    local_style = _style(local.get("altaminoNameStyle"))
    local_effect = _shown_effect(local.get("altaminoProfileEffect"), items)
    title_style = await member_title_style(db, ndc_id, local.get("titles"))
    eligible = lambda style: (
        style if style and (plus_active(user) or is_preset(style["colors"])) else None
    )
    style_mode = (
        "none"
        if local.get("altaminoNameStyleMode") == "none"
        else ("custom" if local_style else "inherit")
    )
    effect_mode = (
        "none"
        if local.get("altaminoProfileEffectMode") == "none"
        else ("custom" if local_effect else "inherit")
    )
    out.update(
        {
            "nameStyleMode": style_mode,
            "profileEffectMode": effect_mode,
            "nameStyle": local_style,
            "profileEffect": local_effect,
            "global": global_choice,
            "titleNameStyle": title_style,
            "nameStyleInherited": style_mode == "inherit",
            "profileEffectInherited": effect_mode == "inherit",
            "effectiveNameStyle": None
            if style_mode == "none"
            else (
                eligible(local_style)
                or title_style
                or eligible(global_choice["nameStyle"])
            ),
            "effectiveProfileEffect": None
            if effect_mode == "none"
            else (local_effect or global_choice["profileEffect"]),
        }
    )
    return out


async def save_personal(db, uid, data, ndc_id=0):
    if not isinstance(data, dict):
        raise ValueError("body")
    data = dict(data)
    apply_all = data.pop("applyToAll", False)
    if type(apply_all) is not bool or (apply_all and ndc_id):
        raise ValueError("scope")
    user = await db.get(table="Users").find_one(
        {"id": uid},
        {
            "isPaidSubscriber": 1,
            "aminoPlus": 1,
            "adminPlus": 1,
            "status": 1,
            "communityList": 1,
        },
    )
    if not user or user.get("status", 0) in INACTIVE_STATUS:
        raise PermissionError("account")
    if ndc_id and not await is_member(db, ndc_id, uid):
        raise LookupError("member")
    if not isinstance(data, dict) or set(data) - {
        "nameStyle",
        "profileEffect",
        "nameStyleMode",
        "profileEffectMode",
    }:
        raise ValueError("fields")
    if ndc_id < 0:
        raise ValueError("scope")
    data = dict(data)
    changes, unset = {}, {}
    for key in ("nameStyle", "profileEffect"):
        mode_key = key + "Mode"
        field = "altamino" + key[0].upper() + key[1:]
        if mode_key not in data:
            if key in data:
                unset[field + "Mode"] = ""  # legacy null retains inheritance
            continue
        mode = data[mode_key]
        if mode not in ("inherit", "none", "custom"):
            raise ValueError(mode_key)
        if mode == "custom":
            if data.get(key) is None:
                raise ValueError(key)
            unset[field + "Mode"] = ""
        elif mode == "none" and ndc_id:
            changes[field + "Mode"] = "none"
            data[key] = None
        else:
            unset[field + "Mode"] = ""
            data[key] = None
    if "nameStyle" in data:
        value = data["nameStyle"]
        if value is None:
            unset["altaminoNameStyle"] = ""
        else:
            if not isinstance(value, dict) or set(value) - {"colors"}:
                raise ValueError("nameStyle")
            chosen = colors(value.get("colors"))
            if not is_preset(chosen) and not plus_active(user):
                raise PermissionError(
                    "plus"
                )  # ready-made colors are free; a custom color needs Amino+
            changes["altaminoNameStyle"] = {"colors": chosen}
    if "profileEffect" in data:
        value = data["profileEffect"]
        if value is None:
            unset["altaminoProfileEffect"] = ""
        else:
            effect_id = value.get("effectId") if isinstance(value, dict) else None
            if (
                not isinstance(value, dict)
                or set(value) - {"effectId"}
                or (
                    effect_id not in EFFECTS and not profile_effects.valid_id(effect_id)
                )
            ):
                raise ValueError("profileEffect")
            if effect_id not in EFFECTS and not await profile_effects.owns(
                db, uid, effect_id
            ):
                raise PermissionError("effect")  # store effects must be bought first
            changes["altaminoProfileEffect"] = {"effectId": effect_id}
    if not changes and not unset:
        raise ValueError("empty")
    update = {}
    if changes:
        update["$set"] = dict(changes, altaminoCosmeticsModifiedAt=now_utc())
    if unset:
        update["$unset"] = unset
    table = db.get(f"x{ndc_id}", "Users") if ndc_id else db.get(table="Users")
    saved = await table.update_one(
        {"id": uid, "status": {"$nin": list(INACTIVE_STATUS)}}, update
    )
    if not saved.matched_count:
        raise LookupError("member" if ndc_id else "account")
    if apply_all:
        for cid in sorted(
            {c for c in user.get("communityList", []) if type(c) is int and c > 0}
        ):
            await db.get(f"x{cid}", "Users").update_one(
                {"id": uid, "status": {"$nin": list(INACTIVE_STATUS)}}, update
            )


# ---------------------------------------------------------------- name color carried by a title (leaders set it)


def title_text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise ValueError("title")
    return value


def title_names(titles):
    return [
        t.get("title")
        for t in (titles or [])
        if isinstance(t, dict) and isinstance(t.get("title"), str)
    ]


async def title_styles(db, ndc_id, names=None):
    query = {"title": {"$in": list(names)}} if names is not None else {}
    return {
        r["title"]: {"colors": list(r["colors"])}
        async for r in db.get(f"x{ndc_id}", "TitleNameStyles").find(query)
    }


async def member_title_style(db, ndc_id, titles):
    """The member's first title (in their own order) that carries a name color."""
    names = title_names(titles)
    if not names:
        return None
    styles = await title_styles(db, ndc_id, names)
    for name in names:
        if name in styles:
            return dict(styles[name], title=name)
    return None


async def set_title_style(db, ndc_id, actor, title, value):
    title = title_text(title)
    table = db.get(f"x{ndc_id}", "TitleNameStyles")
    now = now_utc()
    if value is None:
        await table.delete_one({"title": title})
        saved = None
    else:
        if not isinstance(value, dict) or set(value) - {"colors"}:
            raise ValueError("nameStyle")
        saved = colors(value.get("colors"))
        await table.update_one(
            {"title": title},
            {
                "$set": {"colors": saved, "modifiedBy": actor, "modifiedAt": now},
                "$setOnInsert": {"title": title, "createdAt": now},
            },
            upsert=True,
        )
    await db.get(f"x{ndc_id}", "NameColorAudit").insert_one(
        {"title": title, "actorUid": actor, "colors": saved, "createdAt": now}
    )


# ---------------------------------------------------------------- projection


async def project_profiles(db, profiles, ndc_id=None, *, projection=None):
    """Adds altaminoNameStyle / altaminoProfileEffect to public profile DTOs (in place)."""
    uids = list({p.get("uid") for p in profiles if isinstance(p.get("uid"), str)})
    if not uids:
        return
    if projection is None:
        users = {
            u["id"]: u
            async for u in db.get(table="Users").find(
                {"id": {"$in": uids}},
                {
                    "id": 1,
                    "isPaidSubscriber": 1,
                    "aminoPlus": 1,
                    "adminPlus": 1,
                    "altaminoNameStyle": 1,
                    "altaminoProfileEffect": 1,
                },
            )
        }
    else:
        users = {
            uid: projection.global_users[uid]
            for uid in uids
            if uid in projection.global_users
        }
    local, styles = {}, {}
    if ndc_id:
        if projection is None:
            local = {
                u["id"]: u
                async for u in db.get(f"x{ndc_id}", "Users").find(
                    {
                        "id": {"$in": uids},
                        "$or": [
                            {"titles.0": {"$exists": True}},
                            {"altaminoProfileEffect": {"$exists": True}},
                            {"altaminoNote": {"$exists": True}},
                            {"altaminoNameStyle": {"$exists": True}},
                            {"altaminoNameStyleMode": {"$exists": True}},
                            {"altaminoProfileEffectMode": {"$exists": True}},
                        ],
                    },
                    {
                        "id": 1,
                        "titles": 1,
                        "altaminoNameStyle": 1,
                        "altaminoProfileEffect": 1,
                        "altaminoNameStyleMode": 1,
                        "altaminoProfileEffectMode": 1,
                        "altaminoNote": 1,
                    },
                )
            }
        else:
            local = projection.cosmetic_rows(ndc_id)
        names = {n for row in local.values() for n in title_names(row.get("titles"))}
        styles = await title_styles(db, ndc_id, names) if names else {}
    chosen_effects = [
        _effect_id(row.get("altaminoProfileEffect"))
        for row in list(users.values()) + list(local.values())
    ]
    items = await profile_effects.by_ids(
        db, [e for e in chosen_effects if e and e not in EFFECTS]
    )
    for profile in profiles:
        uid = profile.get("uid")
        ext = (
            profile.get("extensions")
            if isinstance(profile.get("extensions"), dict)
            else {}
        )
        ext = dict(ext)
        ext.pop("altaminoNameStyle", None)
        ext.pop("altaminoProfileEffect", None)
        ext.pop("altaminoNote", None)
        user = users.get(uid) or {}
        here = local.get(uid) or {}
        plus = plus_active(user) if user else False
        style = None
        for name in title_names(here.get("titles")):
            if name in styles:
                style = dict(styles[name], source="title", title=name)
                break
        local_style = _style(here.get("altaminoNameStyle"))
        if local_style and (plus or is_preset(local_style["colors"])):
            style = dict(local_style, source="community")
        own = _style(user.get("altaminoNameStyle"))
        if (
            not style and own and (plus or is_preset(own["colors"]))
        ):  # a custom color shows while Amino+ lasts
            style = dict(own, source="plus" if plus else "preset")
        if here.get("altaminoNameStyleMode") == "none":
            style = None
        if style:
            ext["altaminoNameStyle"] = style
        effect = _shown_effect(
            here.get("altaminoProfileEffect"), items
        ) or _shown_effect(user.get("altaminoProfileEffect"), items)
        if here.get("altaminoProfileEffectMode") == "none":
            effect = None
        if effect:
            ext["altaminoProfileEffect"] = effect
        note = public_note(here.get("altaminoNote"))
        if note:
            ext["altaminoNote"] = note
        profile["extensions"] = ext


# ---------------------------------------------------------------- members editing their own titles

TITLE_COLOR = re.compile(r"#(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})")


async def own_titles(db, ndc_id, uid, value):
    """Profile edit by the member: leaders/agents/staff as before; everyone else may only reorder and recolor
    the titles they were given (no new, renamed or removed titles). Returns the list to store."""
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("customTitles")
    cleaned = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("customTitles")
        color = item.get("color")
        if isinstance(color, int) and not isinstance(color, bool):
            color = "#%06X" % (color & 0xFFFFFF)
        if color is not None and not (
            isinstance(color, str) and TITLE_COLOR.fullmatch(color)
        ):
            raise ValueError("color")
        cleaned.append({"title": title_text(item.get("title")), "color": color})
    if await is_manager(db, ndc_id, uid):
        return cleaned
    local = (
        await db.get(f"x{ndc_id}", "Users").find_one({"id": uid}, {"titles": 1}) or {}
    )
    if sorted(title_names(local.get("titles"))) != sorted(t["title"] for t in cleaned):
        raise PermissionError("titles")
    return cleaned


# ---------------------------------------------------------------- profile note (community profiles)

NOTE_BORDERS = ("gold", "none")
NOTE_HOURS = (
    1,
    6,
    24,
    72,
    168,
)  # how long a note stays; absent / null / 0 = until removed


def note_value(value):
    if not isinstance(value, dict) or set(value) - {"text", "border", "hours"}:
        raise ValueError("note")
    text = value.get("text")
    if not isinstance(text, str):
        raise ValueError("text")
    text = " ".join(text.split())  # one line
    if not 1 <= len(text) <= 60:
        raise ValueError("text")
    border = value.get("border", "gold")
    if border not in NOTE_BORDERS:
        raise ValueError("border")
    hours = value.get("hours") or 0
    if type(hours) is not int or (hours and hours not in NOTE_HOURS):
        raise ValueError("hours")
    return {"text": text, "border": border, "hours": hours}


def _utc(value):
    if not isinstance(value, datetime):
        return None
    return (
        value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    )  # Mongo hands back naive UTC


def public_note(value, now=None):
    if not isinstance(value, dict) or not value.get("text"):
        return None
    expires = _utc(value.get("expiresAt"))
    if expires is not None and expires <= (now or now_utc()):
        return None
    note = {"text": value["text"], "border": value.get("border", "gold")}
    if expires is not None:
        note["hours"] = value.get("hours") or 0
        note["expiresAt"] = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    return note


async def set_note(db, ndc_id, uid, value):
    if not await is_member(db, ndc_id, uid):
        raise LookupError("member")
    table = db.get(f"x{ndc_id}", "Users")
    if value is None:
        await table.update_one({"id": uid}, {"$unset": {"altaminoNote": ""}})
        return None
    note = note_value(value)
    now = now_utc()
    stored = {"text": note["text"], "border": note["border"], "at": now}
    if note["hours"]:
        stored.update(
            hours=note["hours"], expiresAt=now + timedelta(hours=note["hours"])
        )
    await table.update_one({"id": uid}, {"$set": {"altaminoNote": stored}})
    return public_note(stored, now)


async def get_note(db, ndc_id, uid):
    local = (
        await db.get(f"x{ndc_id}", "Users").find_one({"id": uid}, {"altaminoNote": 1})
        or {}
    )
    return public_note(local.get("altaminoNote"))
