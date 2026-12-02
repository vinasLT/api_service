from AuthTools.Permissions.dependencies import require_permissions
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from auction_api.api import AuctionApiClient
from auction_api.types.lot import BasicHistoryLot
from auction_api.types.search import BasicManyCurrentLots
from config import Permissions
from database.db.session import get_async_db
from dependencies.auction_api_service import get_auction_api_service
from request_schemas.resale import ResaleLookupOut, ResaleSaveIn
from schemas.vin_or_lot import VinOrLotIn
from services.http_cache import clear_cache_namespaces
from services.resale import list_resale_page, lookup_resale, save_resale

admin_resale_router = APIRouter()

_PERMISSION = Permissions.RESALE


@admin_resale_router.get(
    "/lookup",
    response_model=ResaleLookupOut,
    dependencies=[Depends(require_permissions(_PERMISSION))],
    description=f"Look up a vehicle by VIN or lot id, required permissions: {_PERMISSION.value}",
)
async def lookup_vehicle(
    data: VinOrLotIn = Query(...),
    db: AsyncSession = Depends(get_async_db),
    api: AuctionApiClient = Depends(get_auction_api_service),
):
    items = await lookup_resale(db, api, site=data.site, vin_or_lot=data.vin_or_lot)
    return ResaleLookupOut(items=items)


@admin_resale_router.get(
    "",
    response_model=BasicManyCurrentLots,
    dependencies=[Depends(require_permissions(_PERMISSION))],
    description=f"List vehicles purchased for resale, required permissions: {_PERMISSION.value}",
)
async def list_resale_vehicles(
    q: str | None = None,
    site: str | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(30, ge=1, le=100),
    db: AsyncSession = Depends(get_async_db),
):
    return await list_resale_page(db, q=q, site=site, page=page, size=size)


@admin_resale_router.put(
    "",
    response_model=BasicHistoryLot,
    dependencies=[Depends(require_permissions(_PERMISSION))],
    description=(
        "Mark a vehicle purchased for resale and set its USD price. "
        f"The description may be empty. Required permissions: {_PERMISSION.value}"
    ),
)
async def update_resale_vehicle(
    data: ResaleSaveIn,
    db: AsyncSession = Depends(get_async_db),
    api: AuctionApiClient = Depends(get_auction_api_service),
):
    saved = await save_resale(db, api, data)
    await clear_cache_namespaces("lot-lookup", "resale")
    return saved
