from datetime import datetime, UTC

from fastapi import APIRouter, Query, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from AuthTools.models.user import HeaderUser

from auction_api.api import AuctionApiClient
from auction_api.types.lot import BasicLot, BasicHistoryLot
from auction_api.types.search import BasicManyCurrentLots, CurrentSearchParams
from auction_api.utils import get_lot_vin_or_lot_id
from core.logger import logger
from database.db.session import get_async_db
from dependencies.auction_api_service import get_auction_api_service
from dependencies.hidden_viewer import is_hidden_moderator, optional_viewer
from request_schemas.lot import LotByIDIn, CurrentBidOut
from schemas.vin_or_lot import VinOrLotIn
from services.hidden_vins import apply_visibility, assert_lot_visible
from services.http_cache import cache_public
from services.saved_lots_read import find_saved_vin_or_lot, saved_lot_to_model
from services.transform_slugs import transform_slugs

cars_router = APIRouter()

@cars_router.get("/vin-or-lot-id", response_model=list[BasicLot] | list[BasicHistoryLot] | BasicLot | BasicHistoryLot,
                 description='Get lot by vin or lot id')
@cache_public(expire=60 * 15, namespace="lot-lookup")
async def get_by_lot_id_or_vin(
    data: VinOrLotIn = Query(...),
    db: AsyncSession = Depends(get_async_db),
    api: AuctionApiClient = Depends(get_auction_api_service),
    viewer: HeaderUser | None = Depends(optional_viewer),
):
    logger.debug('New request to get lot by vin or lot', extra={'data': data.model_dump(mode='json')})
    moderator = is_hidden_moderator(viewer)

    try:
        found = await get_lot_vin_or_lot_id(api, data.site, data.vin_or_lot)
    except Exception as error:
        provider_error = error
        rows = await find_saved_vin_or_lot(db, data.site, data.vin_or_lot)
        if not rows:
            raise provider_error
        lots = [saved_lot_to_model(row) for row in rows]
        found = lots[0] if len(lots) == 1 else lots
    return await apply_visibility(db, found, moderator=moderator)

@cars_router.get("/current-bid", response_model=CurrentBidOut, description='Get current bid for lot by its lot_id')
@cache_public(expire=60 * 5, namespace="current-bid")
async def get_current_bid(
    data: LotByIDIn = Query(),
    db: AsyncSession = Depends(get_async_db),
    api: AuctionApiClient = Depends(get_auction_api_service),
    viewer: HeaderUser | None = Depends(optional_viewer),
):
    logger.debug('New request to get current bid by lot id', extra={'data': data.model_dump(mode='json')})
    await assert_lot_visible(
        db, api, data.lot_id, data.site, moderator=is_hidden_moderator(viewer)
    )
    return await api.request_with_schema(api.GET_CURRENT_BID_FOR_LOT, data)


@cars_router.get("", response_model=BasicManyCurrentLots)
@cache_public(expire=60 * 60, namespace="lot-current")
async def get_current_lots(
    api: AuctionApiClient = Depends(get_auction_api_service),
    db: AsyncSession = Depends(get_async_db),
    search_params: CurrentSearchParams = Query(...),
    viewer: HeaderUser | None = Depends(optional_viewer),
):
    if not search_params.auction_date_from:
        search_params.auction_date_from = datetime.now(UTC)
    data = await transform_slugs(search_params, db)
    logger.debug('New request to get many current lots', extra={'data': data.model_dump(mode='json')})
    found = await api.request_with_schema(api.GET_CURRENT_LOTS, data)
    return await apply_visibility(db, found, moderator=is_hidden_moderator(viewer))

