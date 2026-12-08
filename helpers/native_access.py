"""Native signalling ACLs. Identity always comes from the authenticated SID."""

import asyncio
from uuid import UUID
from helpers.database.mongo import Database


class NativeError(Exception):
    def __init__(self, message, code=110):
        super().__init__(message)
        self.code = code


def native_id(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise NativeError("Invalid object identifier.", 101)


class NativeAccess:
    def __init__(self):
        self.db = None

    async def store(self):
        if self.db is None:
            self.db = await Database().init()
        return self.db

    async def close(self):
        if self.db:
            self.db.close()

    async def collection(self, ndc, name):
        return (await self.store()).get(f"x{ndc}", name)

    async def global_collection(self, name):
        return (await self.store()).get(table=name)

    async def account(self, uid, ndc):
        if (
            not isinstance(ndc, int)
            or isinstance(ndc, bool)
            or not 0 <= ndc <= 2147483647
        ):
            raise NativeError("Invalid community.", 101)
        global_row = await (await self.global_collection("Users")).find_one(
            {"id": uid}, {"status": 1}
        )
        row = await (await self.collection(ndc, "Users")).find_one({"id": uid})
        if (
            not global_row
            or global_row.get("status", 0) in (5, 9, 10)
            or not row
            or row.get("status", 0) in (5, 9, 10)
        ):
            raise NativeError("Active community membership required.")
        return row

    async def room(self, uid, ndc, tid, organizer=False):
        await self.account(uid, ndc)
        native_id(tid)
        room = await (await self.collection(ndc, "Chats")).find_one({"id": tid})
        if (
            not room
            or room.get("status", 0) in (5, 9, 10)
            or uid not in room.get("memberList", [])
            or uid in room.get("bannedUids", [])
        ):
            raise NativeError("Active chat membership required.")
        if organizer and not self.organizer(room, uid):
            raise NativeError("Host or co-host permission required.")
        return room

    @staticmethod
    def organizer(room, uid):
        return (
            uid == room.get("hostId")
            or uid in room.get("cohostsIds", [])
            or (room.get("chatType") == 0 and uid in room.get("memberList", []))
        )

    async def profile(self, uid, ndc, viewer):
        from objects.user import User

        try:
            row = await self.account(uid, ndc)
        except NativeError:
            return None
        reader = (
            await (await self.collection(ndc, "Users")).find_one(
                {"id": viewer}, {"following": 1}
            )
            or {}
        )
        profile = User.OwnNonSensetiveProfile(row, ndcId=ndc)
        bits = (
            0
            if uid == viewer
            else int(uid in (reader.get("following") or []))
            + 2 * int(viewer in (row.get("following") or []))
        )
        visible = await self.visible(uid, ndc)
        return dict(
            profile,
            followingStatus=bits,
            membershipStatus=bits,
            onlineStatus=1 if visible else 2,
        )

    async def visible(self, uid, ndc):
        """Saved invisibility is a privacy choice, separate from transport liveness."""
        local = await self.account(uid, ndc)
        global_row = (
            await (await self.collection(0, "Users")).find_one(
                {"id": uid}, {"onlineStatus": 1}
            )
            or {}
        )
        return all(
            row.get("onlineStatus", 1) not in (2, 3) for row in (global_row, local)
        )

    async def visible_targets(self, targets, ndc):
        """Fresh batched membership and privacy checks, never cached across snapshots."""
        if (
            not isinstance(ndc, int)
            or isinstance(ndc, bool)
            or not 0 <= ndc <= 2147483647
        ):
            raise NativeError("Invalid community.", 101)
        targets = list(dict.fromkeys(targets))
        if not targets:
            return set()
        global_users = await self.global_collection("Users")
        local_users = await self.collection(ndc, "Users")
        zero_users = local_users if ndc == 0 else await self.collection(0, "Users")
        blocked = (5, 9, 10)
        invisible = (2, 3)

        async def load(users, ids):
            rows = {}
            duplicates = set()
            async for row in users.find(
                {"id": {"$in": ids}},
                {"_id": 0, "id": 1, "status": 1, "onlineStatus": 1},
            ):
                uid = row.get("id")
                if uid in rows:
                    duplicates.add(uid)
                else:
                    rows[uid] = row
            for uid in duplicates:
                rows[uid] = {"status": 9, "onlineStatus": 2}
            return rows

        result = set()
        for offset in range(0, len(targets), 128):
            ids = targets[offset : offset + 128]
            if ndc == 0:
                g, l = await asyncio.gather(
                    load(global_users, ids), load(local_users, ids)
                )
                z = l
            else:
                g, l, z = await asyncio.gather(
                    load(global_users, ids),
                    load(local_users, ids),
                    load(zero_users, ids),
                )
            for uid in ids:
                gr, lr, zr = g.get(uid), l.get(uid), z.get(uid, {})
                if (
                    gr
                    and lr
                    and gr.get("status", 0) not in blocked
                    and lr.get("status", 0) not in blocked
                    and lr.get("onlineStatus", 1) not in invisible
                    and zr.get("onlineStatus", 1) not in invisible
                ):
                    result.add(uid)
        return result

    async def foreground(self, uid, ndc):
        """A transport heartbeat is not proof that this community is foreground."""
        from helpers.database.redis import get as get_redis

        redis = get_redis()
        async for key in redis.scan_iter(match=f"x{ndc}:presence:{uid}:*", count=2048):
            if await redis.get(key) in ("1", b"1"):
                return True
        return False
