from pydantic import BaseModel, Field

from auction_api.types.lot import BasicHistoryLot
from schemas.vin_or_lot import VinOrLotIn


class ResaleSaveIn(VinOrLotIn):
    purchased_for_resale: bool
    resale_price: int | None = None
    resale_description: str | None = None


class ResaleLookupOut(BaseModel):
    items: list[BasicHistoryLot]


class ResaleMark(BaseModel):
    lot_id: int
    site: str
    resale_price: int | None = None


class ResaleMarksOut(BaseModel):
    data: list[ResaleMark] = Field(default_factory=list)
