import asyncio
import sys
import time
from contextlib import asynccontextmanager
from functools import wraps
from typing import Optional

from loguru import logger as loguru_logger

from config import settings, Environment

# Bound on the logger itself; shown in the prefix, not repeated as extra fields.
_BOUND_KEYS = frozenset({"service", "environment"})

_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{extra[service]}</cyan> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
    "{extra[_rendered]}\n{exception}"
)


def _format_value(value) -> str:
    text = str(value)
    if text == "" or any(char.isspace() for char in text):
        return repr(value)
    return text


def _context_fields(extra: dict):
    fields = []
    for key, value in extra.items():
        if key in _BOUND_KEYS or str(key).startswith("_"):
            continue
        # Call sites pass stdlib-style extra={...}; loguru stores that dict under "extra".
        if key == "extra" and isinstance(value, dict):
            fields.extend(value.items())
            continue
        fields.append((key, value))
    return fields


def _format(record) -> str:
    fields = _context_fields(record["extra"])
    record["extra"]["_rendered"] = (
        " | " + " ".join(f"{key}={_format_value(value)}" for key, value in fields)
        if fields
        else ""
    )
    return _FORMAT


def setup_logging(service_name: str, environment: str, level: str = "INFO"):
    loguru_logger.remove()
    loguru_logger.add(
        sys.stdout,
        format=_format,
        level=level,
        backtrace=True,
        diagnose=False,
        enqueue=True,
    )
    return loguru_logger.bind(service=service_name, environment=environment)


logger = setup_logging(
    service_name=settings.APP_NAME,
    environment="dev" if settings.ENVIRONMENT == Environment.DEVELOPMENT else "prod",
    level="DEBUG" if settings.DEBUG else "INFO",
)


@asynccontextmanager
async def async_timer(process_name: str):
    start_time = time.perf_counter()

    try:
        yield
    except Exception as e:
        end_time = time.perf_counter()
        execution_time = end_time - start_time

        # Keyword fields make loguru format the message again, so braces in
        # the provider body must be escaped or the original error is lost.
        detail = str(e).replace("{", "{{").replace("}", "}}")
        logger.error(
            f"{process_name} failed after {execution_time:.3f} sec: {detail}",
            execution_time=execution_time,
            process_name=process_name,
            error_type=type(e).__name__,
        )
        raise
    else:
        end_time = time.perf_counter()
        execution_time = end_time - start_time

        logger.info(
            f"{process_name} completed in {execution_time:.3f} sec",
            execution_time=execution_time,
            process_name=process_name,
        )


def log_async_execution_time(process_name: Optional[str] = None):
    def decorator(func):
        if not asyncio.iscoroutinefunction(func):
            raise TypeError(f"Function {func.__name__} must be async")

        @wraps(func)
        async def wrapper(*args, **kwargs):
            _process_name = process_name or f"{func.__module__}.{func.__name__}"
            async with async_timer(_process_name):
                return await func(*args, **kwargs)

        return wrapper

    return decorator
