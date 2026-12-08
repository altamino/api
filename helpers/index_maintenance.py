"""Bounded, retryable first-use indexes for community collections.

Community databases (``x<n>``) are created on demand and never had their hot
indexes provisioned automatically: a ``find_one({"id": ...})`` on ``Blogs`` /
``Chats`` / ``Comments`` was a collection scan, and the reviewed ``Users``
indexes (following/role/createdTime) only existed if the manual migration was
run. This schedules the reviewed set in the background the first time a worker
touches a collection, one build lane per event loop.

Every index is plain (non-unique): partially populated or duplicate-heavy
collections must never fail a build. Existing indexes are detected through
``index_information()`` and skipped, so the work is idempotent across restarts
and workers and cheap on the second touch.
"""

import asyncio
import time

# Reviewed index set. Kept in sync with scripts/migrations/ensure_perf_indexes.py
# (per-community part) plus the ``id``/feed indexes that were missing entirely.
COMMUNITY_INDEXES = {
    "Users": (
        ("perf_status_online_v1", [("id", 1), ("status", 1), ("onlineStatus", 1)]),
        ("perf_following_v1", [("following", 1)]),
        ("perf_role_v1", [("role", 1)]),
        ("perf_recent_created_v1", [("createdTime", -1), ("id", 1)]),
    ),
    # Content is almost always fetched by its custom ``id`` (not ``_id``) and
    # listed newest-first, so these were full scans before.
    "Blogs": (
        ("perf_id_v1", [("id", 1)]),
        ("perf_created_v1", [("createdTime", -1), ("id", 1)]),
    ),
    "Chats": (
        ("perf_id_v1", [("id", 1)]),
        ("perf_timestamp_v1", [("timestamp", -1)]),
    ),
    "Comments": (
        ("perf_id_v1", [("id", 1)]),
        ("perf_blog_created_v1", [("blogId", 1), ("createdTime", -1)]),
    ),
    "Notifications": (("perf_uid_created_v1", [("uid", 1), ("createdTime", -1)]),),
    "Notices": (
        (
            "perf_target_status_created_v1",
            [("targetUid", 1), ("status", 1), ("createdTime", -1), ("id", 1)],
        ),
        (
            "perf_uid_status_created_v1",
            [("uid", 1), ("status", 1), ("createdTime", -1), ("id", 1)],
        ),
    ),
    "Reactions": (("target_createdTime_idx", [("target", 1), ("createdTime", 1)]),),
    "ItemCategories": (
        (
            "perf_status_position_v1",
            [("status", 1), ("position", 1), ("createdTime", 1)],
        ),
        ("perf_parent_status_v1", [("parentCategoryId", 1), ("status", 1)]),
    ),
    "BlogCategories": (
        (
            "perf_status_position_v1",
            [("status", 1), ("position", 1), ("createdTime", 1)],
        ),
        ("perf_category_v1", [("categoryId", 1)]),
    ),
    "MembershipRequests": (
        ("perf_uid_status_v1", [("uid", 1), ("status", 1)]),
        ("perf_request_v1", [("requestId", 1)]),
    ),
    "KnowledgeBaseRequests": (
        ("perf_request_v1", [("requestId", 1)]),
        ("perf_status_modified_v1", [("status", 1), ("modifiedTime", -1)]),
        ("perf_uid_modified_v1", [("uid", 1), ("modifiedTime", -1)]),
    ),
    "SharedFiles": (("perf_fileid_status_v1", [("fileId", 1), ("status", 1)]),),
    "SharedFolders": (
        (
            "perf_status_position_v1",
            [("status", 1), ("position", 1), ("createdTime", -1)],
        ),
        ("perf_folderid_v1", [("folderId", 1)]),
        ("perf_fileids_v1", [("fileIds", 1)]),
    ),
    "ItemPins": (("perf_uid_v1", [("uid", 1)]),),
    "Flags": (
        ("perf_status_created_v1", [("status", 1), ("createdTime", -1)]),
        (
            "perf_object_reporter_v1",
            [("objectId", 1), ("reporterUid", 1), ("status", 1)],
        ),
    ),
}

# The global ``Users`` database keeps only the profile composite; the extras
# above are community-specific (following is per-community).
GLOBAL_USER_INDEXES = (
    ("perf_status_online_v1", [("id", 1), ("status", 1), ("onlineStatus", 1)]),
)

_done = set()
_pending = set()
_retry = {}
_tasks = set()
_lanes = {}


def _covered(existing, keys) -> bool:
    """True when an equivalent plain index already exists (same key prefix)."""
    for index in existing.values():
        if any(
            index.get(flag)
            for flag in ("sparse", "partialFilterExpression", "hidden", "collation")
        ):
            continue
        if [tuple(pair) for pair in index.get("key", [])][: len(keys)] == keys:
            return True
    return False


def _schedule(collection, specs) -> None:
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
        complete = True
        try:
            async with lane:
                try:
                    existing = await collection.index_information()
                except Exception:
                    existing = {}
                for name, raw_keys in specs:
                    keys = [tuple(pair) for pair in raw_keys]
                    if name in existing or _covered(existing, keys):
                        continue
                    try:
                        await collection.create_index(keys, name=name)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # Retry transient/conflicting builds later; never fail a request.
                        complete = False
            if complete:
                if len(_done) >= 50000:
                    _done.clear()
                _done.add(key)
                _retry.pop(key, None)
            else:
                if len(_retry) >= 50000:
                    _retry.clear()
                _retry[key] = time.monotonic() + 60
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


def ensure_user_index(collection) -> None:
    """Global ``Users``: the profile composite (id + status + onlineStatus)."""
    _schedule(collection, GLOBAL_USER_INDEXES)


def ensure_community_indexes(collection) -> None:
    """First-use indexes for a hot collection in a community database."""
    specs = COMMUNITY_INDEXES.get(collection.name)
    if specs:
        _schedule(collection, specs)
