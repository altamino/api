import asyncio
from datetime import UTC, datetime

from helpers.chat_media_metadata import preview_content, public_extensions
from helpers.chat_preferences import is_pinned

from helpers.database.mongo import Database
from helpers.store import build_chat_bubble_object
from services.store import StoreService

from .user import User


def _api_time(value):
    """Mongo dates (naive UTC or aware) -> the API's createdTime format; strings pass through."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return value


class Chat:
    BoilerplateMessage = {
        "messageId": "00000000-0000-0000-0000-000000000",
        "authorId": "00000000-0000-0000-0000-000000000",
        "messageType": 100,
        "clientRefId": 0,
        "content": "",
        "mediaType": 0,
        "mediaValue": None,
        "timestamp": 0,
        "createdTime": "1970-01-01T00:00:00Z",
        "extensions": {"mentionedArray": []},
    }

    @staticmethod
    async def GetMemberInfo(
        memberId: str, xndc_users, membershipStatus: bool = True, ndcId: int = 0
    ):
        xndc_data = await xndc_users.find_one({"id": memberId}) or {}
        async with await StoreService.create(memberId, ndcId) as svc:
            xndc_data["iconFrame"] = await svc.frame_icon(xndc_data.get("frameId"))
        return User.GetUserInfo(
            xndc_data, membershipStatus=1 if membershipStatus else 2, ndcId=ndcId
        )

    @staticmethod
    def Member_ShortInfo(
        data: dict,
        role: int | None = None,
        is_invited: bool = False,
        ndcId: int = 0,
    ):
        return {
            "status": data["status"],
            "uid": data["id"],
            "ndcId": ndcId,
            "isGlobal": ndcId == 0,
            "membershipStatus": int(is_invited),
            "role": role or data.get("role", 0),
            "nickname": data["nickname"],
            "icon": data["icon"],
        }

    @staticmethod
    def InternalSticker(sticker_id: str):
        return {
            "sticker": {
                "status": 0,
                "iconV2": f"ndcsticker://e/{sticker_id}",
                "name": None,
                "stickerId": f"e/{sticker_id}",
                "smallIconV2": None,
                "smallIcon": None,
                "stickerCollectionId": None,
                "mediumIcon": None,
                "extensions": None,
                "usedCount": 0,
                "mediumIconV2": None,
                "createdTime": None,
                "icon": f"ndcsticker://e/{sticker_id}",
            },
            "originalStickerId": f"e/{sticker_id}",
        }

    @staticmethod
    async def LongMessage(
        data: dict,
        threadId: str,
        xndc_users,
        ndcId: int = 0,
        mentionedArray: list = [],
        history_table=None,
        chatBubbleVersion=None,
        chatBubbleId=None,
        global_user=None,
        _reply_depth=0,
        frame_cache=None,
    ):
        extensions = public_extensions(
            data.get("extensions"), data.get("messageType"), data.get("mediaType", 0)
        )
        # rebuild quotes from the stored message; never trust client objects
        extensions.pop("replyMessage", None)
        reply_id = extensions.get("replyMessageId")
        if (
            _reply_depth == 0
            and isinstance(reply_id, str)
            and len(reply_id) <= 100
            and reply_id != data.get("messageId")
        ):
            con = None
            try:
                if history_table is None:
                    con = await Database().init()
                    history_table = con.get(f"x{ndcId}", f"_Chat:{threadId}")
                reply_msg_data = await history_table.find_one({"messageId": reply_id})
                if reply_msg_data:
                    extensions["replyMessage"] = await Chat.LongMessage(
                        reply_msg_data,
                        threadId,
                        xndc_users,
                        ndcId=ndcId,
                        history_table=history_table,
                        _reply_depth=1,
                        frame_cache=frame_cache,
                    )
            finally:
                if con is not None:
                    con.close()
        elif _reply_depth:
            extensions.pop("replyMessageId", None)

        xndc_data = await xndc_users.find_one({"id": data["authorId"]}) or {}
        # staff posts may come from outside; use the sender's real global profile
        if (
            not xndc_data
        ):  # Project Team senders and members who already left the community
            team_message = data.get("projectTeamMessage") is True
            db = await Database().init()
            try:
                xndc_data = (
                    await db.get("x0", "Users").find_one({"id": data["authorId"]}) or {}
                )
                if not xndc_data:
                    xndc_data = (
                        await db.get(table="Users").find_one({"id": data["authorId"]})
                        or {}
                    )
                # preserve historical messages if the sender's profile was deleted
                if not team_message:
                    xndc_data = {
                        k: v for k, v in xndc_data.items() if k not in ("role", "_id")
                    }
                xndc_data = {
                    "id": data["authorId"],
                    "status": 0,
                    "nickname": "Project Team" if team_message else "",
                    "createdTime": data["createdTime"],
                    "modifiedTime": data["createdTime"],
                    "following": [],
                    "whoFollows": [],
                    "allowanceWriteToWall": False,
                    "allowanceWriteToPM": False,
                    "extensions": {},
                    **xndc_data,
                }
            finally:
                db.close()

        if global_user is not None:
            global_row = await global_user.find_one({"id": data["authorId"]}) or {}
            xndc_data["tagList"] = list(
                set(global_row.get("tagList", []) + xndc_data.get("tagList", []))
            )

            xndc_data["isPaidSubscriber"] = global_row.get("isPaidSubscriber", False)

            if "isTeamMember" in global_row:
                xndc_data["isTeamMember"] = global_row["isTeamMember"]

            if "isVerified" in global_row:
                xndc_data["isVerified"] = global_row["isVerified"]
            if global_row.get("status", 0) in [9, 10]:
                xndc_data["status"] = global_row["status"]
            if global_row.get("extensions", {}).get("__disabledLevel__"):
                xndc_data.setdefault("extensions", {})["__disabledLevel__"] = (
                    global_row["extensions"]["__disabledLevel__"]
                )
            xndc_data["isBot"] = global_row.get("isBot", False)

        frame_id = xndc_data.get("frameId")
        if not frame_id:
            xndc_data["iconFrame"] = None
        elif frame_cache is None or not isinstance(frame_id, str):
            async with await StoreService.create(data["authorId"], ndcId) as svc:
                xndc_data["iconFrame"] = await svc.frame_icon(frame_id)
        else:
            from copy import deepcopy

            frame_key = (ndcId, data["authorId"], frame_id)
            if frame_key not in frame_cache:
                async with await StoreService.create(data["authorId"], ndcId) as svc:
                    frame_cache[frame_key] = await svc.frame_icon(frame_id)
            xndc_data["iconFrame"] = deepcopy(frame_cache[frame_key])

        ex = xndc_data.get("extensions", {})
        xndc_data["icon"] = (
            None
            if ex.get("hideUserProfile", False) or xndc_data.get("icon") == ""
            else xndc_data.get("icon")
        )

        result = {
            "includedInSummary": True,
            "uid": data["authorId"],
            "author": User.GetUserInfo(xndc_data, ndcId=ndcId),
            "isHidden": False,
            "isEdited": data.get("isEdited", False),
            "messageId": data["messageId"],
            "mediaType": data.get("mediaType", 0),
            "content": data["content"],
            "clientRefId": data.get("clientRefId", 0),
            "threadId": threadId,
            "ndcId": ndcId,
            "createdTime": data["createdTime"],
            "extensions": {"mentionedArray": mentionedArray} | extensions,
            "type": data["messageType"],
            "mediaValue": data.get("mediaValue"),
        }

        if data.get("isEdited") and data.get("editedTime"):
            result["editedTime"] = _api_time(data["editedTime"])

        if chatBubbleId:
            result["chatBubbleId"] = chatBubbleId
            result["chatBubbleVersion"] = chatBubbleVersion or 1

        return result

    @staticmethod
    def ShortMessage(data: dict):
        result = {
            "uid": data["authorId"],
            "type": data["messageType"],
            "mediaType": data.get("mediaType", 0),
            "content": preview_content(data["content"]),
            "messageId": data["messageId"],
            "createdTime": data["createdTime"],
            "isHidden": False,
            "mediaValue": data.get("mediaValue"),
        }
        # expose validated presentation fields only, not arbitrary extensions
        metadata = public_extensions(
            data.get("extensions"), data.get("messageType"), data.get("mediaType", 0)
        )
        present = {
            key: metadata[key]
            for key in ("altaminoSpoiler", "altaminoAlbum")
            if key in metadata
        }
        if present:
            result["extensions"] = present
        if present.get("altaminoSpoiler") is True:
            result["mediaValue"] = None
        return result

    @staticmethod
    async def resolve_chat_bubbles(
        db, ndc_id: int, chat_id: str, member_uids: list[str]
    ) -> dict:
        if not member_uids:
            return {}

        try:
            users_col = db.get(f"x{ndc_id}", "Users")
            docs = await users_col.find(
                {"id": {"$in": member_uids}},
                {"_id": 0, "id": 1, f"chatBubbles.{chat_id}": 1, "bubbleId": 1},
            ).to_list(length=None)

            uid_to_bid = {}
            for u in docs:
                bid = (u.get("chatBubbles") or {}).get(chat_id) or u.get("bubbleId")
                if bid:
                    uid_to_bid[u["id"]] = bid

            if not uid_to_bid:
                return {}

            bubbles_col = db.get(table="ChatBubbles")
            bubble_docs = await bubbles_col.find(
                {"bubbleId": {"$in": list(set(uid_to_bid.values()))}},
                {"_id": 0},
            ).to_list(length=None)
            bubbles_by_id = {
                b["bubbleId"]: build_chat_bubble_object(b) for b in bubble_docs
            }

            return {
                uid: bubbles_by_id[bid]
                for uid, bid in uid_to_bid.items()
                if bid in bubbles_by_id
            }
        except Exception as e:
            print(e)
            return {}

    @staticmethod
    async def Info(
        chatId: str | dict,
        connection=None,
        ndcId: int = 0,
        trigger_uid: str | None = None,
        xndc_users=None,
    ):
        if not connection:
            connection = await Database().init()

        if isinstance(chatId, str):
            chats = connection.get(f"x{ndcId}", "Chats")
            data = await chats.find_one({"id": chatId})
        else:
            data = chatId
            chatId = data.get("id")

        if data is None:
            return (
                None  # because /s/live-layer/public-chats returns error on custom apis
            )

        if xndc_users is None:
            xndc_users = connection.get(f"x{ndcId}", "Users")

        async def _last_message():
            try:
                messages = connection.get(f"x{ndcId}", f"_Chat:{chatId}")
                found = await messages.find_one({"messageId": data["lastMessageId"]})
                return found if found is not None else Chat.BoilerplateMessage
            except Exception as e:
                print("Can't get message for chat:", e)
                return Chat.BoilerplateMessage

        # last message and host are independent: fetch both together
        message, host_xndcId = await asyncio.gather(
            _last_message(),
            xndc_users.find_one({"id": data["hostId"]}),
        )
        host_xndcId = host_xndcId or {}

        if host_xndcId:
            async with await StoreService.create(data["hostId"], ndcId) as svc:
                host_xndcId["iconFrame"] = await svc.frame_icon(
                    host_xndcId.get("frameId")
                )
        else:
            # The host left (or was removed from) this community, so there is no
            # local profile. Show their global public profile without a local role,
            # as messages from departed members do; an empty row crashed GetUserInfo.
            global_host = await connection.get("x0", "Users").find_one(
                {"id": data["hostId"]}
            ) or await connection.get(table="Users").find_one({"id": data["hostId"]})
            host_xndcId = {
                "id": data["hostId"],
                "status": 0,
                "nickname": "",
                "createdTime": data.get("createdTime"),
                "modifiedTime": data.get("createdTime"),
                "following": [],
                "whoFollows": [],
                "allowanceWriteToWall": False,
                "allowanceWriteToPM": False,
                "extensions": {},
                **{
                    k: v
                    for k, v in (global_host or {}).items()
                    if k not in ("role", "_id")
                },
            }

        membershipStatus = 0
        if trigger_uid in data["memberList"]:
            membershipStatus = 1
        elif trigger_uid in data["invitedList"]:
            membershipStatus = 2
        alert_options = data.get("alertOptions", {})
        return {
            "userAddedTopicList": [],
            "uid": data["hostId"],
            "chatBubbles": await Chat.resolve_chat_bubbles(
                connection, ndcId, chatId, data["memberList"]
            ),
            "membersQuota": 9999,
            "membersSummary": [
                Chat.Member_ShortInfo(i, ndcId=ndcId)
                async for i in xndc_users.find(
                    {"id": {"$in": data["memberList"]}}
                ).limit(10)
            ],
            "threadId": data["id"],
            "keywords": None,
            "membersCount": len(data["memberList"] + data["invitedList"]),
            "strategyInfo": "{}",
            "isPinned": await is_pinned(connection, trigger_uid, ndcId, chatId)
            if trigger_uid
            else False,
            "title": data.get("title"),
            "tipInfo": data.get(
                "tipInfo",
                {
                    "tipOptionList": [
                        {
                            "value": 2,
                            "icon": "https://media.altamino.top/monetization/coins.png",
                        },
                        {
                            "value": 10,
                            "icon": "https://media.altamino.top/monetization/stack_of_coins.png",
                        },
                        {
                            "value": 50,
                            "icon": "https://media.altamino.top/monetization/tall_stack_of_coins.png",
                        },
                    ],
                    "tipMaxCoin": 500,
                    "tippersCount": 0,
                    "tippable": True,
                    "tipMinCoin": 1,
                    "tipCustomOption": {
                        "value": None,
                        "icon": "https://media.altamino.top/monetization/bag_of_coins.png",
                    },
                    "tippedCoins": 0,
                    "tippersList": [],
                },
            ),
            "membershipStatus": membershipStatus,
            "content": data.get("description"),
            "needHidden": False,
            "alertOption": alert_options.get(trigger_uid, 1),
            "lastReadTime": data["lastReadedList"].get(
                trigger_uid,
                datetime.fromtimestamp(0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
            "type": data["chatType"],
            "publishToGlobal": 1 if data.get("publishToGlobal") == 1 else 0,
            "status": data["status"],
            "modifiedTime": data["modifiedTime"],
            "lastMessageSummary": Chat.ShortMessage(message),
            "condition": 1 if data["chatType"] == 2 else 0,
            "icon": data.get("icon"),
            "latestActivityTime": message["createdTime"],
            "author": User.GetUserInfo(host_xndcId, ndcId=ndcId),
            "extensions": {
                "featuredType": data.get("featuredType", 0),
                "viewOnly": data.get("isViewMode", False),
                "coHost": data["cohostsIds"],
                "language": "en",
                "membersCanInvite": data["canMembersInvite"],
                "screeningRoomPermission": {"action": 2},
                "bm": [100, data["background"], None, None, None, {}],
                "bannedMemberUidList": data["bannedUids"],
                "visibility": 2,
                "lastMembersSummaryUpdateTime": 1703655999,
                "fansOnly": bool(data.get("fansOnly", False)),
                "vvChatJoinType": data.get("vvChatJoinType", 1),
                "channelType": data.get("channelType", 0),
                "announcement": data["announcement"],
                "pinAnnouncement": data["pinAnnouncement"],
                "altaminoRpgMode": data.get("altaminoRpgMode") is True,
            },
            "ndcId": ndcId,
            "isGlobal": ndcId == 0,
            "createdTime": data["createdTime"],
        }
