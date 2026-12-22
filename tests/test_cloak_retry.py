"""5/10 秒浏览器提交被 710022002 拒绝时，改用 CloakBrowser 重试一次（2026-11-08）。"""
from contextlib import asynccontextmanager
from pathlib import Path
import os
import time

import pytest

from dola_pool.automation import cloak_retry
import config
from dola_pool.automation import video_worker_ui as ui
from test_task_deadline import _run


# ---------- 什么时候重试 ----------

@pytest.fixture
def retry_ready(monkeypatch):
    monkeypatch.setattr(config, "CLOAK_RETRY", True)
    monkeypatch.setattr(cloak_retry, "find_spec", lambda name: object())
    from dola_pool.network import account_transport
    monkeypatch.setattr(account_transport, "http_proxy", lambda account: "http://127.0.0.1:1")
    monkeypatch.setattr(account_transport.proxy_store, "binding_disabled", lambda account: False)
    monkeypatch.setattr(account_transport.proxy_store, "get_account_proxy", lambda account: None)


def test_retry_ready_when_cloak_installed_and_proxy_bound(retry_ready):
    assert cloak_retry.unavailable_reason("acc1", 10) == ""
    assert cloak_retry.unavailable_reason("acc1", None) == ""


def test_no_retry_when_switched_off(retry_ready, monkeypatch):
    monkeypatch.setattr(config, "CLOAK_RETRY", False)
    assert "DOLA_CLOAK_RETRY" in cloak_retry.unavailable_reason("acc1", 10)


def test_explicit_diagnostics_do_not_depend_on_auto_retry_switch(retry_ready, monkeypatch):
    monkeypatch.setattr(config, "CLOAK_RETRY", False)
    assert cloak_retry.runtime_unavailable_reason("acc1", 10) == ""
    assert "30 秒" in cloak_retry.runtime_unavailable_reason("acc1", 30)


def test_no_retry_for_30s(retry_ready):
    assert "30 秒" in cloak_retry.unavailable_reason("acc1", 30)


def test_no_retry_without_cloakbrowser(retry_ready, monkeypatch):
    monkeypatch.setattr(cloak_retry, "find_spec", lambda name: None)
    assert "未安装" in cloak_retry.unavailable_reason("acc1", 10)


def test_retry_allows_an_account_with_no_binding(retry_ready, monkeypatch):
    from dola_pool.network import account_transport
    monkeypatch.setattr(account_transport, "http_proxy", lambda account: None)
    assert cloak_retry.unavailable_reason("acc1", 10) == ""


def test_no_retry_when_proxy_lookup_refuses(retry_ready, monkeypatch):
    from dola_pool.network import account_transport

    def refuse(account):
        raise RuntimeError("账号绑定的代理已停用，禁止直连")
    monkeypatch.setattr(account_transport, "http_proxy", refuse)
    assert "禁止直连" in cloak_retry.unavailable_reason("acc1", 10)


# ---------- generate_video：先 patchright，被拒再 CloakBrowser ----------

class _Playwright:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Context:
    def __init__(self, name):
        self.name = name
        self.closed = False

    async def close(self):
        self.closed = True


@pytest.fixture
def browsers(monkeypatch, tmp_path):
    """记录每次在哪个浏览器里提交；outcomes 按顺序给出每次的结果（异常或返回值）。"""
    monkeypatch.setattr(config, "UI_FAILURE_SHOT_DIR", str(tmp_path / "shots"))
    state = {"contexts": [], "outcomes": [], "cloak_opened": 0, "progress": [], "retries": 0, "args": []}

    async def launch(p, account, headless=None, use_extension=False):
        context = _Context("patchright")
        state["contexts"].append(context)
        return context

    @asynccontextmanager
    async def cloak(account, use_extension):
        state["cloak_opened"] += 1
        context = _Context("cloak")
        state["contexts"].append(context)
        try:
            yield context
        finally:
            context.closed = True

    async def submit(context, *args):
        state["args"].append(args)
        outcome = state["outcomes"].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return dict(outcome, browser=context.name)

    monkeypatch.setattr(ui, "async_playwright", _Playwright)
    monkeypatch.setattr(ui, "launch_account_context", launch)
    monkeypatch.setattr(ui, "_submit_and_poll", submit)
    monkeypatch.setattr(cloak_retry, "cloak_context", cloak)
    monkeypatch.setattr(cloak_retry, "unavailable_reason", lambda account, duration: "")
    monkeypatch.setattr(cloak_retry, "runtime_unavailable_reason", lambda account, duration: "")
    return state


def _generate(state, duration=10, **kwargs):
    def on_poll(now, **fields):
        if fields.get("progress"):
            state["progress"].append(fields["progress"])

    def on_retry():
        state["retries"] += 1
    return _run(ui.generate_video("acc1", "猫", "9:16", duration, on_poll=on_poll, on_retry=on_retry, **kwargs))


def test_explicit_upstream_rejection_is_not_retried_in_cloakbrowser(browsers):
    browsers["outcomes"] = [ui.SubmitRejectedError("Dola 明确返回 710022002")]
    with pytest.raises(ui.SubmitRejectedError):
        _generate(browsers)
    assert [c.name for c in browsers["contexts"]] == ["patchright"]
    assert browsers["cloak_opened"] == 0 and browsers["retries"] == 0


def test_success_in_patchright_never_opens_cloakbrowser(browsers):
    browsers["outcomes"] = [{"video_url": "v"}]
    assert _generate(browsers)["browser"] == "patchright"
    assert browsers["cloak_opened"] == 0 and browsers["retries"] == 0


@pytest.mark.parametrize("error", [
    ui.RiskControlError("滑块 3 次未通过"),
    ui.LoginExpiredError("acc1 登录态失效"),
    TimeoutError("30s 未拿到 conversation_id"),
])
def test_other_failures_are_not_retried(browsers, error):
    browsers["outcomes"] = [error]
    with pytest.raises(type(error)):
        _generate(browsers)
    assert browsers["cloak_opened"] == 0


def test_no_retry_when_unavailable(browsers, monkeypatch):
    monkeypatch.setattr(cloak_retry, "unavailable_reason", lambda account, duration: "未安装 CloakBrowser")
    browsers["outcomes"] = [ui.SubmitRejectedError("Dola 明确返回 HTTP 403")]
    with pytest.raises(ui.SubmitRejectedError):
        _generate(browsers)
    assert browsers["cloak_opened"] == 0 and browsers["retries"] == 0


def test_logout_without_explicit_code_is_unconfirmed():
    assert "710022002" not in ui.UNCONFIRMED_SUBMISSION_NOTE
    assert issubclass(ui.SubmissionUnconfirmedError, TimeoutError)


@pytest.mark.parametrize("raw,expected", [
    ("dola 返回错误 710022002：访问频繁", "710022002"),
    ("HTTP 401", "认证失效"),
    ("HTTP 403", "403"),
    ("HTTP 429", "429"),
])
def test_only_explicit_upstream_rejections_receive_codes(raw, expected):
    assert expected in ui._confirmed_rejection(raw)


def test_unknown_logout_is_not_labeled_as_rate_limit():
    assert ui._confirmed_rejection("退出登录") == ""


def test_rejection_counts_as_upstream_throttle():
    # 只有明确收到上游错误码才记为限流。页面 logout 本身不能证明 710022002。
    from dola_pool.scheduling import browser_pool
    assert browser_pool.classify_upstream_failure("Dola 明确返回 710022002") == "transient"
    assert browser_pool.classify_upstream_failure(ui.UNCONFIRMED_SUBMISSION_NOTE) != "transient"


# ---------- _submit_and_poll：发送后拦下退出登录并判为被拒 ----------

class _Request:
    def __init__(self, url, resource_type="fetch"):
        self.url = url
        self.resource_type = resource_type


class _Route:
    def __init__(self, request):
        self.request = request
        self.aborted = self.continued = False

    async def abort(self):
        self.aborted = True

    async def continue_(self):
        self.continued = True


class _Box:
    async def click(self):
        pass


class _Keyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, key):
        # dola 拒绝后页面自己调退出登录
        if key == "Enter" and self.page.reject_on_send:
            self.page.routes += await self.page.context.fire("https://www.dola.com/passport/web/logout/")


class _Page:
    def __init__(self, context, reject_on_send):
        self.context = context
        self.reject_on_send = reject_on_send
        self.url = "https://www.dola.com/chat/local_1"
        self.keyboard = _Keyboard(self)
        self.routes = []

    async def goto(self, *a, **k):
        pass

    async def wait_for_timeout(self, ms):
        pass

    def get_by_text(self, *a, **k):
        raise RuntimeError("没有模型按钮")

    async def query_selector(self, selector):
        return _Box()

    async def screenshot(self, **k):
        pass


class _RoutingContext:
    def __init__(self, reject_on_send):
        self.handlers = []
        self.pages = [_Page(self, reject_on_send)]

    async def cookies(self, url):
        return []

    async def route(self, pattern, handler):
        self.handlers.append((pattern, handler))

    async def fire(self, url):
        routes = []
        for pattern, handler in self.handlers:
            if pattern.search(url):
                route = _Route(_Request(url))
                routes.append(route)
                await handler(route)
        return routes


class _Replies:
    unsent = None
    last_explicit_error = ""

    def __init__(self, *a):
        pass

    def start(self):
        pass

    async def settle(self, seconds=2):
        pass

    def acknowledged(self):
        return False

    async def unsent_reason(self):
        return _Replies.unsent

    async def close(self):
        pass


@pytest.fixture
def quiet_page(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "UI_FAILURE_SHOT_DIR", str(tmp_path / "shots"))
    async def nothing(*a, **k):
        return None
    for name in ("dismiss_popups", "ensure_login_stable", "_preflight_balance",
                 "enter_video_mode", "type_prompt"):
        monkeypatch.setattr(ui, name, nothing)
    monkeypatch.setattr(ui, "raise_if_region_restricted", lambda page, account: None)
    monkeypatch.setattr(ui, "find_captcha_frame", lambda page: None)
    monkeypatch.setattr(ui, "BrowserReplies", _Replies)

    async def logged_in(page):
        return False
    monkeypatch.setattr(ui, "is_logged_out", logged_in)
    from dola_pool.automation import browser_video_params
    monkeypatch.setattr(browser_video_params, "select_video_parameters", nothing)


def _submit(context):
    return _run(ui._submit_and_poll(context, "acc1", "猫", "9:16", 10, 60, "seedance_v2.0",
                                    None, None, None, None))


def test_logout_after_send_without_explicit_response_is_unconfirmed(quiet_page):
    context = _RoutingContext(reject_on_send=True)
    with pytest.raises(ui.SubmissionUnconfirmedError) as exc:
        _submit(context)
    assert "提交结果未确认" in str(exc.value)
    assert "710022002" not in str(exc.value)
    page = context.pages[0]
    assert page.routes and all(r.aborted and not r.continued for r in page.routes)


def test_without_rejection_waits_for_conversation_as_before(quiet_page):
    context = _RoutingContext(reject_on_send=False)
    with pytest.raises(ui.SubmissionUnconfirmedError, match="提交结果未确认"):
        _submit(context)


def test_send_failure_on_page_switches_account_without_cloak(quiet_page, monkeypatch):
    monkeypatch.setattr(_Replies, "unsent", "HTTP 500")
    with pytest.raises(ui.SendFailedError, match="未提交生成"):
        _submit(_RoutingContext(reject_on_send=False))


# ---------- 管理员显式首次诊断：只开一次 CloakBrowser，不接管原自动重试 ----------

def test_explicit_cloak_runs_once_and_closes(browsers):
    browsers["outcomes"] = [{"video_url": "v"}]
    result = _generate(browsers, browser_runtime="cloak")
    assert result["browser"] == "cloak"
    assert [c.name for c in browsers["contexts"]] == ["cloak"]
    assert browsers["cloak_opened"] == 1 and browsers["retries"] == 0
    assert browsers["contexts"][0].closed
    assert browsers["args"][0][-1] == "cloak"


@pytest.mark.parametrize("error", [
    ui.SubmitRejectedError("Dola 明确返回 710022002"),
    ui.SubmissionUnconfirmedError("提交结果未确认"),
])
def test_explicit_cloak_never_replays_a_failed_attempt(browsers, error):
    browsers["outcomes"] = [error]
    with pytest.raises(type(error)):
        _generate(browsers, browser_runtime="cloak")
    assert [c.name for c in browsers["contexts"]] == ["cloak"]
    assert browsers["cloak_opened"] == 1 and browsers["retries"] == 0
    assert browsers["contexts"][0].closed


def test_explicit_cloak_unavailable_does_not_open_a_browser(browsers, monkeypatch):
    monkeypatch.setattr(cloak_retry, "runtime_unavailable_reason", lambda account, duration: "未安装 CloakBrowser")
    with pytest.raises(ui.PreSubmissionParametersError, match="尚未提交生成"):
        _generate(browsers, browser_runtime="cloak")
    assert browsers["contexts"] == [] and browsers["cloak_opened"] == 0


@pytest.mark.parametrize("kwargs", [
    {"duration": 30, "browser_runtime": "cloak"},
    {"duration": 10, "browser_runtime": "cloak", "reference_image_paths": ["ref.png"]},
    {"duration": 10, "browser_runtime": "chromium"},
])
def test_explicit_cloak_rejects_unsupported_shape_before_launch(browsers, kwargs):
    expected = ValueError if kwargs["browser_runtime"] == "chromium" else ui.PreSubmissionParametersError
    with pytest.raises(expected):
        _generate(browsers, **kwargs)
    assert browsers["contexts"] == [] and browsers["cloak_opened"] == 0


class _ShotPage:
    def __init__(self, error=None):
        self.error = error

    async def screenshot(self, path):
        if self.error:
            raise self.error
        Path(path).write_bytes(b"png")


def test_failure_shot_is_bounded_sanitized_and_redacts_errors(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "shots"
    folder.mkdir()
    monkeypatch.setattr(config, "UI_FAILURE_SHOT_DIR", str(folder))
    old = folder / "000-old.png"
    old.write_bytes(b"old")
    ancient = 1_700_000_000
    now = time.time()
    os.utime(old, (ancient, ancient))
    for i in range(105):
        p = folder / f"prior-{i:03}.png"
        p.write_bytes(b"x")
        os.utime(p, (now - 200 + i, now - 200 + i))
    saved = _run(ui._save_submission_failure_shot("acc/57", _ShotPage(), "cloak"))
    target = Path(saved)
    assert target.exists() and target.parent == folder
    assert "acc_57" in target.name and target.name.endswith("-cloak.png")
    assert not old.exists()
    assert len(list(folder.glob("*.png"))) == ui.UI_FAILURE_SHOT_KEEP
    assert _run(ui._save_submission_failure_shot(
        "acc57", _ShotPage(RuntimeError("super-secret-cookie-value")), "cloak")) == ""
    output = capsys.readouterr().out
    assert "RuntimeError" in output and "super-secret-cookie-value" not in output
