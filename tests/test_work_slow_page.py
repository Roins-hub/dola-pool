"""11-25 线上失败回归：慢代理下编辑器晚到、历史会话标题含技能名、助手等确认被当成失败、发送后迟到的会话。"""
import json

import pytest

from test_task_deadline import _run
from test_work_session import Page, SkillPage, Target, bot, load_agent, send_session, session, video, wait, PROMPT
from dola_pool.dialogue.work_reply import waits_for_confirmation

LISTING = {"code": 0, "data": {"featured": [{"name": "dola-creative-video", "display_name": "クリエイティブ動画",
                                             "external_skill_id": "302885379089", "type": 2}]}}
DOUBAO_WAITING = ("按你的要求，这条只使用当前账号已有的免费或会员生成权益；如果 Seedance 2.0 Mini、5 秒或该权益任一不可用，"
                  "我会说明原因并停下。\n你还没确认，我就先停在这里，不开始生成。\n\n方案和参数都已经准备好了："
                  "Seedance 2.0 Mini、5 秒、16:9、1 条。你确认“按要求生成”后，我就直接按这套方案出片")


def allow(item):
    async def allowed():
        pass
    item.raise_if_blocked = allowed


def test_work_mode_waits_for_the_slow_editor(monkeypatch):
    page = SkillPage("クリエイティブ動画")
    _, item = session(monkeypatch, page)
    allow(item)
    states = iter([False] * 40 + [True])
    page.editor_ready = lambda: next(states)
    page.get_by_text = lambda pattern: Target()
    _run(item.enter_work_mode())
    assert next(states, "used") == "used" and not page.keys


def test_other_editor_implementation_still_reaches_the_skill_menu(monkeypatch):
    page = SkillPage("クリエイティブ動画")
    _, item = session(monkeypatch, page)
    allow(item)
    page.editor_ready = lambda: False
    page.get_by_text = lambda pattern: Target()
    page.locator = lambda selector: Target(1 if selector.startswith('[contenteditable') else 0)
    reloads = no_reload(item)
    _run(item.enter_work_mode())
    assert reloads == [1]


def test_missing_editor_stops_before_typing(monkeypatch):
    page = SkillPage("クリエイティブ動画")
    agent, item = session(monkeypatch, page)
    allow(item)
    page.editor_ready = lambda: False
    page.locator = lambda selector: Target(0)
    page.get_by_text = lambda pattern: Target()
    reloads = no_reload(item)
    with pytest.raises(agent.PreSubmissionParametersError, match="编辑器 90 秒没有加载出来.*尚未发送"):
        _run(item.enter_work_mode())
    assert not page.keys and not item.sent and reloads == [1]     # 刷新过一次仍不行才报错


def no_reload(item):
    """把刷新页面换成计数，返回刷新次数列表。"""
    reloads = []

    async def reopen():
        reloads.append(1)
    item.open_chat = reopen
    return reloads


def test_slow_editor_reloads_the_page_once_before_typing(monkeypatch):
    # 2026-12-07 acc141：代理一半连接 502，编辑器 75 秒才出来，发送后网页没发出请求
    page = SkillPage("クリエイティブ動画")
    agent, item = session(monkeypatch, page)
    allow(item)
    states = iter([False] * 61 + [True])
    page.editor_ready = lambda: next(states)
    page.get_by_text = lambda pattern: Target()
    notes = []
    monkeypatch.setattr(agent, "emit_feedback", lambda on_poll, **kw: notes.append(kw.get("progress", "")))
    reloads = no_reload(item)
    _run(item.enter_work_mode())
    assert reloads == [1] and not page.keys
    assert any("60 秒没加载好，刷新页面" in n for n in notes)


def test_editor_is_not_reloaded_once_a_send_was_tried(monkeypatch):
    page = SkillPage("クリエイティブ動画")
    _, item = session(monkeypatch, page)
    allow(item)
    states = iter([False] * 70 + [True])
    page.editor_ready = lambda: next(states)
    page.get_by_text = lambda pattern: Target()
    reloads = no_reload(item)
    item.submit_clicked = True
    _run(item.enter_work_mode())
    item.submit_clicked = False
    states = iter([False] * 70 + [True])
    _run(item.enter_work_mode(reload=False))
    assert reloads == []


def test_failure_screenshot_is_saved_and_old_ones_pruned(monkeypatch, tmp_path):
    import os
    import time as clock
    agent = load_agent(monkeypatch)
    monkeypatch.setattr(agent.config, "WORK_FAILURE_SHOT_DIR", str(tmp_path / "shots"))
    monkeypatch.setattr(agent, "FAILURE_SHOT_KEEP", 3)
    (tmp_path / "shots").mkdir()
    for i in range(4):
        old = tmp_path / "shots" / f"old{i}.png"
        old.write_bytes(b"x")
        stamp = clock.time() - (10 * 86400 if i == 0 else 100 - i)
        os.utime(old, (stamp, stamp))

    class Shot:
        async def screenshot(self, path, timeout):
            open(path, "wb").write(b"png")

    path = _run(agent._failure_shot(Shot(), "acc9"))
    names = sorted(p.name for p in (tmp_path / "shots").iterdir())
    assert path.endswith("-acc9.png") and len(names) == 3 and "old0.png" not in names

    class Broken:
        async def screenshot(self, path, timeout):
            raise RuntimeError("Target page, context or browser has been closed")

    assert _run(agent._failure_shot(Broken(), "acc9")) == ""      # 存不下不影响原报错


def test_dola_attaches_the_official_skill_without_the_menu(monkeypatch):
    page = SkillPage("クリエイティブ動画")
    agent, item = session(monkeypatch, page)
    original, inserted = page.evaluate, []

    async def evaluate(script, args):
        if script == agent.SKILLS_JS:
            return {"status": 200, "text": json.dumps(LISTING)}
        if script == agent.SELECT_SKILL_JS:
            inserted.append(args["reference"])
            page.selected = args["reference"]["label"]
            return True
        return await original(script, args)
    page.evaluate = evaluate
    page.get_by_text = lambda *a, **k: pytest.fail("技能引用可用时不应再按文字查找")
    _run(item.choose_skill())
    assert inserted[0]["id"] == "dola-creative-video" and inserted[0]["external_skill_id"] == "302885379089"
    assert page.selected == "クリエイティブ動画" and not page.keys


def test_history_conversation_with_the_skill_name_is_not_clicked(monkeypatch):
    page = SkillPage("クリエイティブ動画")
    agent, item = session(monkeypatch, page)
    item.skill_labels = ["クリエイティブ動画"]
    original = page.get_by_text

    def get(pattern):
        menu, history = original(pattern), Target()

        async def count():
            return 2

        async def outside(script):
            assert script == agent.OUTSIDE_MENU_JS
            return True

        async def wrong(**kwargs):
            pytest.fail("点到了历史会话")
        history.count, history.evaluate, history.click = count, outside, wrong
        history.nth = lambda index: menu
        return history
    page.get_by_text = get
    _run(item.choose_skill())
    assert page.selected == "クリエイティブ動画"


def test_menu_filter_excludes_history_sidebar_and_editors(monkeypatch):
    agent, _ = session(monkeypatch, SkillPage())
    for part in ('[data-testid^="conversation-"]', '[data-testid^="sidebar"]', 'a[href*="/chat/"]', 'contenteditable'):
        assert part in agent.OUTSIDE_MENU_JS


def test_waiting_for_confirmation_after_reading_the_skill_is_answered(monkeypatch):
    reading = bot(DOUBAO_WAITING, tool=True)
    reading["messages"][0]["content_block"][-1]["content"]["generic_tool_block"]["tool_name"] = "read_file"
    page = Page([reading] * 8 + [video()])
    _, item = session(monkeypatch, page)
    item.duration, item.model = 5, "doubao-seedance-2.0-mini"
    wait(item)
    assert page.typed == ["确认"]


DOLA_JA_WAITING = ("補足: `seedance_2.0_fast` は 5–15 秒・4:3 に対応しているため、ご指定のモデル・尺・比率そのままで実行できます。\n\n"
                   "**この内容で生成してよろしければ「確認 / OK / 生成開始」とお返事ください。**")


def test_japanese_confirmation_request_is_answered_not_failed(monkeypatch):
    # 2026-12-07 acc139：读完 SKILL.md 后用日文请求确认，被判成「生成失败」
    reading = bot(DOLA_JA_WAITING, tool=True)
    reading["messages"][0]["content_block"][-1]["content"]["generic_tool_block"]["tool_name"] = "read_file"
    page = Page([reading] * 8 + [video()])
    _, item = session(monkeypatch, page)
    item.duration, item.ratio, item.model = 15, "4:3", "seedance-2.0-fast"
    wait(item)
    assert page.typed == ["确认"]

def test_confirmed_task_still_ends_when_nothing_more_happens(monkeypatch):
    reading = bot(DOUBAO_WAITING, tool=True)
    reading["messages"][0]["content_block"][-1]["content"]["generic_tool_block"]["tool_name"] = "read_file"
    page = Page([reading])
    agent, item = session(monkeypatch, page)
    item.duration, item.model = 5, "doubao-seedance-2.0-mini"
    with pytest.raises(agent.UpstreamReplyError):
        wait(item)
    assert page.typed == ["确认"]


def test_started_generation_is_never_confirmed_again(monkeypatch):
    page = Page([bot(DOUBAO_WAITING, tool=True)])          # text_to_video 已调用
    agent, item = session(monkeypatch, page)
    item.duration, item.model = 5, "doubao-seedance-2.0-mini"
    with pytest.raises(agent.UpstreamReplyError) as caught:
        wait(item)
    assert caught.value.generation_started is True and page.typed == []


@pytest.mark.parametrize("text,expected", [
    (DOUBAO_WAITING, True), ("请确认以上参数：回复\"确认 / 开始生成\"即按此执行。", True),
    ("この内容でよろしければ「確認」と返信してください。", True),
    ("**この内容で生成してよろしければ「確認 / OK / 生成開始」とお返事ください。** スタイル後半のトーン変更があれば、あわせてご指示ください。", True),
    ("確認（「生成して」「OK」等）をいただければ、上記パラメータで 1 本を生成します。", True),
    ("Please confirm the parameters above and I will start generating.", True),
    ("動画の生成を開始しました。確認できます。", False),
    ("视频已开始生成，确认后可查看。", False), ("正在生成，请确认网络。", False),
    ("参数确认无误，视频如下。", False), ("", False),
])
def test_only_an_explicit_request_counts_as_waiting(text, expected):
    assert waits_for_confirmation(text) is expected


CONSENT = ("我将为你生成一条 5 秒视频。你在本功能中上传、使用的素材，均已获充分授权，无侵权违法风险。"
           "违反前述承诺或存在不当使用等违反《豆包使用规范》，你需自行承担责任。请确认")


def consent_page(monkeypatch, chains, *, button=True, enabled=True):
    page = Page(chains)
    agent, item = session(monkeypatch, page)
    item.duration, item.model, item.site = 5, "doubao-seedance-2.0-mini", agent.sites.DOUBAO
    monkeypatch.setattr(agent.config, "DOUBAO_CONFIRM_MATERIAL_AUTH", enabled)
    page.locator = lambda selector: (Target(1 if button else 0, page, "consent")
                                     if "ai-creation-common-button" in selector else Target())
    return agent, item, page


def consent_card(finished=True, tool=False, index=2):
    card = bot(CONSENT, finished, index=index, tool=tool)
    if tool:
        card["messages"][0]["content_block"][-1]["content"]["generic_tool_block"]["tool_name"] = "tool_search"
    return card


@pytest.mark.parametrize("finished,tool", [(True, False), (True, True), (False, False)])
def test_material_consent_card_is_clicked_once_then_the_video_comes_back(monkeypatch, finished, tool):
    agent, item, page = consent_page(monkeypatch, [consent_card(finished, tool)] * 3 + [video()])
    assert json.loads(wait(item))
    assert page.clicked == ["consent"] and page.typed == [] and item.tried == ["授权确认"]


def test_material_consent_is_not_clicked_when_disabled(monkeypatch):
    agent, item, page = consent_page(monkeypatch, [consent_card()], enabled=False)
    with pytest.raises(agent.UpstreamReplyError, match="素材授权待确认.*DOUBAO_CONFIRM_MATERIAL_AUTH=0") as caught:
        wait(item)
    assert page.clicked == [] and page.typed == [] and caught.value.generation_started is False


def test_second_material_consent_card_is_not_confirmed_again(monkeypatch):
    agent, item, page = consent_page(monkeypatch, [consent_card(index=2)] * 2 + [consent_card(index=4)])
    with pytest.raises(agent.UpstreamReplyError, match="已确认过一次") as caught:
        wait(item)
    assert page.clicked == ["consent"] and caught.value.allow_account_retry is False


def test_material_consent_without_a_button_ends_before_generation(monkeypatch):
    agent, item, page = consent_page(monkeypatch, [consent_card()], button=False)
    with pytest.raises(agent.UpstreamReplyError, match="没有找到确认按钮") as caught:
        wait(item)
    assert page.typed == [] and caught.value.generation_started is False


def test_dola_never_clicks_the_doubao_consent_button(monkeypatch):
    agent, item, page = consent_page(monkeypatch, [consent_card()])
    item.site = agent.sites.DOLA
    with pytest.raises(agent.UpstreamReplyError, match="素材授权待确认"):
        wait(item)
    assert page.clicked == []


@pytest.mark.parametrize("enabled,clicked", [(True, ["send"]), (False, [])])
def test_doubao_reply_uses_the_send_button_when_available(monkeypatch, enabled, clicked):
    page = Page([video()])
    agent, item = session(monkeypatch, page)
    item.site, pressed = agent.sites.DOUBAO, []
    button = Target(1, page, "send")

    async def is_enabled():
        return enabled

    async def press(key):
        pressed.append(key)
    button.is_enabled, page.keyboard.press = is_enabled, press
    page.locator = lambda selector: button if "send_button" in selector else Target()
    _run(item.type_reply("确认"))
    assert page.typed == ["确认"] and page.clicked == clicked and pressed == ([] if enabled else ["Enter"])


def test_late_conversation_is_found_before_switching_accounts(monkeypatch):
    agent, item, page = send_session(monkeypatch, jumps=True)
    monkeypatch.setattr(agent, "CONVERSATION_WAIT_SECONDS", 1)
    page.text = "Creative video "
    results = iter([(True, None), (True, "456")])

    async def lookup(since):
        return next(results)
    item.find_conversation = lookup
    assert _run(item.send(PROMPT)) == "456"
    assert page.enters == 1


@pytest.mark.parametrize("sent,detail", [(True, "提交请求已发出"), (False, "没有产生提交请求")])
def test_no_reply_reports_whether_the_request_left_the_page(monkeypatch, sent, detail):
    agent, item, page = send_session(monkeypatch, jumps=True)
    monkeypatch.setattr(agent, "CONVERSATION_WAIT_SECONDS", 1)
    page.text = "Creative video "
    if sent:
        item.sent.append("completion")

    async def lookup(since):
        return True, None
    item.find_conversation = lookup
    with pytest.raises(agent.PreSubmissionParametersError, match=detail):
        _run(item.send(PROMPT))


def test_unreadable_second_check_never_switches_accounts(monkeypatch):
    agent, item, page = send_session(monkeypatch, jumps=True)
    monkeypatch.setattr(agent, "CONVERSATION_WAIT_SECONDS", 1)
    page.text = "Creative video "
    results = iter([(True, None), (False, None)])

    async def lookup(since):
        return next(results)
    item.find_conversation = lookup
    with pytest.raises(TimeoutError, match="不换号重提"):
        _run(item.send(PROMPT))



# ---- 2026-12-07 acc141：选择题卡片读不到、过期后输入框没回来 ----

def test_reply_skips_a_hidden_ask_box_and_types_into_the_composer(monkeypatch):
    page = Page([video()])
    _, item = session(monkeypatch, page)
    hidden = Target(1, page, "ask")

    async def invisible():
        return False
    hidden.is_visible = invisible
    page.get_by_placeholder = lambda pattern: hidden
    page.locator = lambda selector: Target(1, page, "composer")
    _run(item.type_reply("确认"))
    assert page.typed == ["确认"] and page.clicked == ["composer"]


def reopening_page(boxes_after_reload):
    page = Page([video()])
    page.reloads = []

    async def goto(url, **kwargs):
        page.reloads.append(url)
    page.goto = goto
    page.locator = lambda selector: Target(boxes_after_reload if page.reloads else 0, page, "composer")
    return page


def test_reply_reopens_the_conversation_when_the_composer_never_comes_back(monkeypatch):
    page = reopening_page(1)
    _, item = session(monkeypatch, page)
    item.conversation_id = "38418674111738641"
    _run(item.type_reply("确认生成"))
    assert page.reloads == ["https://www.dola.com/chat/38418674111738641"]
    assert page.typed == ["确认生成"] and page.clicked == ["composer"]


def test_reply_that_cannot_be_typed_is_reported_as_not_sent(monkeypatch):
    page = reopening_page(0)
    agent, item = session(monkeypatch, page)
    item.conversation_id = "123"
    with pytest.raises(agent.UpstreamReplyError) as caught:
        _run(item.type_reply("确认生成"))
    assert caught.value.category == "上游在等待回复" and caught.value.generation_started is False
    assert "回复没有发出去" in str(caught.value) and page.typed == [] and len(page.reloads) == 1


def test_card_on_the_page_is_answered_while_the_chain_has_no_message_yet(monkeypatch):
    """卡片挂着时会话接口还没返回这条消息：按页面上卡片自己的输入框作答，不能干等到它过期。"""
    page = Page([{"messages": []}] * 3 + [video()])
    _, item = session(monkeypatch, page)
    card = Target(1, page, "card")

    async def visible():
        return not page.typed
    card.is_visible = visible
    page.get_by_placeholder = lambda pattern: card
    wait(item)
    assert page.typed == ["确认，按推荐方案直接生成"] and page.clicked[0] == "card"


def test_no_card_on_the_page_means_no_answer(monkeypatch):
    page = Page([{"messages": []}] * 3 + [video()])
    _, item = session(monkeypatch, page)
    wait(item)
    assert page.typed == []


def test_readonly_check_stops_watching_a_conversation_that_waits_for_confirmation(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    import test_work_session as base
    agent = base.load_agent(monkeypatch)
    waiting = bot("等待确认期间不启动生成。当前待确认：模型 seedance_2.0_fast / 15 秒 / 4:3。你回复「确认生成」即可开始。")

    @asynccontextmanager
    async def browser(account, on_poll=None, **kwargs):
        async def query():
            return "q"

        async def read(query, conv):
            return waiting
        session_ = SimpleNamespace(chain_query=query, read_chain=read, find_videos=agent.video_models,
                                   check_references=lambda *a, **k: None, thread_messages=lambda: [])
        session_.reply_failure = lambda text, ran_tools: None
        yield session_

    monkeypatch.setattr(agent, "_work_browser", browser)
    result = _run(agent.fetch_work_conversation_video("acc141", "38418674111738641"))
    assert result["status"] == "failed" and result["final"] is True
    assert "回复没有发出去" in result["detail"]


# ---- 2026-12-07 acc147：选完技能后输入框重新挂载，技能标签掉成普通文字 ----

class RemountPage(Page):
    """技能标签（chip）和正文分开记；drops 次输入后页面重挂载，标签变成开头的普通文字。"""
    url = "https://www.dola.com/chat"

    def __init__(self, drops=1, keep_text=False):
        super().__init__([])
        self.chip, self.residue, self.body = True, "", ""
        self.drops, self.keep_text, self.restores = drops, keep_text, 0
        self.keyboard = self

    async def insert_text(self, text):
        self.body += text
        if self.drops > 0:
            self.drops -= 1
            self.chip = False
            self.residue = "" if self.keep_text else "クリエイティブ動画"

    async def press(self, key):
        if key == "Backspace":
            self.residue = self.body = ""

    async def evaluate(self, script, args):
        if "cloneNode" in script:
            return self.residue + self.body
        if "node-mention" in script:
            return "クリエイティブ動画" if self.chip else ""
        return ""


def remount_session(monkeypatch, **options):
    page = RemountPage(**options)
    agent, item = session(monkeypatch, page)
    item.skill_labels = ["クリエイティブ動画"]

    async def choose():
        page.restores += 1
        page.chip = True
    item.choose_skill = choose
    return agent, item, page


@pytest.mark.parametrize("keep_text", [False, True])
def test_lost_skill_tag_is_selected_again_before_the_prompt_goes_out(monkeypatch, keep_text):
    _, item, page = remount_session(monkeypatch, keep_text=keep_text)
    _run(item.fill_prompt(PROMPT))
    assert (page.chip, page.residue, page.body, page.restores) == (True, "", PROMPT, 1)


def test_skill_tag_that_keeps_falling_off_stops_before_sending(monkeypatch):
    agent, item, page = remount_session(monkeypatch, drops=9)
    with pytest.raises(agent.PreSubmissionParametersError, match="尚未发送生成|没有写进输入框"):
        _run(item.fill_prompt(PROMPT))
    assert not item.sent


def test_other_leftover_text_is_still_refused(monkeypatch):
    agent, item, page = remount_session(monkeypatch, drops=0)
    page.body = "上一次的草稿"
    with pytest.raises(agent.PreSubmissionParametersError, match="非本次任务内容"):
        _run(item.fill_prompt(PROMPT))
    assert page.restores == 0
