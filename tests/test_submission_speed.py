"""提交链路提速必须保留匿名会话、迟到滑块和明确拒绝的保护。"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dola_pool.automation import video_worker_ui as ui


def run(coro):
    return asyncio.run(coro)


class _ClockPage:
    def __init__(self, *, ready=True, elapsed=None):
        self.ready = ready
        self.elapsed = elapsed if elapsed is not None else [0.0]

    async def wait_for_timeout(self, ms):
        self.elapsed[0] += ms / 1000

    async def evaluate(self, *args):
        return self.ready


@pytest.fixture
def login_probe(monkeypatch):
    async def logged_out(page):
        return False
    monkeypatch.setattr(ui, "is_logged_out", logged_out)
    monkeypatch.setattr(ui, "raise_if_region_restricted", lambda page, account: None)


def test_authenticated_evidence_shortens_login_wait_but_requires_both_signals(login_probe):
    page = _ClockPage()
    evidence = SimpleNamespace(confirmed=True, logged_out=False)
    run(ui.ensure_login_stable(page, "acc1", evidence=evidence, has_session=True,
                               clock=lambda: page.elapsed[0]))
    assert page.elapsed[0] == 4

    # 仅有页面输入框或接口成功标志之一时，仍走原稳定窗口，避免匿名页误提交。
    for has_session, confirmed in ((True, False), (False, True)):
        slow = _ClockPage()
        run(ui.ensure_login_stable(
            slow, "acc1", evidence=SimpleNamespace(confirmed=confirmed, logged_out=False),
            has_session=has_session, clock=lambda: slow.elapsed[0]))
        assert slow.elapsed[0] >= 22


def test_explicit_unauthenticated_evidence_stops_immediately(login_probe):
    page = _ClockPage()
    evidence = SimpleNamespace(confirmed=False, logged_out=True)
    with pytest.raises(ui.LoginExpiredError, match="上游明确返回未登录"):
        run(ui.ensure_login_stable(page, "acc1", evidence=evidence, has_session=True,
                                   clock=lambda: page.elapsed[0]))
    assert page.elapsed[0] == 2


def test_missing_chat_composer_never_uses_fast_path(login_probe):
    page = _ClockPage(ready=False)
    evidence = SimpleNamespace(confirmed=True, logged_out=False)
    with pytest.raises(ui.LoginExpiredError, match="登录态不稳定"):
        run(ui.ensure_login_stable(page, "acc1", evidence=evidence, has_session=True,
                                   clock=lambda: page.elapsed[0]))
    assert page.elapsed[0] >= 38


def test_historical_eta_does_not_claim_realtime_remaining(tmp_path, monkeypatch):
    import config
    from dola_pool.tasks import store as store_mod

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "tasks.db"))
    st = store_mod.TaskStore(str(tmp_path / "tasks.db"))
    now = time_now = __import__("time").time()
    for i, seconds in enumerate((360, 420, 540)):
        ident = "done" + str(i)
        st.create(ident, "seedance-2.0-fast", "p", "16:9", 5)
        with store_mod._LOCK:
            st._conn.execute(
                "UPDATE tasks SET status='completed', started_at=?, finished_at=? WHERE id=?",
                (now - 1000 - i, now - 1000 - i + seconds, ident))
            st._conn.commit()
    info = st.queue_progress(created_at=time_now, duration=5)
    assert info["eta_basis"] == "history" and info["sample_count"] == 3
    assert info["typical_min_seconds"] == 360
    assert info["typical_max_seconds"] == 540
    assert info["typical_seconds"] == 440


def test_ui_separates_total_attempt_and_historical_estimate():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    root = Path(__file__).resolve().parents[1]
    html = (root / "web/index.html").read_text(encoding="utf8")

    def source(start, end):
        return html[html.index(start):html.index(end, html.index(start))]

    script = r"""
const assert=require('assert');
let NOW=1000;
function serverNow(){return NOW;}
function fmtDur(s){if(!s||s<=0)return '-';s=Math.round(s);if(s<60)return s+' 秒';
  return Math.floor(s/60)+' 分 '+(s%60)+' 秒';}
const noTr=s=>String(s),esc=s=>String(s);
function liveSpan(kind){return '['+kind+']';}
""" + source("function liveText(el)", "/** 历史耗时") + r"""
assert.equal(liveText({dataset:{kind:'total',t0:'900'}}),'总耗时 1 分 40 秒');
assert.equal(liveText({dataset:{kind:'attempt',t0:'970'}}),'当前尝试 30 秒');
""" + source("function historyEtaText(pg)", "function tickLive") + source("function costCell(t)", "/** 报错原文") + r"""
const history={eta_seconds:420,eta_min_seconds:360,eta_max_seconds:540,
  eta_basis:'history',eta_sample_count:3,typical_seconds:420,ahead:1};
assert.equal(historyEtaText(history),
  '近 3 天 3 次完成历史参考 6 分 0 秒–9 分 0 秒（不含失败重试）');
assert(historyEtaText({typical_seconds:420,eta_basis:'fallback'}).includes('样本不足'));
const upstream=costCell({status:'processing',created_at:100,started_at:110,
  attempt_started_at:220,account:'acc136',site:'dola',upstream_wait:600,
  attempt:2,progress:history});
assert(upstream.includes('[total]'));
assert(upstream.includes('当前 acc136 [attempt]'));
assert(upstream.includes('dola 预计 10 分 0 秒（上游估算，非实时进度）'));
assert(upstream.includes('已换号 1 次 · 第 2 次尝试'));
assert(!upstream.includes('还剩'));
const historical=costCell({status:'processing',created_at:100,started_at:110,
  account:'acc1',site:'dola',attempt:1,progress:history});
assert(historical.includes('近 3 天 3 次完成历史参考 6 分 0 秒–9 分 0 秒'));
assert(!historical.includes('已换号'));
assert(costCell({status:'queued',created_at:100,site:'dola',progress:history})
  .includes('近 3 天 3 次完成历史参考 6 分 0 秒–9 分 0 秒（不含失败重试）（前面 1 个）'));
"""
    subprocess.run([node], input=script, text=True, encoding="utf8",
                   capture_output=True, check=True, timeout=15)
