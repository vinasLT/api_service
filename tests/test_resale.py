import asyncio
from datetime import datetime, timezone

import pytest
from AuthTools.Permissions.serialize import get_user
from AuthTools.models.user import HeaderUser
from fastapi.testclient import TestClient
from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend
from rfc9457 import NotFoundProblem
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import jobs.lots_sync as lots_sync
import jobs.saved_lots_upsert as upsert
from auction_api.api import Endpoint
from auction_api.types.db_lot import DBDeleteLot, DBUpdateLot
from auction_api.types.lot import BasicLot
from core.time import as_utc
from config import Permissions
from database.db.session import get_async_db
from database.models.hidden_vins import HiddenVin
from database.models.saved_lots import SavedLots
from database.models.status import Status
from database.models.transmission import Transmission
from dependencies.auction_api_service import get_auction_api_service
from services.saved_lots_read import NO_FEED_UPDATE
from main import app

OLD = datetime(2026, 10, 1, tzinfo=timezone.utc)
FEED = datetime(2027, 1, 1, tzinfo=timezone.utc)
GONE = datetime(2027, 2, 1, tzinfo=timezone.utc)
VIN = "1HGCM82633A004352"


def _user() -> HeaderUser:
    return HeaderUser(
        uuid="test-user",
        email="test@example.com",
        roles=["admin"],
        permissions=[Permissions.RESALE.value],
        token_expire="9999999999",
    )


class FakeApi:
    def __init__(self):
        self.calls: list[str] = []
        self.web: dict[int, BasicLot] = {}
        self.vin_current: dict[str, BasicLot] = {}
        self.vin_all: dict[str, BasicLot] = {}
        self.history_lot: dict[int, BasicLot] = {}
        self.history_vin: dict[str, BasicLot] = {}

    async def request_with_schema(self, schema, data):
        self.calls.append(schema.endpoint.value)
        endpoint = schema.endpoint
        if endpoint is Endpoint.LOT_BY_ID_WEB:
            lot = self.web.get(int(data.lot_id))
        elif endpoint is Endpoint.LOT_BY_VIN_CURRENT:
            lot = self.vin_current.get(data.vin)
        elif endpoint is Endpoint.LOT_BY_VIN_FOR_ALL_TIME:
            lot = self.vin_all.get(data.vin)
        elif endpoint is Endpoint.HISTORY_BY_ID:
            lot = self.history_lot.get(int(data.lot_id))
        elif endpoint is Endpoint.HISTORY_BY_VIN:
            lot = self.history_vin.get(data.vin)
        else:
            lot = None
        if lot is None:
            raise NotFoundProblem(detail="Lot not found")
        return lot


def _lot(**extra) -> BasicLot:
    payload = {
        "lot_id": 42,
        "site": 1,
        "base_site": "copart",
        "vin": VIN,
        "year": 2018,
        "make": "Honda",
        "model": "Accord",
        "title": "2018 Honda Accord",
    }
    payload.update(extra)
    return BasicLot(**payload)


@pytest.fixture
def api():
    return FakeApi()


def _replace_cache(backend, prefix: str) -> dict:
    """Install a cache backend. ``init`` does nothing once another test has one."""
    previous = {
        "ready": FastAPICache._init,
        "backend": FastAPICache._backend,
        "prefix": FastAPICache._prefix,
        "expire": FastAPICache._expire,
        "coder": FastAPICache._coder,
        "key_builder": FastAPICache._key_builder,
        "header": FastAPICache._cache_status_header,
        "enable": FastAPICache._enable,
    }
    FastAPICache.reset()
    FastAPICache.init(backend, prefix=prefix)
    return previous


def _restore_cache(previous: dict) -> None:
    FastAPICache.reset()
    if not previous["ready"]:
        return
    FastAPICache.init(
        previous["backend"],
        prefix=previous["prefix"] or "",
        expire=previous["expire"],
        coder=previous["coder"],
        key_builder=previous["key_builder"],
        cache_status_header=previous["header"] or "X-FastAPI-Cache",
        enable=previous["enable"],
    )


@pytest.fixture
def client(api, monkeypatch):
    async def fail_redis():
        raise RuntimeError("redis disabled")

    monkeypatch.setattr("services.redis_client.init_redis", fail_redis)
    previous_cache = _replace_cache(InMemoryBackend(), f"resale-test-{id(api)}")

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    async def prepare():
        async with engine.begin() as connection:
            await connection.run_sync(SavedLots.__table__.create)
            await connection.run_sync(HiddenVin.__table__.create)
            await connection.run_sync(Status.__table__.create)
            await connection.run_sync(Transmission.__table__.create)

    asyncio.run(prepare())
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_async_db] = override_db
    app.dependency_overrides[get_user] = _user
    app.dependency_overrides[get_auction_api_service] = lambda: api
    try:
        with TestClient(app) as test_client:
            yield test_client, maker
    finally:
        app.dependency_overrides.pop(get_async_db, None)
        app.dependency_overrides.pop(get_user, None)
        app.dependency_overrides.pop(get_auction_api_service, None)
        asyncio.run(engine.dispose())
        _restore_cache(previous_cache)


def _seed(maker, **extra) -> None:
    payload = {
        "lot_id": "42",
        "site": 1,
        "base_site": "copart",
        "vin": VIN,
        "title": "2018 Honda Accord",
        "year": 2018,
        "make": "Honda",
        "model": "Accord",
        "is_deleted": False,
        "purchased_for_resale": False,
    }
    payload.update(extra)

    async def insert():
        async with maker() as session:
            session.add(SavedLots(**payload))
            await session.commit()

    asyncio.run(insert())


def test_feed_upsert_keeps_resale_columns(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lots.sqlite'}")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def create_schema():
        async with engine.begin() as connection:
            await connection.run_sync(SavedLots.__table__.create)

    asyncio.run(create_schema())
    monkeypatch.setattr(upsert, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(lots_sync, "AsyncSessionLocal", session_factory)
    try:
        asyncio.run(
            upsert.save_lots(
                [DBUpdateLot(lot_id=9, site=1, vin="KEEP", updated_at=OLD)],
                engine=engine,
            )
        )

        async def flag():
            async with session_factory() as session:
                row = (await session.execute(select(SavedLots))).scalar_one()
                row.purchased_for_resale = True
                row.resale_price = 15000
                row.resale_description = "Clean title"
                await session.commit()

        asyncio.run(flag())
        asyncio.run(
            upsert.save_lots(
                [DBUpdateLot(lot_id=9, site=1, vin="KEEP", make="Ford", updated_at=FEED)],
                engine=engine,
            )
        )
        deleted = DBDeleteLot(
            id="x", lot_id=9, site=1, created_at=OLD, updated_at=GONE
        )
        asyncio.run(lots_sync._mark_deleted_lots([deleted]))

        async def read():
            async with session_factory() as session:
                return (await session.execute(select(SavedLots))).scalar_one()

        row = asyncio.run(read())
        assert row.is_deleted is True
        assert row.make == "Ford"
        assert row.purchased_for_resale is True
        assert row.resale_price == 15000
        assert row.resale_description == "Clean title"
    finally:
        asyncio.run(engine.dispose())


def test_admin_lookup_by_vin_uses_the_saved_row(client, api):
    test_client, maker = client
    _seed(maker, purchased_for_resale=True, resale_price=12000, resale_description="Ready")

    response = test_client.get(
        "/admin/v1/resale/lookup",
        params={"vin_or_lot": VIN.lower(), "site": "copart"},
    )

    assert response.status_code == 200
    assert api.calls == []
    item = response.json()["items"][0]
    assert item["lot_id"] == 42
    assert item["purchased_for_resale"] is True
    assert item["resale_price"] == 12000
    assert item["resale_description"] == "Ready"


def test_admin_lookup_by_lot_id_reads_the_provider_without_inserting(client, api):
    test_client, maker = client
    api.web[77] = _lot(lot_id=77, vin="WBAVA335X8KX12345")

    response = test_client.get(
        "/admin/v1/resale/lookup",
        params={"vin_or_lot": "77", "site": "1"},
    )

    assert response.status_code == 200
    assert api.calls == [Endpoint.LOT_BY_ID_WEB.value]
    item = response.json()["items"][0]
    assert item["purchased_for_resale"] is False
    assert "resale_description" not in item

    async def count():
        async with maker() as session:
            return len((await session.execute(select(SavedLots))).scalars().all())

    assert asyncio.run(count()) == 0


def test_save_rejects_a_flag_without_a_positive_price(client):
    test_client, _maker = client
    response = test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "42",
            "purchased_for_resale": True,
            "resale_price": 0,
            "resale_description": "   ",
        },
    )
    assert response.status_code == 400


def test_save_stores_a_blank_description_as_null(client):
    test_client, maker = client
    _seed(maker)

    response = test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "42",
            "purchased_for_resale": True,
            "resale_price": 9800,
            "resale_description": "  ",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["purchased_for_resale"] is True
    assert body["resale_price"] == 9800
    assert "resale_description" not in body


def test_save_inserts_a_provider_lot_and_updates_an_existing_row(client, api):
    test_client, maker = client
    api.web[42] = _lot()

    created = test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "42",
            "purchased_for_resale": True,
            "resale_price": 11000,
            "resale_description": "One owner",
        },
    )
    assert created.status_code == 200
    assert created.json()["resale_description"] == "One owner"
    assert Endpoint.LOT_BY_ID_WEB.value in api.calls

    updated = test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "42",
            "purchased_for_resale": True,
            "resale_price": 11500,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["resale_price"] == 11500
    assert "resale_description" not in updated.json()

    async def read():
        async with maker() as session:
            return (await session.execute(select(SavedLots))).scalars().all()

    rows = asyncio.run(read())
    assert len(rows) == 1
    assert rows[0].is_deleted is False
    assert rows[0].vin == VIN
    assert as_utc(rows[0].updated_at) == NO_FEED_UPDATE


def test_save_archives_a_history_only_vehicle(client, api):
    test_client, maker = client
    api.history_lot[55] = _lot(lot_id=55, vin="JH4KA4650MC012345")

    response = test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "55",
            "purchased_for_resale": True,
            "resale_price": 8000,
        },
    )

    assert response.status_code == 200
    assert response.json()["form_get_type"] == "history"
    assert api.calls == [Endpoint.LOT_BY_ID_WEB.value, Endpoint.HISTORY_BY_ID.value]

    async def read():
        async with maker() as session:
            return (await session.execute(select(SavedLots))).scalar_one()

    assert asyncio.run(read()).is_deleted is True


def test_admin_list_filters_by_vin_fragment_lot_and_site(client):
    test_client, maker = client
    _seed(maker, lot_id="66986146", vin=VIN, purchased_for_resale=True, resale_price=2000)
    _seed(
        maker,
        lot_id="70000001",
        site=2,
        base_site="iaai",
        vin="2HGCM82633A004353",
        purchased_for_resale=True,
        resale_price=3000,
    )

    fragment = test_client.get("/admin/v1/resale", params={"q": VIN[-6:]})
    assert fragment.status_code == 200
    assert [item["lot_id"] for item in fragment.json()["data"]] == [66986146]

    lot = test_client.get("/admin/v1/resale", params={"q": "700000"})
    assert [item["lot_id"] for item in lot.json()["data"]] == [70000001]

    other_site = test_client.get("/admin/v1/resale", params={"site": "iaai"})
    assert [item["lot_id"] for item in other_site.json()["data"]] == [70000001]

    missing = test_client.get("/admin/v1/resale", params={"q": "ZZZZ"})
    assert missing.json()["data"] == []


def test_public_list_applies_sidebar_filters(client):
    test_client, maker = client
    _seed(
        maker,
        lot_id="46447630",
        site=2,
        base_site="iaai",
        vin="1G1YY6789E5100001",
        year=1984,
        make="Chevrolet",
        model="Corvette",
        vehicle_type="Automobile",
        transmission="Automatic",
        status="Run & Drive",
        cylinders=8,
        odometer=1,
        auction_date=datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc),
        purchased_for_resale=True,
        resale_price=2000,
    )

    async def seed_names():
        async with maker() as session:
            session.add_all(
                [
                    Transmission(name="Automatic", slug="automatic"),
                    Transmission(name="Manual", slug="manual"),
                    Status(name="Run & Drive", slug="run-drive"),
                    Status(name="Stationary", slug="stationary"),
                ]
            )
            await session.commit()

    asyncio.run(seed_names())

    def ids(**params):
        response = test_client.get("/public/v1/lot/resale", params=params)
        assert response.status_code == 200
        return [item["lot_id"] for item in response.json()["data"]]

    assert ids(make="chevrolet", vehicle_type="automobile") == [46447630]
    assert ids(transmission="automatic", status="run-drive", cylinders=8) == [46447630]
    assert ids(site="iaai", year_from=1980, year_to=1990, odometer_max=10) == [46447630]
    assert ids(
        auction_date_from="2026-12-01",
        auction_date_to="2026-12-01",
    ) == [46447630]
    assert ids(site="copart") == []
    assert ids(make="Nissan") == []
    assert ids(transmission="manual") == []
    assert ids(status="stationary") == []
    assert ids(cylinders=4) == []
    assert ids(year_from=1990) == []
    assert ids(odometer_min=2) == []
    assert ids(auction_date_from="2026-12-02") == []
    assert ids(vehicle_type="motorcycle") == []


def test_public_list_and_marks_include_only_flagged_rows(client):
    test_client, maker = client
    _seed(maker, lot_id="42", purchased_for_resale=True, resale_price=10000, is_deleted=True)
    _seed(
        maker,
        lot_id="43",
        vin="2HGCM82633A004353",
        purchased_for_resale=False,
        resale_price=9000,
    )

    listing = test_client.get("/public/v1/lot/resale")
    assert listing.status_code == 200
    body = listing.json()
    assert body["count"] == 1
    assert body["data"][0]["lot_id"] == 42
    assert body["data"][0]["form_get_type"] == "history"

    marks = test_client.get("/public/v1/lot/resale", params={"marks": "true"})
    assert marks.status_code == 200
    assert marks.json()["data"] == [
        {"lot_id": 42, "site": "copart", "resale_price": 10000}
    ]


def test_public_lot_is_not_found_when_the_flag_is_off(client):
    test_client, maker = client
    _seed(maker, purchased_for_resale=False, resale_price=10000)

    hidden = test_client.get(
        "/public/v1/lot/resale/lot",
        params={"vin_or_lot": "42", "site": "copart"},
    )
    assert hidden.status_code == 404

    test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "42",
            "purchased_for_resale": True,
            "resale_price": 10000,
            "resale_description": None,
        },
    )
    shown = test_client.get(
        "/public/v1/lot/resale/lot",
        params={"vin_or_lot": VIN, "site": "copart"},
    )
    assert shown.status_code == 200
    assert shown.json()["resale_price"] == 10000
    assert "resale_description" not in shown.json()


def test_cached_lookup_reflects_resale_flag_after_save(client):
    test_client, maker = client
    _seed(maker, purchased_for_resale=False)
    lookup = "/public/v1/lot/current/vin-or-lot-id"
    params = {"vin_or_lot": "42", "site": "copart"}

    before = test_client.get(lookup, params=params)
    assert before.status_code == 200
    assert before.headers["X-FastAPI-Cache"] == "MISS"
    assert before.json()["purchased_for_resale"] is False

    cached = test_client.get(lookup, params=params)
    assert cached.headers["X-FastAPI-Cache"] == "HIT"
    assert cached.json()["purchased_for_resale"] is False

    saved = test_client.put(
        "/admin/v1/resale",
        json={
            "site": "copart",
            "vin_or_lot": "42",
            "purchased_for_resale": True,
            "resale_price": 1000,
        },
    )
    assert saved.status_code == 200

    after = test_client.get(lookup, params=params)
    assert after.status_code == 200
    assert after.headers["X-FastAPI-Cache"] == "MISS"
    assert after.json()["purchased_for_resale"] is True
    assert after.json()["resale_price"] == 1000
