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
@cache(expire=60, key_builder=query_key_builder)
async def list_public_resale(
    q: str | None = None,
    site: str | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(30, ge=1, le=100),
    marks: bool = False,
    db: AsyncSession = Depends(get_async_db),
):
    if marks:
        return await list_resale_marks(db)
    return await list_resale_page(db, q=q, site=site, page=page, size=size)


@resale_lots_router.get(
    "/lot",
    response_model=BasicHistoryLot,
    description="One vehicle Vinas purchased for direct sale",
)
@cache(expire=60, key_builder=query_key_builder)
async def get_public_resale(
    vin_or_lot: str,
    site: str | None = None,
    db: AsyncSession = Depends(get_async_db),
):
    return await get_public_resale_lot(db, site=site, vin_or_lot=vin_or_lot)
