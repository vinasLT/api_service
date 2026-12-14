"""Cache keys that ignore per-request objects such as the API client and DB session."""

import hashlib
import inspect
from collections.abc import Callable
from functools import wraps
from typing import Any

from fastapi_cache import FastAPICache
from fastapi_cache.decorator import cache
from starlette.requests import Request
from starlette.responses import Response

from core.logger import logger
from dependencies.hidden_viewer import is_hidden_moderator


def query_key_builder(
    func: Callable[..., Any],
    namespace: str = "",
    *,
    request: Request | None = None,
    response: Response | None = None,
    args: tuple[Any, ...] | None = None,
    kwargs: dict[str, Any] | None = None,
) -> str:
    if request is not None:
        query = "&".join(
            f"{key}={value}" for key, value in sorted(request.query_params.multi_items())
        )
        raw = f"{request.url.path}?{query}"
    else:
        raw = f"{func.__module__}:{func.__name__}"
    digest = hashlib.md5(raw.encode()).hexdigest()
    return f"{namespace}:{digest}"


def cache_public(*, expire: int, namespace: str = ""):
    """Cache the public body, and skip the cache for a hide moderator.

    The key is the path and query only. A moderator response includes hidden
    vehicles, so it must not be stored under that key or served from it.
    """

    def decorator(func):
        cached = cache(expire=expire, namespace=namespace, key_builder=query_key_builder)(func)

        @wraps(cached)
        async def inner(*args, **kwargs):
            if is_hidden_moderator(kwargs.get("viewer")):
                cleaned = {
                    key: value
                    for key, value in kwargs.items()
                    if not key.startswith("__fastapi_cache")
                }
                return await func(*args, **cleaned)
            return await cached(*args, **kwargs)

        inner.__signature__ = inspect.signature(cached)
        return inner

    return decorator


async def clear_cache_namespaces(*namespaces: str) -> None:
    """Drop cached responses for the given route namespaces.

    A missing cache (Redis down at startup) must not fail the request that
    changed the data.
    """
    for namespace in namespaces:
        try:
            await FastAPICache.clear(namespace=namespace)
        except Exception as exc:
            logger.warning(f"Could not clear cache namespace {namespace}: {exc}")
