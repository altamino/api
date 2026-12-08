import asyncio
import time
from functools import lru_cache

import motor.motor_asyncio

from ..config import Config

# One client (and its connection pool) per event loop, shared by every Database().
# Before this, each Database() built a new client: a TCP connect + SCRAM auth + monitor
# threads per request (~130 new Mongo connections/s), which is what kept api and mongo busy.
_clients: dict = {}


def _client() -> motor.motor_asyncio.AsyncIOMotorClient:
    try:
        key = id(asyncio.get_running_loop())
    except RuntimeError:
        key = None
    client = _clients.get(key)
    if client is None:
        client = motor.motor_asyncio.AsyncIOMotorClient(
            Config.MONGODB_CONNECTION_STRING, uuidRepresentation="pythonLegacy"
        )
        _clients[key] = client
    return client


# chats looked up by messageId without an index = full scans (reactions, replies, edits);
# new chat collections get the index the first time this process touches them
_indexed: set = set()
_tasks: set = set()
_index_lanes: dict = {}
_index_retry: dict = {}


def _ensure_message_index(collection) -> None:
    key = (collection.database.name, collection.name)
    if key in _indexed or _index_retry.get(key, 0) > time.monotonic():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    # Limit outstanding builds, even when many new chat collections are touched.
    # A skipped collection can be scheduled on its next access.
    if len(_tasks) >= 64:
        return
    _indexed.add(key)
    if len(_indexed) > 50000:
        _indexed.clear()
    lane = _index_lanes.setdefault(id(loop), asyncio.Semaphore(1))

    async def make():
        async with lane:
            try:
                indexes = await collection.index_information()
            except Exception:
                _indexed.discard(key)
                return
            complete = True
            for field, direction, name in (
                ("messageId", 1, "messageId_1"),
                ("timestamp", -1, "timestamp_-1"),
            ):
                if any(
                    v.get("key")
                    and v["key"][0][0] == field
                    and not v.get("sparse")
                    and not v.get("partialFilterExpression")
                    for v in indexes.values()
                ):
                    continue
                try:
                    await collection.create_index([(field, direction)], name=name)
                except Exception:
                    complete = False  # retry transient/conflicting builds without failing a request
            if not complete:
                _indexed.discard(key)
                if len(_index_retry) >= 50000:
                    _index_retry.clear()
                _index_retry[key] = time.monotonic() + 60
            else:
                _index_retry.pop(key, None)

    task = loop.create_task(make())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@lru_cache(maxsize=4096)
def _cached_handle(client_identity, client, database, table):
    """Bounded handle metadata only. Documents, queries and ACLs are never cached."""
    store = client[database]
    return store if table is None else store[table]


def _handle(client, database, table):
    # Motor clients with equal connection options can compare equal even when
    # bound to different event loops. Identity MUST participate in the cache key.
    return _cached_handle(id(client), client, database, table)


_handle.cache_info = _cached_handle.cache_info
_handle.cache_clear = _cached_handle.cache_clear


def _community_db(name: str) -> bool:
    """True for a per-community database name like ``x123`` (including ``x0``)."""
    return len(name) > 1 and name[0] == "x" and name[1:].isdigit()


class Database:
    def __init__(self):
        self.__connection = _client()

    async def init(self) -> "Database":
        self.__connection = _client()
        return self

    def get(self, database: str = Config.MONGODB_MAIN_DB, table: None | str = None):
        if table is None:
            return _handle(self.__connection, database, None)
        collection = _handle(self.__connection, database, table)
        if _community_db(database):
            from helpers.index_maintenance import ensure_community_indexes

            ensure_community_indexes(collection)
        elif table == "Users":
            from helpers.index_maintenance import ensure_user_index

            ensure_user_index(collection)
        if table.startswith("_Chat:"):
            _ensure_message_index(collection)
        return collection

    def close(self):
        # shared pool: nothing to close per request
        return None

    @property
    def connection(self):
        return self.__connection
