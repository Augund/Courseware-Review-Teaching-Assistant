"""Auth-related domain models and exceptions."""

from __future__ import annotations

from dataclasses import dataclass

from database.supabase_client import RepositoryError


class AuthError(RepositoryError):
    """Base class for authentication failures."""


class InvalidOwnerKeyError(AuthError):
    """The Owner Key is incorrect (or has been rotated)."""


class InvalidDeviceTokenError(AuthError):
    """The device Token does not exist or has an invalid format."""


class DeviceRevokedError(AuthError):
    """The device has been revoked."""


class PermissionDeniedError(AuthError):
    """The resource does not belong to the current Owner; access denied."""


class AuthRequiredError(AuthError):
    """The current request has no valid device identity."""


@dataclass(frozen=True)
class OwnerContext:
    """An authenticated request context.

    owner_id can only be resolved server-side from the device Token; it is never accepted from the front end.
    """

    owner_id: str
    device_id: str | None = None
    device_name: str | None = None

    @property
    def authenticated(self) -> bool:
        """Whether this comes from a verified device (rather than merely holding an owner_id)."""
        return bool(self.owner_id and self.device_id)


@dataclass(frozen=True)
class BindResult:
    """Result of a successful binding. device_token is returned only once, at this moment."""

    owner_id: str
    device_id: str
    device_name: str
    device_token: str

    def __repr__(self) -> str:  # pragma: no cover - security only
        from auth.tokens import mask_secret

        return (
            f"BindResult(owner_id={self.owner_id!r}, device_id={self.device_id!r}, "
            f"device_name={self.device_name!r}, device_token={mask_secret(self.device_token)!r})"
        )


__all__ = [
    "AuthError",
    "AuthRequiredError",
    "BindResult",
    "DeviceRevokedError",
    "InvalidDeviceTokenError",
    "InvalidOwnerKeyError",
    "OwnerContext",
    "PermissionDeniedError",
]
