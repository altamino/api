"""Linked communities on the global profile (the app's "Linked Communities" row and its editor).

The member picks which of their joined communities show on their global profile, in their own order
(global Users.linkedCommunities = [ndcId, ...]). Leaving a community drops it from the list on read.
"""

from objects.communities import Communities

MAX_LINKED = 50


async def _user(db, uid):
    return (
        await db.get(table="Users").find_one(
            {"id": uid}, {"linkedCommunities": 1, "communityList": 1}
        )
        or {}
    )


def _joined(row):
    return [n for n in row.get("communityList") or [] if isinstance(n, int)]


def _linked(row):
    joined = set(_joined(row))
    seen, out = set(), []
    for n in row.get("linkedCommunities") or []:
        if isinstance(n, int) and n in joined and n not in seen:
            seen.add(n)
            out.append(n)
    return out


async def objects(db, ids, viewer):
    """Community objects in the given order; missing communities are skipped."""
    if not ids:
        return []
    found = {}
    async for item in db.get(table="Communities").find({"id": {"$in": list(ids)}}):
        found[item["id"]] = await Communities.Info(item, db, viewer)
    return [found[n] for n in ids if n in found]


async def profile_list(db, uid, viewer):
    return await objects(db, _linked(await _user(db, uid)), viewer)


async def listing(db, uid, viewer):
    row = await _user(db, uid)
    linked = _linked(row)
    unlinked = (
        [n for n in _joined(row) if n not in set(linked)] if viewer == uid else []
    )
    return {
        "linkedCommunityList": await objects(db, linked, viewer),
        "unlinkedCommunityList": await objects(db, unlinked, viewer),
    }


async def link(db, uid, ndc):
    row = await _user(db, uid)
    if ndc not in _joined(row):
        raise LookupError("not joined")
    linked = _linked(row)
    if ndc not in linked:
        if len(linked) >= MAX_LINKED:
            raise ValueError("too many")
        linked.append(ndc)
    await db.get(table="Users").update_one(
        {"id": uid}, {"$set": {"linkedCommunities": linked}}
    )
    return linked


async def unlink(db, uid, ndc):
    linked = [n for n in _linked(await _user(db, uid)) if n != ndc]
    await db.get(table="Users").update_one(
        {"id": uid}, {"$set": {"linkedCommunities": linked}}
    )
    return linked


async def reorder(db, uid, ids):
    if (
        not isinstance(ids, list)
        or not all(type(n) is int for n in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("ndcIds")
    linked = _linked(await _user(db, uid))
    if set(ids) != set(linked):
        raise ValueError("ndcIds")
    await db.get(table="Users").update_one(
        {"id": uid}, {"$set": {"linkedCommunities": ids}}
    )
    return ids
