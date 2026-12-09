from helpers.database.redis import get as get_redis

# atomic: check 24h block, count, set block on 10th tip (old sequence raced)
_SCRIPT = """
if redis.call('EXISTS', KEYS[2]) == 1 then
    return {1, 86400}
end
local n = redis.call('INCR', KEYS[1])
if n == 1 then
    redis.call('EXPIRE', KEYS[1], 300)
end
if n >= 10 then
    redis.call('SET', KEYS[2], '1', 'EX', 86400)
    return {1, 86400}
end
return {0, 0}
"""


async def check_and_increment_tipping_limit(uid: str) -> tuple[bool, int]:
    """Return (is_blocked, ttl_seconds); blocks at 10 tips in 5 minutes."""
    redis = get_redis()
    try:
        blocked, ttl = await redis.eval(
            _SCRIPT, 2, f"tipping_count:{uid}", f"tipping_blocked:{uid}"
        )
    except Exception:
        # don't let the limiter block tipping if Redis fails
        return False, 0
    return bool(int(blocked)), int(ttl)
