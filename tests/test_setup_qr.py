"""End-to-end setup dialog with synthetic PNG, Xiaomi HTTP transport and isolated vault."""

import json
import os
import time
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw

from mi_fitness_mcp import auth, config, security
from mi_fitness_mcp.adapters import mi_fitness_cloud
from mi_fitness_mcp.auth import terminal_qr
from mi_fitness_mcp.main import main


def _fixture_png():
    # Three finders and two isolated cells exercise both halves of the terminal glyph.
    image = Image.new("1", (29, 29), 1)
    draw = ImageDraw.Draw(image)
    for x, y in ((4, 4), (18, 4), (4, 18)):
        for i in range(3):
            draw.rectangle((x + i, y + i, x + 6 - i, y + 6 - i), fill=i % 2)
    draw.point([(14, 14), (15, 15)], fill=0)
    buf = BytesIO()
    image.resize((290, 290), Image.Resampling.NEAREST).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_config_dir", lambda: tmp_path)
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(tmp_path / "vault"))
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "synthetic-local-master")
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("mi_fitness_mcp.main._interactive_terminal", lambda: True)
    monkeypatch.setattr(terminal_qr.shutil, "get_terminal_size", lambda: os.terminal_size((80, 24)))
    config.save_config(config.Config(database_path=tmp_path / "health.db", timezone="Asia/Shanghai"))
    auth.save_default_account("old", "keep-original", "sg")
    state = SimpleNamespace(dc="cn", uid="123456", png=_fixture_png(), calls=[], clients=[], polls=[])
    base = "https://account.xiaomi.com"

    def upstream(req):
        assert req.url.host == "account.xiaomi.com"
        path = req.url.path
        state.calls.append(path)
        if path == "/longPolling/loginUrl":
            assert req.url.params["_hasLogo"] == "false"
            assert "deviceId=" + config.load_config().login_device_id in req.headers["cookie"]
            return httpx.Response(200, headers={"set-cookie": "ticket=test; Path=/"}, json={
                "qr": base + "/image", "lp": base + "/poll?ticket=private-ticket", "dc": state.dc,
            })
        if path in ("/image", "/poll"):
            assert "ticket=test" in req.headers["cookie"] and "deviceId=" in req.headers["cookie"]
            if path == "/image":
                return httpx.Response(200, content=state.png)
            if state.polls:
                item = state.polls.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item
            return httpx.Response(200, json={"code": 0, "userId": "123456", "passToken": "new-secret"})
        if path == "/pass/serviceLogin":
            assert "passToken=new-secret" in req.headers["cookie"]
            return httpx.Response(200, text="&&&START&&&" + json.dumps({
                "userId": state.uid, "passToken": "rotated-secret", "ssecurity": "dGVzdA==", "location": base + "/sts",
            }))
        if path == "/sts":
            return httpx.Response(200, headers={"set-cookie": "session=ok"})
        pytest.fail("unexpected request")

    def factory(**options):
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream), **options)
        state.clients.append(client)
        return client

    monkeypatch.setattr(terminal_qr, "build_async_http_client", factory)
    monkeypatch.setattr(mi_fitness_cloud, "build_async_http_client", factory)
    yield state
    assert all(client.is_closed for client in state.clients)
    assert not security.WEB_CREDENTIALS.get()
    assert not (tmp_path / "health.db").exists()


def test_setup_menu_qr_verifies_before_saving_and_never_syncs(account, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("builtins.input", lambda _: "")
    account.polls = [httpx.Response(204)]
    main(["setup"])
    out = capsys.readouterr().out
    assert "未同步" in out and "▀▄" in out and "\033[?1049l" in out
    assert account.calls == ["/longPolling/loginUrl", "/image", "/poll", "/poll", "/pass/serviceLogin", "/sts"]
    cfg, uid, token = auth.load_default_account()
    assert (uid, token, cfg.region, cfg.timezone) == ("123456", "rotated-secret", "cn", "Asia/Shanghai")
    for secret in ("123456", "new-secret", "rotated-secret", "private-ticket", "https://"):
        assert secret not in out and secret.encode() not in (tmp_path / "vault").read_bytes()
        assert secret not in config.get_config_path().read_text("utf8")


def test_qr_accepts_c3_cluster_for_cn_without_unconfirmed_opt_in(account):
    account.dc = "c3"
    main(["setup", "--qr"])
    assert auth.load_mi_fitness_token() == ("123456", "rotated-secret")
    assert config.load_config().region == "cn"


def test_qr_only_allows_unknown_region_with_explicit_opt_in(account, capsys):
    account.dc = "ak"
    with pytest.raises(SystemExit, match="1"):
        main(["setup", "--qr"])
    assert "--allow-unconfirmed-region" in capsys.readouterr().out
    assert account.calls == ["/longPolling/loginUrl"]
    main(["setup", "--qr", "--allow-unconfirmed-region", "--region", "sg"])
    assert auth.load_mi_fitness_token() == ("123456", "rotated-secret")
    assert config.load_config().region == "sg"


@pytest.mark.parametrize("failure", ["region", "small", "image", "incomplete", "identity", "late", "cancel"])
def test_setup_qr_failures_keep_original_login(account, capsys, monkeypatch, failure):
    if failure == "region":
        account.dc = "us"
    elif failure == "small":
        monkeypatch.setattr(terminal_qr.shutil, "get_terminal_size", lambda: os.terminal_size((20, 10)))
    elif failure == "image":
        account.png = b"private-ticket"
    elif failure == "incomplete":
        account.polls = [httpx.Response(200, json={"code": 0, "userId": "private-ticket"})]
    elif failure == "identity":
        account.uid = "wrong-user"
    elif failure == "late":
        now = time.monotonic()
        monkeypatch.setattr(terminal_qr, "time", SimpleNamespace(monotonic=iter((now, now + 400)).__next__))
    elif failure == "cancel":
        account.polls = [KeyboardInterrupt()]
    with pytest.raises(SystemExit) as stop:
        main(["setup", "--qr", "--allow-unconfirmed-region"])
    assert stop.value.code == (130 if failure == "cancel" else 1)
    cfg, uid, token = auth.load_default_account()
    assert (uid, token, cfg.region) == ("old", "keep-original", "sg")
    out = capsys.readouterr().out
    assert "private-ticket" not in out and "new-secret" not in out
    if failure in ("region", "small", "image"):
        assert "/poll" not in account.calls
    else:
        assert "\033[?1049l" in out
    assert ("/pass/serviceLogin" in account.calls) == (failure == "identity")


def test_setup_qr_rejects_conflicts_non_tty_and_unavailable_vault_before_ticket(account, monkeypatch, tmp_path):
    for args in (["--username", "x"], ["--region", "unknown"], ["--pass-token", "fake"]):
        with pytest.raises(SystemExit, match="1"):
            main(["setup", "--qr", *args])
    monkeypatch.setattr("mi_fitness_mcp.main._interactive_terminal", lambda: False)
    with pytest.raises(SystemExit, match="1"):
        main(["setup", "--qr"])
    monkeypatch.setattr("mi_fitness_mcp.main._interactive_terminal", lambda: True)
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(SystemExit, match="1"):
        main(["setup", "--qr"])
    assert not account.calls


def test_setup_qr_config_failure_rolls_back_token(account, monkeypatch):
    write_config = config.save_config

    def write(cfg):
        if cfg.region == "cn":
            raise OSError("configuration unavailable")
        write_config(cfg)

    monkeypatch.setattr(config, "save_config", write)
    with pytest.raises(SystemExit, match="1"):
        main(["setup", "--qr"])
    assert account.calls[-1] == "/sts"
    assert auth.load_mi_fitness_token() == ("old", "keep-original")
    assert config.load_config().region == "sg"


def test_setup_keeps_password_and_existing_credential_choices(account, monkeypatch):
    choices = iter(("2", "3", "existing", "cn"))
    monkeypatch.setattr("builtins.input", lambda _: next(choices))
    monkeypatch.setattr("getpass.getpass", lambda _: "manual-token")
    password = []
    monkeypatch.setattr("mi_fitness_mcp.main._setup_with_password", lambda args: password.append(args.region))
    main(["setup", "--region", "de"])
    assert password == ["de"]
    main(["setup"])
    assert auth.load_mi_fitness_token() == ("existing", "manual-token")
    assert not account.calls
