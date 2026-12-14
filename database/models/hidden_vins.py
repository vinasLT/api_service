from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from database.models.base import Base


class HiddenVin(Base):
    """Vehicles an admin has hidden from the public catalog.

    Keyed by VIN so every Copart and IAAI lot, current or history, drops out
    together. The feed's ``saved_lots.is_deleted`` flag is a different thing
    and must not be reused here.
    """

    __tablename__ = "hidden_vins"

    vin: Mapped[str] = mapped_column(String(20), primary_key=True)
    hidden_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    hidden_by: Mapped[Optional[str]] = mapped_column(String(64))
