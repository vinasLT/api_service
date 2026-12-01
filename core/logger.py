import asyncio
import time
from datetime import datetime, timezone
from loguru import logger as loguru_logger
import json
from contextlib import asynccontextmanager
from functools import wraps
from typing import Optional

from config import settings, Environment


class ConsoleLogger:
    def __init__(
            self,
            service_name: str,
            environment: str = "",
            include_extra: bool = True
    ) -> None:
        self.service_name = service_name
        self.environment = environment
        self.include_extra = include_extra

    def sink(self, message) -> None:
        record = message.record
        doc = {
            "@timestamp": datetime.now(timezone.utc).isoformat(),
            "service": self.service_name,
            "environment": self.environment,
            "level": record["level"].name,
            "level_value": record["level"].no,
            "logger": record["name"],
            "message": record["message"],
            "module": record["module"],
            "function": record["function"],
            "line": record["line"],
            "file": record["file"].path,
            "thread": {
                "name": record["thread"].name,
                "id": record["thread"].id
            },
            "process": {
                "name": record["process"].name,
                "id": record["process"].id
            },
            "time": record["time"].isoformat()
        }

        exc = record.get("exception")
        if exc and (exc.type or exc.value):
            doc["exception"] = {
                "type": exc.type.__name__ if exc.type else None,
                "value": str(exc.value) if exc.value else None,
                "traceback": exc.traceback or None
            }

        if self.include_extra:
            extra = record.get("extra")
            if extra:
                doc["extra"] = extra

        print(json.dumps(doc, ensure_ascii=False), flush=True)


@asynccontextmanager
async def async_timer(process_name: str):
    start_time = time.perf_counter()

    try:
        yield
    except Exception as e:
        end_time = time.perf_counter()
        execution_time = end_time - start_time

        logger.error(
            f"{process_name} failed after {execution_time:.3f} sec: {str(e)}",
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


def setup_logging(
        service_name: str,
        environment: str,
        level: str = "INFO",
        include_extra: bool = True
):
    console_logger = ConsoleLogger(
        service_name=service_name,
        environment=environment,
        include_extra=include_extra
    )
    loguru_logger.remove()
    loguru_logger.add(console_logger.sink, format="{message}", level=level, backtrace=True, diagnose=True, enqueue=True)
    return loguru_logger.bind(service=service_name, environment=environment)


logger = setup_logging(
    service_name=settings.APP_NAME,
    environment="dev" if settings.ENVIRONMENT == Environment.DEVELOPMENT else "prod",
    level="DEBUG" if settings.DEBUG else "INFO",
    include_extra=True
)