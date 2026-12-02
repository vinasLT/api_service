from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi_cache.decorator import cache
from sqlalchemy.ext.asyncio import AsyncSession

from auction_api.types.lot import BasicHistoryLot
from auction_api.types.search import BasicManyCurrentLots
from database.db.session import get_async_db
from request_schemas.resale import ResaleMarksOut
from services.http_cache import query_key_builder
from services.resale import get_public_resale_lot, list_resale_marks, list_resale_page

resale_lots_router = APIRouter()


@resale_lots_router.get(
    "",
    response_model=BasicManyCurrentLots | ResaleMarksOut,
    description="Vehicles Vinas purchased for direct sale",
)
@cache(expire=60, namespace="resale", key_builder=query_key_builder)
async def list_public_resale(
    q: str | None = None,
    site: str | None = None,
    make: str | None = None,
    vehicle_type: str | None = None,
    transmission: str | None = None,
    status: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    odometer_min: int | None = Query(None, ge=0),
    odometer_max: int | None = Query(None, ge=0),
    cylinders: list[int] | None = Query(None),
    auction_date_from: date | None = None,
    auction_date_to: date | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(30, ge=1, le=100),
    marks: bool = False,
    db: AsyncSession = Depends(get_async_db),
):
    if marks:
        return await list_resale_marks(db)
    return await list_resale_page(
        db,
        q=q,
        site=site,
        page=page,
        size=size,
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


@resale_lots_router.get(
    "/lot",
    response_model=BasicHistoryLot,
    description="One vehicle Vinas purchased for direct sale",
)
@cache(expire=60, namespace="resale", key_builder=query_key_builder)
async def get_public_resale(
    vin_or_lot: str,
    site: str | None = None,
    db: AsyncSession = Depends(get_async_db),
):
    return await get_public_resale_lot(db, site=site, vin_or_lot=vin_or_lot)
