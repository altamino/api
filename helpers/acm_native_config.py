"""Native ACM configuration translation. Explicit allowlist; no arbitrary Mongo paths."""

from copy import deepcopy
from objects.communities import (
    RANKING_TABLE,
    _build_pages,
    _build_appearance,
    _build_leaderboards,
    MODULE_DEFAULTS,
)

POST_TYPES = {
    "publicChatRooms": "chat",
    "blog": "blog",
    "poll": "poll",
    "image": "image",
    "question": "question",
    "catalogEntry": "catalog",
    "quiz": "quiz",
    "story": "story",
    "webLink": "webLink",
    "liveMode": "liveMode",
}
BOOL_FIELDS = {
    "chat": {
        "spamProtectionEnabled",
        "avChat.screeningRoomEnabled",
        "avChat.audioEnabled",
        "avChat.audio2Enabled",
        "avChat.videoEnabled",
        "avChat.privacyProtectionEnabled",
    },
    "ranking": set(),
    "featured": {"postEnabled", "memberEnabled", "publicChatRoomEnabled"},
    "catalog": {"curationEnabled"},
    "influencer": {"lock"},
}
INT_FIELDS = {
    "featured": {"layout": (0, 10)},
    "influencer": {"maxVipNumbers": (1, 100), "maxVipMonthlyFee": (1, 500)},
}
MODULES = set(MODULE_DEFAULTS)


def _module(conf, name):
    mods = conf.setdefault("modules", {})
    v = mods.get(name)
    if not isinstance(v, dict):
        v = {"enabled": v} if type(v) is bool else {}
        mods[name] = v
    return v


def _set_nested(root, field, value):
    parts = field.split(".")
    for p in parts[:-1]:
        if not isinstance(root.get(p), dict):
            root[p] = {}
        root = root[p]
    root[parts[-1]] = value


def _bool(v):
    if type(v) is not bool:
        raise ValueError("boolean required")
    return v


def _int(v, lo, hi):
    if type(v) is not int or not lo <= v <= hi:
        raise ValueError("integer out of range")
    return v


def _text(v, n):
    if not isinstance(v, str) or len(v) > n:
        raise ValueError("invalid text")
    return v


def _priv(v):
    if not isinstance(v, dict) or set(v) - {"type", "minLevel"} or "type" not in v:
        raise ValueError("invalid privilege")
    return {
        "accessType": _int(v["type"], 0, 10),
        "minLevel": _int(v.get("minLevel", 3), 0, 20),
    }


def _nav(v):
    if not isinstance(v, list) or len(v) > 100:
        raise ValueError("invalid navigation")
    out = []
    for item in v:
        if not isinstance(item, dict) or set(item) - {"id", "isStartPage"}:
            raise ValueError("invalid navigation entry")
        ent = {"id": _text(item.get("id"), 128)}
        if not ent["id"] or ent["id"] in [i["id"] for i in out]:
            raise ValueError("duplicate")
        if "isStartPage" in item:
            ent["isStartPage"] = _bool(item["isStartPage"])
        out.append(ent)
    if sum(i.get("isStartPage", False) for i in out) > 1:
        raise ValueError("multiple start pages")
    return out


def apply_config(original, body):
    import re
    from uuid import uuid4

    conf = deepcopy(original or {})
    ops = body.get("batch") if "batch" in body else [body]
    if not isinstance(ops, list) or not 1 <= len(ops) <= 100:
        raise ValueError("invalid batch")
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("invalid operation")
        path = op.get("path")
        v = op.get("value")
        action = op.get("action", "set")
        if (
            not isinstance(path, str)
            or len(path) > 256
            or action not in ("set", "add", "delete")
        ):
            raise ValueError("invalid path")
        if action == "set" and "value" not in op:
            raise ValueError("missing value")
        # Handle only the concrete built-in leaderboard properties sent by ACM.
        if m := re.fullmatch(
            r"module\.ranking\.leaderboardList\[id=([1-5])\]\.(enabled|style\.backgroundMediaList)",
            path,
        ):
            rows = deepcopy(_build_leaderboards(conf))
            row = next(i for i in rows if i["id"] == m[1])
            if m[2] == "enabled" and action == "set":
                row["enabled"] = _bool(v)
            elif m[2] == "style.backgroundMediaList":
                style = row.get("style")
                if not isinstance(style, dict):
                    style = {}
                if action == "delete":
                    style.pop("backgroundMediaList", None)
                elif action == "set":
                    from urllib.parse import urlsplit

                    if not isinstance(v, list) or len(v) > 1:
                        raise ValueError("invalid leaderboard media")
                    for media in v:
                        if (
                            not isinstance(media, list)
                            or len(media) != 3
                            or type(media[0]) is not int
                            or media[0] != 100
                            or not isinstance(media[1], str)
                            or len(media[1]) > 2048
                            or media[2] is not None
                        ):
                            raise ValueError("invalid leaderboard media")
                        u = urlsplit(media[1])
                        if (
                            u.scheme != "https"
                            or u.hostname
                            not in ("media.altamino.top", "static.altamino.top")
                            or u.username
                            or u.password
                            or u.port not in (None, 443)
                        ):
                            raise ValueError("invalid leaderboard media host")
                    style["backgroundMediaList"] = deepcopy(v)
                else:
                    raise ValueError("unsupported leaderboard action")
                row["style"] = style
            else:
                raise ValueError("unsupported leaderboard action")
            conf["leaderboardList"] = rows
        elif path.startswith("module.") and action == "set":
            bits = path.split(".")
            name = bits[1]
            field = ".".join(bits[2:])
            if name not in MODULES:
                raise ValueError("unknown module")
            if name == "post" and field.startswith("postType."):
                x = field.split(".")
                if len(x) != 3 or x[1] not in POST_TYPES:
                    raise ValueError("unknown post type")
                mod = _module(conf, POST_TYPES[x[1]])
                if x[2] == "enabled":
                    mod["enabled"] = _bool(v)
                elif x[2] == "privilege":
                    mod.update(_priv(v))
                else:
                    raise ValueError("unknown post field")
            elif name == "ranking" and field == "leaderboardEnabled":
                _module(conf, "leaderboard")["enabled"] = _bool(v)
            elif field == "enabled" or field in BOOL_FIELDS.get(name, set()):
                _set_nested(_module(conf, name), field, _bool(v))
            elif field in INT_FIELDS.get(name, {}):
                _module(conf, name)[field] = _int(v, *INT_FIELDS[name][field])
            elif name == "chat" and field == "publicChat.privilege":
                _module(conf, "chat").update(_priv(v))
            elif name == "chat" and field == "publicChat.enabled":
                _module(conf, "chat")["publicChatEnabled"] = _bool(v)
            elif name == "sharedFolder" and field in (
                "uploadPrivilege",
                "albumManagePrivilege",
            ):
                _module(conf, name)[field] = (
                    _priv(v)["accessType"] if isinstance(v, dict) else _int(v, 0, 10)
                )
            elif name == "ranking" and field == "rankingTable":
                if v is not None:
                    raise ValueError("only reset supported")
                conf.pop("rankingTable", None)
            elif name == "ranking" and re.fullmatch(
                r"rankingTable\[id=[0-9]+\]\.title", field
            ):
                ident = field.split("=")[1].split("]")[0]
                table = deepcopy(conf.get("rankingTable", RANKING_TABLE))
                row = next((i for i in table if str(i.get("id")) == ident), None)
                if row is None:
                    raise ValueError("unknown rank")
                row["title"] = _text(v, 80)
                conf["rankingTable"] = table
            else:
                raise ValueError("unsupported module property")
        elif path == "general.welcomeMessage" and action == "set":
            if not isinstance(v, dict) or set(v) - {"enabled", "text"}:
                raise ValueError("invalid welcome message")
            if "enabled" in v:
                conf["welcomeMessageEnabled"] = _bool(v["enabled"])
            if "text" in v:
                conf["welcomeMessage"] = _text(v["text"], 10000)
        elif path == "general.invitePermission" and action == "set":
            conf["invitePermission"] = _int(v, 0, 10)
        elif path == "appearance.leftSidePanel.style.iconColor":
            if action == "delete":
                conf.pop("sidepanelIconColor", None)
            elif action == "set":
                if not isinstance(v, str) or not re.fullmatch(r"#[0-9a-fA-F]{6,8}", v):
                    raise ValueError("invalid color")
                conf["sidepanelIconColor"] = v
            else:
                raise ValueError("unsupported action")
        elif path == "appearance.homePage.navigation":
            if action == "set":
                conf["homepageNav"] = _nav(v)
            elif action == "add":
                old = deepcopy(_build_appearance(conf)["homePage"]["navigation"])
                conf["homepageNav"] = _nav(old + [v])
            else:
                raise ValueError("unsupported action")
        elif path == "appearance.leftSidePanel.navigation" and action == "set":
            if not isinstance(v, dict) or set(v) - {"level1", "level2"}:
                raise ValueError("invalid sidepanel")
            if "level1" in v:
                conf["sidepanelTopNav"] = _nav(v["level1"])
            if "level2" in v:
                conf["sidepanelBottomNav"] = _nav(v["level2"])
        elif path == "page.customList" and action == "add":
            if not isinstance(v, dict) or set(v) - {"url", "alias", "originalTitle"}:
                raise ValueError("invalid page")
            url = _text(v.get("url"), 2048)
            if not url.startswith(("ndc://", "https://", "http://")):
                raise ValueError("invalid URL")
            pages = conf.setdefault("pageCustomList", [])
            if len(pages) >= 100:
                raise ValueError("too many pages")
            pages.append(
                {
                    "id": str(uuid4()),
                    "url": url,
                    "alias": _text(v.get("alias", ""), 100),
                    "originalTitle": _text(v.get("originalTitle", ""), 100),
                    "parentId": None,
                }
            )
        elif m := re.fullmatch(
            r"page\.(defaultList|customList)\[id=([A-Za-z0-9_-]{1,128})\](\.alias)?",
            path,
        ):
            key = "pageDefaultList" if m[1] == "defaultList" else "pageCustomList"
            rows = deepcopy(_build_pages(conf.get("modules", {}), conf)[m[1]])
            row = next((i for i in rows if i.get("id") == m[2]), None)
            if row is None:
                raise ValueError("unknown page")
            if action == "set" and m[3]:
                row["alias"] = None if v is None else _text(v, 100)
            elif action == "delete" and key == "pageCustomList" and not m[3]:
                rows.remove(row)
                for k in ("homepageNav", "sidepanelTopNav", "sidepanelBottomNav"):
                    if k in conf:
                        conf[k] = [i for i in conf[k] if i.get("id") != m[2]]
            else:
                raise ValueError("unsupported page operation")
            conf[key] = rows
        elif (
            m := re.fullmatch(
                r"appearance\.homePage\.navigation\[id=([A-Za-z0-9_-]{1,128})\]\.isStartPage",
                path,
            )
        ) and action == "set":
            flag = _bool(v)
            rows = deepcopy(_build_appearance(conf)["homePage"]["navigation"])
            if not any(i.get("id") == m[1] for i in rows):
                raise ValueError("unknown page")
            for i in rows:
                if flag or i.get("id") == m[1]:
                    i["isStartPage"] = flag and i.get("id") == m[1]
            conf["homepageNav"] = _nav(rows)
        else:
            raise ValueError("unsupported configuration path")
    return conf
