"""Bounded, retryable first-use indexes for new user collections."""

import asyncio, time

_done = set()
_pending = set()
_retry = {}
_tasks = set()
_lanes = {}


def ensure_user_index(collection):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    key = (id(loop), collection.database.name, collection.name)
    if (
        key in _done
        or key in _pending
        or _retry.get(key, 0) > time.monotonic()
        or len(_tasks) >= 32
    ):
        return
    _pending.add(key)
    lane = _lanes.setdefault(id(loop), asyncio.Semaphore(1))

    async def build():
        try:
            async with lane:
                await collection.create_index(
                    [("id", 1), ("status", 1), ("onlineStatus", 1)],
                    name="perf_status_online_v1",
                )
            if len(_done) >= 50000:
                _done.clear()
            _done.add(key)
            _retry.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            if len(_retry) >= 50000:
                _retry.clear()
            _retry[key] = time.monotonic() + 60
        finally:
            _pending.discard(key)

    task = loop.create_task(build())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
