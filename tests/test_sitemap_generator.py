import asyncio
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from config import settings
from database.models import Base, HiddenVin, SavedLots
from jobs.sitemap_generator import (
    SitemapChunkWriter,
    _lot_batch_statement,
    _lot_lastmod,
    _lot_path,
    _require_site_url,
    publish_sitemap,
)
from tests.test_sitemap_paths import _row


class MemoryS3:
    def __init__(self):
        self.objects: dict[str, dict] = {}
        self.uploads = 0

    def head_object(self, **params):
        item = self.objects.get(params["Key"])
        if item is None:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"Metadata": item["metadata"]}

    def upload_fileobj(self, fileobj, Bucket, Key, ExtraArgs=None):
        self.uploads += 1
        self.objects[Key] = {
            "body": fileobj.read(),
            "metadata": dict((ExtraArgs or {}).get("Metadata") or {}),
        }


@pytest.fixture
def bucket(monkeypatch):
    monkeypatch.setattr(settings, "SITEMAP_BUCKET", "vinas-files")
    monkeypatch.setattr(settings, "SITEMAP_PREFIX", "sitemaps/")


def test_lot_lastmod_stays_stable_when_the_feed_refreshes():
    created = datetime(2024, 1, 1, tzinfo=timezone.utc)
    updated = datetime(2026, 11, 1, tzinfo=timezone.utc)
    active = _row(created_at=created, updated_at=updated, is_deleted=False, deleted_at=None)
    assert _lot_lastmod(active) == created

    deleted_at = datetime(2025, 5, 1, tzinfo=timezone.utc)
    sold = _row(
        created_at=created,
        updated_at=updated,
        is_deleted=True,
        deleted_at=deleted_at,
    )
    assert _lot_lastmod(sold) == deleted_at


def test_only_a_sold_status_lands_in_the_sold_sitemap(bucket, monkeypatch):
    import jobs.sitemap_generator as generator

    monkeypatch.setattr(settings, "SITE_URL", "https://vinas.lt")
    monkeypatch.setattr(settings, "SITEMAP_LANGUAGES", ["en"])
    rows = [
        _row(lot_id="1", is_deleted=False, sale_status="Sold", created_at=None, deleted_at=None),
        _row(lot_id="2", is_deleted=True, sale_status=" SOLD ", created_at=None, deleted_at=None),
        _row(lot_id="3", is_deleted=True, sale_status="Not sold", created_at=None, deleted_at=None),
        _row(lot_id="4", is_deleted=True, sale_status=None, created_at=None, deleted_at=None),
    ]

    async def batches():
        yield rows

    monkeypatch.setattr(generator, "_stream_lot_batches", batches)
    s3 = MemoryS3()

    async def build():
        uploader = generator.ChunkUploader(s3, datetime(2026, 12, 3, tzinfo=timezone.utc))
        return await generator._build_and_upload_lot_sitemaps(uploader)

    chunks, lot_count = asyncio.run(build())

    def lot_ids(name: str) -> list[str]:
        body = s3.objects[f"sitemaps/{name}"]["body"].decode()
        return [line.split("/lot/iaai/")[1].split("/")[0] for line in body.splitlines() if "/lot/" in line]

    assert lot_count == 4
    assert sorted(chunk.name for chunk in chunks) == [
        "sitemap-lots-en-1.xml",
        "sitemap-lots-sold-en-1.xml",
        "sitemap-lots-unsold-en-1.xml",
    ]
    assert lot_ids("sitemap-lots-en-1.xml") == ["1"]
    assert lot_ids("sitemap-lots-sold-en-1.xml") == ["2"]
    assert lot_ids("sitemap-lots-unsold-en-1.xml") == ["3", "4"]


def test_lot_batches_are_ordered_by_lot_and_site():
    compiled = str(
        _lot_batch_statement().compile(compile_kwargs={"literal_binds": True})
    ).lower().replace('"', "")

    assert "row_number" in compiled
    assert "public_rank" in compiled
    assert "copart" in compiled and "iaai" in compiled


def test_sitemap_keeps_the_auction_row_and_a_lone_catalog_copy(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lots.sqlite'}")
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def run():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            session.add_all(
                [
                    SavedLots(
                        lot_id="30104070",
                        site=2,
                        base_site="iaai",
                        make="Volkswagen",
                        is_deleted=True,
                    ),
                    SavedLots(
                        lot_id="30104070",
                        site=4,
                        base_site="iaai",
                        make="Ford",
                        is_deleted=True,
                    ),
                    SavedLots(
                        lot_id="51829456",
                        site=3,
                        base_site="copart",
                        make="GMC",
                        is_deleted=False,
                    ),
                    SavedLots(
                        lot_id="77",
                        site=3,
                        base_site="iaai",
                        make="Older",
                        is_deleted=True,
                    ),
                    SavedLots(
                        lot_id="77",
                        site=4,
                        base_site=" IAAI ",
                        make="Newer",
                        is_deleted=False,
                    ),
                ]
            )
            await session.commit()
            result = await session.stream(_lot_batch_statement())
            return {(row.lot_id, row.make) async for row in result}

    try:
        assert asyncio.run(run()) == {
            ("30104070", "Volkswagen"),
            ("51829456", "GMC"),
            ("77", "Newer"),
        }
    finally:
        asyncio.run(engine.dispose())


def test_sitemap_skips_a_hidden_vin(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hidden.sqlite'}")
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def run():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            session.add_all(
                [
                    SavedLots(
                        lot_id="10",
                        site=1,
                        base_site="copart",
                        vin="1HGCM82633A004352",
                        make="Honda",
                        is_deleted=False,
                    ),
                    SavedLots(
                        lot_id="11",
                        site=2,
                        base_site="iaai",
                        vin="1HGCM82633A004352",
                        make="Honda",
                        is_deleted=True,
                    ),
                    SavedLots(
                        lot_id="12",
                        site=1,
                        base_site="copart",
                        vin="2HGCM82633A004353",
                        make="Toyota",
                        is_deleted=False,
                    ),
                    HiddenVin(
                        vin="1HGCM82633A004352",
                        hidden_at=datetime.now(timezone.utc),
                    ),
                ]
            )
            await session.commit()
            result = await session.stream(_lot_batch_statement())
            return {row.lot_id async for row in result}

    try:
        assert asyncio.run(run()) == {"12"}
    finally:
        asyncio.run(engine.dispose())


def test_same_rows_produce_the_same_sitemap_bytes():
    def build(lot_ids: list[str]) -> list[bytes]:
        writer = SitemapChunkWriter("en")
        for lot_id in lot_ids:
            path = _lot_path(_row(lot_id=lot_id))
            writer.add(f"<url><loc>https://vinas.lt/en{path}</loc></url>\n".encode())
        writer.finish()
        return [chunk.data.getvalue() for chunk in writer.chunks]

    ordered = ["1", "2", "3"]
    assert build(ordered) == build(ordered)
    assert build(ordered) != build(list(reversed(ordered)))


def test_unchanged_upload_keeps_the_previous_lastmod(bucket):
    s3 = MemoryS3()
    data = b"<urlset></urlset>\n"
    previous = datetime(2026, 1, 1, tzinfo=timezone.utc)
    current = datetime(2026, 11, 16, tzinfo=timezone.utc)

    publish_sitemap(s3, "sitemap-lots-en-1.xml", data, previous)
    lastmod, uploaded = publish_sitemap(s3, "sitemap-lots-en-1.xml", data, current)

    assert uploaded is False
    assert lastmod == previous
    assert s3.uploads == 1


def test_changed_upload_uses_the_run_lastmod(bucket):
    s3 = MemoryS3()
    previous = datetime(2026, 1, 1, tzinfo=timezone.utc)
    current = datetime(2026, 11, 16, tzinfo=timezone.utc)
    publish_sitemap(s3, "sitemap-lots-en-1.xml", b"<urlset></urlset>\n", previous)

    lastmod, uploaded = publish_sitemap(
        s3, "sitemap-lots-en-1.xml", b"<urlset><url></url></urlset>\n", current
    )

    assert uploaded is True
    assert lastmod == current
    assert s3.uploads == 2
    stored = s3.objects["sitemaps/sitemap-lots-en-1.xml"]["metadata"]["lastmod"]
    assert stored == "2026-11-16T00:00:00+00:00"


def test_byte_guard_starts_a_new_chunk(monkeypatch):
    import jobs.sitemap_generator as generator

    entry = b"<url><loc>https://vinas.lt/en/lot/x</loc></url>\n"
    probe = SitemapChunkWriter("en")
    probe._open_next()
    limit = probe._current.data.tell() + len(entry) + len(generator._URLSET_CLOSE)
    monkeypatch.setattr(generator, "MAX_SITEMAP_BYTES", limit)

    writer = SitemapChunkWriter("en")
    assert writer.add(entry) is None
    finished = writer.add(entry)

    assert finished is not None
    assert finished.url_count == 1
    tail = writer.finish()
    assert tail is not None
    assert tail.url_count == 1
    assert len(writer.chunks) == 2
    assert finished.size <= limit
    assert tail.size <= limit


def test_site_url_must_be_an_absolute_origin(monkeypatch):
    monkeypatch.setattr(settings, "SITE_URL", "vinas.lt/sitemaps")
    with pytest.raises(RuntimeError, match="absolute http"):
        _require_site_url()

    monkeypatch.setattr(settings, "SITE_URL", "https://vinas.lt/")
    assert _require_site_url() == "https://vinas.lt"

    monkeypatch.setattr(settings, "SITE_URL", "http://localhost")
    assert _require_site_url() == "http://localhost"
