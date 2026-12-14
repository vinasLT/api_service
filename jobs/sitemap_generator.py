import asyncio
import hashlib
import io
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import IO, Any
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

import boto3
from botocore.exceptions import ClientError
from sqlalchemy import Row, Select, case, func, or_, select

from config import settings
from core.logger import logger
from core.time import as_utc
from database.db.session import AsyncSessionLocal
from database.models.hidden_vins import HiddenVin
from database.models.saved_lots import SavedLots
from jobs.common import has_saved_lots, run_job

# Setting name -> env var to set when it is missing.
REQUIRED_SETTINGS = {
    "SITE_URL": "COMPANY_LINK",
    "SITEMAP_BUCKET": "S3_BUCKET",
}
MAX_URLS_PER_SITEMAP = 50_000
MAX_SITEMAP_BYTES = 50 * 1024 * 1024 - 64
FETCH_BATCH = 20_000
_URLSET_CLOSE = b"</urlset>\n"
_COMBINING = re.compile(r"[\u0300-\u036f]")
_NON_ALNUM = re.compile(r"[^a-zA-Z0-9]+")
_MISSING_OBJECT_CODES = {"403", "404", "NoSuchKey", "NotFound", "AccessDenied"}

STATIC_SITEMAP_FOLDER = "static_sitemaps/"
STATIC_SITEMAP_SUFFIXES = (".xml", ".xml.gz")
SITEMAP_SITES = ("copart", "iaai")
# Chunk files are named {prefix}-{lang}-{n}.xml. The frontend's GSC report parses these names.
LOT_SITEMAP_PREFIXES = {
    "active": "sitemap-lots",
    "sold": "sitemap-lots-sold",
    "unsold": "sitemap-lots-unsold",
}
INDEX_NAME = "sitemap.xml"
S3_DELETE_BATCH = 1000
MAX_CONCURRENT_UPLOADS = 4
PROGRESS_LOG_EVERY = 100_000

SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>\n'
XML_CONTENT_TYPE = "application/xml"

def _w3c_datetime(value: datetime) -> str:
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _path_segment(value: str) -> str:
    return quote(value, safe="-")


def _slug_part(value: Any) -> str:
    text = unicodedata.normalize("NFKD", "" if value is None else str(value))
    text = _NON_ALNUM.sub("-", _COMBINING.sub("", text)).strip("-")
    return text.lower()


def _lot_slug(row: Row) -> str:
    parts = (_slug_part(part) for part in (row.year, row.make, row.model, row.vin))
    return "-".join(part for part in parts if part) or "lot"


def lot_public_path(row: Row) -> str:
    base_site = _path_segment(row.base_site.strip().lower())
    lot_id = _path_segment(str(row.lot_id).strip())
    return f"/lot/{base_site}/{lot_id}/{_lot_slug(row)}"


def _lot_path(row: Row) -> str:
    return escape(lot_public_path(row))


def _lot_group(row: Row) -> str:
    """Listed lots are active. A deleted lot is sold only when its stored sale says so."""
    if not getattr(row, "is_deleted", False):
        return "active"
    status = getattr(row, "sale_status", None)
    if isinstance(status, str) and status.strip().lower() == "sold":
        return "sold"
    return "unsold"


def _lot_lastmod(row: Row) -> datetime | None:
    """Stable lastmod. Feed refreshes change updated_at and must not recrawl the URL."""
    if getattr(row, "is_deleted", False):
        value = getattr(row, "deleted_at", None) or getattr(row, "created_at", None)
    else:
        value = getattr(row, "created_at", None)
    return as_utc(value)


def _require_site_url() -> str:
    value = settings.SITE_URL.strip()
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise RuntimeError(
            "SITE_URL must be an absolute http(s) URL with no path, "
            f"got {settings.SITE_URL!r}"
        )
    return value.rstrip("/")


def _sitemap_key(name: str) -> str:
    return f"{settings.SITEMAP_PREFIX}{name}"


def _sitemap_public_url(name: str) -> str:
    # Traefik exposes sitemaps on the site domain (e.g. domain.com/sitemap.xml).
    return f"{settings.SITE_URL.rstrip('/')}/{name}"


def _mb(size: int) -> float:
    return size / (1024 * 1024)


def _lot_batch_statement() -> Select:
    """One public URL per auction lot id.

    The page is ``/lot/{copart|iaai}/{lot_id}``. Several saved rows can share
    that lot id and ``base_site`` under different site numbers, with different
    vehicles. The lookup keeps numeric site 1 for copart and 2 for iaai when
    that row exists, otherwise the active row. Emit that same row. Any other
    copy would be a sitemap URL the page redirects.
    """
    base_site = func.lower(func.trim(SavedLots.base_site))
    canonical_site = case((base_site == "copart", 1), (base_site == "iaai", 2))
    ranked = (
        select(
            SavedLots.base_site,
            SavedLots.lot_id,
            SavedLots.year,
            SavedLots.make,
            SavedLots.model,
            SavedLots.vin,
            SavedLots.created_at,
            SavedLots.is_deleted,
            SavedLots.deleted_at,
            SavedLots.sale_status,
            func.row_number()
            .over(
                partition_by=(SavedLots.lot_id, base_site),
                order_by=(
                    case((SavedLots.site == canonical_site, 0), else_=1),
                    SavedLots.is_deleted.asc(),
                    SavedLots.id.desc(),
                ),
            )
            .label("public_rank"),
        )
        .where(
            base_site.in_(SITEMAP_SITES),
            or_(
                SavedLots.vin.is_(None),
                func.upper(func.trim(SavedLots.vin)).notin_(select(HiddenVin.vin)),
            ),
        )
        .subquery()
    )
    return (
        select(
            ranked.c.base_site,
            ranked.c.lot_id,
            ranked.c.year,
            ranked.c.make,
            ranked.c.model,
            ranked.c.vin,
            ranked.c.created_at,
            ranked.c.is_deleted,
            ranked.c.deleted_at,
            ranked.c.sale_status,
        )
        .where(ranked.c.public_rank == 1)
        .order_by(ranked.c.lot_id, ranked.c.base_site)
        .execution_options(yield_per=FETCH_BATCH)
    )


async def _stream_lot_batches() -> AsyncIterator[Sequence[Row]]:
    statement = _lot_batch_statement()
    async with AsyncSessionLocal() as session:
        result = await session.stream(statement)
        async for batch in result.partitions():
            yield batch


@dataclass
class SitemapChunk:
    name: str
    data: io.BytesIO | None
    url_count: int = 0
    size: int = 0
    lastmod: datetime | None = None


class SitemapChunkWriter:
    def __init__(self, lang: str, name_prefix: str = "sitemap-lots"):
        self.lang = lang
        self.name_prefix = name_prefix
        self.chunks: list[SitemapChunk] = []
        self._current: SitemapChunk | None = None

    def add(self, entry: bytes) -> SitemapChunk | None:
        """Returns the previous chunk once it is full and ready to upload."""
        finished = None
        chunk = self._current
        if chunk is None or self._is_full(chunk, entry):
            finished = self._close_current()
            chunk = self._open_next()

        chunk.data.write(entry)
        chunk.url_count += 1
        return finished

    def _is_full(self, chunk: SitemapChunk, entry: bytes) -> bool:
        if chunk.url_count >= MAX_URLS_PER_SITEMAP:
            return True
        projected = chunk.data.tell() + len(entry) + len(_URLSET_CLOSE)
        return projected > MAX_SITEMAP_BYTES

    def finish(self) -> SitemapChunk | None:
        return self._close_current()

    def _open_next(self) -> SitemapChunk:
        name = f"{self.name_prefix}-{self.lang}-{len(self.chunks) + 1}.xml"
        data = io.BytesIO()
        data.write(f'{XML_DECLARATION}<urlset xmlns="{SITEMAP_NS}">\n'.encode("utf-8"))
        chunk = SitemapChunk(name=name, data=data)
        self._current = chunk
        self.chunks.append(chunk)
        return chunk

    def _close_current(self) -> SitemapChunk | None:
        chunk = self._current
        if chunk is None:
            return None
        chunk.data.write(_URLSET_CLOSE)
        chunk.size = chunk.data.tell()
        chunk.data.seek(0)
        self._current = None
        return chunk


def _parse_w3c(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S+00:00")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc)


def _stored_fingerprint(s3: Any, name: str) -> tuple[str | None, datetime | None]:
    try:
        head = s3.head_object(Bucket=settings.SITEMAP_BUCKET, Key=_sitemap_key(name))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in _MISSING_OBJECT_CODES:
            return None, None
        raise
    metadata = {key.lower(): value for key, value in (head.get("Metadata") or {}).items()}
    return metadata.get("sha256"), _parse_w3c(metadata.get("lastmod"))


def _upload_fileobj(
    s3: Any, name: str, fileobj: IO[bytes], metadata: dict[str, str] | None = None
) -> None:
    extra: dict[str, Any] = {"ContentType": XML_CONTENT_TYPE}
    if metadata:
        extra["Metadata"] = metadata
    s3.upload_fileobj(
        fileobj,
        settings.SITEMAP_BUCKET,
        _sitemap_key(name),
        ExtraArgs=extra,
    )


def publish_sitemap(s3: Any, name: str, data: bytes, run_lastmod: datetime) -> tuple[datetime, bool]:
    """Upload `data` unless the stored object already has the same bytes.

    Returns the file's lastmod and whether a new object was uploaded.
    """
    digest = hashlib.sha256(data).hexdigest()
    stored_hash, stored_lastmod = _stored_fingerprint(s3, name)
    if stored_hash == digest and stored_lastmod is not None:
        return stored_lastmod, False
    _upload_fileobj(
        s3,
        name,
        io.BytesIO(data),
        {"sha256": digest, "lastmod": _w3c_datetime(run_lastmod)},
    )
    return run_lastmod, True


class ChunkUploader:
    def __init__(self, s3: Any, run_lastmod: datetime):
        self.s3 = s3
        self.run_lastmod = run_lastmod
        self.uploaded: list[SitemapChunk] = []
        self.skipped = 0
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_UPLOADS)
        self._tasks: set[asyncio.Task] = set()

    async def submit(self, chunk: SitemapChunk) -> None:
        self._raise_failed()
        await self._slots.acquire()
        task = asyncio.create_task(self._upload(chunk), name=f"upload-{chunk.name}")
        self._tasks.add(task)

    async def wait(self) -> None:
        await asyncio.gather(*self._tasks)
        self._tasks.clear()

    async def abort(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _upload(self, chunk: SitemapChunk) -> None:
        try:
            data = chunk.data.getvalue()
            lastmod, uploaded = await asyncio.to_thread(
                publish_sitemap, self.s3, chunk.name, data, self.run_lastmod
            )
            chunk.lastmod = lastmod
            if not uploaded:
                self.skipped += 1
            self.uploaded.append(chunk)
        finally:
            chunk.data = None
            self._slots.release()

    def _raise_failed(self) -> None:
        for task in [task for task in self._tasks if task.done()]:
            self._tasks.discard(task)
            task.result()


class BuildTimings:
    def __init__(self):
        self.started_at = time.perf_counter()
        self.db_seconds = 0.0
        self.upload_wait_seconds = 0.0

    async def track_upload_wait(self, awaitable: Awaitable[None]) -> None:
        started_at = time.perf_counter()
        await awaitable
        self.upload_wait_seconds += time.perf_counter() - started_at

    def log_progress(
        self, lot_count: int, uploaded_count: int, final: bool = False
    ) -> None:
        elapsed = time.perf_counter() - self.started_at
        logger.info(
            "{} {} lots ({:.0f} lots/s, {} files uploaded) in {:.1f}s: "
            "db {:.1f}s, build {:.1f}s, waiting for uploads {:.1f}s",
            "Finished" if final else "Added",
            lot_count,
            lot_count / elapsed if elapsed else 0,
            uploaded_count,
            elapsed,
            self.db_seconds,
            elapsed - self.db_seconds - self.upload_wait_seconds,
            self.upload_wait_seconds,
        )


async def _build_and_upload_lot_sitemaps(
    uploader: ChunkUploader,
) -> tuple[list[SitemapChunk], int]:
    languages = settings.SITEMAP_LANGUAGES
    writers_by_group = {
        group: {lang: SitemapChunkWriter(lang, name_prefix=prefix) for lang in languages}
        for group, prefix in LOT_SITEMAP_PREFIXES.items()
    }
    site_url = escape(settings.SITE_URL.rstrip("/"))
    loc_prefixes = {
        lang: f"<url><loc>{site_url}/{lang}".encode("utf-8") for lang in languages
    }

    timings = BuildTimings()
    lot_count = 0
    next_progress_log = PROGRESS_LOG_EVERY
    waiting_since = time.perf_counter()
    async for batch in _stream_lot_batches():
        timings.db_seconds += time.perf_counter() - waiting_since

        for row in batch:
            lastmod = _lot_lastmod(row)
            entry_tail = f"{_lot_path(row)}</loc>"
            if lastmod is not None:
                entry_tail += f"<lastmod>{_w3c_datetime(lastmod)}</lastmod>"
            entry_tail_bytes = f"{entry_tail}</url>\n".encode("utf-8")

            writers = writers_by_group[_lot_group(row)]
            for lang, writer in writers.items():
                finished = writer.add(loc_prefixes[lang] + entry_tail_bytes)
                if finished is not None:
                    await timings.track_upload_wait(uploader.submit(finished))

        lot_count += len(batch)
        if lot_count >= next_progress_log:
            next_progress_log += PROGRESS_LOG_EVERY
            timings.log_progress(lot_count, len(uploader.uploaded))
        waiting_since = time.perf_counter()

    for writers in writers_by_group.values():
        for writer in writers.values():
            finished = writer.finish()
            if finished is not None:
                await timings.track_upload_wait(uploader.submit(finished))
    await timings.track_upload_wait(uploader.wait())
    timings.log_progress(lot_count, len(uploader.uploaded), final=True)

    chunks = [
        chunk
        for writers in writers_by_group.values()
        for writer in writers.values()
        for chunk in writer.chunks
    ]
    return chunks, lot_count


def _build_index(
    chunks: Iterable[SitemapChunk],
    static_sitemaps: Iterable[tuple[str, datetime | None]],
) -> io.BytesIO:
    entries: list[tuple[str, datetime | None]] = list(static_sitemaps)
    entries.extend((chunk.name, chunk.lastmod) for chunk in chunks)

    parts = [XML_DECLARATION, f'<sitemapindex xmlns="{SITEMAP_NS}">\n']
    for name, lastmod in entries:
        entry = f"<sitemap><loc>{escape(_sitemap_public_url(name))}</loc>"
        if lastmod is not None:
            entry += f"<lastmod>{_w3c_datetime(lastmod)}</lastmod>"
        parts.append(f"{entry}</sitemap>\n")
    parts.append("</sitemapindex>\n")

    return io.BytesIO("".join(parts).encode("utf-8"))


def _list_static_sitemaps(s3: Any) -> list[tuple[str, datetime | None]]:
    paginator = s3.get_paginator("list_objects_v2")
    static_sitemaps = [
        (obj["Key"].removeprefix(settings.SITEMAP_PREFIX), obj.get("LastModified"))
        for page in paginator.paginate(
            Bucket=settings.SITEMAP_BUCKET, Prefix=_sitemap_key(STATIC_SITEMAP_FOLDER)
        )
        for obj in page.get("Contents", [])
        if obj["Key"].endswith(STATIC_SITEMAP_SUFFIXES)
    ]
    if not static_sitemaps:
        logger.warning(
            "No static sitemaps found under {}", _sitemap_key(STATIC_SITEMAP_FOLDER)
        )
    return sorted(static_sitemaps)


def _delete_stale_sitemaps(s3: Any, keep_names: set[str]) -> int:
    static_prefix = _sitemap_key(STATIC_SITEMAP_FOLDER)
    keep_keys = {_sitemap_key(name) for name in keep_names}
    paginator = s3.get_paginator("list_objects_v2")
    keys = [
        obj["Key"]
        for page in paginator.paginate(
            Bucket=settings.SITEMAP_BUCKET, Prefix=settings.SITEMAP_PREFIX
        )
        for obj in page.get("Contents", [])
        if not obj["Key"].startswith(static_prefix) and obj["Key"] not in keep_keys
    ]

    for start in range(0, len(keys), S3_DELETE_BATCH):
        batch = keys[start : start + S3_DELETE_BATCH]
        response = s3.delete_objects(
            Bucket=settings.SITEMAP_BUCKET,
            Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
        )
        errors = response.get("Errors")
        if errors:
            raise RuntimeError(
                f"Failed to delete {len(errors)} sitemap objects: {errors[:5]}"
            )
    return len(keys)


async def run() -> dict:
    missing = [env for name, env in REQUIRED_SETTINGS.items() if not getattr(settings, name)]
    if missing:
        raise RuntimeError(f"Sitemap generation is not configured; set {', '.join(missing)}")
    if not await has_saved_lots():
        logger.warning("Sitemap generation skipped: saved_lots is empty")
        return {"skipped": "not_bootstrapped"}

    _require_site_url()
    started_at = datetime.now(timezone.utc).replace(microsecond=0)
    logger.info("Starting sitemap generation")
    s3 = boto3.client("s3", region_name=settings.SITEMAP_BUCKET_REGION)
    uploader = ChunkUploader(s3, started_at)

    try:
        chunks, lot_count = await _build_and_upload_lot_sitemaps(uploader)
    except BaseException:
        await uploader.abort()
        raise

    url_count = sum(chunk.url_count for chunk in chunks)
    logger.info(
        "Uploaded {} lot sitemaps ({} unchanged) with {} URLs for {} lots ({:.1f} MB)",
        len(chunks) - uploader.skipped,
        uploader.skipped,
        url_count,
        lot_count,
        _mb(sum(chunk.size for chunk in chunks)),
    )

    static_sitemaps = await asyncio.to_thread(_list_static_sitemaps, s3)
    logger.info("Found {} static sitemaps", len(static_sitemaps))
    index = _build_index(chunks, static_sitemaps)
    _, index_uploaded = await asyncio.to_thread(
        publish_sitemap, s3, INDEX_NAME, index.getvalue(), started_at
    )
    logger.info("{} {}", "Uploaded" if index_uploaded else "Unchanged", INDEX_NAME)

    keep_names = {chunk.name for chunk in chunks} | {INDEX_NAME}
    deleted_count = await asyncio.to_thread(_delete_stale_sitemaps, s3, keep_names)
    logger.info("Deleted {} stale sitemap objects", deleted_count)

    return {
        "lots": lot_count,
        "urls": url_count,
        "sitemaps": len(chunks),
        "deleted": deleted_count,
    }


def main() -> None:
    run_job("sitemap_generator", run)


if __name__ == "__main__":
    main()
