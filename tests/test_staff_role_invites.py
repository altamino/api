from inspect import unwrap
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from objects.types import UserRole
from routers import altacm, communities

NDC = 460


class FakeDb:
    def __init__(self):
        self.tables = {}
        self.close = Mock()

    def get(self, *args, **kwargs):
        if "table" in kwargs:
            key = (args[0] if args else kwargs.get("database"), kwargs["table"])
        else:
            key = args
        return self.tables.setdefault(key, AsyncMock())


def rows(table, data):
    async def find_one(query, *args, **kwargs):
        return data.get(query.get("id"))

    table.find_one.side_effect = find_one
    table.update_one.return_value = SimpleNamespace(matched_count=1)


def request(uid, path, body=None):
    state = SimpleNamespace(
        session={"uid": uid, "validsession": True}, json_body=body or {}, lang="en"
    )
    return SimpleNamespace(state=state, url=SimpleNamespace(path=path))


class RoleTargetTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = FakeDb()
        rows(
            self.db.get(table="Users"),
            {
                "mod": {"role": UserRole.AltAminoMod},
                "admin": {"role": UserRole.AltAminoAdmin},
                "staff": {"role": UserRole.AltAminoStaff},
                "system": {"role": UserRole.System},
                "feed": {"role": UserRole.Feed},
                "user": {"role": UserRole.User},
                "banned": {"role": UserRole.AltAminoMod, "status": 9},
            },
        )
        local = self.db.get(f"x{NDC}", "Users")
        local.find_one.side_effect = lambda query, *a, **k: {"id": query["id"]}
        self.enterContext(
            patch.object(communities, "is_member", AsyncMock(return_value=True))
        )

    async def target(self, uid, invite):
        return await communities._role_target(self.db, NDC, uid, invite=invite)

    async def test_staff_can_be_invited(self):
        for uid in ("mod", "admin", "staff", "user"):
            self.assertEqual(await self.target(uid, True), {"id": uid}, uid)

    async def test_service_accounts_cannot_be_invited(self):
        for uid in ("system", "feed", "banned"):
            self.assertIsNone(await self.target(uid, True), uid)

    async def test_staff_roles_cannot_be_removed(self):
        for uid in ("mod", "admin", "staff", "system"):
            self.assertIsNone(await self.target(uid, False), uid)
        self.assertEqual(await self.target("user", False), {"id": "user"})


class RoleEndpointTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = FakeDb()
        rows(
            self.db.get(table="Users"),
            {"owner": {"role": 0}, "mod": {"role": UserRole.AltAminoMod}},
        )
        self.local = self.db.get(f"x{NDC}", "Users")
        rows(
            self.local,
            {
                "owner": {"id": "owner", "role": UserRole.Agent},
                "mod": {"id": "mod", "role": UserRole.Leader},
                "fresh": {"id": "fresh", "role": UserRole.User},
            },
        )
        self.notices = self.db.get(f"x{NDC}", "Notices")
        self.notices.find_one.return_value = None
        self.enterContext(
            patch.object(communities.Database, "init", return_value=self.db)
        )
        self.enterContext(
            patch.object(communities, "is_member", AsyncMock(return_value=True))
        )
        self.enterContext(
            patch.object(
                communities,
                "_role_actor",
                AsyncMock(return_value={"agent": "owner"}),
            )
        )
        self.enterContext(
            patch.object(communities.Communities, "invalidate_head_cache", AsyncMock())
        )

    async def test_owner_invites_staff_member(self):
        self.local.find_one.side_effect = None
        self.local.find_one.return_value = {"id": "mod", "role": UserRole.User}
        await communities.acm_invite_role(
            request("owner", f"/x{NDC}/s/user-profile/mod/leader"), NDC, "mod"
        )
        row = self.notices.insert_one.await_args.args[0]
        self.assertEqual((row["targetUid"], row["noticeType"]), ("mod", 1))

    async def test_owner_cannot_remove_staff_role(self):
        await communities.acm_remove_role(
            request("owner", f"/x{NDC}/s/user-profile/mod/leader"), NDC, "mod"
        )
        self.local.update_one.assert_not_awaited()


class AltAcmPromoteTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = FakeDb()
        rows(
            self.db.get(table="Users"),
            {
                "owner": {"id": "owner", "role": 0},
                "mod": {"id": "mod", "role": UserRole.AltAminoMod},
                "staff": {"id": "staff", "role": UserRole.AltAminoStaff},
                "user": {"id": "user", "role": 0},
            },
        )
        self.local = self.db.get(f"x{NDC}", "Users")
        rows(
            self.local,
            {
                "owner": {"id": "owner", "role": UserRole.Agent},
                "mod": {"id": "mod", "role": UserRole.Leader},
                "staff": {"id": "staff", "role": UserRole.User},
                "user": {"id": "user", "role": UserRole.User},
            },
        )
        self.enterContext(patch.object(altacm.Database, "init", return_value=self.db))
        self.enterContext(patch.object(altacm, "_audit", AsyncMock()))
        self.enterContext(
            patch.object(altacm.Communities, "invalidate_head_cache", AsyncMock())
        )

    async def promote(self, actor, target, method="POST", role=UserRole.Leader):
        req = request(actor, "", {"role": role})
        req.method = method
        await unwrap(altacm.promotions)(req, NDC, target)

    async def test_owner_cannot_change_staff_roles(self):
        await self.promote("owner", "mod", "DELETE")
        await self.promote("owner", "staff")
        self.local.update_one.assert_not_awaited()

    async def test_owner_still_manages_members(self):
        await self.promote("owner", "user")
        self.local.update_one.assert_awaited_once_with(
            {"id": "user"}, {"$set": {"role": UserRole.Leader}}
        )

    async def test_staff_can_remove_staff_local_role(self):
        await self.promote("staff", "mod", "DELETE")
        self.local.update_one.assert_awaited_once_with(
            {"id": "mod"}, {"$set": {"role": UserRole.User}}
        )
