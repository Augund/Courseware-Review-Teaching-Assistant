"""二维码渲染（服务端生成 PNG，不依赖任何第三方短链/外部二维码服务）。

为什么要降级：部署环境可能没有安装 `qrcode`（本项目本地环境就装不上）。
二维码只是“让手机更快拿到链接”的便捷方式，缺少它时应仍然可用：
  * 有 qrcode → 生成 PNG，手机扫码；
  * 没有 qrcode → 页面上直接给出**可复制/可点击的链接**，手机手动打开即可。

无论哪种方式，链接里都只有一次性票据，不含 Owner Key / Device Token。
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QrResult:
    """二维码生成结果。"""

    png_bytes: bytes | None
    url: str
    available: bool
    reason: str | None = None


def generate_qr_png(url: str, *, box_size: int = 8, border: int = 2) -> bytes | None:
    """生成二维码 PNG；失败返回 None（调用方应降级为文本链接）。"""
    target = (url or "").strip()
    if not target:
        return None
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M
    except Exception as exc:  # noqa: BLE001 - 没装 qrcode 就降级
        logger.info("未安装 qrcode，二维码不可用，降级为文本链接：%s", exc)
        return None

    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=ERROR_CORRECT_M,
            box_size=max(2, int(box_size)),
            border=max(0, int(border)),
        )
        qr.add_data(target)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white")

        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception as exc:  # noqa: BLE001 - 生成失败同样降级
        logger.warning("生成二维码失败，降级为文本链接：%s", exc)
        return None


def render_qr(url: str, **kwargs: Any) -> QrResult:
    """返回二维码结果；`available=False` 时调用方需展示文本链接。"""
    if not url:
        return QrResult(None, url, False, "链接为空")
    if not url.startswith("http"):
        # 相对路径（例如没配置 APP_BASE_URL 时的 ?bind_ticket=...）
        return QrResult(None, url, False, "尚未配置可访问的应用地址（APP_BASE_URL）")

    png = generate_qr_png(url, **kwargs)
    if png is None:
        return QrResult(None, url, False, "当前环境未安装 qrcode，请使用链接打开")
    return QrResult(png, url, True, None)


def qr_available() -> bool:
    """当前环境能否生成二维码图片。"""
    try:
        import qrcode  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


__all__ = ["QrResult", "generate_qr_png", "qr_available", "render_qr"]
