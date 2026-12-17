"""Purge cached lot pages when a lot is marked sold. No-op until Cloudflare credentials are set."""

from collections.abc import Iterable
from urllib.parse import quote

import httpx

from config import settings
from core.logger import logger
from jobs.sitemap_generator import lot_public_path

_PURGE_URL = "https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache"
_BATCH = 30


def cloudflare_configured() -> bool:
    return bool(settings.CLOUDFLARE_API_TOKEN and settings.CLOUDFLARE_ZONE_ID and settings.SITE_URL)


def lot_page_urls(row) -> list[str]:
    if not getattr(row, "base_site", None) or not settings.SITE_URL:
        return []
    origin = settings.SITE_URL.rstrip("/")
    path = lot_public_path(row)
    return [f"{origin}/{lang}{path}" for lang in settings.SITEMAP_LANGUAGES]


def vin_page_urls(vin: str) -> list[str]:
    token = quote(str(vin or "").strip().upper(), safe="")
    if not token or not settings.SITE_URL:
        return []
    origin = settings.SITE_URL.rstrip("/")
    return [f"{origin}/{lang}/vin/{token}" for lang in settings.SITEMAP_LANGUAGES]


def hidden_vin_page_urls(vin: str, rows: Iterable) -> list[str]:
    """Lot pages for the stored rows, plus the VIN hub in each sitemap language."""
    urls: list[str] = []
    seen: set[str] = set()
    for url in (
        *(url for row in rows for url in lot_page_urls(row)),
        *vin_page_urls(vin),
    ):
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


async def purge_urls(urls: Iterable[str]) -> None:
    if not cloudflare_configured():
        return

    pending = list(urls)
    if not pending:
        return

    endpoint = _PURGE_URL.format(zone_id=settings.CLOUDFLARE_ZONE_ID)
    headers = {
        "Authorization": f"Bearer {settings.CLOUDFLARE_API_TOKEN}",
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            for start in range(0, len(pending), _BATCH):
                batch = pending[start : start + _BATCH]
                response = await client.post(endpoint, headers=headers, json={"files": batch})
                if response.status_code >= 300:
                    logger.warning(
                        "Cloudflare purge failed",
                        extra={
                            "data": {
                                "status_code": response.status_code,
                                "urls": len(batch),
                            }
                        },
                    )
                    return
        logger.info("Purged {} lot page URLs from Cloudflare", len(pending))
    except httpx.HTTPError as exc:
        logger.warning(f"Cloudflare purge request failed: {exc}")


async def purge_lot_urls(rows: Iterable) -> None:
    await purge_urls(url for row in rows for url in lot_page_urls(row))
