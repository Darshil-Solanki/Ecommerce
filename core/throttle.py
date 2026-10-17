from django.conf import settings
from django.core.cache import cache


def allow(key: str, limit: int, period: int) -> bool:
    """Count a hit on `key`. False once there have been more than `limit` hits within `period`
    seconds. Backed by the cache, so the count is shared between workers when Redis is used."""
    cache.add(key, 0, timeout=period)
    try:
        return cache.incr(key) <= limit
    except ValueError:  # the key expired between add and incr
        cache.set(key, 1, timeout=period)
        return True


def client_ip(request) -> str:
    """The caller's address. X-Forwarded-For is client-controlled, so it is only read when
    TRUSTED_PROXY_COUNT says how many proxies of ours sit in front: each appends the address it
    saw, so the real client is that many entries from the right."""
    count = settings.TRUSTED_PROXY_COUNT
    if count > 0:
        forwarded = [
            part.strip()
            for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
            if part.strip()
        ]
        if len(forwarded) >= count:
            return forwarded[-count]
    return request.META.get("REMOTE_ADDR", "unknown")
