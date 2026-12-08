from helpers.database.redis import get as get_redis

# One atomic step: check the 24h block, count the tip, and set the block on the
# 10th tip. The old read/incr/delete sequence let a burst of parallel requests
# through and reset the counter when the block fired.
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
    """
    Checks if a user is tipping-blocked, or if they reached 10 tips in 5 minutes.
    Returns: (is_blocked: bool, ttl_remaining_seconds: int)
    """
    redis = get_redis()
    try:
        blocked, ttl = await redis.eval(
            _SCRIPT, 2, f"tipping_count:{uid}", f"tipping_blocked:{uid}"
        )
    except Exception:
        # Never let the limiter itself block tipping if Redis misbehaves.
        return False, 0
    return bool(int(blocked)), int(ttl)
