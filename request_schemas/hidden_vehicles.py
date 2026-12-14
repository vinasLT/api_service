from datetime import datetime

from pydantic import BaseModel, Field


class HideVinIn(BaseModel):
    vin: str = Field(..., description="VIN to hide on every site")


class HiddenLotOut(BaseModel):
    lot_id: str
    site: int
    base_site: str | None = None
    year: int | None = None
    make: str | None = None
    model: str | None = None
    vin: str | None = None
    path: str | None = None


class HiddenVehicleOut(BaseModel):
    vin: str
    hidden_at: datetime
    hidden_by: str | None = None
    lots: list[HiddenLotOut] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)


class HiddenVehicleListOut(BaseModel):
    items: list[HiddenVehicleOut]
