"""VIN hide list. Public lot responses drop these vehicles; moderators still see them."""

import re
from collections.abc import Iterable
from datetime import datetime, UTC

from rfc9457 import BadRequestProblem, NotFoundProblem
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models.hidden_vins import HiddenVin
from database.models.saved_lots import SavedLots
from core.logger import logger
from jobs.sitemap_generator import lot_public_path
from request_schemas.hidden_vehicles import HiddenLotOut, HiddenVehicleOut
from services.cloudflare_cache import hidden_vin_page_urls, purge_urls
from services.http_cache import clear_cache_namespaces
from services.redis_client import get_redis
from services.saved_lots_read import find_saved_lot, find_saved_lots_by_vin

_VIN = re.compile(r"^[A-Z0-9]{5,20}$")

# FastAPI namespaces that can hold a public lot body. ":" is the default
# namespace (current search and current bid before they had their own names,
# plus any key written as prefix::digest).
PUBLIC_LOT_CACHE_NAMESPACES = (
    "lot-lookup",
    "history-vin",
    "resale",
    "lot-current",
    "current-bid",
    ":",
)


def normalize_vin(value: str) -> str:
    vin = re.sub(r"\s+", "", str(value or "")).upper()
    if not _VIN.fullmatch(vin):
        raise BadRequestProblem(detail="VIN is invalid")
    return vin


def canonical_vin(value) -> str | None:
    if value is None:
        return None
    vin = re.sub(r"\s+", "", str(value)).upper()
    if not vin or not _VIN.fullmatch(vin):
        return None
    return vin


def _vin_of(lot) -> str | None:
    if lot is None:
        return None
    if isinstance(lot, dict):
        return lot.get("vin")
    return getattr(lot, "vin", None)


def _mark_hidden(lot) -> None:
    if isinstance(lot, dict):
        lot["hidden_by_admin"] = True
        return
    if "hidden_by_admin" in getattr(type(lot), "model_fields", {}):
        lot.hidden_by_admin = True


async def hidden_vin_set(db: AsyncSession, vins: Iterable) -> set[str]:
    wanted = {token for token in (canonical_vin(vin) for vin in vins) if token}
    if not wanted:
        return set()
    result = await db.execute(select(HiddenVin.vin).where(HiddenVin.vin.in_(wanted)))
    return set(result.scalars().all())


async def _keep(db: AsyncSession, lots: list, *, moderator: bool) -> list:
    hidden = await hidden_vin_set(db, [_vin_of(lot) for lot in lots])
    kept = []
    for lot in lots:
        token = canonical_vin(_vin_of(lot))
        if token and token in hidden:
            if not moderator:
                continue
            _mark_hidden(lot)
        kept.append(lot)
    return kept


def _is_page(payload) -> bool:
    if isinstance(payload, dict):
        return isinstance(payload.get("data"), list)
    return isinstance(getattr(payload, "data", None), list)


async def apply_visibility(db: AsyncSession, payload, *, moderator: bool, collapse: bool = True):
    """Drop hidden VINs for the public. A direct lookup with nothing left is not-found.

    List pages keep their shape when every row on the page was hidden. The
    provider total is left as the provider sent it.
    """
    if payload is None:
        raise NotFoundProblem(detail="Lot not found")
    if _is_page(payload):
        items = payload["data"] if isinstance(payload, dict) else list(payload.data)
        kept = await _keep(db, items, moderator=moderator)
        if isinstance(payload, dict):
            payload["data"] = kept
        else:
            payload.data = kept
        return payload

    items = payload if isinstance(payload, list) else [payload]
    kept = await _keep(db, items, moderator=moderator)
    if not kept:
        raise NotFoundProblem(detail="Lot not found")
    if isinstance(payload, list):
        if collapse and len(kept) == 1:
            return kept[0]
        return kept
    return kept[0]


async def reject_hidden_vin(db: AsyncSession, vin, *, moderator: bool) -> None:
    if moderator:
        return
    token = canonical_vin(vin)
    if token and token in await hidden_vin_set(db, [token]):
        raise NotFoundProblem(detail="Lot not found")


async def assert_lot_visible(db: AsyncSession, api, lot_id, site, *, moderator: bool) -> None:
    """Hide a current-bid response when the lot's VIN is on the hide list.

    The bid payload has no VIN. A stored row supplies it; otherwise the lot
    lookup does. A lot we cannot identify stays available.
    """
    if moderator:
        return
    row = await find_saved_lot(db, lot_id, site)
    vin = getattr(row, "vin", None) if row is not None else None
    if canonical_vin(vin) is None and api is not None:
        try:
            from auction_api.utils import get_lot_vin_or_lot_id

            found = await get_lot_vin_or_lot_id(api, site, str(lot_id))
        except Exception:
            found = None
        if isinstance(found, list):
            vin = _vin_of(found[0]) if found else None
        else:
            vin = _vin_of(found)
    await reject_hidden_vin(db, vin, moderator=False)


def _lot_out(row: SavedLots) -> HiddenLotOut:
    path = None
    if row.base_site and row.lot_id:
        path = lot_public_path(row)
    return HiddenLotOut(
        lot_id=str(row.lot_id),
        site=row.site,
        base_site=row.base_site,
        year=row.year,
        make=row.make,
        model=row.model,
        vin=row.vin,
        path=path,
    )


def _paths(lots: list[HiddenLotOut]) -> list[str]:
    seen: list[str] = []
    for lot in lots:
        if lot.path and lot.path not in seen:
            seen.append(lot.path)
    return seen


async def _lots_for_vins(db: AsyncSession, vins: list[str]) -> dict[str, list[HiddenLotOut]]:
    if not vins:
        return {}
    result = await db.execute(
        select(SavedLots)
        .where(func.upper(SavedLots.vin).in_(vins))
        .order_by(SavedLots.site, SavedLots.lot_id)
    )
    grouped: dict[str, list[HiddenLotOut]] = {}
    for row in result.scalars().all():
        token = canonical_vin(row.vin)
        if token is None:
            continue
        grouped.setdefault(token, []).append(_lot_out(row))
    return grouped


def _vehicle(row: HiddenVin, lots: list[HiddenLotOut]) -> HiddenVehicleOut:
    return HiddenVehicleOut(
        vin=row.vin,
        hidden_at=row.hidden_at,
        hidden_by=row.hidden_by,
        lots=lots,
        paths=_paths(lots),
    )


async def hide_vin(db: AsyncSession, vin: str, hidden_by: str | None) -> HiddenVehicleOut:
    normalized = normalize_vin(vin)
    now = datetime.now(UTC)
    row = await db.get(HiddenVin, normalized)
    if row is None:
        row = HiddenVin(vin=normalized, hidden_at=now, hidden_by=hidden_by)
        db.add(row)
    else:
        row.hidden_at = now
        row.hidden_by = hidden_by
    await db.commit()
    await db.refresh(row)
    lots = (await _lots_for_vins(db, [normalized])).get(normalized, [])
    return _vehicle(row, lots)


async def restore_vin(db: AsyncSession, vin: str) -> HiddenVehicleOut:
    normalized = normalize_vin(vin)
    row = await db.get(HiddenVin, normalized)
    if row is None:
        raise NotFoundProblem(detail="Vehicle is not hidden")
    lots = (await _lots_for_vins(db, [normalized])).get(normalized, [])
    vehicle = _vehicle(row, lots)
    await db.delete(row)
    await db.commit()
    return vehicle


async def list_hidden(db: AsyncSession) -> list[HiddenVehicleOut]:
    result = await db.execute(select(HiddenVin).order_by(HiddenVin.hidden_at.desc(), HiddenVin.vin))
    rows = list(result.scalars().all())
    grouped = await _lots_for_vins(db, [row.vin for row in rows])
    return [_vehicle(row, grouped.get(row.vin, [])) for row in rows]


async def saved_rows_for_vin(db: AsyncSession, vin: str) -> list[SavedLots]:
    return await find_saved_lots_by_vin(db, normalize_vin(vin))


async def forget_bid_cache(rows: Iterable[SavedLots]) -> None:
    """Drop gRPC current-bid entries for lots we know belong to this VIN.

    List caches are filtered again on read. Bid entries have no VIN, so a
    stale bid would still be served unless the key is removed.
    """
    client = get_redis()
    if client is None:
        return
    keys: set[str] = set()
    for row in rows:
        lot_id = str(row.lot_id).strip()
        if not lot_id:
            continue
        keys.add(f"bid:current:{lot_id}")
        sites = {
            str(row.site),
            (row.base_site or "").strip().lower(),
            "copart",
            "iaai",
            "1",
            "2",
        }
        for site in sites:
            if site:
                keys.add(f"bid:current:{lot_id}:{site}")
    if not keys:
        return
    try:
        await client.delete(*keys)
    except Exception as exc:
        logger.warning(f"Could not drop cached bids for a hidden VIN: {exc}")


async def release_cached_views(db: AsyncSession, vin: str) -> None:
    """Forget public responses and page HTML for every stored lot of this VIN."""
    rows = await find_saved_lots_by_vin(db, vin)
    await clear_cache_namespaces(*PUBLIC_LOT_CACHE_NAMESPACES)
    await purge_urls(hidden_vin_page_urls(vin, rows))
    await forget_bid_cache(rows)
