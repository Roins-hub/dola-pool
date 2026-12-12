"""AI 优先覆盖 Dola 的工作模式、浏览器对话和纯接口对话；程序认不出的工作模式回复交给 AI（2026-12-07）。"""
import asyncio

import pytest

from dola_pool.dialogue import dola_responder as r
from test_ai_dialogue import decision, pure_handler, stub_ai
from test_doubao import _run
from test_work_session import Page, bot, session, video, wait

CREDIT = 'クレジットが不足しています。'
JA_CONFIRM = ("補足: `seedance_2.0_fast` は 5–15 秒・4:3 に対応しているため、ご指定のモデル・尺・比率そのままで実行できます。\n\n"
              "**この内容で生成してよろしければ「確認 / OK / 生成開始」とお返事ください。**")
WEEK_LIMIT = ("7日間の無料利用分の上限に到達しました。2026年11月14日 10:57（GMT+08:00）に再開するか、"
              "チャットモードで私とチャットしてください。")
ODD = 'パラメータを整理しました。このまま進めてもよいでしょうか？'


@pytest.fixture(autouse=True)
def responder_settings():
    r.apply_settings({})
    yield
    r.apply_settings({})


def ai_first(monkeypatch):
    monkeypatch.setitem(r.SETTINGS, 'priority', 'ai')


def reading(text):
    """读过技能说明（read_file 工具）后说完的回复：没有出片痕迹。"""
    chain = bot(text, tool=True)
    chain['messages'][0]['content_block'][-1]['content']['generic_tool_block']['tool_name'] = 'read_file'
    return chain


# ---- 工作模式 ----

def test_work_unknown_reply_after_reading_skill_goes_to_ai_not_failure(monkeypatch):
    page = Page([reading(ODD)] * 8 + [video()])
    _, item = session(monkeypatch, page)
    calls = stub_ai(monkeypatch, decision(text=ODD, reply='确认，按上面的要求直接开始生成视频。'))
    wait(item)
    assert len(calls) == 1 and page.typed == ['确认，按上面的要求直接开始生成视频。']
    assert calls[0][1]['situation'].startswith('这是工作模式')


def test_work_ai_wait_on_an_unknown_reply_still_ends_instead_of_waiting_forever(monkeypatch):
    page = Page([reading(ODD)] * 60)
    agent, item = session(monkeypatch, page)
    calls = stub_ai(monkeypatch, decision('wait', text=ODD, reply=''))
    with pytest.raises(agent.UpstreamReplyError) as caught:
        wait(item)
    assert caught.value.category == '生成失败' and len(calls) == 1 and page.typed == []


def test_work_without_ai_still_fails_an_unknown_reply_after_reading_skill(monkeypatch):
    page = Page([reading(ODD)] * 60)
    agent, item = session(monkeypatch, page)
    with pytest.raises(agent.UpstreamReplyError):
        wait(item)
    assert page.typed == []


def test_work_ai_first_answers_a_confirmation_request_itself(monkeypatch):
    ai_first(monkeypatch)
    page = Page([reading(JA_CONFIRM)] * 8 + [video()])
    _, item = session(monkeypatch, page)
    item.duration, item.ratio, item.model = 15, '4:3', 'seedance-2.0-fast'
    reply = '确认，按原参数 15 秒、4:3 直接开始生成视频，不需要再确认。'
    calls = stub_ai(monkeypatch, decision(text=JA_CONFIRM, reply=reply))
    wait(item)
    assert len(calls) == 1 and page.typed == [reply]


def test_work_ai_first_wait_falls_back_to_the_program_confirmation(monkeypatch):
    ai_first(monkeypatch)
    text = '请确认参数：15 秒、16:9，确认后开始生成。'
    page = Page([bot(text)] * 8 + [video()])
    _, item = session(monkeypatch, page)
    calls = stub_ai(monkeypatch, decision('wait', text=text, reply=''))
    wait(item)
    assert len(calls) == 1 and page.typed == ['确认']


def test_work_ai_first_switch_on_week_limit_keeps_the_program_lock(monkeypatch):
    ai_first(monkeypatch)
    page = Page([bot(WEEK_LIMIT)] * 8)
    agent, item = session(monkeypatch, page)
    calls = stub_ai(monkeypatch, decision('switch_account', 'quota', WEEK_LIMIT, reply=''))
    with pytest.raises(agent.WorkQuotaError) as caught:
        wait(item)
    assert caught.value.until and len(calls) == 1 and page.typed == []


def test_work_ai_first_never_asks_once_generation_started(monkeypatch):
    ai_first(monkeypatch)
    page = Page([bot('视频处理中', False, tool=True)] * 10 + [video()])
    _, item = session(monkeypatch, page)
    calls = stub_ai(monkeypatch, decision())
    wait(item)
    assert not calls and not page.typed


# ---- Dola 浏览器对话 ----

def test_browser_ai_first_answers_on_the_first_finished_reply(monkeypatch):
    from test_start_confirm import UNKNOWN_Q, _poll, _stall_run
    ai_first(monkeypatch)
    calls = stub_ai(monkeypatch, decision(text=UNKNOWN_Q, reply='按原提示词处理即可，请直接开始生成视频。'))
    _, typed = _stall_run([_poll(UNKNOWN_Q)], with_typed=True)
    assert len(calls) == 1 and typed == ['按原提示词处理即可，请直接开始生成视频。']


def test_browser_rules_priority_does_not_ask_ai_on_the_first_reply(monkeypatch):
    from test_start_confirm import UNKNOWN_Q, _poll, _stall_run
    calls = stub_ai(monkeypatch, decision(text=UNKNOWN_Q))
    _, typed = _stall_run([_poll(UNKNOWN_Q)], with_typed=True)
    assert not calls and not typed


def test_browser_ai_first_skips_a_started_job(monkeypatch):
    from test_start_confirm import UNKNOWN_Q, _poll, _stall_run
    ai_first(monkeypatch)
    calls = stub_ai(monkeypatch, decision(text=UNKNOWN_Q))
    _, typed = _stall_run([_poll(UNKNOWN_Q, any_video_gen=True)] * 3, with_typed=True)
    assert not calls and not typed


# ---- Dola 纯接口对话 ----

def test_pure_rules_priority_ends_on_credit_without_ai(monkeypatch):
    from dola_pool.dialogue.generation_errors import CreditError
    calls = stub_ai(monkeypatch, decision())
    callback, poll, sent = pure_handler(monkeypatch, CREDIT)
    with pytest.raises(CreditError):
        _run(asyncio.to_thread(callback, poll))
    assert not calls and not sent


def test_pure_ai_first_asks_ai_before_the_credit_rule(monkeypatch):
    ai_first(monkeypatch)
    calls = stub_ai(monkeypatch, decision(text=CREDIT, reply='请直接开始生成视频。'))
    callback, poll, sent = pure_handler(monkeypatch, CREDIT)
    _run(asyncio.to_thread(callback, poll))
    assert len(calls) == len(sent) == 1


@pytest.mark.parametrize('action', ['switch_account', 'wait'])
def test_pure_ai_first_keeps_the_program_credit_error(monkeypatch, action):
    from dola_pool.dialogue.generation_errors import CreditError
    ai_first(monkeypatch)
    stub_ai(monkeypatch, decision(action, 'quota', CREDIT, reply=''))
    callback, poll, sent = pure_handler(monkeypatch, CREDIT)
    with pytest.raises(CreditError):
        _run(asyncio.to_thread(callback, poll))
    assert not sent
