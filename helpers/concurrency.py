"""Bounded-concurrency helpers for list endpoints."""

import asyncio

# bound in-flight calls so a page can't exhaust the shared Mongo pool
DEFAULT_CONCURRENCY = 16


async def gather_map(func, items, limit: int = DEFAULT_CONCURRENCY) -> list:
    """Bounded-concurrency map that preserves input order."""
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
