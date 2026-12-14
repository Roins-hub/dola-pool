"""豆包扫码只走独立窗口，验证和入池复用 Cookie 账号。"""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException


@pytest.fixture
def srv(monkeypatch):
    import server

    monkeypatch.setattr(server, "_admin_auth", lambda key: None)
    monkeypatch.setattr(server, "JOBS", {})
    monkeypatch.setattr(server, "ADD_ACCOUNT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(server, "ADD_SEM_HOLDER", {"what": ""})
    monkeypatch.setattr(server, "pool", Mock(accounts=[]))
    monkeypatch.setattr(server, "validate_proxy_ids", lambda ids: ids)
    monkeypatch.setattr(server, "get_account_proxy", lambda name: None)
    monkeypatch.setattr(server, "set_account_proxy", Mock())
    monkeypatch.setattr(server.cred_store, "store", Mock(side_effect=AssertionError))
    monkeypatch.setenv("DISPLAY", ":mock")
    return server


def test_headless_linux_rejects_before_job(srv, monkeypatch):
    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DOLA_DOUBAO_QR_HEADLESS", raising=False)
    # 默认无头模式支持无桌面 Linux 直接在网页面板展示二维码。
    assert "unavailable" not in srv._login_catalog()["doubao"]["methods"]["qr"]
    # 显式关闭无头模式时，无图形桌面的 Linux 仍拒绝创建任务。
    monkeypatch.setenv("DOLA_DOUBAO_QR_HEADLESS", "0")
    method = srv._login_catalog()["doubao"]["methods"]["qr"]
    assert "图形桌面" in method["unavailable"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(srv.admin_account_add(srv.AccountAdd(name="sample", site="doubao", login_method="qr")))
    assert exc.value.status_code == 409
    assert not srv.JOBS and "sample" not in srv.LOGIN_TASKS
    monkeypatch.setenv("WAYLAND_DISPLAY", "mock")
    assert "unavailable" not in srv._login_catalog()["doubao"]["methods"]["qr"]


@pytest.mark.parametrize("fields", [
    {"site": "dola", "login_method": "qr"},
    {"site": "doubao", "email": "user@example.invalid"},
    {"site": "doubao", "login_method": "apple", "password": "x"},
    {"site": "doubao", "login_method": "qr", "cookie_skip_verify": True},
    {"site": "doubao", "login_method": "qr", "cookies": "[]"},
    {"site": "doubao", "login_method": "cookie", "cookies": '[{"name":"a","value":"x","domain":".dola.com"}]'},
    {"site": "dola", "cookies": '[{"name":"a","value":"x","domain":".doubao.com"}]'},
])
def test_incompatible_method_rejected_before_job(srv, fields):
    with pytest.raises(HTTPException) as error:
        asyncio.run(srv.admin_account_add(srv.AccountAdd(name="newqr", **fields)))
    assert error.value.status_code == 400
    assert not srv.JOBS


@pytest.mark.parametrize("site", ["dola", "doubao"])
def test_single_site_cookie_bundle(site):
    from dola_pool.identity.cookie_login import validate_cookie_site

    entry = {"name": "test", "value": "dummy", "domain": f"www.{site}.com"}
    validate_cookie_site({"cookies": [entry]}, site)
    other = "dola" if site == "doubao" else "doubao"
    with pytest.raises(ValueError):
        validate_cookie_site([entry, {**entry, "domain": f".{other}.com"}], site)
    with pytest.raises(ValueError):
        validate_cookie_site([{**entry, "domain": f"{site}.com.example.org"}], site)


@pytest.mark.parametrize("verified", [True, False])
def test_qr_add_uses_cookie_verification(srv, monkeypatch, verified):
    cookies = [{"name": "sessionid", "domain": ".doubao.com", "value": "private-test"}]
    bind = Mock()
    monkeypatch.setattr(srv, "bind_selected_proxy", bind)
    monkeypatch.setattr(srv, "import_cookie_account", AsyncMock(return_value={"verified": verified}))

    async def login(name, stage):
        bind.assert_called_once_with(name, "proxy1")
        stage("等待扫码")
        assert srv.JOBS[name]["stage"] == "等待扫码"
        return cookies

    monkeypatch.setattr(srv, "doubao_login_flow", login)

    async def run():
        result = await srv.admin_account_add(srv.AccountAdd(
            name="newqr", site="doubao", login_method="qr", proxy_id="proxy1"))
        assert result["job"] == "running"
        async with asyncio.timeout(3):
            while srv.JOBS["newqr"]["status"] == "running":
                await asyncio.sleep(0.01)

    asyncio.run(run())
    assert srv.JOBS["newqr"]["status"] == "success"
    assert "private-test" not in json.dumps(srv.JOBS)
    srv.import_cookie_account.assert_awaited_once_with("newqr", cookies, require_login=True)
    srv.pool.set_source.assert_called_once_with("newqr", "cookie")
    srv.pool.set_login_status.assert_called_once_with("newqr", verified)


def test_closed_window_does_not_add_account(srv, monkeypatch):
    from dola_pool.identity.doubao_login import WindowClosed

    monkeypatch.setattr(srv, "doubao_login_flow", AsyncMock(side_effect=WindowClosed("已取消")))
    monkeypatch.setattr(srv, "bind_selected_proxy", Mock())
    async def add():
        await srv.admin_account_add(srv.AccountAdd(name="newqr", site="doubao", login_method="qr", proxy_id="p1"))
        await srv.LOGIN_TASKS["newqr"]
    asyncio.run(add())
    srv.set_account_proxy.assert_called_once_with("newqr", None)
    assert "newqr" not in srv.JOBS
    assert "newqr" not in srv.LOGIN_TASKS
    srv.pool.ensure_account.assert_not_called()
    assert not srv.ADD_ACCOUNT_SEM.locked()


def test_wait_for_confirmation(monkeypatch):
    from dola_pool.identity import doubao_login

    cookies = [{"name": "sessionid", "value": "test"}]
    context = SimpleNamespace(pages=[object()], cookies=AsyncMock(side_effect=[[], cookies]))
    monkeypatch.setattr(doubao_login.asyncio, "sleep", AsyncMock())
    assert asyncio.run(doubao_login._wait_for_login(context)) == cookies
    context.cookies.assert_called_with(doubao_login.DOUBAO_CHAT)
    context.pages.clear()
    with pytest.raises(doubao_login.DoubaoLoginError):
        asyncio.run(doubao_login._wait_for_login(context))


def test_delayed_dialog_retries_then_leaves_user_in_control(monkeypatch):
    from dola_pool.identity import doubao_login

    cookies = [{"name": "sessionid", "value": "test"}]
    context = SimpleNamespace(pages=[object()], cookies=AsyncMock(side_effect=[[], [], [], [], cookies]))
    prompt = AsyncMock(side_effect=[False, False, True])
    monkeypatch.setattr(doubao_login, "_try_login_dialog", prompt)
    monkeypatch.setattr(doubao_login.asyncio, "sleep", AsyncMock())
    messages = []
    assert asyncio.run(doubao_login._wait_for_login(context, object(), messages.append)) == cookies
    assert prompt.await_count == 3
    assert len(messages) == 2 and "等待" in messages[0] and "已打开" in messages[1]


def test_missing_dialog_still_permits_manual_login(monkeypatch):
    from dola_pool.identity import doubao_login

    cookies = [{"name": "sessionid", "value": "test"}]
    context = SimpleNamespace(pages=[object()], cookies=AsyncMock(side_effect=[[], cookies]))
    prompt = AsyncMock(return_value=False)
    monkeypatch.setattr(doubao_login, "_try_login_dialog", prompt)
    monkeypatch.setattr(doubao_login, "OPEN_DIALOG_SECONDS", 0)
    monkeypatch.setattr(doubao_login.asyncio, "sleep", AsyncMock())
    messages = []
    page = object()
    assert asyncio.run(doubao_login._wait_for_login(context, page, messages.append)) == cookies
    prompt.assert_awaited_once_with(page, click_login=False)
    assert all("已打开" not in message for message in messages)


def test_login_dialog_handles_promo_and_narrow_layout():
    import subprocess
    import sys
    from pathlib import Path

    # 全量用例会替换浏览器模块，独立进程保证这里使用真实 Chromium。
    harness = Path(__file__).with_name("doubao_dialog_harness.py")
    result = subprocess.run([sys.executable, "-X", "utf8", str(harness)],
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    if result.returncode == 77:
        pytest.skip("Chromium is not installed")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("cause", "message"), [
    ("net::ERR_PROXY_CONNECTION_FAILED", "代理连接失败"),
    ("net::ERR_TUNNEL_CONNECTION_FAILED", "代理连接失败"),
    ("net::ERR_NAME_NOT_RESOLVED", "无法加载豆包登录页"),
    ("net::ERR_CONNECTION_TIMED_OUT", "等待豆包首页响应超时"),
    ("net::ERR_CERT_AUTHORITY_INVALID", "HTTPS 安全连接失败"),
    ("Target page, context or browser has been closed", "窗口已关闭"),
    (407, "代理认证失败"),
    (503, "HTTP 503"),
])
def test_qr_navigation_errors_are_safe_and_specific(monkeypatch, tmp_path, cause, message):
    from dola_pool.identity import doubao_login
    from dola_pool.network.account_transport import redact_error

    monkeypatch.chdir(tmp_path)
    proxy = {"server": "http://example.invalid:7890"}
    monkeypatch.setattr(doubao_login, "proxy_kwargs_for", lambda name: proxy)
    goto = AsyncMock()
    if isinstance(cause, int):
        goto.return_value = SimpleNamespace(status=cause)
    else:
        goto.side_effect = RuntimeError(f"{cause} https://example.invalid/private-test")

    @asynccontextmanager
    async def window(platform, selected):
        assert selected is proxy
        yield SimpleNamespace(new_page=AsyncMock(return_value=SimpleNamespace(goto=goto)))

    monkeypatch.setattr(doubao_login, "login_window", window)
    stage = Mock()
    error = doubao_login.WindowClosed if message == "窗口已关闭" else doubao_login.DoubaoLoginError
    with pytest.raises(error, match=message) as exc:
        asyncio.run(doubao_login.doubao_login_flow("acc1", stage))
    assert "private-test" not in str(exc.value)
    assert "[REDACTED]" not in redact_error(exc.value)
    goto.assert_awaited_once()
    stage.assert_not_called()


@pytest.mark.parametrize("second_ok", [True, False])
def test_first_response_retries_once_on_same_page(second_ok):
    from dola_pool.identity import doubao_login

    failed = RuntimeError("net::ERR_EMPTY_RESPONSE https://example.invalid/private-test")
    page = SimpleNamespace(goto=AsyncMock(side_effect=[
        failed, SimpleNamespace(status=200) if second_ok else failed,
    ]))
    messages = []
    run = doubao_login._open_login(page, messages.append, via_proxy=True)
    if second_ok:
        asyncio.run(run)
    else:
        with pytest.raises(doubao_login.DoubaoLoginError, match="当前代理.*ERR_EMPTY_RESPONSE") as error:
            asyncio.run(run)
        assert "private-test" not in str(error.value)
    assert len(messages) == 1 and "原线路" in messages[0]
    first, second = page.goto.await_args_list
    assert first.args == second.args == (doubao_login.DOUBAO_CHAT,)
    assert first.kwargs["wait_until"] == second.kwargs["wait_until"] == "commit"
    assert 0 < second.kwargs["timeout"] <= first.kwargs["timeout"] <= 15000


def test_panel_qr_image_streamed_refreshed_and_cleared(srv, monkeypatch):
    import base64
    from fastapi import Response

    cookies = [{"name": "sessionid", "domain": ".doubao.com", "value": "private-qr"}]
    png1 = b"\x89PNG\r\n\x1a\nqr-v1"
    png2 = b"\x89PNG\r\n\x1a\nqr-v2"
    url1 = "data:image/png;base64," + base64.b64encode(png1).decode("ascii")
    url2 = "data:image/png;base64," + base64.b64encode(png2).decode("ascii")
    ready = asyncio.Event()
    finish = asyncio.Event()
    refreshed = asyncio.Event()

    async def fake_flow(name, stage, *, on_qr=None, refresh_requested=None):
        assert on_qr is not None and refresh_requested is not None
        on_qr(url1)
        stage("请用豆包或飞书 App 扫描下方二维码并确认登录")
        ready.set()
        while not refresh_requested():
            await asyncio.sleep(0.01)
        on_qr(url2)
        refreshed.set()
        await finish.wait()
        return cookies

    monkeypatch.setattr(srv, "doubao_login_flow", fake_flow)
    monkeypatch.setattr(srv, "bind_selected_proxy", Mock())
    monkeypatch.setattr(srv, "import_cookie_account", AsyncMock(return_value={"verified": True}))

    async def scenario():
        await srv.admin_account_add(srv.AccountAdd(name="panelqr", site="doubao", login_method="qr"))
        await asyncio.wait_for(ready.wait(), timeout=2)
        resp = Response()
        payload = await srv.admin_jobs(response=resp)
        assert resp.headers["Cache-Control"] == "no-store, private"
        assert payload["jobs"]["panelqr"]["qr_image"] == url1
        await srv.admin_login_refresh("panelqr")
        await asyncio.wait_for(refreshed.wait(), timeout=2)
        assert srv.JOBS["panelqr"]["qr_image"] == url2
        finish.set()
        await srv.LOGIN_TASKS["panelqr"]

    asyncio.run(scenario())
    assert srv.JOBS["panelqr"]["status"] == "success"
    assert srv.JOBS["panelqr"]["qr_image"] is None
    assert "private-qr" not in json.dumps(srv.JOBS)


def test_wait_for_login_captures_deduplicates_and_refreshes_qr(monkeypatch):
    from dola_pool.identity import doubao_login

    cookies = [{"name": "sessionid", "value": "test"}]
    png1 = b"\x89PNG\r\n\x1a\nfirst"
    png2 = b"\x89PNG\r\n\x1a\nsecond"
    # 轮次：1 首次截图 png1，2 相同截图跳过推送，3 收到手动刷新请求 -> 截图 png2，4 登录成功
    context = SimpleNamespace(pages=[object()], cookies=AsyncMock(side_effect=[[], [], [], cookies]))
    page = SimpleNamespace(locator=Mock())
    monkeypatch.setattr(doubao_login, "_try_login_dialog", AsyncMock(return_value=True))
    monkeypatch.setattr(doubao_login, "_capture_qr_image", AsyncMock(side_effect=[png1, png1, png2]))
    refresh_mock = AsyncMock(side_effect=["", "", "clicked", ""])
    monkeypatch.setattr(doubao_login, "_refresh_qr", refresh_mock)
    monkeypatch.setattr(doubao_login, "_is_qr_scanned", AsyncMock(return_value=False))
    monkeypatch.setattr(doubao_login, "QR_POLL_SECONDS", 0.0)
    monkeypatch.setattr(doubao_login.asyncio, "sleep", AsyncMock())

    qr_updates = []
    messages = []
    refresh_flags = iter([False, False, True, False])
    result = asyncio.run(doubao_login._wait_for_login(
        context, page, messages.append,
        on_qr=qr_updates.append,
        refresh_requested=lambda: next(refresh_flags, False),
    ))
    assert result == cookies
    assert len(qr_updates) == 2
    assert qr_updates[0].startswith("data:image/png;base64,")
    assert qr_updates[0] != qr_updates[1]
    assert any("刷新" in m for m in messages)
    assert any("扫描下方二维码" in m for m in messages)


def test_doubao_login_flow_passes_headless_flag(monkeypatch, tmp_path):
    from dola_pool.identity import doubao_login

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doubao_login, "proxy_kwargs_for", lambda name: None)
    seen = []

    @asynccontextmanager
    async def fake_window(platform, selected, *, headless=False):
        seen.append(headless)
        page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=200)))
        yield SimpleNamespace(new_page=AsyncMock(return_value=page), pages=[page],
                              cookies=AsyncMock(return_value=[{"name": "sessionid", "value": "ok"}]))

    monkeypatch.setattr(doubao_login, "login_window", fake_window)
    monkeypatch.delenv("DOLA_DOUBAO_QR_HEADLESS", raising=False)
    asyncio.run(doubao_login.doubao_login_flow("acc_h1", Mock()))
    monkeypatch.setenv("DOLA_DOUBAO_QR_HEADLESS", "0")
    asyncio.run(doubao_login.doubao_login_flow("acc_h2", Mock()))
    assert seen == [True, False]


def test_doubao_platform_aligns_user_agent_and_timezone():
    from dola_pool.identity.login.platforms import DOUBAO
    from dola_pool.identity.login.runtime import _native_chrome_ua

    assert DOUBAO.timezone == "Asia/Shanghai"
    ua = _native_chrome_ua("134.0.6998.16")
    assert "Chrome/134.0.6998.16" in ua
    assert "HeadlessChrome" not in ua


def test_login_window_passes_platform_user_agent_and_timezone(monkeypatch):
    import sys
    import types
    from dola_pool.identity.login.platforms import DOUBAO
    from dola_pool.identity.login.runtime import login_window

    captured = {}

    class FakeBrowser:
        version = "134.0.6998.16"

        async def new_context(self, **kwargs):
            captured["context"] = kwargs
            return SimpleNamespace()

        async def close(self):
            captured["closed"] = True

    class FakeChromium:
        async def launch(self, **kwargs):
            captured["launch"] = kwargs
            return FakeBrowser()

    @asynccontextmanager
    async def fake_pw():
        yield SimpleNamespace(chromium=FakeChromium())

    fake_mod = types.ModuleType("patchright.async_api")
    fake_mod.async_playwright = fake_pw
    monkeypatch.setitem(sys.modules, "patchright.async_api", fake_mod)

    async def scenario():
        async with login_window(DOUBAO, {"server": "http://127.0.0.1:7890"}, headless=True):
            pass

    asyncio.run(scenario())
    assert captured["launch"]["headless"] is True
    assert "Chrome/134.0.6998.16" in captured["context"]["user_agent"]
    assert "HeadlessChrome" not in captured["context"]["user_agent"]
    assert captured["context"]["timezone_id"] == "Asia/Shanghai"
    assert captured["context"]["locale"] == "zh-CN"
    assert captured["closed"] is True


def test_collect_settled_cookies_waits_for_full_doubao_bundle(monkeypatch):
    from dola_pool.identity import doubao_login

    initial = [{"name": "sessionid", "value": "sid1", "domain": ".doubao.com"}]
    partial = [
        {"name": "sessionid", "value": "sid1", "domain": ".doubao.com"},
        {"name": "s_v_web_id", "value": "verify_abc", "domain": ".doubao.com"},
        {"name": "unrelated", "value": "x", "domain": ".example.com"},
    ]
    complete = [
        {"name": "sessionid", "value": "sid1", "domain": ".doubao.com"},
        {"name": "sessionid_ss", "value": "sid1", "domain": ".doubao.com"},
        {"name": "s_v_web_id", "value": "verify_abc", "domain": ".doubao.com"},
        {"name": "ttwid", "value": "ttwid1", "domain": ".doubao.com"},
        {"name": "unrelated", "value": "x", "domain": ".example.com"},
    ]
    context = SimpleNamespace(cookies=AsyncMock(side_effect=[partial, complete]))
    page = SimpleNamespace(wait_for_load_state=AsyncMock())
    monkeypatch.setattr(doubao_login, "SETTLE_MIN_SECONDS", 0.0)
    monkeypatch.setattr(doubao_login, "SETTLE_MAX_SECONDS", 2.0)
    monkeypatch.setattr(doubao_login.asyncio, "sleep", AsyncMock())
    messages = []

    result = asyncio.run(doubao_login._collect_settled_cookies(context, page, initial, notify=messages.append))
    names = {c["name"] for c in result}
    assert {"sessionid", "sessionid_ss", "s_v_web_id", "ttwid"} <= names
    assert "unrelated" not in names
    assert page.wait_for_load_state.await_count == 1
    assert any("同步完整登录态" in m for m in messages)


def test_normalize_qr_data_url_accepts_raw_and_prefixed_png_only():
    import base64
    from dola_pool.identity.doubao_login import _normalize_qr_data_url

    raw_png = b"\x89PNG\r\n\x1a\nfake-qr-bytes"
    b64 = base64.b64encode(raw_png).decode("ascii")
    expected = "data:image/png;base64," + b64
    assert _normalize_qr_data_url(b64) == expected
    assert _normalize_qr_data_url(expected) == expected
    assert _normalize_qr_data_url(base64.b64encode(b"not-a-png").decode("ascii")) is None
    assert _normalize_qr_data_url("javascript:alert(1)") is None


def test_network_qr_hook_pushes_official_png_and_scan_status_without_screenshot(monkeypatch):
    import base64
    from dola_pool.identity import doubao_login

    raw_png = b"\x89PNG\r\n\x1a\nofficial-qr"
    b64 = base64.b64encode(raw_png).decode("ascii")
    listeners = {}

    class FakePage:
        def on(self, event, cb):
            listeners[event] = cb

    page = FakePage()
    qr_state = {}
    doubao_login._attach_qr_network_hooks(page, qr_state)

    async def scenario():
        listeners["response"](SimpleNamespace(
            url="https://accounts.doubao.com/passport/web/get_qrcode/?aid=497858",
            status=200,
            json=AsyncMock(return_value={"data": {"qrcode": b64, "token": "t1"}}),
        ))
        listeners["response"](SimpleNamespace(
            url="https://accounts.doubao.com/passport/web/check_qrconnect/?aid=497858",
            status=200,
            json=AsyncMock(return_value={"data": {"status": "2"}}),
        ))
        await asyncio.sleep(0)
        assert qr_state["data_url"] == "data:image/png;base64," + b64
        assert qr_state["status"] == "2"

        cookies = [{"name": "sessionid", "value": "ok", "domain": ".doubao.com"}]
        context = SimpleNamespace(pages=[page], cookies=AsyncMock(side_effect=[[], cookies]))
        monkeypatch.setattr(doubao_login, "_try_login_dialog", AsyncMock(return_value=True))
        monkeypatch.setattr(doubao_login, "_capture_qr_image", AsyncMock(side_effect=AssertionError("不应回退截图")))
        monkeypatch.setattr(doubao_login.asyncio, "sleep", AsyncMock())
        qrs, msgs = [], []
        got = await doubao_login._wait_for_login(
            context, page, msgs.append, on_qr=qrs.append, qr_state=qr_state
        )
        assert got == cookies
        assert qrs == ["data:image/png;base64," + b64]
        assert any("已扫码" in m for m in msgs)

    asyncio.run(scenario())
