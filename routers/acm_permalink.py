"""First-party permalink previews and verified community-scoped broadcast links."""

import re
from html import escape
from urllib.parse import urlsplit
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from helpers.database.mongo import Database
from helpers.processors.session import SessionProcessor
from helpers.community_access import is_member

router = APIRouter()
HOSTS = {"altamino.top", "www.altamino.top", "service.altamino.top"}
ID = re.compile(r"[a-fA-F0-9-]{36}")
CODE = re.compile(r"[A-Za-z0-9_-]{1,128}")
KINDS = {
    0: "user-profile",
    1: "blog",
    2: "blog",
    131: "announcement",
    12: "chat-thread",
    15: "community",
    16: "community",
}
HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; img-src https://media.altamino.top https://static.altamino.top; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
}


def text(value, limit=200):
    return value[:limit] if isinstance(value, str) else ""


async def resolve_target(db, link):
    try:
        u = urlsplit(link)
    except ValueError:
        return None
    parts = u.path.strip("/").split("/") if u.path.strip("/") else []
    ndc = None
    kind = None
    ident = None
    if u.scheme == "ndc":
        if u.netloc in ("g", "x0"):
            ndc = 0
        elif re.fullmatch(r"x[1-9][0-9]{0,9}", u.netloc):
            ndc = int(u.netloc[1:])
        else:
            return None
        if not parts or parts == ["home"]:
            kind, ident = "community", str(ndc)
        elif len(parts) == 2:
            kind, ident = parts
        else:
            return None
    elif u.scheme in ("https", "http") and u.netloc in HOSTS:
        if len(parts) == 2 and parts[0] in ("c", "p", "u") and CODE.fullmatch(parts[1]):
            prefix, code = parts
            if prefix == "c":
                row = await db.get(table="Communities").find_one(
                    {"aminoId": code, "status": 0}
                )
                if row is None and code.isdecimal():
                    row = await db.get(table="Communities").find_one(
                        {"id": int(code), "status": 0}
                    )
                if not row:
                    return None
                ndc, kind, ident = row["id"], "community", str(row["id"])
            else:
                types = [1, 2, 12, 131] if prefix == "p" else [0]
                matches = (
                    await db.get(table="Links")
                    .find({"code": code, "objectType": {"$in": types}})
                    .limit(2)
                    .to_list(length=2)
                )
                if len(matches) == 1:
                    row = matches[0]
                    ndc, kind, ident = (
                        row.get("ndcId"),
                        KINDS[row["objectType"]],
                        row.get("objectId"),
                    )
                elif not matches and prefix == "p" and ID.fullmatch(code):
                    ndc, kind, ident = 0, "announcement", code
                else:
                    return None
        elif (
            len(parts) == 4
            and parts[0] == "web"
            and re.fullmatch(r"x(?:0|[1-9][0-9]{0,9})", parts[1])
        ):
            ndc = int(parts[1][1:])
            kind, ident = parts[2:]
        else:
            return None
    else:
        return None
    if type(ndc) is not int or ndc < 0:
        return None
    if ndc == 0:
        if (
            kind not in ("blog", "announcement")
            or not isinstance(ident, str)
            or not ID.fullmatch(ident)
        ):
            return None
        obj = await db.get("x0", "Blogs").find_one(
            {
                "id": ident,
                "blogType": 0,
                "status": {"$in": [0, None]},
                "hidden": {"$ne": True},
                "isHidden": {"$ne": True},
                "extensions.fansOnly": {"$ne": True},
            },
            {"id": 1, "title": 1, "mediaList": 1},
        )
        if not obj:
            return None
        return (
            0,
            "announcement",
            obj,
            {"name": "AltAmino"},
            f"ndc://g/announcement/{ident}",
        )
    community = await db.get(table="Communities").find_one(
        {"id": ndc, "status": 0},
        {
            "id": 1,
            "name": 1,
            "icon": 1,
            "joinType": 1,
            "hidden": 1,
            "searchable": 1,
            "listedStatus": 1,
        },
    )
    if not community:
        return None
    if kind == "community":
        if str(ident) != str(ndc):
            return None
        obj = community
        canonical = f"ndc://x{ndc}/community/{ndc}"
    elif kind in ("blog", "chat-thread", "user-profile"):
        if not isinstance(ident, str) or not ID.fullmatch(ident):
            return None
        table = {"blog": "Blogs", "chat-thread": "Chats", "user-profile": "Users"}[kind]
        query = {
            "id": ident,
            "status": 0,
            "hidden": {"$ne": True},
            "isHidden": {"$ne": True},
        }
        if kind == "chat-thread":
            query["chatType"] = 2
        if kind == "user-profile":
            query["banned"] = {"$ne": True}
        obj = await db.get(f"x{ndc}", table).find_one(
            query, {"id": 1, "title": 1, "nickname": 1, "icon": 1, "mediaList": 1}
        )
        if not obj:
            return None
        canonical = f"ndc://x{ndc}/{kind}/{ident}"
    else:
        return None
    return ndc, kind, obj, community, canonical


async def same_community_link(db, link, ndcId):
    target = await resolve_target(db, link)
    return target[4] if target and target[0] == ndcId else None


async def preview_viewer(request, db):
    auth = request.headers.get("NDCAUTH", "")
    if not auth.startswith("sid=") or not 8 < len(auth) <= 4096:
        return None
    session = await SessionProcessor.Get(auth[4:])
    uid = (session or {}).get("uid")
    if not uid:
        return None
    account = await db.get(table="Users").find_one(
        {"id": uid, "status": {"$nin": [5, 9, 10, 11]}}, {"id": 1}
    )
    return uid if account else None


def render(title, description="", image="", canonical="", status=200):
    title = escape(text(title), quote=True)
    description = escape(text(description), quote=True)
    try:
        u = urlsplit(image)
    except ValueError:
        u = None
    img = (
        escape(image, quote=True)
        if u
        and u.scheme == "https"
        and u.netloc in ("media.altamino.top", "static.altamino.top")
        else ""
    )
    meta = f'<meta property="og:image" content="{img}">' if img else ""
    anchor = (
        f'<p><a href="{escape(canonical, quote=True)}">Open in AltAmino</a></p>'
        if canonical
        else ""
    )
    body = f'<!doctype html><html><head><meta charset="utf-8"><title>{title}</title><meta property="og:title" content="{title}"><meta property="og:description" content="{description}"><meta name="description" content="{description}">{meta}</head><body><h1>{title}</h1><p>{description}</p>{anchor}</body></html>'
    return HTMLResponse(body, status_code=status, headers=HEADERS)


@router.get("/c/{code}")
@router.get("/p/{code}")
@router.get("/u/{code}")
@router.get("/web/x{ndcId}/{kind}/{code}")
async def permalink_preview(
    request: Request, code: str, ndcId: int | None = None, kind: str | None = None
):
    db = await Database().init()
    try:
        target = await resolve_target(
            db, "https://service.altamino.top" + request.url.path
        )
        if not target:
            return render("Link unavailable", status=404)
        ndc, kind, obj, community, canonical = target
        # A logged-in active member can preview their community content.
        # Without membership expose only a public community's own listing metadata.
        if ndc == 0 and kind == "announcement":
            return render(
                obj.get("title") or "AltAmino",
                "Official AltAmino announcement",
                canonical=canonical,
            )
        uid = await preview_viewer(request, db)
        member = bool(uid and await is_member(db, ndc, uid))
        public = (
            community.get("joinType") in (0, 1, None)
            and not community.get("hidden")
            and community.get("searchable", True)
            and community.get("listedStatus") in (2, None)
        )
        if not member and not (public and kind == "community"):
            return (
                render(
                    "AltAmino link",
                    "Open AltAmino to view this content.",
                    canonical=canonical,
                )
                if public
                else render("Link unavailable", status=404)
            )
        if kind == "community":
            title = obj.get("name")
            image = obj.get("icon") or ""
        elif kind == "user-profile":
            title = obj.get("nickname")
            image = obj.get("icon") or ""
        else:
            title = obj.get("title") or (
                "Public chat" if kind == "chat-thread" else "AltAmino post"
            )
            image = ""
            for item in obj.get("mediaList") or []:
                if (
                    isinstance(item, list)
                    and len(item) > 1
                    and item[0] == 100
                    and isinstance(item[1], str)
                ):
                    image = item[1]
                    break
        return render(
            title or "AltAmino", community.get("name") or "AltAmino", image, canonical
        )
    finally:
        db.close()
