import asyncio
import os
import sys
from datetime import datetime, timezone

import grpc
import pytest
from AuthTools.Permissions.serialize import get_user
from AuthTools.models.user import HeaderUser
from fastapi.testclient import TestClient
from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from auction_api.api import AuctionApiClient, Endpoint
from auction_api.types.lot import BasicHistoryLot, BasicLot
from auction_api.types.search import BasicManyCurrentLots, BasicManyHistoryLot
from config import Permissions
from database.db.session import get_async_db
from database.models.hidden_vins import HiddenVin
from database.models.saved_lots import SavedLots
from dependencies.auction_api_service import get_auction_api_service
from main import app
from request_schemas.lot import CurrentBidOut

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rpc_server", "gen", "python"))

from rpc_server.gen.python.auction.v1 import lot_pb2
from rpc_server.lot_rpc import LotRpc

VIN = "1HGCM82633A004352"
OTHER = "2HGCM82633A004353"


def _moderator() -> HeaderUser:
    return HeaderUser(
        uuid="mod-user",
        email="mod@example.com",
        roles=["admin"],
        permissions=[Permissions.HIDDEN_VEHICLES.value],
        token_expire="9999999999",
    )


def _viewer_headers() -> dict[str, str]:
    user = _moderator()
    return {
        "X-User-ID": user.uuid,
        "X-User-Email": user.email,
        "X-User-Role": "admin",
        "X-Permissions": Permissions.HIDDEN_VEHICLES.value,
        "X-Token-Expires": user.token_expire,
    }


def _lot(lot_id: int, vin: str, site: int = 1) -> BasicLot:
    return BasicLot(
        lot_id=lot_id,
        site=site,
        base_site="copart" if site == 1 else "iaai",
        vin=vin,
        year=2018,
        make="Honda",
        model="Accord",
        title="2018 Honda Accord",
    )


def _page(model, lots: list[BasicLot]):
    return model(size=10, page=1, pages=1, count=len(lots), data=lots)


class FakeApi:
    GET_LOT_BY_ID_FOR_WEB = AuctionApiClient.GET_LOT_BY_ID_FOR_WEB
    GET_LOT_BY_VIN_FOR_CURRENT = AuctionApiClient.GET_LOT_BY_VIN_FOR_CURRENT
    GET_LOT_BY_VIN_FOR_ALL_TIME = AuctionApiClient.GET_LOT_BY_VIN_FOR_ALL_TIME
    GET_CURRENT_LOTS = AuctionApiClient.GET_CURRENT_LOTS
    GET_HISTORY_LOTS = AuctionApiClient.GET_HISTORY_LOTS
    GET_CURRENT_BID_FOR_LOT = AuctionApiClient.GET_CURRENT_BID_FOR_LOT

    def __init__(self):
        self.calls: list[str] = []

    async def request_with_schema(self, schema, data):
        self.calls.append(schema.endpoint.value)
        endpoint = schema.endpoint
        if endpoint is Endpoint.LOTS_CURRENT:
            return _page(BasicManyCurrentLots, [_lot(1, VIN), _lot(2, OTHER)])
        if endpoint is Endpoint.HISTORY_LOTS:
            return _page(
                BasicManyHistoryLot,
                [
                    BasicHistoryLot(**_lot(1, VIN).model_dump()),
                    BasicHistoryLot(**_lot(2, OTHER).model_dump()),
                ],
            )
        if endpoint is Endpoint.LOT_BY_VIN_CURRENT:
            return [_lot(1, VIN, site=1), _lot(3, VIN, site=2)]
        if endpoint is Endpoint.CURRENT_BID_BY_ID:
            return CurrentBidOut(pre_bid=1250)
        return None


def _replace_cache(backend, prefix: str) -> dict:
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
def client(monkeypatch):
    async def fail_redis():
        raise RuntimeError("redis disabled")

    monkeypatch.setattr("services.redis_client.init_redis", fail_redis)
    previous_cache = _replace_cache(InMemoryBackend(), "hidden-vin-test")
    api = FakeApi()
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
    app.dependency_overrides[get_user] = _moderator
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


def _seed(maker) -> None:
    async def insert():
        async with maker() as session:
            session.add(
                SavedLots(
                    lot_id="1",
                    site=1,
                    base_site="copart",
                    vin=VIN,
                    year=2018,
                    make="Honda",
                    model="Accord",
                    is_deleted=False,
                )
            )
            session.add(
                SavedLots(
                    lot_id="3",
                    site=2,
                    base_site="iaai",
                    vin=VIN,
                    year=2018,
                    make="Honda",
                    model="Accord",
                    is_deleted=True,
                )
            )
            await session.commit()

    asyncio.run(insert())


def test_hide_requires_permission(client):
    test_client, _maker = client
    app.dependency_overrides[get_user] = lambda: HeaderUser(
        uuid="plain",
        email="plain@example.com",
        roles=["user"],
        permissions=[],
        token_expire="9999999999",
    )
    response = test_client.post("/admin/v1/hidden-vehicles", json={"vin": VIN})
    assert response.status_code == 403


def test_invalid_vin_is_rejected(client):
    test_client, _maker = client
    response = test_client.post("/admin/v1/hidden-vehicles", json={"vin": "no"})
    assert response.status_code == 400


def test_hide_lists_matches_and_restore(client):
    test_client, maker = client
    _seed(maker)
    created = test_client.post("/admin/v1/hidden-vehicles", json={"vin": f" {VIN.lower()} "})
    assert created.status_code == 200
    body = created.json()
    assert body["vin"] == VIN
    assert body["hidden_by"] == "mod-user"
    assert {lot["lot_id"] for lot in body["lots"]} == {"1", "3"}
    assert "/lot/copart/1/" in " ".join(body["paths"])

    listed = test_client.get("/admin/v1/hidden-vehicles")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["lots"][0]["make"] == "Honda"

    restored = test_client.delete(f"/admin/v1/hidden-vehicles/{VIN}")
    assert restored.status_code == 200
    assert restored.json()["paths"]
    assert test_client.get("/admin/v1/hidden-vehicles").json()["items"] == []
    missing = test_client.delete(f"/admin/v1/hidden-vehicles/{VIN}")
    assert missing.status_code == 404


def test_public_search_and_lookup_hide_every_site(client):
    test_client, maker = client
    _seed(maker)
    assert test_client.post("/admin/v1/hidden-vehicles", json={"vin": VIN}).status_code == 200

    moderator = test_client.get(
        "/public/v1/lot/current",
        params={"site": "1"},
        headers=_viewer_headers(),
    )
    assert moderator.status_code == 200
    moderator_vins = {lot["vin"]: lot for lot in moderator.json()["data"]}
    assert set(moderator_vins) == {VIN, OTHER}
    assert moderator_vins[VIN]["hidden_by_admin"] is True
    assert "hidden_by_admin" not in moderator_vins[OTHER]

    public = test_client.get("/public/v1/lot/current", params={"site": "1"})
    assert public.status_code == 200
    public_lots = public.json()["data"]
    assert [lot["vin"] for lot in public_lots] == [OTHER]
    assert "hidden_by_admin" not in public_lots[0]
    assert "hidden" not in public.text.lower()

    history = test_client.get("/public/v1/lot/history", params={"site": "1"})
    assert [lot["vin"] for lot in history.json()["data"]] == [OTHER]

    anonymous = test_client.get(
        "/public/v1/lot/current/vin-or-lot-id",
        params={"vin_or_lot": VIN},
    )
    assert anonymous.status_code == 404
    assert "hidden" not in anonymous.text.lower()

    visible = test_client.get(
        "/public/v1/lot/current/vin-or-lot-id",
        params={"vin_or_lot": VIN},
        headers=_viewer_headers(),
    )
    assert visible.status_code == 200
    lots = visible.json()
    assert isinstance(lots, list)
    assert {lot["site"] for lot in lots} == {1, 2}
    assert all(lot["hidden_by_admin"] is True for lot in lots)

    bid = test_client.get(
        "/public/v1/lot/current/current-bid",
        params={"lot_id": 1, "site": "1"},
    )
    assert bid.status_code == 404
    moderator_bid = test_client.get(
        "/public/v1/lot/current/current-bid",
        params={"lot_id": 1, "site": "1"},
        headers=_viewer_headers(),
    )
    assert moderator_bid.status_code == 200
    assert moderator_bid.json()["pre_bid"] == 1250


def test_plain_lot_json_omits_the_hidden_flag():
    dumped = BasicLot(lot_id=1, site=1, vin=OTHER).model_dump()
    assert "hidden_by_admin" not in dumped
    marked = BasicLot(lot_id=1, site=1, vin=VIN, hidden_by_admin=True).model_dump()
    assert marked["hidden_by_admin"] is True


def test_grpc_get_lot_hides_the_vin(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def prepare():
        async with engine.begin() as connection:
            await connection.run_sync(SavedLots.__table__.create)
            await connection.run_sync(HiddenVin.__table__.create)
        async with maker() as session:
            session.add(
                SavedLots(
                    lot_id="42",
                    site=1,
                    base_site="copart",
                    vin=VIN,
                    is_deleted=False,
                )
            )
            session.add(HiddenVin(vin=VIN, hidden_at=datetime.now(timezone.utc)))
            await session.commit()

    asyncio.run(prepare())
    monkeypatch.setattr("rpc_server.lot_rpc.settings.REDIS_URL", "")
    monkeypatch.setattr("rpc_server.lot_rpc.AsyncSessionLocal", maker)
    rpc = LotRpc()
    context = grpc_context()
    request = lot_pb2.GetLotRequest(lot_id=42, site="1")

    async def run():
        return await rpc.GetLot(request, context)

    try:
        response = asyncio.run(run())
    finally:
        asyncio.run(engine.dispose())

    assert context.code == grpc.StatusCode.NOT_FOUND
    assert len(response.lot) == 0


class grpc_context:
    def __init__(self):
        self.code = None
        self.details = None

    def set_code(self, code):
        self.code = code

    def set_details(self, details):
        self.details = details
