"""Project authoritative cosmetic badges on public profile DTOs in JSON responses."""

import json
import logging

import orjson

from helpers.database.mongo import Database
from helpers.profile_badges import project_payload

log = logging.getLogger(__name__)


OFFICIAL_ROLES = (200, 201)


def neutral_official_roles(node):
    """The AltAmino/ACM apps render any profile with global role 200/201 as the official "Team AltAmino"
    account (User.nickname()/roleName()), hiding the moderator's own name and picture. Global
    moderators are people, so public profiles carry role 0 for every client but AltTeam; permissions
    are always read from the database, and the account object (own, with e-mail) keeps the real role."""
    if isinstance(node, dict):
        if (
            node.get("role") in OFFICIAL_ROLES
            and isinstance(node.get("uid"), str)
            and "nickname" in node
            and "email" not in node
        ):
            node["role"] = 0
        for child in node.values():
            neutral_official_roles(child)
    elif isinstance(node, list):
        for child in node:
            neutral_official_roles(child)


def neutral_projected_roles(payload, projection):
    """Reuse the response's profile index; recheck extensions created by enrichment."""
    nodes = getattr(projection, "nodes", None)
    if nodes is None:
        neutral_official_roles(payload)
        return
    for node, _ in nodes:
        if node.get("role") in OFFICIAL_ROLES and "email" not in node:
            node["role"] = 0
        # Badges/cosmetics only add or replace data inside profile extensions.
        # Newly introduced nested profiles retain the exact legacy role handling.
        neutral_official_roles(node.get("extensions"))


ALTTEAM_AGENT = "Apple iPhone16,1 iOS v15.0 Main/3.22"  # lib/core/api/constants.dart of the AltTeam app


def _is_altteam(user_agent, path):
    """AltTeam needs the real staff roles; every other client (AltAmino sends an iPhone-style agent
    too, "Apple iPhone13,1 iOS v16.5 Main/3.20.0") gets neutral roles on public profiles."""
    return (user_agent or "").startswith(ALTTEAM_AGENT) or "/altteam" in (path or "")


def _loads(body):
    try:
        return orjson.loads(body)
    except Exception:
        return json.loads(body)


def _dumps(payload) -> bytes:
    try:
        return orjson.dumps(payload, option=orjson.OPT_NON_STR_KEYS)
    except Exception:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf8"
        )


async def project_response(
    response, lang="en", path=None, viewer_uid=None, user_agent=None
):
    # /api/v1/x{ndcId}/... -> the community whose cosmetic roles apply
    import re

    match = re.match(r"^/api/v1/x(\d+)/", path or "")
    ndc_id = int(match.group(1)) if match else None
    body = getattr(response, "body", None)
    if not isinstance(body, bytes) or not body or len(body) > 8 * 1024 * 1024:
        return response
    # Skip media, errors and DTOs without profiles without connecting to Mongo.
    if b'"nickname"' not in body or b'"uid"' not in body:
        return response
    try:
        payload = _loads(body)
    except (ValueError, UnicodeDecodeError):
        return response
    db = await Database().init()
    try:
        from helpers.profile_projection import ProfileProjection

        projection = await ProfileProjection(db, payload, ndc_id or 0).load()
        await project_payload(db, payload, lang, ndc_id=ndc_id, projection=projection)
        if not _is_altteam(user_agent, path):
            neutral_projected_roles(payload, projection)
        from helpers.presence import project_presence

        await project_presence(
            db, payload, viewer_uid, ndc_id or 0, projection=projection
        )
        response.body = _dumps(payload)
        response.headers["content-length"] = str(len(response.body))
    except Exception:
        # Cosmetic projection must not prevent login, feeds, chat or moderation.
        # Remove untrusted/precomputed badges rather than display a stale entitlement.
        def clear(node):
            if isinstance(node, dict):
                ext = node.get("extensions")
                if isinstance(ext, dict):
                    ext.pop("profileBadge", None)
                    ext.pop("altaminoNameStyle", None)
                    ext.pop("altaminoProfileEffect", None)
                for child in node.values():
                    clear(child)
            elif isinstance(node, list):
                for child in node:
                    clear(child)

        clear(payload)
        response.body = _dumps(payload)
        response.headers["content-length"] = str(len(response.body))
        log.exception("Cosmetic badge projection unavailable")
    finally:
        db.close()
    return response
