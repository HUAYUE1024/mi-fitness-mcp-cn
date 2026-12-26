"""Xiaomi account username/password authentication (exchanges credentials for passToken).

Security & privacy guarantees:
- Communicates strictly with official Xiaomi Passport endpoints (`https://account.xiaomi.com`).
- Never persists the user's password to disk, keyring, SQLite, or logs; only exchanges it for
  `(user_id, pass_token)` and discards the password immediately.
- Never attempts to bypass CAPTCHA or secondary verification (2FA): when Xiaomi triggers either,
  surfaces a clear structured state (with a domain-validated official verification URL if present)
  so the user can verify directly or switch to QR login.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from mi_fitness_mcp.adapters.mi_fitness_cloud import XIAOMI_USER_AGENT
from mi_fitness_mcp.config import config_lock, load_config, save_config
from mi_fitness_mcp.security import (
    FileLockBusyError,
    ProxyConfigurationError,
    build_async_http_client,
    xiaomi_https_url,
)

logger = logging.getLogger(__name__)

SERVICE_LOGIN_URL = "https://account.xiaomi.com/pass/serviceLogin"
SERVICE_LOGIN_AUTH2_URL = "https://account.xiaomi.com/pass/serviceLoginAuth2"
XIAOMI_ACCOUNT_ORIGIN = "https://account.xiaomi.com"
DEFAULT_SID = "miothealth"
LOGIN_PREFIX = "&&&START&&&"

_INVALID_CREDENTIAL_CODES = {70002, 70008, 70016}
_CAPTCHA_CODES = {87001}


class PasswordLoginError(RuntimeError):
    """Sanitized, user-facing authentication error (never embeds passwords or tokens)."""

    def __init__(self, message: str, *, code: str = "login_failed", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class PasswordLoginResult:
    """Outcome of a Xiaomi username/password authentication attempt."""

    status: Literal["ok", "verification_required", "captcha_required"]
    user_id: str | None = None
    pass_token: str | None = field(default=None, repr=False)
    ssecurity: str | None = field(default=None, repr=False)
    location: str | None = field(default=None, repr=False)
    verification_url: str | None = field(default=None, repr=False)
    continuation: httpx.Cookies | None = field(default=None, repr=False)
    message: str | None = None


def _parse_xiaomi_json(text: str) -> dict:
    body = text[len(LOGIN_PREFIX) :] if text.startswith(LOGIN_PREFIX) else text
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError("Xiaomi login response must be a JSON object")
    return parsed


def _resolve_xiaomi_url(raw_url: str) -> str:
    candidate = raw_url.strip()
    if candidate.startswith("/") and not candidate.startswith(("//", "/\\")):
        candidate = f"{XIAOMI_ACCOUNT_ORIGIN}{candidate}"
    return xiaomi_https_url(candidate)


def _normalize_xiaomi_user_id(raw: Any) -> str | None:
    if type(raw) is int and raw > 0:
        return str(raw)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            return cleaned
    return None


def _login_device_id() -> str:
    """One random device ID per local configuration, shared by CLI and Web."""
    with config_lock():
        config = load_config(initialize=False)
        if not config.login_device_id:
            config.login_device_id = secrets.token_hex(8).upper()
            save_config(config)
        return config.login_device_id


def _validate_inputs(username: str, password: str) -> tuple[str, str]:
    if not isinstance(username, str) or not isinstance(password, str):
        raise PasswordLoginError("账号和密码必须为字符串", code="invalid_input", status_code=400)
    cleaned_user = username.strip()
    if not cleaned_user:
        raise PasswordLoginError("请输入小米账号（手机号、邮箱或小米 ID）", code="invalid_input", status_code=400)
    if not password:
        raise PasswordLoginError("请输入小米账号密码", code="invalid_input", status_code=400)
    if len(cleaned_user) > 256 or len(password) > 1024:
        raise PasswordLoginError("账号或密码长度超出限制", code="invalid_input", status_code=400)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned_user):
        raise PasswordLoginError("账号包含非法控制字符", code="invalid_input", status_code=400)
    return cleaned_user, password


async def login_with_password(
    username: str,
    password: str,
    *,
    sid: str = DEFAULT_SID,
    continuation: httpx.Cookies | None = None,
    timeout: float = 20.0,
) -> PasswordLoginResult:
    """Exchange Xiaomi username/password for `(user_id, pass_token)`.

    A new login gets its own cookies. Only the same challenged login can resume
    its server-side cookie jar; no browser cookies or passwords are imported.
    """
    cleaned_user, raw_password = _validate_inputs(username, password)
    pw_hash = hashlib.md5(raw_password.encode("utf-8")).hexdigest().upper()
    del raw_password, password
    try:
        device_id = await asyncio.to_thread(_login_device_id)
    except (FileLockBusyError, OSError, ValueError) as exc:
        logger.warning("Failed to read or initialize login_device_id (%s)", type(exc).__name__)
        raise PasswordLoginError(
            "本机配置不可读写或配置锁忙，请检查配置目录权限后重试",
            code="config_error",
            status_code=503,
        ) from None

    client_timeout = httpx.Timeout(
        connect=min(5.0, timeout),
        read=timeout,
        write=min(10.0, timeout),
        pool=min(5.0, timeout),
    )

    try:
        async with build_async_http_client(
            follow_redirects=False,
            timeout=client_timeout,
            headers={"User-Agent": XIAOMI_USER_AGENT},
            cookies=continuation if continuation is not None else {"sdkVersion": "3.9", "deviceId": device_id},
        ) as client:
            step1_resp = await client.get(
                SERVICE_LOGIN_URL,
                params={"sid": sid, "_json": "true"},
            )
            step1_resp.raise_for_status()
            step1 = _parse_xiaomi_json(step1_resp.text)

            sign = step1.get("_sign")
            if not isinstance(sign, str) or not sign.strip():
                raise PasswordLoginError(
                    "小米登录握手未返回签名参数，请稍后重试或改用扫码登录",
                    code="handshake_failed",
                    status_code=502,
                )

            qs_raw = step1.get("qs")
            qs = qs_raw if isinstance(qs_raw, str) and qs_raw else f"%3F_json%3Dtrue%26sid%3D{sid}"
            sid_raw = step1.get("sid")
            sid_val = sid_raw if isinstance(sid_raw, str) and sid_raw else sid
            callback_raw = step1.get("callback")
            callback = ""
            if isinstance(callback_raw, str) and callback_raw.strip():
                callback = _resolve_xiaomi_url(callback_raw)

            form = {
                "_json": "true",
                "qs": qs,
                "sid": sid_val,
                "_sign": sign,
                "callback": callback,
                "user": cleaned_user,
                "hash": pw_hash,
            }

            step2_resp = await client.post(
                SERVICE_LOGIN_AUTH2_URL,
                data=form,
                headers={"Referer": SERVICE_LOGIN_URL},
            )
            step2_resp.raise_for_status()
            step2 = _parse_xiaomi_json(step2_resp.text)
    except PasswordLoginError:
        raise
    except ProxyConfigurationError as exc:
        raise PasswordLoginError(str(exc), code="proxy_configuration", status_code=503) from None
    except httpx.HTTPError as exc:
        logger.warning("Xiaomi password login HTTP error (%s)", type(exc).__name__)
        raise PasswordLoginError(
            "请求小米登录服务失败，请检查网络连接后重试",
            code="upstream_error",
            status_code=502,
        ) from exc
    except (ValueError, TypeError) as exc:
        logger.warning("Xiaomi password login response error (%s)", type(exc).__name__)
        raise PasswordLoginError(
            "小米返回了意外的登录响应",
            code="unexpected_response",
            status_code=502,
        ) from exc

    code = step2.get("code")
    code_is_ok = code is None or (type(code) is int and code == 0)

    # Check interactive challenges (CAPTCHA / 2FA) before accepting a partial passToken.
    captcha_url = step2.get("captchaUrl")
    if (isinstance(captcha_url, str) and captcha_url.strip()) or (
        type(code) is int and code in _CAPTCHA_CODES
    ):
        return PasswordLoginResult(
            status="captcha_required",
            message="小米触发了图形验证码安全校验，请改用「扫码登录」完成授权。",
        )

    notification_url = step2.get("notificationUrl")
    if isinstance(notification_url, str) and notification_url.strip():
        try:
            validated = _resolve_xiaomi_url(notification_url)
        except ValueError as exc:
            raise PasswordLoginError(
                "小米返回了非白名单的二次验证地址",
                code="unexpected_response",
                status_code=502,
            ) from exc
        return PasswordLoginResult(
            status="verification_required",
            verification_url=validated,
            continuation=client.cookies,
            message="小米账号触发了二次安全验证。请先在浏览器打开官方验证链接完成确认，或改用「扫码登录」。",
        )

    user_id = _normalize_xiaomi_user_id(step2.get("userId"))
    raw_pass_token = step2.get("passToken")
    if code_is_ok and user_id and isinstance(raw_pass_token, str) and raw_pass_token.strip():
        raw_location = step2.get("location")
        location = None
        if isinstance(raw_location, str) and raw_location.strip():
            try:
                location = _resolve_xiaomi_url(raw_location)
            except ValueError as exc:
                raise PasswordLoginError(
                    "小米返回了非白名单的登录跳转地址",
                    code="unexpected_response",
                    status_code=502,
                ) from exc
        raw_ssec = step2.get("ssecurity")
        return PasswordLoginResult(
            status="ok",
            user_id=user_id,
            pass_token=raw_pass_token.strip(),
            ssecurity=raw_ssec if isinstance(raw_ssec, str) and raw_ssec else None,
            location=location,
        )

    if type(code) is int and code in _INVALID_CREDENTIAL_CODES:
        raise PasswordLoginError(
            "小米账号或密码不正确，请核对后重试（若多次失败可改用扫码登录）",
            code="invalid_credentials",
            status_code=400,
        )

    code_hint = f"（错误码 {code}）" if type(code) is int else ""
    raise PasswordLoginError(
        f"小米账号登录未通过{code_hint}，请稍后重试或改用扫码登录",
        code="login_rejected",
        status_code=400,
    )
