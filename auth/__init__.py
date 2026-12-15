"""auth package: personal Owner identity and multi-device binding.

Module responsibilities:
  tokens          — secure random generation, hashing, constant-time comparison (no external dependencies)
  models          — OwnerContext / BindResult / auth exceptions
  owner_manager   — owner initialization, Owner Key verification and rotation
  device_auth     — device binding, verification, revocation, current identity resolution
  guards          — resource ownership checks (session / file / review / storage path)
  cookie_manager  — browser credential persistence (Cookie preferred, URL parameter fallback)
"""

from auth.models import (  # noqa: F401
    AuthError,
    AuthRequiredError,
    BindResult,
    DeviceRevokedError,
    InvalidDeviceTokenError,
    InvalidOwnerKeyError,
    OwnerContext,
    PermissionDeniedError,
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
