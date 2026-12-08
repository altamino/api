"""Request-scoped batch reads; no shared profile cache or stale auth state."""

from copy import deepcopy


class PageLookup:
    def __init__(self, collection, field, rows=None, projection=None):
        self.collection = collection
        self.field = field
        self.projection = projection
        self.rows = rows if rows is not None else {}

    @classmethod
    async def load(cls, collection, field, values, projection=None):
        values = list(dict.fromkeys(values))
        rows = {value: None for value in values}
        if values:
            query = {field: {"$in": values}}
            cursor = (
                collection.find(query, projection)
                if projection is not None
                else collection.find(query)
            )
            async for row in cursor:
                value = row.get(field)
                if value in rows and rows[value] is None:
                    rows[value] = row
        return cls(collection, field, rows, projection)

    async def find_one(self, query, *args, **kwargs):
        if args or kwargs or not isinstance(query, dict) or set(query) != {self.field}:
            return await self.collection.find_one(query, *args, **kwargs)
        value = query[self.field]
        if not isinstance(value, str):
            return await self.collection.find_one(query)
        if value not in self.rows:
            self.rows[value] = (
                await self.collection.find_one(query, self.projection)
                if self.projection is not None
                else await self.collection.find_one(query)
            )
        return deepcopy(self.rows[value])
