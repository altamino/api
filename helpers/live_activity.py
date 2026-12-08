"""REST live-layer uses the same validated activity semantics as native WS."""

import json
from datetime import datetime, timedelta, timezone
from helpers.database.redis import get as get_redis
from helpers.native_access import NativeAccess, NativeError, native_id
from helpers.database.mongo import Database


class LiveReader:
    def __init__(self, access):
        self.access = access

    async def resource(self, uid, ndc, path):
        if path.startswith("chat-thread/"):
            await self.access.room(uid, ndc, path.split("/", 1)[1])
        elif path and "/" in path:
            kind, target_id = path.split("/", 1)
            native_id(target_id)
            collection = (
                "Users"
                if kind == "user-profile"
                else (
                    "Blogs"
                    if kind in ("blog", "quiz", "poll", "wiki", "item")
                    else None
                )
            )
            if collection is None:
                raise NativeError("This activity resource is not implemented.", 109)
            row = await (await self.access.collection(ndc, collection)).find_one(
                {"id": target_id, "status": {"$nin": [5, 9, 10]}}, {"id": 1}
            )
            if not row:
                raise NativeError("Activity resource is unavailable.", 109)

    async def _raw_entries(self, ndc):
        redis = get_redis()
        cursor = 0
        while True:
            cursor, keys = await redis.scan(
                cursor=cursor, match=f"x{ndc}:activity:*", count=2048
            )
            for offset in range(0, len(keys), 256):
                for raw in await redis.mget(keys[offset : offset + 256]):
                    if not raw:
                        continue
                    try:
                        e = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if (
                        isinstance(e, dict)
                        and e.get("visible")
                        and isinstance(e.get("uid"), str)
                        and isinstance(e.get("path"), str)
                        and isinstance(e.get("actions"), list)
                        and all(isinstance(a, str) for a in e["actions"])
                    ):
                        yield e
            if not cursor:
                break

    async def snapshot_ids(self, ndc, topic, viewer, *, raw_cache=None):
        uids = set()
        visibility = {}
        foreground = {}
        channel_topics = {
            "users-live-chatting": [1],
            "users-live-chatting-private": [1],
            "users-vv-chatting": [3, 4],
            "users-vv-chatting-private": [3, 4],
            "users-watching-videos": [5],
            "users-watching-videos-private": [5],
        }
        if topic in channel_topics:
            threshold = datetime.now(timezone.utc) - timedelta(seconds=90)
            types = channel_topics[topic]
            private = topic.endswith("-private")
            async for channel in (
                await self.access.global_collection("WsChannelState")
            ).find(
                {
                    "ndcId": ndc,
                    "channelType": {"$in": types},
                    "members.lastSeen": {"$gt": threshold},
                }
            ):
                tid = channel.get("threadId")
                room = (
                    await (await self.access.collection(ndc, "Chats")).find_one(
                        {"id": tid}
                    )
                    or {}
                )
                if (
                    not room
                    or room.get("status", 0) in (5, 9, 10)
                    or room.get("channelType", channel.get("channelType")) not in types
                ):
                    continue
                if (room.get("chatType") != 2) != private:
                    continue
                if viewer in room.get("bannedUids", []):
                    continue
                if private:
                    try:
                        await self.access.room(viewer, ndc, tid)
                    except NativeError:
                        continue
                for member in channel.get("members", []):
                    seen = member.get("lastSeen")
                    if (
                        not isinstance(seen, datetime)
                        or seen.replace(tzinfo=seen.tzinfo or timezone.utc) <= threshold
                    ):
                        continue
                    try:
                        await self.access.room(member["uid"], ndc, tid)
                        if await self.access.visible(member["uid"], ndc):
                            uids.add(member["uid"])
                    except (NativeError, KeyError):
                        continue
            return uids
        if "typing-at:" in topic or "recording-at:" in topic:
            from handlers.chat import _redis_set_members

            kind = "typing" if "typing" in topic else "recording"
            return set(
                await _redis_set_members(
                    f"x{ndc}:chat:{topic.rsplit(':', 1)[1]}:{kind}"
                )
            )
        candidates = []
        room_rows = {}
        if raw_cache is None:
            entries = [e async for e in self._raw_entries(ndc)]
        else:
            if ndc not in raw_cache:
                raw_cache[ndc] = [e async for e in self._raw_entries(ndc)]
            entries = raw_cache[ndc]
        for e in entries:
            path, actions = e["path"], e["actions"]
            match = False
            if "-at:" in topic:
                kind = topic.split("users-browsing-", 1)[1].split("-at:", 1)[0]
                match = "Browsing" in actions and path in (
                    kind + "/" + topic.rsplit(":", 1)[1],
                    ("wiki/" if kind == "item" else kind + "/")
                    + topic.rsplit(":", 1)[1],
                )
            elif topic == "users-browsing-pages":
                match = "Browsing" in actions and not path.startswith(
                    (
                        "blog/",
                        "quiz/",
                        "poll/",
                        "item/",
                        "wiki/",
                        "user-profile/",
                        "chat-thread/",
                        "public-chats",
                    )
                )
            elif topic == "users-browsing-blogs":
                match = "Browsing" in actions and path.startswith("blog/")
            elif topic in ("users-browsing-items", "users-browsing-item"):
                match = "Browsing" in actions and path.startswith(("wiki/", "item/"))
            elif topic == "users-browsing-user-profiles":
                match = "Browsing" in actions and path.startswith("user-profile/")
            elif topic == "users-playing-quizzes":
                match = path.startswith(("quiz/", "blog/")) and (
                    "Playing" in actions
                    or (path.startswith("quiz/") and "Browsing" in actions)
                )
            elif topic == "users-polling-polls":
                match = path.startswith(("poll/", "blog/")) and (
                    "Polling" in actions
                    or (path.startswith("poll/") and "Browsing" in actions)
                )
            elif topic == "users-commenting-blogs":
                match = "Commenting" in actions and path.startswith("blog/")
            elif topic == "users-voting-blogs":
                match = "Voting" in actions and path.startswith("blog/")
            elif topic == "users-chatting" and path == "public-chats":
                match = bool(set(actions) & {"Chatting", "Browsing"})
            elif (
                topic in ("users-chatting", "users-chatting-private")
                and bool(set(actions) & {"Chatting", "Browsing"})
                and path.startswith("chat-thread/")
            ):
                tid = path.split("/")[1]
                if tid not in room_rows:
                    room_rows[tid] = (
                        await (await self.access.collection(ndc, "Chats")).find_one(
                            {"id": tid}, {"chatType": 1, "memberList": 1}
                        )
                        or {}
                    )
                room = room_rows[tid]
                if e["uid"] not in room.get("memberList", []):
                    continue
                match = (room.get("chatType") == 2) == (topic == "users-chatting")
                if topic == "users-chatting-private":
                    try:
                        await self.access.room(viewer, ndc, tid)
                    except NativeError:
                        match = False
            if match:
                candidates.append(e)
        # Discard unrelated activities before expensive access/resource checks.
        # Visibility remains freshly verified for every snapshot.
        allowed = await self.access.visible_targets({e["uid"] for e in candidates}, ndc)
        resources = {}
        for e in candidates:
            uid = e["uid"]
            if uid not in allowed:
                continue
            try:
                if e.get("requiresForeground"):
                    if uid not in foreground:
                        foreground[uid] = await self.access.foreground(uid, ndc)
                    if not foreground[uid]:
                        continue
                key = (uid, e["path"])
                if key not in resources:
                    try:
                        await self.resource(uid, ndc, e["path"])
                        resources[key] = True
                    except (NativeError, KeyError):
                        resources[key] = False
                if resources[key]:
                    uids.add(uid)
            except (NativeError, KeyError):
                continue
        return uids


async def activity_users(ndc, topic, viewer=None, visitor=False, *, raw_cache=None):
    category = topic.split(":", 2)[-1] if topic.startswith("ndtopic:") else topic
    allowed = {
        "users-live-chatting-private",
        "users-vv-chatting",
        "users-vv-chatting-private",
        "users-watching-videos",
        "users-watching-videos-private",
        "online-members",
        "users-chatting",
        "users-chatting-private",
        "users-browsing-blogs",
        "users-browsing-pages",
        "users-browsing-items",
        "users-browsing-item",
        "users-browsing-user-profiles",
        "users-playing-quizzes",
        "users-polling-polls",
        "users-commenting-blogs",
        "users-voting-blogs",
        "users-live-chatting",
    }
    import re

    if category not in allowed and not re.fullmatch(
        r"users-browsing-(?:blog|item|user-profile)-at:[0-9a-f-]{36}", category
    ):
        raise NativeError("Unsupported topic.", 109)
    db = await Database().init()
    access = NativeAccess()
    access.db = db
    try:
        if visitor:
            # Public community seen by a non-member: only the online list, nothing about chats or pages.
            if category != "online-members":
                raise NativeError("Active community membership required.")
        else:
            await access.account(viewer, ndc)
        reader = LiveReader(access)
        if category == "online-members":
            uids = set()
            async for key in get_redis().scan_iter(
                match=f"x{ndc}:online:*", count=2048
            ):
                key = key.decode() if isinstance(key, bytes) else key
                uids.add(key.rsplit(":", 1)[-1])
            # Same fresh membership/privacy checks, in bounded batches instead of
            # three Mongo round trips for every online user.
            return sorted(await access.visible_targets(uids, ndc))
        if "-at:" in category:
            kind, target = category.removeprefix("users-browsing-").split("-at:", 1)
            await reader.resource(viewer, ndc, kind + "/" + target)
        return sorted(
            await reader.snapshot_ids(ndc, category, viewer, raw_cache=raw_cache)
        )
    finally:
        db.close()
