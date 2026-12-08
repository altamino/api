"""Small concurrency helpers for list endpoints.

Feeds and "list" routes build one DTO per row. ``[await build(x) for x in rows]``
runs every call strictly one after another, so a page of 25 rows costs the sum
of 25 round-trips even though the calls are independent. ``gather_map`` runs
them concurrently and returns the results in the same order, so the serialized
response is byte-for-byte identical to the sequential version.
"""

import asyncio

# Bound the number of in-flight per-item calls. Each item usually issues a
# couple of Mongo/Redis queries, and the shared Mongo pool is finite; a page of
# 100 rows must not open 100+ simultaneous queries and starve other requests.
DEFAULT_CONCURRENCY = 16


async def gather_map(func, items, limit: int = DEFAULT_CONCURRENCY) -> list:
    """``[await func(x) for x in items]`` with bounded concurrency.

    The returned list preserves the input order, so callers that serialize the
    result produce the same payload as the sequential version.
    """
    items = list(items)
    if not items:
        return []
    if len(items) == 1:
        return [await func(items[0])]

    semaphore = asyncio.Semaphore(limit)

    async def run(item):
        async with semaphore:
            return await func(item)

    return list(await asyncio.gather(*(run(item) for item in items)))
