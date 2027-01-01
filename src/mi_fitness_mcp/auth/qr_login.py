"""Xiaomi QR transport shared by the Web and terminal flows. Never log a ticket."""

import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx

from mi_fitness_mcp.adapters.mi_fitness_cloud import KNOWN_REGIONS, XIAOMI_USER_AGENT
from mi_fitness_mcp.auth.password_login import _normalize_xiaomi_user_id, _parse_xiaomi_json
from mi_fitness_mcp.security import xiaomi_https_url

LOGIN_URL_ENDPOINT = "https://account.xiaomi.com/longPolling/loginUrl"
POLL_GRACE_SECONDS = 10


class QRLoginError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, repr=False)
class Ticket:
    png: bytes
    poll_url: str
    login_url: str
    region_verified: bool
    expires_at: float


def client_options(device_id: str) -> dict:
    cookies = httpx.Cookies()
    cookies.set("deviceId", device_id, domain="account.xiaomi.com")
    return {
        "follow_redirects": False,
        "cookies": cookies,
        "timeout": httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0),
        "headers": {"User-Agent": XIAOMI_USER_AGENT},
    }


def _check_ticket_region(
    data: dict, urls: tuple[str, ...], region: str, *, allow_unconfirmed_region: bool = False
) -> bool:
    # c3 is Xiaomi's Mainland China auth cluster (c3.account.xiaomi.com / c3.lp.account.xiaomi.com).
    # ak identifies a route, not a country. Never translate it into the requested region.
    aliases = {"c3": "cn", "sgp": "sg", "in": "i2", "ak": "ak"}
    raw_dc = data.get("dc")
    if raw_dc is not None and not isinstance(raw_dc, str):
        raise ValueError("invalid ticket dc")
    codes = [raw_dc] if isinstance(raw_dc, str) and raw_dc.strip() else []
    for url in urls:
        parts = urlsplit(url)
        for name, values in parse_qs(parts.query, keep_blank_values=True).items():
            if name.lower() == "dc":
                codes.extend(v for v in values if v.strip())
        labels = (parts.hostname or "").split(".")[:-2]
        codes.extend(label for label in labels if label in aliases or label in KNOWN_REGIONS)
    normalized = {aliases.get(c.strip().lower(), c.strip().lower()) for c in codes if c.strip()}
    if region in KNOWN_REGIONS and normalized == {region}:
        return True
    if region in KNOWN_REGIONS and len(normalized) <= 1 and normalized.isdisjoint(KNOWN_REGIONS):
        if allow_unconfirmed_region:
            return False
        raise QRLoginError(409, "无法确认票据区域，请检查代理 / VPN 出口。可选「代理兼容扫码」（终端加 --allow-unconfirmed-region）或改用密码登录。")
    if len(normalized) > 1:
        reason = "小米扫码票据中的区域信息冲突"
    elif region in KNOWN_REGIONS and normalized and normalized.issubset(KNOWN_REGIONS):
        reason = f"小米扫码票据为 {next(iter(normalized))}，与所选区域 {region} 不符"
    else:
        reason = "无法确认小米扫码票据的区域"
    raise QRLoginError(409, f"{reason}。请核对账号区域，并检查服务端的代理 / VPN 出口，或改用密码登录。")


def _qr_response(response: httpx.Response) -> dict:
    try:
        return _parse_xiaomi_json(response.text)
    except (ValueError, RecursionError):
        raise QRLoginError(502, "小米返回了意外的登录响应，未保存登录。") from None


async def fetch_ticket(client: httpx.AsyncClient, region: str, *, allow_unconfirmed_region: bool) -> Ticket:
    params = {
        "_qrsize": "480",
        "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
        "callback": "https://sts.api.io.mi.com/sts",
        "_hasLogo": "false",
        "sid": "xiaomiio",
        "serviceParam": "",
        "_locale": "zh_CN",
        "_dc": str(int(time.time() * 1000)),
    }
    resp = await client.get(LOGIN_URL_ENDPOINT, params=params)
    if resp.status_code != 200:
        raise QRLoginError(502, "小米登录服务未返回扫码票据，请检查网络和代理设置")
    data = _qr_response(resp)
    if "qr" not in data or "lp" not in data:
        raise QRLoginError(502, "小米未返回完整二维码")
    timeout = data.get("timeout", 300)
    if type(timeout) not in (int, str):
        raise ValueError("invalid expiry")
    expires_in = int(timeout)
    if not 0 < expires_in <= 3600:
        raise ValueError("invalid expiry")
    expires_at = time.monotonic() + expires_in
    poll_url = xiaomi_https_url(data["lp"])
    login_url = data.get("loginUrl", "") or ""
    if login_url:
        login_url = xiaomi_https_url(login_url)
    qr_url = xiaomi_https_url(data["qr"])
    region_verified = _check_ticket_region(
        data, (login_url, poll_url, qr_url), region, allow_unconfirmed_region=allow_unconfirmed_region
    )
    try:
        qr_resp = await client.get(qr_url)
        qr_resp.raise_for_status()
    except httpx.HTTPError:
        raise QRLoginError(502, "已取票，但从小米下载二维码图片失败，请检查网络后重新生成") from None
    if not qr_resp.content or len(qr_resp.content) > 2 * 1024 * 1024:
        raise QRLoginError(502, "已取票，但二维码图片为空或过大，请重新生成")
    if time.monotonic() >= expires_at:
        raise QRLoginError(502, "已取票，但下载图片时二维码已过期，请重新生成")
    return Ticket(qr_resp.content, poll_url, login_url, region_verified, expires_at)


def poll_result(response: httpx.Response) -> tuple[str, str] | None:
    if response.status_code in (204, 408):
        return None
    if response.status_code != 200:
        raise QRLoginError(502, "小米扫码轮询异常，请检查网络和代理设置")
    body = _qr_response(response)
    code = body.get("code")
    if type(code) is int and code != 0:
        return None
    user_id = _normalize_xiaomi_user_id(body.get("userId"))
    raw = body.get("passToken")
    if type(code) is not int or not user_id or not isinstance(raw, str) or not raw.strip():
        raise QRLoginError(502, "扫码未获得完整登录结果，未保存登录")
    return user_id, raw.strip()
