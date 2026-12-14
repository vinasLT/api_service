"""Optional viewer for public lot routes.

``get_user`` requires every ``X-User-*`` header, so a public request with no
gateway user would fail before the handler. Missing headers mean anonymous.
A present user is a moderator only when they hold the hide permission.
"""

from fastapi import Header
from AuthTools.models.user import HeaderUser

from config import Permissions


def optional_viewer(
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
    x_user_email: str | None = Header(default=None, alias="X-User-Email"),
    x_user_role: str | None = Header(default=None, alias="X-User-Role"),
    x_permissions: str | None = Header(default=None, alias="X-Permissions"),
    x_token_expires: str | None = Header(default=None, alias="X-Token-Expires"),
) -> HeaderUser | None:
    if (
        not x_user_id
        or not x_user_email
        or x_user_role is None
        or x_permissions is None
        or not x_token_expires
    ):
        return None
    return HeaderUser(
        uuid=x_user_id,
        email=x_user_email,
        roles=x_user_role.split(",") if x_user_role else [],
        permissions=x_permissions.split(",") if x_permissions else [],
        token_expire=x_token_expires,
    )


def is_hidden_moderator(viewer: HeaderUser | None) -> bool:
    if viewer is None:
        return False
    return Permissions.HIDDEN_VEHICLES.value in viewer.permissions
