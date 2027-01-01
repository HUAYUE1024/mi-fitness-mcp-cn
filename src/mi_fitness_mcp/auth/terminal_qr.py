"""Display Xiaomi's original QR image in an interactive terminal, entirely in memory."""

import asyncio
import os
import shutil
import time
from io import BytesIO

import httpx
from PIL import Image, ImageOps

from mi_fitness_mcp.auth.password_login import _login_device_id
from mi_fitness_mcp.auth.qr_login import (
    POLL_GRACE_SECONDS,
    QRLoginError,
    client_options,
    fetch_ticket,
    poll_result,
)
from mi_fitness_mcp.security import ProxyConfigurationError, build_async_http_client


def _render(png: bytes) -> list[str]:
    # The ticket need not contain a loginUrl. Sample the actual, logo-free PNG,
    # rather than guessing the QR payload or sending it to an encoding service.
    try:
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            if image.width != image.height or image.width > 2048:
                raise ValueError
            rgba = image.convert("RGBA")
        gray = Image.new("L", rgba.size, 255)
        gray.paste(rgba, mask=rgba.getchannel("A"))
        ink = gray.point(lambda p: 255 if p < 128 else 0, mode="1")
        bounds = ink.getbbox()
        if bounds is None:
            raise ValueError
        ink = ink.crop(bounds)
        # The top edge of a QR finder is exactly seven modules wide.
        edge = next(x for x in range(ink.width) if not ink.getpixel((x, 0)))
        if not edge or ink.width != ink.height:
            raise ValueError
        size = round(7 * ink.width / edge)
        if not 21 <= size <= 177 or size % 4 != 1:
            raise ValueError
        grid = ink.resize((size, size), Image.Resampling.NEAREST)
        for left, top in ((0, 0), (size - 7, 0), (0, size - 7)):
            for y in range(7):
                for x in range(7):
                    if bool(grid.getpixel((left + x, top + y))) != (max(abs(x - 3), abs(y - 3)) != 2):
                        raise ValueError
    except (ValueError, OSError, SyntaxError, StopIteration, Image.DecompressionBombError):
        raise QRLoginError(502, "小米二维码图片异常，未开始轮询。请重新取票或改用 dashboard。") from None

    # Four white modules on every side. Each console cell holds two vertical modules.
    pixels = ImageOps.expand(grid, (4, 4, 4, 5), fill=0).load()
    return [
        "".join(" ▀▄█"[bool(pixels[x, y]) + 2 * bool(pixels[x, y + 1])] for x in range(size + 8))
        for y in range(0, size + 8, 2)
    ]


def _enable_windows_vt_mode() -> None:
    """Enable ANSI VT100 escape sequences on legacy Windows conhost.exe consoles."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if handle in (0, -1):
            return
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


async def scan(region: str, *, allow_unconfirmed_region: bool) -> tuple[str, str]:
    try:
        device_id = _login_device_id()
    except (OSError, ValueError):
        raise QRLoginError(503, "配置目录不可读写或被占用，请检查后重试。") from None
    try:
        async with build_async_http_client(**client_options(device_id)) as client:
            ticket = await fetch_ticket(client, region, allow_unconfirmed_region=allow_unconfirmed_region)
            rows = _render(ticket.png)
            width, height = shutil.get_terminal_size()
            columns, lines = max(len(rows[0]) + 1, 40), len(rows) + 1
            if width < columns or height < lines:
                raise QRLoginError(400, f"终端过小，请放大到至少 {columns} 列 × {lines} 行后重新扫码。")
            area = region if ticket.region_verified else f"{region}（未确认）"
            _enable_windows_vt_mode()
            print(f"\033[?1049h\033[2J\033[H小米账号扫码 · {area} · Ctrl+C 取消")
            try:
                print("\n".join(f"\033[30;107m{row}\033[0m" for row in rows), end="", flush=True)
                while time.monotonic() < ticket.expires_at:
                    try:
                        resp = await client.get(ticket.poll_url, timeout=15)
                    except httpx.ReadTimeout:
                        result = None
                    except httpx.HTTPError:
                        if time.monotonic() >= ticket.expires_at:
                            break
                        raise
                    else:
                        # Same grace as Web: finish only a poll started before expiry.
                        if time.monotonic() >= ticket.expires_at + POLL_GRACE_SECONDS:
                            break
                        result = poll_result(resp)
                    if result is not None:
                        return result
                    await asyncio.sleep(min(1, max(0, ticket.expires_at - time.monotonic())))
                raise QRLoginError(408, "二维码已过期，请重新运行 setup --qr。")
            finally:
                print("\033[0m\033[2J\033[?1049l", end="", flush=True)
    except ProxyConfigurationError as exc:
        raise QRLoginError(503, str(exc)) from None
    except (httpx.HTTPError, OSError):
        raise QRLoginError(502, "无法连接小米扫码服务，请检查网络及代理设置。") from None
    except (ValueError, TypeError, OverflowError):
        raise QRLoginError(502, "小米返回了意外的登录响应，未保存登录。") from None
