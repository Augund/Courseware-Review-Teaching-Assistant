"""认证相关的领域模型与异常。"""

from __future__ import annotations

from dataclasses import dataclass

from database.supabase_client import RepositoryError


class AuthError(RepositoryError):
    """认证失败的基类。"""


class InvalidOwnerKeyError(AuthError):
    """Owner Key 不正确（或已轮换）。"""


class InvalidDeviceTokenError(AuthError):
    """设备 Token 不存在或格式非法。"""


class DeviceRevokedError(AuthError):
    """设备已被撤销。"""


class PermissionDeniedError(AuthError):
    """资源不属于当前 Owner，拒绝访问。"""


class AuthRequiredError(AuthError):
    """当前请求没有有效的设备身份。"""


@dataclass(frozen=True)
class OwnerContext:
    """已认证的请求上下文。

    owner_id 只能由服务端从设备 Token 解析得到，绝不接受前端传入。
    """

    owner_id: str
    device_id: str | None = None
    device_name: str | None = None

    @property
    def authenticated(self) -> bool:
        """是否来自已验证的设备（而非仅持有 owner_id）。"""
        return bool(self.owner_id and self.device_id)


@dataclass(frozen=True)
class BindResult:
    """绑定成功的结果。device_token 只在此刻返回一次。"""

    owner_id: str
    device_id: str
    device_name: str
    device_token: str

    def __repr__(self) -> str:  # pragma: no cover - 仅用于安全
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
