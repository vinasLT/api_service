import asyncio

import pytest

import jobs.lots_sync as lots_sync
from auction_api.api import AuctionApiClient


class _Feed:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def request_with_schema(self, schema, data):
        self.calls.append((schema, data))
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_feed_retries_502_then_returns(monkeypatch):
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(lots_sync.asyncio, "sleep", record_sleep)
    gateway = RuntimeError(
        "Provider db/cars/update failed with status 502: "
        "<html> <head><title>502 Bad Gateway</title></head> </html>"
    )
    feed = _Feed([gateway, {"page": 95}])

    result = asyncio.run(
        lots_sync._request_feed(
            feed, AuctionApiClient.GET_DB_UPDATED_LOTS, {"page": 95}, "Updated-lot page 95"
        )
    )

    assert result == {"page": 95}
    assert len(feed.calls) == 2
    assert sleeps == [lots_sync.FETCH_RETRY_DELAY_SECONDS]


def test_feed_failure_keeps_provider_status_after_retries(monkeypatch):
    async def no_sleep(_delay):
        return None

    monkeypatch.setattr(lots_sync.asyncio, "sleep", no_sleep)
    gateway = RuntimeError(
        "Provider db/cars/update failed with status 502:\n"
        "<html>\n<head><title>502 Bad Gateway</title></head>\n</html>"
    )
    feed = _Feed([gateway, gateway, gateway])

    with pytest.raises(RuntimeError, match="failed after 3 attempts") as caught:
        asyncio.run(
            lots_sync._request_feed(
                feed,
                AuctionApiClient.GET_DB_UPDATED_LOTS,
                {"page": 95},
                "Updated-lot page 95",
            )
        )

    message = str(caught.value)
    assert message.startswith("Updated-lot page 95 failed after 3 attempts:")
    assert "status 502" in message
    assert "\n" not in message
    assert len(feed.calls) == 3
