import sys
from typing import Any, AsyncGenerator

from sqlalchemy import Engine, create_engine
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine, AsyncSession, async_sessionmaker
from config import settings
from core.utils import BASE_DIR

# Cancel a request query that is still running after 5 seconds so it cannot
# hold a pooled connection until the 30 second pool timeout.
_REQUEST_STATEMENT_TIMEOUT_MS = "5000"

if settings.DEBUG:
    SQLALCHEMY_ASYNC_DATABASE_URL = f"sqlite+aiosqlite:///{BASE_DIR}/db.sqlite"
    SQLALCHEMY_DATABASE_URL = f'sqlite:///{BASE_DIR}/db.sqlite'
else:
    SQLALCHEMY_ASYNC_DATABASE_URL = f'postgresql+asyncpg://{settings.DB_USER}:{settings.DB_PASS}@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}'
    SQLALCHEMY_DATABASE_URL = f'postgresql+psycopg://{settings.DB_USER}:{settings.DB_PASS}@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}'

engine: Engine = create_engine(SQLALCHEMY_DATABASE_URL)


def _limit_request_statements() -> bool:
    """HTTP and gRPC only. The scheduler uses this same engine for sitemap scans."""
    if settings.DEBUG:
        return False
    command = " ".join(sys.argv)
    return "uvicorn" in command or "serve_rpc" in command


def _async_engine() -> AsyncEngine:
    options: dict[str, Any] = {"echo": False}
    if _limit_request_statements():
        options["connect_args"] = {
            "server_settings": {"statement_timeout": _REQUEST_STATEMENT_TIMEOUT_MS},
        }
    return create_async_engine(SQLALCHEMY_ASYNC_DATABASE_URL, **options)


engine_async: AsyncEngine = _async_engine()
AsyncSessionLocal = async_sessionmaker(
    bind=engine_async,
    expire_on_commit=False,
    class_=AsyncSession,
)

async def get_async_db()-> AsyncGenerator[AsyncSession | Any, Any]:
    async with AsyncSessionLocal() as session:
        yield session

