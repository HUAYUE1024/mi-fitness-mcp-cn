"""Offline unit tests for Xiaomi username/password authentication (`auth/password_login.py`)."""

from __future__ import annotations

import hashlib
import json
import logging
from urllib.parse import parse_qs

import httpx
import pytest

from mi_fitness_mcp.auth import password_login


@pytest.fixture(autouse=True)
def device_config(tmp_path, monkeypatch):
    monkeypatch.setattr("mi_fitness_mcp.config.get_config_path", lambda: tmp_path / "config.json")


def test_reuse_login_device_id_from_local_config():
    from mi_fitness_mcp.config import load_config

    first = password_login._login_device_id()
    assert len(first) == 16
    assert load_config().login_device_id == first == password_login._login_device_id()


def _make_mock_client(handler):
    def factory(**kwargs):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=kwargs.get("follow_redirects", False),
            headers=kwargs.get("headers"),
            cookies=kwargs.get("cookies"),
        )

    return factory


async def test_password_login_success_exchanges_md5_for_pass_token(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get("cookie", ""), request.content.decode("utf-8")))
        if request.url.path == "/pass/serviceLogin":
            assert request.url.params["sid"] == "miothealth"
            assert request.url.params["_json"] == "true"
            return httpx.Response(
                200,
                text='&&&START&&&' + json.dumps({
                    "_sign": "sig-123",
                    "qs": "%3F_json%3Dtrue%26sid%3Dmiothealth",
                    "callback": "https://sts.hlth.io.mi.com/sts",
                    "sid": "miothealth",
                    "code": 70016,
                }),
            )
        assert request.url.path == "/pass/serviceLoginAuth2"
        form = parse_qs(request.content.decode("utf-8"))
        assert form["user"] == ["user@example.com"]
        assert form["hash"] == [hashlib.md5(b"my secret pw ").hexdigest().upper()]
        assert form["_sign"] == ["sig-123"]
        assert form["sid"] == ["miothealth"]
        return httpx.Response(
            200,
            text='&&&START&&&' + json.dumps({
                "code": 0,
                "userId": 12345678,
                "passToken": "pt_ok_token",
                "ssecurity": "ssec_val",
                "location": "https://sts.hlth.io.mi.com/sts?ticket=1",
            }),
        )

    monkeypatch.setattr(password_login, "build_async_http_client", _make_mock_client(handler))
    res = await password_login.login_with_password("  user@example.com  ", "my secret pw ")
    assert res.status == "ok"
    assert res.user_id == "12345678"
    assert res.pass_token == "pt_ok_token"
    assert res.ssecurity == "ssec_val"
    assert len(seen) == 2
    assert "deviceId=" in seen[0][2] and "sdkVersion=3.9" in seen[0][2]


async def test_password_login_handles_invalid_credentials_captcha_and_2fa(monkeypatch):
    responses = [
        {"code": 70016, "desc": "登录验证失败"},
        {"code": 87001, "captchaUrl": "/pass/getCode?icodeType=login"},
        {"code": 0, "notificationUrl": "/pass/auth/security/home?c=1"},
        {"code": 0, "notificationUrl": "https://evil.example.com/phish"},
        {"code": 0, "notificationUrl": "//evil.example.com/phish"},
    ]
    idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        if request.url.path == "/pass/serviceLogin":
            return httpx.Response(200, text='&&&START&&&{"_sign":"s1","callback":"https://sts.hlth.io.mi.com/sts"}')
        payload = responses[idx]
        idx += 1
        return httpx.Response(200, text="&&&START&&&" + json.dumps(payload))

    monkeypatch.setattr(password_login, "build_async_http_client", _make_mock_client(handler))

    with pytest.raises(password_login.PasswordLoginError) as err:
        await password_login.login_with_password("alice", "wrong")
    assert err.value.code == "invalid_credentials" and err.value.status_code == 400

    cap = await password_login.login_with_password("alice", "pw")
    assert cap.status == "captcha_required" and "扫码" in (cap.message or "")

    ver = await password_login.login_with_password("alice", "pw")
    assert ver.status == "verification_required"
    assert ver.verification_url == "https://account.xiaomi.com/pass/auth/security/home?c=1"

    for _ in range(2):
        with pytest.raises(password_login.PasswordLoginError) as bad_url:
            await password_login.login_with_password("alice", "pw")
        assert bad_url.value.status_code == 502


async def test_password_login_validates_inputs_and_never_leaks_secrets_in_errors_or_logs(monkeypatch, caplog):
    for bad_u, bad_p in [("", "pw"), ("   ", "pw"), ("alice", ""), ("alice\r\nbad", "pw"), ("a" * 257, "pw")]:
        with pytest.raises(password_login.PasswordLoginError) as exc:
            await password_login.login_with_password(bad_u, bad_p)
        assert exc.value.code == "invalid_input" and exc.value.status_code == 400

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect failed with super_secret_password_999")

    monkeypatch.setattr(password_login, "build_async_http_client", _make_mock_client(failing_handler))
    with caplog.at_level(logging.WARNING), pytest.raises(password_login.PasswordLoginError) as exc:
        await password_login.login_with_password("alice@example.com", "super_secret_password_999")
    assert exc.value.status_code == 502
    assert "super_secret_password_999" not in exc.value.message
    assert "super_secret_password_999" not in caplog.text
    assert "alice@example.com" not in caplog.text


async def test_password_login_challenge_precedence_strict_fields_and_repr_redaction(monkeypatch):
    payloads = [
        # notificationUrl must take precedence even if passToken is also present
        {"code": 0, "userId": 42, "passToken": "partial", "notificationUrl": "https://account.xiaomi.com/pass/2fa"},
        # code=False must not pass `code == 0`
        {"code": False, "userId": 42, "passToken": "pt"},
        # userId=0 or non-string/int must be rejected
        {"code": 0, "userId": 0, "passToken": "pt"},
        {"code": 0, "userId": {"bad": 1}, "passToken": "pt"},
        # Protocol-relative backslash path rejected
        {"code": 0, "notificationUrl": r"/\evil.com/phish"},
    ]
    idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        if request.url.path == "/pass/serviceLogin":
            return httpx.Response(200, text='&&&START&&&{"_sign":"s1"}')
        body = payloads[idx]
        idx += 1
        return httpx.Response(200, text="&&&START&&&" + json.dumps(body))

    monkeypatch.setattr(password_login, "build_async_http_client", _make_mock_client(handler))
    res_2fa = await password_login.login_with_password("alice", "pw")
    assert res_2fa.status == "verification_required"
    assert res_2fa.verification_url not in repr(res_2fa)

    for _ in range(3):
        with pytest.raises(password_login.PasswordLoginError) as err:
            await password_login.login_with_password("alice", "pw")
        assert err.value.status_code == 400

    with pytest.raises(password_login.PasswordLoginError) as err_url:
        await password_login.login_with_password("alice", "pw")
    assert err_url.value.status_code == 502

    # repr() must never expose pass_token, ssecurity, or location
    secret_result = password_login.PasswordLoginResult(
        status="ok", user_id="42", pass_token="PT_SECRET_XYZ", ssecurity="SSEC_XYZ", location="https://sts.hlth.io.mi.com/sts?ticket=SECRET"
    )
    rendered = repr(secret_result)
    assert "PT_SECRET_XYZ" not in rendered and "SSEC_XYZ" not in rendered and "ticket=SECRET" not in rendered


async def test_verification_keeps_only_its_own_login_cookies(monkeypatch):
    attempts = []

    def handler(request):
        if request.url.path == "/pass/serviceLogin":
            return httpx.Response(200, json={"_sign": "fixture"})
        attempts.append(request.headers.get("cookie", ""))
        if "challenge=isolated" not in attempts[-1]:
            return httpx.Response(200, headers={"set-cookie": "challenge=isolated; Path=/; Secure"},
                                  json={"notificationUrl": "/pass/verify", "passToken": "not-valid", "userId": 7})
        return httpx.Response(200, json={"code": 0, "userId": 7, "passToken": "verified"})

    monkeypatch.setattr(password_login, "build_async_http_client", _make_mock_client(handler))
    first = await password_login.login_with_password("alice", "fixture")
    assert first.status == "verification_required" and first.pass_token is None
    assert "isolated" not in repr(first)
    assert (await password_login.login_with_password("bob", "fixture")).status == "verification_required"
    assert len(attempts) == 2
    resumed = await password_login.login_with_password("alice", "fixture", continuation=first.continuation)
    assert resumed.status == "ok" and resumed.pass_token == "verified"
    assert resumed.continuation is None
