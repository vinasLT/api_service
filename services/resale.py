"""Vinas direct-sale inventory stored on saved_lots."""

import math
from datetime import datetime, timezone

from rfc9457 import BadRequestProblem, NotFoundProblem
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auction_api.api import AuctionApiClient
from auction_api.types.lot import BasicHistoryLot
from auction_api.types.search import BasicManyCurrentLots
from auction_api.utils import AuctionApiUtils
from database.models.saved_lots import SavedLots
from request_schemas.lot import LotByIDIn, LotByVINIn
from request_schemas.resale import ResaleMark, ResaleMarksOut, ResaleSaveIn
from services.saved_lots_read import (
    _assign_body,
    _coerce_lots,
    find_saved_vin_or_lot,
    saved_lot_to_model,
    site_match,
    site_number,
)


def clean_description(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def require_resale_price(purchased_for_resale: bool, resale_price: int | None) -> None:
    if purchased_for_resale and (resale_price is None or resale_price <= 0):
        raise BadRequestProblem(detail="A positive selling price in USD is required")


def _resale_filters(q: str | None, site: object) -> list:
    filters = [SavedLots.purchased_for_resale.is_(True)]
    token = (q or "").replace(" ", "").upper()
    if token:
        filters.append(
            or_(
                SavedLots.lot_id.icontains(token),
                SavedLots.vin.icontains(token),
            )
        )
    match = site_match(site)
    if match is not None:
        filters.append(match)
    return filters


async def list_resale_page(
    db: AsyncSession,
    *,
    q: str | None,
    site: object,
    page: int,
    size: int,
) -> BasicManyCurrentLots:
    filters = _resale_filters(q, site)
    count = int(
        await db.scalar(select(func.count()).select_from(SavedLots).where(*filters))
        or 0
    )
    result = await db.execute(
        select(SavedLots)
        .where(*filters)
        .order_by(SavedLots.updated_at.desc().nulls_last(), SavedLots.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    rows = list(result.scalars().all())
    return BasicManyCurrentLots(
        size=size,
        page=page,
        pages=math.ceil(count / size) if count else 0,
        count=count,
        data=[saved_lot_to_model(row) for row in rows],
    )


def _mark_site(row: SavedLots) -> str:
    name = (row.base_site or "").strip().lower()
    if name in {"copart", "iaai"}:
        return name
    try:
        converted = AuctionApiUtils.num_to_auction_name(int(row.site))
    except Exception:
        return name
    return converted if converted in {"copart", "iaai"} else name or converted


async def list_resale_marks(db: AsyncSession) -> ResaleMarksOut:
    result = await db.execute(
        select(SavedLots)
        .where(SavedLots.purchased_for_resale.is_(True))
        .order_by(SavedLots.id.asc())
    )
    marks = []
    for row in result.scalars().all():
        if not str(row.lot_id).isdigit():
            continue
        marks.append(
            ResaleMark(
                lot_id=int(row.lot_id),
                site=_mark_site(row),
                resale_price=row.resale_price,
            )
        )
    return ResaleMarksOut(data=marks)


async def lookup_resale(
    db: AsyncSession,
    api: AuctionApiClient,
    *,
    site: object,
    vin_or_lot: str,
) -> list[BasicHistoryLot]:
    token = vin_or_lot.replace(" ", "").upper()
    rows = await find_saved_vin_or_lot(db, site, token)
    if rows:
        return [saved_lot_to_model(row) for row in rows]
    lots, _archived = await load_provider_vehicle(api, site, token)
    return lots


async def get_public_resale_lot(
    db: AsyncSession, *, site: object, vin_or_lot: str
) -> BasicHistoryLot:
    token = vin_or_lot.replace(" ", "").upper()
    rows = await find_saved_vin_or_lot(db, site, token)
    flagged = [row for row in rows if row.purchased_for_resale]
    if not flagged:
        raise NotFoundProblem(detail="Vehicle is not for resale")
    return saved_lot_to_model(flagged[0])


def _choose_lots(result, site: object) -> list[BasicHistoryLot]:
    items = result if isinstance(result, list) else [result]
    lots = _coerce_lots(items)
    if not lots:
        raise NotFoundProblem(detail="Vehicle not found")
    site_num = site_number(site)
    if site_num is None:
        return lots
    matched = [lot for lot in lots if lot.site == site_num]
    return matched or lots


async def load_provider_vehicle(
    api: AuctionApiClient, site: object, vin_or_lot: str
) -> tuple[list[BasicHistoryLot], bool]:
    """Current catalog first, then sale history. History rows are archived."""
    token = vin_or_lot.replace(" ", "").upper()
    if len(token) > 64:
        raise BadRequestProblem(detail="Identifier is too long")
    try:
        if token.isdigit():
            result = await api.request_with_schema(
                AuctionApiClient.GET_LOT_BY_ID_FOR_WEB,
                LotByIDIn(site=site, lot_id=int(token)),
            )
        else:
            try:
                result = await api.request_with_schema(
                    AuctionApiClient.GET_LOT_BY_VIN_FOR_CURRENT,
                    LotByVINIn(vin=token, site=None),
                )
            except NotFoundProblem:
                result = await api.request_with_schema(
                    AuctionApiClient.GET_LOT_BY_VIN_FOR_ALL_TIME,
                    LotByVINIn(vin=token, site=site),
                )
        return _choose_lots(result, site), False
    except NotFoundProblem:
        if token.isdigit():
            result = await api.request_with_schema(
                AuctionApiClient.GET_LOT_HISTORY_BY_ID,
                LotByIDIn(site=site, lot_id=int(token)),
            )
        else:
            result = await api.request_with_schema(
                AuctionApiClient.GET_LOT_HISTORY_BY_VIN,
                LotByVINIn(vin=token, site=site),
            )
        return _choose_lots(result, site), True


def _new_row(lot: BasicHistoryLot, *, archived: bool) -> SavedLots:
    if lot.lot_id is None or lot.site is None:
        raise NotFoundProblem(detail="Vehicle not found")
    now = datetime.now(timezone.utc)
    row = SavedLots(
        lot_id=str(lot.lot_id),
        site=int(lot.site),
        is_deleted=archived,
        deleted_at=now if archived else None,
    )
    _assign_body(row, lot)
    row.is_deleted = archived
    row.deleted_at = now if archived else None
    return row


def _apply_resale(row: SavedLots, data: ResaleSaveIn) -> None:
    description = clean_description(data.resale_description)
    require_resale_price(data.purchased_for_resale, data.resale_price)
    if data.purchased_for_resale:
        row.resale_price = data.resale_price
        row.resale_description = description
    row.purchased_for_resale = data.purchased_for_resale


async def save_resale(
    db: AsyncSession, api: AuctionApiClient, data: ResaleSaveIn
) -> BasicHistoryLot:
    require_resale_price(data.purchased_for_resale, data.resale_price)
    token = data.vin_or_lot.replace(" ", "").upper()
    rows = await find_saved_vin_or_lot(db, data.site, token)
    if rows:
        row = rows[0]
        _apply_resale(row, data)
    else:
        lots, archived = await load_provider_vehicle(api, data.site, token)
        row = _new_row(lots[0], archived=archived)
        _apply_resale(row, data)
        db.add(row)
    await db.commit()
    await db.refresh(row)
    return saved_lot_to_model(row)
