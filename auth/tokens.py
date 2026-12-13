"""令牌工具：安全随机生成、哈希、格式判断。只依赖标准库。

设计说明（为什么用 sha256 而不是 bcrypt/argon2）：
  * Owner Key 与 Device Token 都是 `secrets.token_urlsafe(32)` 生成的
    256 位随机串，不存在"用户弱密码"问题，暴力破解空间不可行。
  * 设备验证需要按 Token 定位记录，必须是确定性哈希（O(1) 索引查询）；
    加盐会让查询退化成全表扫描。
  * 因此使用 sha256(raw)，并在数据库层用 CHECK 约束强制 64 位十六进制，
    从结构上杜绝明文 Token 落库。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets

#: Owner Key 前缀，便于人眼区分与日志脱敏
OWNER_KEY_PREFIX = "ok_"
#: Device Token 前缀
DEVICE_TOKEN_PREFIX = "dt_"
#: 扫码绑定的票据前缀（放在二维码链接里，一次性、短期有效）
BIND_TICKET_PREFIX = "bt_"
#: 申请绑定的 claim secret 前缀（只存在手机浏览器会话里）
BIND_CLAIM_PREFIX = "bc_"

#: 随机部分字节数（256 bit）
TOKEN_BYTES = 32

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_OWNER_KEY_RE = re.compile(r"^ok_[A-Za-z0-9_-]{40,64}$")
_DEVICE_TOKEN_RE = re.compile(r"^dt_[A-Za-z0-9_-]{40,64}$")
_BIND_TICKET_RE = re.compile(r"^bt_[A-Za-z0-9_-]{40,64}$")
_BIND_CLAIM_RE = re.compile(r"^bc_[A-Za-z0-9_-]{40,64}$")


def generate_owner_key() -> str:
    """生成 Owner Key（只在生成时展示一次，之后只存哈希）。"""
    return OWNER_KEY_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def generate_device_token() -> str:
    """生成设备 Token（写入浏览器凭证，服务端只存哈希）。"""
    return DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def generate_bind_ticket() -> str:
    """生成扫码绑定票据（高熵、一次性、短期有效）。

    注意：它**不是**身份凭证，只是「发起绑定」的会话句柄；
    真正能否绑定由电脑端批准 + claim secret 共同决定。
    """
    return BIND_TICKET_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def generate_bind_claim() -> str:
    """生成申请绑定时的 claim secret（只保存在手机浏览器会话中）。"""
    return BIND_CLAIM_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(raw: str) -> str:
    """计算令牌的 sha256 十六进制摘要（与数据库 CHECK 约束一致）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("令牌不能为空")
    return hashlib.sha256(raw.strip().encode("utf-8")).hexdigest()


def is_hash(value: object) -> bool:
    """判断是否形如 sha256 十六进制摘要。"""
    return isinstance(value, str) and bool(_SHA256_HEX.match(value))


def looks_like_owner_key(value: object) -> bool:
    return isinstance(value, str) and bool(_OWNER_KEY_RE.match(value.strip()))


def looks_like_device_token(value: object) -> bool:
    return isinstance(value, str) and bool(_DEVICE_TOKEN_RE.match(value.strip()))


def looks_like_bind_ticket(value: object) -> bool:
    return isinstance(value, str) and bool(_BIND_TICKET_RE.match(value.strip()))


def looks_like_bind_claim(value: object) -> bool:
    return isinstance(value, str) and bool(_BIND_CLAIM_RE.match(value.strip()))


def constant_time_equals(left: str, right: str) -> bool:
    """恒定时间比较，避免时序侧信道。"""
    return hmac.compare_digest(str(left), str(right))


def mask_secret(value: str) -> str:
    """日志用的脱敏表示。"""
    text = (value or "").strip()
    if not text:
        return "<empty>"
    if len(text) <= 12:
        return "****"
    return f"{text[:6]}…{text[-4:]}"


__all__ = [
    "OWNER_KEY_PREFIX",
    "DEVICE_TOKEN_PREFIX",
    "BIND_TICKET_PREFIX",
    "BIND_CLAIM_PREFIX",
    "TOKEN_BYTES",
    "constant_time_equals",
    "generate_bind_claim",
    "generate_bind_ticket",
    "generate_device_token",
    "generate_owner_key",
    "hash_token",
    "is_hash",
    "looks_like_bind_claim",
    "looks_like_bind_ticket",
    "looks_like_device_token",
    "looks_like_owner_key",
    "mask_secret",
]
