from AuthTools.Permissions.dependencies import require_permissions
from AuthTools.models.user import HeaderUser
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from config import Permissions
from database.db.session import get_async_db
from request_schemas.hidden_vehicles import HiddenVehicleListOut, HiddenVehicleOut, HideVinIn
from services.hidden_vins import hide_vin, list_hidden, release_cached_views, restore_vin

admin_hidden_vehicles_router = APIRouter()

_PERMISSION = Permissions.HIDDEN_VEHICLES


@admin_hidden_vehicles_router.get(
    "",
    response_model=HiddenVehicleListOut,
    dependencies=[Depends(require_permissions(_PERMISSION))],
    description=f"List vehicles hidden by VIN, required permissions: {_PERMISSION.value}",
)
async def list_hidden_vehicles(db: AsyncSession = Depends(get_async_db)):
    return HiddenVehicleListOut(items=await list_hidden(db))


@admin_hidden_vehicles_router.post(
    "",
    response_model=HiddenVehicleOut,
    description=(
        "Hide every current and history lot with this VIN on Copart and IAAI. "
        f"Required permissions: {_PERMISSION.value}"
    ),
)
async def hide_vehicle(
    data: HideVinIn,
    db: AsyncSession = Depends(get_async_db),
    user: HeaderUser = Depends(require_permissions(_PERMISSION)),
):
    saved = await hide_vin(db, data.vin, user.uuid)
    await release_cached_views(db, saved.vin)
    return saved


@admin_hidden_vehicles_router.delete(
    "/{vin}",
    response_model=HiddenVehicleOut,
    dependencies=[Depends(require_permissions(_PERMISSION))],
    description=(
        "Show a previously hidden VIN to the public again. "
        f"Required permissions: {_PERMISSION.value}"
    ),
)
async def restore_vehicle(
    vin: str,
    db: AsyncSession = Depends(get_async_db),
):
    restored = await restore_vin(db, vin)
    await release_cached_views(db, restored.vin)
    return restored
