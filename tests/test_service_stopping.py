"""服务停止时浏览器随之被关：页面报错按中断处理，任务留在队列里等重启后接着等。

线上 2026-12-03：B 的系统自动更新 7 秒内连续重启号池两次。第一次重启后任务接着等
原会话；第二次 systemd 把 SIGTERM 同时发给浏览器，页面先报 `Page.goto: net::ERR_ABORTED`，
任务被记成失败，而 Dola 那边视频已经在生成。
"""
from __future__ import annotations

import asyncio
import signal
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from dola_pool.core import service_state


@pytest.fixture(autouse=True)
def _stubs():
    sys.modules.setdefault("patchright", types.ModuleType("patchright"))
    pa = types.ModuleType("patchright.async_api")

    def _no(*_a, **_k):
        raise RuntimeError("stub")

    pa.async_playwright = _no
    sys.modules.setdefault("patchright.async_api", pa)
    service_state.reset()
    yield
    service_state.reset()


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class BrowserPool:
    """浏览器登录号：续等走 pool.resume_video。"""

    def __init__(self, error: BaseException):
        self.error = error
        self.calls = 0

    def is_pure_account(self, name):
        return False

    async def resume_video(self, *a, **k):
        self.calls += 1
        raise self.error


def _server(tmp_path, monkeypatch, pool):
    import server as server_mod
    from dola_pool.tasks import store as store_mod
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(tmp_path / "dl"))
    (tmp_path / "dl").mkdir(exist_ok=True)
    monkeypatch.setattr(server_mod, "pool", pool)
    monkeypatch.setattr(server_mod, "store", store_mod.TaskStore(str(tmp_path / "tasks.db")))
    server_mod.store.create("test_r", "seedance-2.0-fast", "p", "16:9", 5)
    server_mod.store.update("test_r", status="queued", account="acc136", conversation_id="conv136",
                            deadline_at=time.time() + 3600)
    return server_mod


def test_guard_turns_browser_errors_into_an_interruption_while_stopping():
    async def broken():
        raise RuntimeError("Page.goto: net::ERR_ABORTED")

    service_state.mark_stopping()
    with pytest.raises(service_state.ServiceStopping) as caught:
        _run(service_state.guard(broken()))
    assert isinstance(caught.value, asyncio.CancelledError)
    assert isinstance(caught.value.__cause__, RuntimeError)


def test_guard_leaves_errors_alone_while_running():
    async def broken():
        raise RuntimeError("Page.goto: net::ERR_ABORTED")

    with pytest.raises(RuntimeError):
        _run(service_state.guard(broken()))


def test_signal_marker_sets_the_flag_and_still_calls_the_previous_handler():
    seen = []
    original = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, lambda signum, frame: seen.append(signum))
        assert service_state.install_signal_marker()
        assert service_state.install_signal_marker() is False      # 重复安装不叠加
        handler = signal.getsignal(signal.SIGTERM)
        assert getattr(handler, "_dola_marks_stopping", False)
        handler(signal.SIGTERM, None)
        assert service_state.stopping() and seen == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, original)
        signal.signal(signal.SIGINT, signal.default_int_handler)


def test_resumed_task_stays_queued_when_the_browser_dies_during_shutdown(tmp_path, monkeypatch):
    pool = BrowserPool(RuntimeError("Page.goto: net::ERR_ABORTED at https://www.dola.com/chat/x"))
    server = _server(tmp_path, monkeypatch, pool)
    service_state.mark_stopping()
    with pytest.raises(service_state.ServiceStopping):
        _run(server._resume_task(server.store.get("test_r")))
    row = server.store.get("test_r")
    assert pool.calls == 1
    assert row["status"] == "queued"
    assert row["account"] == "acc136" and row["conversation_id"] == "conv136"
    assert "重启后接着等" in row["error"]
    # 下次启动会按「有会话的任务」接着等，不会重新提交
    assert [r["id"] for r in server.store.recoverable_tasks()] == ["test_r"]


def test_resumed_task_cancelled_by_a_second_restart_stays_queued(tmp_path, monkeypatch):
    pool = BrowserPool(asyncio.CancelledError())
    server = _server(tmp_path, monkeypatch, pool)
    with pytest.raises(asyncio.CancelledError):
        _run(server._resume_task(server.store.get("test_r")))
    row = server.store.get("test_r")
    assert row["status"] == "queued" and row["conversation_id"] == "conv136"


def test_resume_failure_outside_shutdown_is_still_a_failure(tmp_path, monkeypatch):
    pool = BrowserPool(RuntimeError("Page.goto: net::ERR_ABORTED"))
    server = _server(tmp_path, monkeypatch, pool)
    _run(server._resume_task(server.store.get("test_r")))
    assert server.store.get("test_r")["status"] == "failed"
