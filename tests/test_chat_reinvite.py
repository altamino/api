from inspect import unwrap
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from objects.types import ChatType
from routers import chats


class ChatReinviteTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.thread = {
            "chatType": ChatType.Public,
            "hostId": "host",
            "cohostsIds": ["cohost"],
            "memberList": ["host", "cohost", "member"],
            "bannedUids": ["kicked", "blocked", "other"],
            "invitedList": ["pending"],
        }
        self.chat = AsyncMock()
        self.chat.find_one.return_value = self.thread
        self.chat.update_one.return_value = SimpleNamespace(matched_count=1)
        users = AsyncMock()
        users.find_one.return_value = {"id": "host"}
        db = Mock()
        db.get.side_effect = lambda *args, **kwargs: (
            self.chat if "Chats" in args else users
        )
        self.enterContext(patch.object(chats.Database, "init", return_value=db))
        self.enterContext(
            patch.object(chats.StoreService, "create", return_value=AsyncMock())
        )
        self.enterContext(patch.object(chats.User, "GetUserInfo", return_value={}))
        self.enterContext(
            patch(
                "helpers.constraint_decorator.blocked_between",
                side_effect=lambda db, uid, target: target == "blocked",
            )
        )
        self.push = self.enterContext(patch.object(chats, "send_admin_ws"))

    async def invite(self, uid, *targets):
        state = SimpleNamespace(
            session={"uid": uid}, json_body={"uids": list(targets)}, lang="en"
        )
        await unwrap(chats.invite_to_chat)(SimpleNamespace(state=state), "room")

    async def test_host_reinvites_only_eligible_targets(self):
        await self.invite(
            "host", "kicked", "kicked", "member", "pending", "blocked", "new"
        )
        self.chat.update_one.assert_awaited_once_with(
            {"id": "room", "hostId": "host"},
            {
                "$addToSet": {"invitedList": {"$each": ["kicked", "new"]}},
                "$pull": {"bannedUids": {"$in": ["kicked"]}},
            },
        )
        self.assertEqual(self.push.call_args.args[1], ["kicked", "new"])

    async def test_host_repairs_stuck_group_invite(self):
        self.thread["chatType"] = ChatType.PrivateGroup
        self.thread["invitedList"].append("kicked")
        await self.invite("host", "kicked")
        update = self.chat.update_one.await_args.args[1]
        self.assertEqual(update["$pull"], {"bannedUids": {"$in": ["kicked"]}})
        self.assertEqual(update["$addToSet"], {"invitedList": {"$each": ["kicked"]}})

    async def test_non_hosts_cannot_lift_kicks(self):
        for uid in ("cohost", "member"):
            await self.invite(uid, "kicked")
        self.chat.update_one.assert_not_awaited()
        self.push.assert_not_called()

    async def test_host_change_prevents_notification(self):
        self.chat.update_one.return_value = SimpleNamespace(matched_count=0)
        await self.invite("host", "kicked")
        self.push.assert_not_called()
