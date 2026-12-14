import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend
from rfc9457 import BadRequestProblem
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import jobs.saved_lots_upsert as upsert
from auction_api.api import AuctionApiClient
from auction_api.types.db_lot import DBUpdateLot
from auction_api.types.lot import BasicHistoryLot, BasicLot, FormGetType, SaleHistoryItem
from database.db.session import get_async_db
from database.models import Base, HiddenVin, SavedLots
from dependencies.auction_api_service import get_auction_api_service
from main import app
from core.time import as_utc
from services.saved_lots_read import (
    NO_FEED_UPDATE,
    apply_sale_fields,
    find_saved_lot,
    find_saved_vin_or_lot,
    sales_from_row,
    saved_lot_to_model,
    store_archival_lots,
    store_catalog_lot,
)

FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)
NEW = datetime(2026, 11, 1, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lots.sqlite'}")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def create_schema():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(create_schema())
    monkeypatch.setattr(upsert, "AsyncSessionLocal", session_factory)
    yield engine, session_factory
    asyncio.run(engine.dispose())


def _rows(session_factory) -> dict[tuple[str, int], SavedLots]:
    async def fetch():
        async with session_factory() as session:
            rows = (await session.execute(select(SavedLots))).scalars().all()
            return {(row.lot_id, row.site): row for row in rows}

    return asyncio.run(fetch())


def _store(session_factory, store, lot):
    async def run():
        async with session_factory() as session:
            await store(session, lot)

    asyncio.run(run())


def test_catalog_history_without_a_row_inserts_nothing(db):
    _, session_factory = db
    _store(
        session_factory,
        store_catalog_lot,
        BasicHistoryLot(lot_id=21, site=1, vin="HIST", sale_count=7),
    )

    assert _rows(session_factory) == {}


def test_web_result_fills_sale_count_on_an_active_row(db):
    engine, session_factory = db
    asyncio.run(
        upsert.save_lots(
            [DBUpdateLot(lot_id=12, site=1, vin="FEED", updated_at=NEW)],
            engine=engine,
        )
    )
    lot = BasicHistoryLot(
        lot_id=12,
        site=1,
        vin="OTHER",
        auction_date=FUTURE,
        sale_count=4,
    )
    assert lot.form_get_type is FormGetType.ACTIVE

    _store(session_factory, store_catalog_lot, lot)

    row = _rows(session_factory)[("12", 1)]
    assert row.is_deleted is False
    assert row.vin == "FEED"
    assert row.sale_count == 4
    assert row.sale_history_fetched_at is None


def test_active_web_response_still_writes_sale_count(db):
    engine, session_factory = db
    asyncio.run(
        upsert.save_lots(
            [DBUpdateLot(lot_id=12, site=1, vin="FEED", updated_at=NEW)],
            engine=engine,
        )
    )
    lot = AuctionApiClient().process_response(
        {
            "lot_id": 12,
            "site": 1,
            "vin": "LIVE",
            "form_get_type": "active",
            "sale_count": 4,
        },
        AuctionApiClient.GET_LOT_BY_ID_FOR_WEB,
    )
    assert type(lot) is BasicLot

    _store(session_factory, store_catalog_lot, lot)

    row = _rows(session_factory)[("12", 1)]
    assert row.is_deleted is False
    assert row.vin == "FEED"
    assert row.sale_count == 4


def test_active_web_result_without_a_row_inserts_nothing(db):
    _, session_factory = db
    lot = BasicHistoryLot(
        lot_id=30,
        site=1,
        vin="LIVE",
        auction_date=FUTURE,
        sale_count=4,
    )
    assert lot.form_get_type is FormGetType.ACTIVE

    _store(session_factory, store_catalog_lot, lot)

    assert _rows(session_factory) == {}


def test_web_payload_count_aliases_land_on_sale_count():
    client = AuctionApiClient()
    schema = AuctionApiClient.GET_LOT_BY_ID_FOR_WEB

    from_sales_count = client.process_response(
        {"lot_id": 1, "site": 1, "vin": "A", "sales_count": 6},
        schema,
    )
    from_count = client.process_response(
        {"lot_id": 2, "site": 1, "vin": "B", "count": 3},
        schema,
    )
    from_histories_count = client.process_response(
        {"lot_id": 4, "site": 1, "vin": "D", "sale_histories_count": 8},
        schema,
    )
    missing = client.process_response(
        {"lot_id": 3, "site": 1, "vin": "C", "make": "Ford"},
        schema,
    )

    assert from_sales_count.sale_count == 6
    assert from_count.sale_count == 3
    assert from_histories_count.sale_count == 8
    assert missing.sale_count is None

    active = client.process_response(
        {
            "lot_id": 5,
            "site": 1,
            "vin": "E",
            "form_get_type": "active",
            "sale_count": 4,
        },
        schema,
    )
    assert type(active) is BasicLot
    assert active.form_get_type is FormGetType.ACTIVE
    assert active.sale_count == 4


def test_sale_history_insert_dedupes_and_keeps_an_active_row_active(db):
    engine, session_factory = db
    history = BasicHistoryLot(
        lot_id=3,
        site=2,
        vin="SOLD",
        sale_status="Sold",
        purchase_price=1000,
        sale_history=[SaleHistoryItem(lot_id=3, site=2, purchase_price=1000, sale_status="Sold")],
    )

    _store(session_factory, store_archival_lots, history)
    _store(session_factory, store_archival_lots, history)

    rows = _rows(session_factory)
    stored = rows[("3", 2)]
    assert list(rows) == [("3", 2)]
    assert stored.is_deleted is True
    assert stored.sale_status == "Sold"
    assert stored.purchase_price == 1000
    assert stored.sale_history_fetched_at is not None
    assert stored.sale_history[0]["purchase_price"] == 1000

    asyncio.run(
        upsert.save_lots(
            [DBUpdateLot(lot_id=4, site=1, vin="FEED", updated_at=NEW)],
            engine=engine,
        )
    )
    _store(
        session_factory,
        store_archival_lots,
        BasicHistoryLot(lot_id=4, site=1, vin="OTHER", sale_status="Sold", purchase_price=9),
    )

    active = _rows(session_factory)[("4", 1)]
    assert active.is_deleted is False
    assert active.vin == "FEED"
    assert active.sale_status == "Sold"
    assert active.purchase_price == 9
    assert active.sale_history_fetched_at is not None


def test_archival_insert_uses_the_epoch_updated_at(db):
    _, session_factory = db
    past = datetime(2026, 12, 2, 17, tzinfo=timezone.utc)
    _store(
        session_factory,
        store_archival_lots,
        BasicHistoryLot(
            lot_id=46632017,
            site=2,
            vin="YV4102PK1J1364248",
            auction_date=past,
            sale_status="Not sold",
            purchase_price=3100,
        ),
    )

    row = _rows(session_factory)[("46632017", 2)]
    assert row.is_deleted is True
    assert as_utc(row.updated_at) == NO_FEED_UPDATE


def test_feed_row_rewrites_an_archival_insert(db):
    engine, session_factory = db
    past = datetime(2026, 12, 2, 17, tzinfo=timezone.utc)
    _store(
        session_factory,
        store_archival_lots,
        BasicHistoryLot(
            lot_id=46632017,
            site=2,
            auction_date=past,
            sale_status="Not sold",
        ),
    )
    feed_at = datetime(2026, 12, 3, 7, 49, tzinfo=timezone.utc)
    asyncio.run(
        upsert.save_lots(
            [
                DBUpdateLot(
                    lot_id=46632017,
                    site=2,
                    vin="YV4102PK1J1364248",
                    auction_date=FUTURE,
                    is_buynow=True,
                    price_new=3850,
                    updated_at=feed_at,
                )
            ],
            engine=engine,
        )
    )

    row = _rows(session_factory)[("46632017", 2)]
    assert row.is_deleted is False
    assert as_utc(row.auction_date) == FUTURE
    assert as_utc(row.updated_at) == feed_at
    assert saved_lot_to_model(row).form_get_type is FormGetType.ACTIVE


def test_sale_writes_leave_updated_at_unchanged(db):
    engine, session_factory = db
    feed_at = datetime(2026, 12, 3, 7, 49, tzinfo=timezone.utc)
    asyncio.run(
        upsert.save_lots(
            [DBUpdateLot(lot_id=12, site=1, vin="FEED", updated_at=feed_at)],
            engine=engine,
        )
    )

    async def apply():
        async with session_factory() as session:
            row = await find_saved_lot(session, 12, 1)
            apply_sale_fields(
                row,
                BasicHistoryLot(
                    lot_id=12,
                    site=1,
                    sale_status="Not sold",
                    purchase_price=3100,
                ),
            )
            await session.commit()

    asyncio.run(apply())
    _store(
        session_factory,
        store_catalog_lot,
        BasicHistoryLot(lot_id=12, site=1, sale_count=4),
    )

    row = _rows(session_factory)[("12", 1)]
    assert as_utc(row.updated_at) == feed_at
    assert row.sale_count == 4
    assert row.sale_status == "Not sold"


def test_lot_missing_site_is_skipped(db):
    _, session_factory = db
    _store(session_factory, store_archival_lots, BasicHistoryLot(lot_id=5, vin="X"))
    assert _rows(session_factory) == {}


def test_store_failure_is_swallowed(monkeypatch):
    class Session:
        def __init__(self):
            self.rolled_back = False

        async def rollback(self):
            self.rolled_back = True

    session = Session()

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("services.saved_lots_read.find_saved_lot", boom)
    asyncio.run(store_archival_lots(session, BasicHistoryLot(lot_id=1, site=1, vin="X")))
    assert session.rolled_back is True


def test_listed_buy_now_past_its_auction_date_is_history():
    past = datetime(2026, 11, 23, 19, 16, tzinfo=timezone.utc)
    history = [
        {
            "lot_id": 67009726,
            "site": 1,
            "sale_status": "Not sold",
            "sale_date": past.isoformat(),
            "purchase_price": 5000,
            "is_buynow": False,
        }
    ]
    row = SavedLots(
        lot_id="67009726",
        site=1,
        is_buynow=True,
        price_new=8200,
        current_bid=575,
        auction_date=past,
        is_deleted=False,
        sale_status="Not sold",
        sale_date=past,
        purchase_price=5000,
        sale_history=history,
    )

    lot = saved_lot_to_model(row)

    assert lot.form_get_type is FormGetType.HISTORY
    assert lot.is_buynow is True
    assert lot.price_new == 8200
    assert lot.auction_date == past
    assert lot.sale_status == "Not sold"
    assert lot.sale_date == past
    assert lot.purchase_price == 5000
    sales = sales_from_row(row)
    assert [(sale.status, sale.final_bid) for sale in sales] == [("Not sold", 5000)]


class _NoProviderApi:
    async def request_with_schema(self, schema, data):
        raise BadRequestProblem(detail="Request to API Failed")


@pytest.fixture
def lookup_client(monkeypatch):
    async def fail_redis():
        raise RuntimeError("redis disabled")

    monkeypatch.setattr("services.redis_client.init_redis", fail_redis)
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    async def prepare():
        async with engine.begin() as connection:
            await connection.run_sync(SavedLots.__table__.create)
            await connection.run_sync(HiddenVin.__table__.create)

    asyncio.run(prepare())
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_async_db] = override_db
    app.dependency_overrides[get_auction_api_service] = _NoProviderApi
    with TestClient(app) as client:
        FastAPICache.init(InMemoryBackend(), prefix=f"archive-test-{id(maker)}")
        yield client, maker
    FastAPICache.reset()
    app.dependency_overrides.pop(get_async_db, None)
    app.dependency_overrides.pop(get_auction_api_service, None)
    asyncio.run(engine.dispose())


def _seed_buy_now(maker, lot_id: str, *, is_deleted: bool, auction_date: datetime) -> None:
    async def insert():
        async with maker() as session:
            session.add(
                SavedLots(
                    lot_id=lot_id,
                    site=1,
                    base_site="copart",
                    vin=f"VIN{lot_id}",
                    is_buynow=True,
                    price_new=9500,
                    auction_date=auction_date,
                    is_deleted=is_deleted,
                )
            )
            await session.commit()

    asyncio.run(insert())


def test_listed_row_past_its_auction_date_is_history_over_http(lookup_client):
    client, maker = lookup_client
    past = datetime(2026, 12, 1, 2, tzinfo=timezone.utc)
    _seed_buy_now(maker, "71998106", is_deleted=False, auction_date=past)

    response = client.get(
        "/public/v1/lot/current/vin-or-lot-id",
        params={"site": "copart", "vin_or_lot": "71998106"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["form_get_type"] == "history"
    assert body["is_buynow"] is True
    assert body["price_new"] == 9500
    assert body["auction_date"].startswith("2026-12-01T02:00:00")

    cached = client.get(
        "/public/v1/lot/current/vin-or-lot-id",
        params={"site": "copart", "vin_or_lot": "71998106"},
    )
    assert cached.json()["form_get_type"] == "history"


def test_deleted_row_with_a_future_auction_date_is_active_over_http(lookup_client):
    client, maker = lookup_client
    _seed_buy_now(maker, "71998107", is_deleted=True, auction_date=FUTURE)

    response = client.get(
        "/public/v1/lot/current/vin-or-lot-id",
        params={"site": "copart", "vin_or_lot": "71998107"},
    )
    assert response.status_code == 200
    assert response.json()["form_get_type"] == "active"

    cached = client.get(
        "/public/v1/lot/current/vin-or-lot-id",
        params={"site": "copart", "vin_or_lot": "71998107"},
    )
    assert cached.json()["form_get_type"] == "active"


def test_derived_form_get_type_survives_a_round_trip():
    past = datetime(2026, 11, 23, 19, 16, tzinfo=timezone.utc)
    for auction_date, expected in ((FUTURE, FormGetType.ACTIVE), (past, FormGetType.HISTORY)):
        row = SavedLots(lot_id="10", site=1, auction_date=auction_date, is_deleted=False)
        lot = saved_lot_to_model(row)
        assert lot.form_get_type is expected

        restored = BasicHistoryLot.model_validate(lot.model_dump())
        assert restored.form_get_type is expected
        assert BasicLot.model_validate(lot.model_dump(mode="json")).form_get_type is expected


def test_naive_sqlite_dates_are_read_as_utc():
    naive_future = FUTURE.replace(tzinfo=None)
    row = SavedLots(lot_id="11", site=1, auction_date=naive_future)

    lot = saved_lot_to_model(row)

    assert lot.form_get_type is FormGetType.ACTIVE
    assert lot.auction_date == FUTURE


def test_row_without_dates_is_history():
    lot = saved_lot_to_model(SavedLots(lot_id="12", site=1, is_deleted=False))

    assert lot.form_get_type is FormGetType.HISTORY


def test_provider_lot_without_form_get_type_is_still_inferred_from_the_date():
    past = datetime(2026, 11, 23, 19, 16, tzinfo=timezone.utc)
    assert BasicLot.model_validate({"lot_id": 1, "site": 1, "auction_date": past}).form_get_type is FormGetType.HISTORY
    assert BasicLot.model_validate({"lot_id": 1, "site": 1, "auction_date": FUTURE}).form_get_type is FormGetType.ACTIVE


def test_active_sold_row_keeps_its_sale_result():
    past = datetime(2026, 11, 23, 19, 16, tzinfo=timezone.utc)
    row = SavedLots(
        lot_id="8",
        site=1,
        auction_date=FUTURE,
        is_deleted=False,
        sale_status="Sold",
        sale_date=past,
        purchase_price=5000,
    )

    lot = saved_lot_to_model(row)

    assert lot.form_get_type is FormGetType.ACTIVE
    assert lot.sale_status == "Sold"
    assert lot.sale_date == past
    assert lot.purchase_price == 5000


def test_active_row_hides_a_not_sold_attempt():
    past = datetime(2026, 11, 23, 19, 16, tzinfo=timezone.utc)
    row = SavedLots(
        lot_id="13",
        site=1,
        auction_date=FUTURE,
        is_deleted=True,
        sale_status="Not sold",
        sale_date=past,
        purchase_price=5000,
    )

    lot = saved_lot_to_model(row)

    assert lot.form_get_type is FormGetType.ACTIVE
    assert (lot.sale_status, lot.sale_date, lot.purchase_price) == (None, None, None)


def test_past_auction_date_is_history_with_its_sale_result():
    past = datetime(2026, 11, 23, 19, 16, tzinfo=timezone.utc)
    for is_deleted in (True, False):
        row = SavedLots(
            lot_id="9",
            site=1,
            auction_date=past,
            is_deleted=is_deleted,
            sale_status="Sold",
            sale_date=past,
            purchase_price=5000,
        )

        lot = saved_lot_to_model(row)

        assert lot.form_get_type is FormGetType.HISTORY
        assert lot.auction_date == past
        assert lot.sale_status == "Sold"
        assert lot.sale_date == past
        assert lot.purchase_price == 5000


def test_site_all_row_matches_its_base_site(db):
    _, session_factory = db

    async def seed():
        async with session_factory() as session:
            session.add_all(
                [
                    SavedLots(
                        lot_id="51829456",
                        site=3,
                        base_site=" Copart ",
                        vin="1GTCS19E878227153",
                    ),
                    SavedLots(lot_id="12", site=1, base_site="copart"),
                ]
            )
            await session.commit()

    asyncio.run(seed())

    async def lookup(site, vin_or_lot):
        async with session_factory() as session:
            rows = await find_saved_vin_or_lot(session, site, vin_or_lot)
            row = await find_saved_lot(session, vin_or_lot, site)
            return [item.lot_id for item in rows], None if row is None else row.lot_id

    assert asyncio.run(lookup("copart", "51829456")) == (["51829456"], "51829456")
    assert asyncio.run(lookup("all", "51829456")) == (["51829456"], "51829456")
    assert asyncio.run(lookup("iaai", "51829456")) == ([], None)
    assert asyncio.run(lookup("1", "12")) == (["12"], "12")

    async def by_vin(site):
        async with session_factory() as session:
            rows = await find_saved_vin_or_lot(session, site, "1gtcs19e878227153")
            return [row.lot_id for row in rows]

    assert asyncio.run(by_vin("copart")) == ["51829456"]
    assert asyncio.run(by_vin("iaai")) == []


def test_numeric_auction_row_wins_over_another_site_with_the_same_base_site(db):
    _, session_factory = db

    async def seed():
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
                        is_deleted=False,
                    ),
                ]
            )
            await session.commit()

    asyncio.run(seed())

    async def lookup():
        async with session_factory() as session:
            row = await find_saved_lot(session, "30104070", "iaai")
            rows = await find_saved_vin_or_lot(session, "iaai", "30104070")
            return None if row is None else row.make, [item.make for item in rows]

    assert asyncio.run(lookup()) == ("Volkswagen", ["Volkswagen"])


def test_sale_count_is_absent_from_current_lot_merge_sql():
    assert "sale_count" in upsert.EXCLUDED_COLUMNS
    assert "sale_count" not in upsert.UPSERT_COLUMNS
    assert "sale_count" not in upsert._merge_sql(replace=True)
    assert "sale_count" not in upsert._merge_sql(replace=False)
