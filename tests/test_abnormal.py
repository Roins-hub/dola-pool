"""P5：派发后 5 分钟无任何回执 → 账号进【异常】组，任务提示「请重试」。"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config


@pytest.fixture(autouse=True)
def _stubs():
    v = types.ModuleType("dola_pool.automation.video_worker_ui")
    for exc in ("AccountLimitedError", "CreditInsufficientError",
                "LoginExpiredError", "RiskControlError", "SendFailedError"):
        setattr(v, exc, type(exc, (Exception,), {}))

    async def _gen(*_a, **_k):
        raise RuntimeError("stub")

    v.generate_video = _gen
    v.resume_video = _gen
    sys.modules["dola_pool.automation.video_worker_ui"] = v

    yield


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _pool(tmp_path, monkeypatch, names=("acc1", "acc2")):
    from dola_pool.scheduling import browser_pool

    monkeypatch.setattr(config, "POOL_DB_PATH", str(tmp_path / "pool.db"))
    monkeypatch.setattr(config, "DAILY_LIMIT", 4)
    monkeypatch.setattr(browser_pool, "DAILY_LIMIT", 4)
    monkeypatch.setattr(config, "V20_WAIT_SECONDS", 0)
    monkeypatch.setattr(config, "HELLO_PROBE_SUBMIT_GAP_SECONDS", 0)
    accounts_dir = tmp_path / "accounts"
    for name in names:
        (accounts_dir / name).mkdir(parents=True, exist_ok=True)
    bp = browser_pool.BrowserPool(accounts_dir=str(accounts_dir),
                                  db_path=str(tmp_path / "pool.db"))
    for name in names:
        bp.set_login_status(name, True)
    return browser_pool, bp


def test_no_ack_marks_account_abnormal_and_switches(tmp_path, monkeypatch):
    browser_pool, bp = _pool(tmp_path, monkeypatch)
    from dola_pool.generation.pure_api_gen import AbnormalNoAckError

    calls = []

    async def fake(account, *a, **k):
        calls.append(account)
        raise AbnormalNoAckError("生视频过程中出现异常情况，请重试（提交后 300 秒内上游没有任何回执）")

    bp._generate_effective = fake

    with pytest.raises(RuntimeError) as exc:
        _run(bp.generate_video("p", None, 10, "seedance-2.5"))

    # 两个号都被换了一遍，且都进了【异常】组
    assert calls == ["acc1", "acc2"]
    for name in ("acc1", "acc2"):
        row = bp._meta(name)
        assert row["abnormal_until"] > 0
        assert "请重试" in row["abnormal_reason"]
    assert "请重试" in str(exc.value)
    groups = {a["name"]: a["group"] for a in bp.list_accounts()}
    assert groups == {"acc1": browser_pool.GROUP_ABNORMAL, "acc2": browser_pool.GROUP_ABNORMAL}


def test_abnormal_account_is_not_dispatched(tmp_path, monkeypatch):
    browser_pool, bp = _pool(tmp_path, monkeypatch)
    bp._mark_abnormal("acc1", "5 分钟无回执")
    calls = []

    async def fake(account, *a, **k):
        calls.append(account)
        return {"account": account, "local_path": "x.mp4"}

    bp._generate_effective = fake

    result = _run(bp.generate_video("p", None, 10, "seedance-2.5"))

    assert result["account"] == "acc2"      # 异常号被跳过
    assert calls == ["acc2"]


def test_no_ack_seconds_default_is_5_minutes():
    from dola_pool.generation import pure_api_gen
    assert config.NO_ACK_SECONDS == 300
    assert pure_api_gen.NO_ACK_SECONDS == config.NO_ACK_SECONDS
    assert "请重试" in pure_api_gen.ABNORMAL_RETRY_HINT


def test_browser_closed_by_shutdown_does_not_switch_accounts_or_mark_them(tmp_path, monkeypatch):
    """停服务时浏览器先被关：这次报错是中断，不换号重提、不给账号记错。"""
    from dola_pool.core import service_state

    browser_pool, bp = _pool(tmp_path, monkeypatch)
    calls = []

    async def fake(account, *a, **k):
        calls.append(account)
        service_state.mark_stopping()
        raise RuntimeError("Target page, context or browser has been closed")

    bp._generate_effective = fake
    try:
        with pytest.raises(service_state.ServiceStopping):
            _run(bp.generate_video("p", None, 10, "seedance-2.5"))
    finally:
        service_state.reset()
    assert calls == ["acc1"]
    row = bp._meta("acc1")
    assert not row["abnormal_until"] and not row["cooldown_until"]


def test_send_failed_cools_account_and_switches(tmp_path, monkeypatch):
    """页面显示发送失败（没提交）：该号冷却 30 分钟，换号重发（2026-12-04 acc136）。"""
    import time
    browser_pool, bp = _pool(tmp_path, monkeypatch)
    send_failed = browser_pool.SendFailedError
    calls = []

    async def fake(account, *a, **k):
        calls.append(account)
        if account == "acc1":
            raise send_failed("Dola 显示消息发送失败（HTTP 500），未提交生成")
        return {"account": account, "local_path": "x.mp4"}

    bp._generate_effective = fake
    result = _run(bp.generate_video("p", None, 10, "seedance-2.5"))
    assert calls == ["acc1", "acc2"] and result["account"] == "acc2"
    assert bp._meta("acc1")["cooldown_until"] > time.time() + 1700
    assert not bp._meta("acc1")["risk_control"] and not bp._meta("acc2")["cooldown_until"]
