from fastapi import HTTPException, status
from redis.exceptions import RedisError

from app.core.redis_client import get_redis, key


def enforce_rate_limit(bucket: str, identity: str, limit: int = 30, window_seconds: int = 60) -> None:
    """Fixed-window limiter. Fail closed for auth endpoints when Redis is unavailable."""
    client = get_redis()
    redis_key = key(f"rate:{bucket}:{identity}")
    try:
        count = client.incr(redis_key)
        if count == 1:
            client.expire(redis_key, window_seconds)
        if count > limit:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded; retry shortly")
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Rate limiter is temporarily unavailable") from exc
