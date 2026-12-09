from redis import asyncio as aioredis
from redis.asyncio import BlockingConnectionPool

from ..config import Config

_connection = None


def get():
    global _connection
    if not _connection:
        # BlockingConnectionPool waits briefly for a free connection instead of
        # raising MaxConnectionsError, which the default pool does at 100/worker
        # under bursty load (badge_response, presence, cache reads).
        pool = BlockingConnectionPool.from_url(
            Config.REDIS_CONNECTION_STRING,
            decode_responses=True,
            socket_timeout=5,
            socket_connect_timeout=5,
            health_check_interval=30,
            max_connections=256,
            timeout=5,
        )
        _connection = aioredis.Redis(connection_pool=pool)
    return _connection
