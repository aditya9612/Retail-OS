
from functools import lru_cache

import redis

from app.core.config import get_settings


@lru_cache
def get_redis() -> redis.Redis:
    kwargs = {
        "decode_responses": True,
        "socket_connect_timeout": 2,
        "socket_timeout": 2,
    }
    major_ver = int(str(getattr(redis, "__version__", "4")).split(".", 1)[0])
    if major_ver >= 5:
        kwargs["protocol"] = 2
    return redis.from_url(get_settings().REDIS_URL, **kwargs)
