"""auth 包：个人 Owner 身份与多设备绑定。

模块职责：
  tokens          —— 安全随机数生成、哈希、常量时间比较（无外部依赖）
  models          —— OwnerContext / BindResult / 认证异常
  owner_manager   —— owner 初始化、Owner Key 校验与轮换
  device_auth     —— 设备绑定、验证、撤销、当前身份解析
  guards          —— 资源归属校验（session / file / review / storage path）
  cookie_manager  —— 浏览器凭证持久化（Cookie 优先，URL 参数兜底）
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
