"""Vinas direct-sale inventory stored on saved_lots."""

import math
from datetime import date, datetime, time, timezone

from rfc9457 import BadRequestProblem, NotFoundProblem
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auction_api.api import AuctionApiClient
from auction_api.types.lot import BasicHistoryLot
from auction_api.types.search import BasicManyCurrentLots
from auction_api.utils import AuctionApiUtils
from database.models.saved_lots import SavedLots
from database.models.status import Status
from database.models.transmission import Transmission
from request_schemas.lot import LotByIDIn, LotByVINIn
from request_schemas.resale import ResaleMark, ResaleMarksOut, ResaleSaveIn
from services.hidden_vins import canonical_vin, hidden_vin_set
from services.saved_lots_read import (
    NO_FEED_UPDATE,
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


def _text_equals(column, value: str | None):
    text = (value or "").strip()
    if not text:
        return None
    return func.lower(column) == text.lower()


def _slug_equals(column, model, slug: str | None, *, empty_slug: str):
    text = (slug or "").strip()
    if not text:
        return None
    name = select(model.name).where(model.slug == text).limit(1).scalar_subquery()
    named = func.lower(column) == func.lower(name)
    if text != empty_slug:
        return named
    return or_(column.is_(None), func.trim(column) == "", named)


def _resale_filters(
    q: str | None,
    site: object,
    *,
    make: str | None = None,
    vehicle_type: str | None = None,
    transmission: str | None = None,
    status: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    odometer_min: int | None = None,
    odometer_max: int | None = None,
    cylinders: list[int] | None = None,
    auction_date_from: date | None = None,
    auction_date_to: date | None = None,
) -> list:
    filters = [SavedLots.purchased_for_resale.is_(True)]
    token = (q or "").replace(" ", "").upper()
    if token:
        filters.append(
            or_(
                SavedLots.lot_id.icontains(token),
                SavedLots.vin.icontains(token),
            )
        )
    for clause in (
        site_match(site),
        _text_equals(SavedLots.make, make),
        _text_equals(SavedLots.vehicle_type, vehicle_type),
        _slug_equals(SavedLots.transmission, Transmission, transmission, empty_slug="undefined"),
        _slug_equals(SavedLots.status, Status, status, empty_slug="unknown"),
    ):
        if clause is not None:
            filters.append(clause)
    if year_from is not None:
        filters.append(SavedLots.year >= year_from)
    if year_to is not None:
        filters.append(SavedLots.year <= year_to)
    if odometer_min is not None:
        filters.append(SavedLots.odometer >= odometer_min)
    if odometer_max is not None:
        filters.append(SavedLots.odometer <= odometer_max)
    if cylinders:
        filters.append(SavedLots.cylinders.in_(cylinders))
    if auction_date_from is not None:
        start = datetime.combine(auction_date_from, time.min, tzinfo=timezone.utc)
        filters.append(SavedLots.auction_date >= start)
    if auction_date_to is not None:
        end = datetime.combine(auction_date_to, time.max, tzinfo=timezone.utc)
        filters.append(SavedLots.auction_date <= end)
    return filters


async def list_resale_page(
    db: AsyncSession,
    *,
    q: str | None,
    site: object,
    page: int,
    size: int,
    make: str | None = None,
    vehicle_type: str | None = None,
    transmission: str | None = None,
    status: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    odometer_min: int | None = None,
    odometer_max: int | None = None,
    cylinders: list[int] | None = None,
    auction_date_from: date | None = None,
    auction_date_to: date | None = None,
) -> BasicManyCurrentLots:
    filters = _resale_filters(
        q,
        site,
        make=make,
        vehicle_type=vehicle_type,
        transmission=transmission,
        status=status,
        year_from=year_from,
        year_to=year_to,
        odometer_min=odometer_min,
        odometer_max=odometer_max,
        cylinders=cylinders,
        auction_date_from=auction_date_from,
        auction_date_to=auction_date_to,
    )
    count = int(
        await db.scalar(select(func.count()).select_from(SavedLots).where(*filters))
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
        pages=math.ceil(count / size),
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


async def list_resale_marks(db: AsyncSession, *, moderator: bool = False) -> ResaleMarksOut:
    result = await db.execute(
        select(SavedLots)
        .where(SavedLots.purchased_for_resale.is_(True))
        .order_by(SavedLots.id.asc())
    )
    rows = list(result.scalars().all())
    hidden = set() if moderator else await hidden_vin_set(db, [row.vin for row in rows])
    marks = []
    for row in rows:
        if not str(row.lot_id).isdigit():
            continue
        if not moderator and canonical_vin(row.vin) in hidden:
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
    rows = await find_saved_vin_or_lot(db, site, vin_or_lot)
    if rows:
        return [saved_lot_to_model(row) for row in rows]
    lots, _archived = await load_provider_vehicle(api, site, vin_or_lot)
    return lots


async def get_public_resale_lot(
    db: AsyncSession, *, site: object, vin_or_lot: str
) -> BasicHistoryLot:
    rows = await find_saved_vin_or_lot(db, site, vin_or_lot)
    flagged = [row for row in rows if row.purchased_for_resale]
    if not flagged:
        raise NotFoundProblem(detail="Vehicle is not for resale")
    return saved_lot_to_model(flagged[0])


def _choose_lots(result, site: object) -> list[BasicHistoryLot]:
    lots = _coerce_lots(result)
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
    now = datetime.now(timezone.utc)
    row = SavedLots(
        lot_id=str(lot.lot_id),
        site=int(lot.site),
        is_deleted=archived,
        deleted_at=now if archived else None,
        updated_at=NO_FEED_UPDATE,
    )
    _assign_body(row, lot)
    return row


def _apply_resale(row: SavedLots, data: ResaleSaveIn) -> None:
    description = clean_description(data.resale_description)
    if data.purchased_for_resale:
        row.resale_price = data.resale_price
        row.resale_description = description
    row.purchased_for_resale = data.purchased_for_resale


async def save_resale(
    db: AsyncSession, api: AuctionApiClient, data: ResaleSaveIn
) -> BasicHistoryLot:
    require_resale_price(data.purchased_for_resale, data.resale_price)
    rows = await find_saved_vin_or_lot(db, data.site, data.vin_or_lot)
    if rows:
        row = rows[0]
        _apply_resale(row, data)
    else:
        lots, archived = await load_provider_vehicle(api, data.site, data.vin_or_lot)
        row = _new_row(lots[0], archived=archived)
        _apply_resale(row, data)
        db.add(row)
    await db.commit()
    await db.refresh(row)
    return saved_lot_to_model(row)
