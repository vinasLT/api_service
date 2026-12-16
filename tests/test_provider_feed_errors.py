import asyncio

import httpx
import pytest
from rfc9457 import NotFoundProblem

import jobs.lots_full_load as full_load
from auction_api.api import AuctionApiClient
from request_schemas.db_save_schemas import DBCurrentDeleteIn
from request_schemas.lot import LotByVINIn

_SUBSCRIPTION = "You must have an active subscription or available credits."


def _api(handler) -> AuctionApiClient:
    api = AuctionApiClient()
    api._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return api


def test_deleted_feed_403_reports_provider_status():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/db/cars/deleted")
        return httpx.Response(
            403,
            json={
                "message": _SUBSCRIPTION,
                "error": "Forbidden",
                "statusCode": 403,
            },
        )

    api = _api(handler)

    async def run():
        try:
            request = DBCurrentDeleteIn(date_from="2026-12-13", date_to="2026-12-17")
            with pytest.raises(RuntimeError, match="status 403") as caught:
                await api.request_with_schema(api.GET_DB_DELETED_LOTS, request)
            message = str(caught.value)
            assert "db/cars/deleted" in message
            assert _SUBSCRIPTION in message
            assert "\n" not in message
        finally:
            await api._http_client.aclose()

    asyncio.run(run())


def test_lot_lookup_404_stays_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "/db/" not in request.url.path
        return httpx.Response(404, json={"message": "Lot not found"})

    api = _api(handler)

    async def run():
        try:
            with pytest.raises(NotFoundProblem):
                await api.request_with_schema(
                    api.GET_LOT_BY_VIN_FOR_CURRENT,
                    LotByVINIn(site=1, vin="1HGCM82633A004352"),
                )
        finally:
            await api._http_client.aclose()

    asyncio.run(run())


def test_all_lot_retry_keeps_provider_status(monkeypatch):
    async def no_sleep(_delay):
        return None

    async def forbidden(_client, _api, _page):
        raise RuntimeError(
            "All-lot page 1 failed with status 403:\n"
            f'{{"message":"{_SUBSCRIPTION}"}}'
        )

    monkeypatch.setattr(full_load.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(full_load, "_request_all_lot_page", forbidden)

    with pytest.raises(RuntimeError, match="failed after 3 attempts") as caught:
        asyncio.run(full_load._fetch_all_lot_page(None, None, 1))

    message = str(caught.value)
    assert "status 403" in message
    assert _SUBSCRIPTION in message
    assert "\n" not in message
