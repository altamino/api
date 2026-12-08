"""Fresh, bounded-to-one-response source rows shared by cosmetic projections.

No cross-request positive caches: bans, revoked entitlements and privacy are read
again on the next request. Raw rows never become public response fields.
"""

import asyncio

GLOBAL_FIELDS = {
    field: 1
    for field in (
        "id",
        "status",
        "onlineStatus",
        "isPaidSubscriber",
        "aminoPlus",
        "adminPlus",
        "profileBadgeSelection",
        "lastAwardedProfileBadgeId",
        "altaminoNameStyle",
        "altaminoProfileEffect",
    )
}
LOCAL_FIELDS = {
    field: 1
    for field in (
        "id",
        "status",
        "onlineStatus",
        "profileBadgeSelection",
        "lastAwardedProfileBadgeId",
        "titles",
        "altaminoNameStyle",
        "altaminoProfileEffect",
        "altaminoNameStyleMode",
        "altaminoProfileEffectMode",
        "altaminoNote",
    )
}


class ProfileProjection:
    def __init__(self, db, payload, ndc_id=0):
        self.db = db
        self.nodes = []
        self.badge_nodes = []
        self.global_users = {}
        self.local_rows = {}

        def walk(value, badges_allowed=True):
            if isinstance(value, dict):
                if isinstance(value.get("uid"), str) and "nickname" in value:
                    scope = value.get("ndcId", ndc_id)
                    if type(scope) is not int or scope < 0:
                        scope = ndc_id
                    self.nodes.append((value, scope))
                    if badges_allowed:
                        self.badge_nodes.append(value)
                for key, child in value.items():
                    if isinstance(child, (dict, list)):
                        walk(
                            child,
                            badges_allowed and key not in ("extensions", "badgeState"),
                        )
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, (dict, list)):
                        walk(child, badges_allowed)

        walk(payload)
        self.ids = list({node["uid"] for node, _ in self.nodes})
        self.scopes = {0, ndc_id} | {scope for _, scope in self.nodes}

    async def load(self):
        if not self.ids:
            return self
        query = {"id": {"$in": self.ids}}

        async def global_rows():
            return {
                row["id"]: row
                async for row in self.db.get(table="Users").find(query, GLOBAL_FIELDS)
            }

        async def local_rows(scope):
            return scope, [
                row
                async for row in self.db.get(f"x{scope}", "Users").find(
                    query, LOCAL_FIELDS
                )
            ]

        results = await asyncio.gather(
            global_rows(), *(local_rows(scope) for scope in self.scopes)
        )
        self.global_users = results[0]
        self.local_rows = {scope: rows for scope, rows in results[1:]}
        return self

    def local(self, scope, predicate=None):
        # Filter before indexing by id, preserving legacy duplicate-row behavior.
        return {
            row["id"]: row
            for row in self.local_rows.get(scope, [])
            if predicate is None or predicate(row)
        }

    def cosmetic_rows(self, scope):
        def eligible(row):
            titles = row.get("titles")
            has_title = (isinstance(titles, list) and bool(titles)) or (
                isinstance(titles, dict) and "0" in titles
            )
            return has_title or any(
                key in row
                for key in (
                    "altaminoProfileEffect",
                    "altaminoNote",
                    "altaminoNameStyle",
                    "altaminoNameStyleMode",
                    "altaminoProfileEffectMode",
                )
            )

        return self.local(scope, eligible)
