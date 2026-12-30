"""2026-12-03 acc136/139/140/15 stopped with 「页面未进入视频创作模式」 before upload:
acc136's home page opened on the ワーク tab, which has no 動画を作成 entry, and on acc139
the composer's 動画を作成 chip rendered 10-30 s late, after the 8 s click wait."""
import pytest
from dola_pool.dialogue.generation_errors import PreSubmissionParametersError
import asyncio

from dola_pool.automation import browser_video_params
from dola_pool.automation import video_worker_ui as ui

WORK_ACTIVE = 'button[data-active="true"]'


class Loc:
    def __init__(self, page, selector, texts=()):
        self.page, self.selector, self.texts = page, selector, texts

    def filter(self, has_text=None, visible=None):
        return Loc(self.page, self.selector, self.texts + ((has_text,) if has_text else ()))

    @property
    def first(self):
        return self

    def _matches(self):
        p = self.page
        if self.selector in (WORK_ACTIVE, 'button.v4-home-active',
                             '[role="tab"][aria-selected="true"]',
                             'button[aria-selected="true"]',
                             'button[aria-pressed="true"]'):
            if self.selector != p.active_selector:
                return 0
            active = 'ワーク' if p.tab == 'work' else 'チャット'
            return int(all(t.search(active) for t in self.texts))
        if self.selector == 'button':
            return sum(1 for b in p.buttons() if all(t.search(b) for t in self.texts))
        if self.selector == ui.VIDEO_BTN:
            return int(p.tab == 'chat' and p.entry_ready)
        return 0

    async def count(self):
        return self._matches()

    async def click(self, timeout=None):
        assert self._matches(), f'nothing to click for {self.selector}'
        self.page.events.append(('click', self.selector))
        if self.selector == 'button':
            self.page.tab = 'chat'

    async def wait_for(self, state=None, timeout=None):
        self.page.events.append(('wait', self.selector, timeout))
        p = self.page
        if p.entry_late and p.tab == 'chat':
            p.entry_ready = True       # the chip shows up while we wait
        if not self._matches():
            raise TimeoutError('wait_for timeout')

    def get_by_text(self, *a, **kw):
        return self


class Page:
    def __init__(self, tab, entry='ready', active_selector=WORK_ACTIVE):
        self.tab, self.events, self.video_on = tab, [], False
        self.entry_ready, self.entry_late = entry == 'ready', entry == 'late'
        self.active_selector = active_selector

    def buttons(self):
        # what the live page showed: the toggle, plus the composer's 「ワーク 高」 in Work mode
        return ['チャット', 'ワーク', 'ワーク 高'] if self.tab == 'work' else ['チャット', 'ワーク', 'チャット 高']

    def locator(self, selector):
        return Loc(self, selector)

    def get_by_text(self, text, exact=False):
        return Loc(self, ui.VIDEO_BTN)

    async def click(self, selector, timeout=None):
        if selector != ui.VIDEO_BTN or self.tab != 'chat' or not self.entry_ready:
            raise TimeoutError('Page.click: Timeout 8000ms exceeded.')
        self.events.append(('video_click',))
        self.video_on = True

    async def wait_for_timeout(self, ms):
        pass

    async def evaluate(self, *a, **kw):
        pass


def run(coro):
    return asyncio.run(coro)


def test_work_tab_is_switched_to_chat():
    page = Page('work')
    assert run(ui.leave_work_tab(page, 'acc136')) is True
    assert page.tab == 'chat' and page.events == [('click', 'button')]


def test_chat_tab_is_left_alone():
    page = Page('chat')
    assert run(ui.leave_work_tab(page, 'acc150')) is False
    assert page.events == []


@pytest.mark.parametrize('active_selector', [
    WORK_ACTIVE, 'button.v4-home-active', '[role="tab"][aria-selected="true"]',
    'button[aria-selected="true"]', 'button[aria-pressed="true"]',
])
def test_work_tab_is_switched_with_legacy_and_current_active_markers(active_selector):
    page = Page('work', active_selector=active_selector)
    assert run(ui.leave_work_tab(page, 'acc140')) is True
    assert page.tab == 'chat' and page.events == [('click', 'button')]


@pytest.mark.parametrize('active_selector', [
    WORK_ACTIVE, 'button.v4-home-active', '[role="tab"][aria-selected="true"]',
])
def test_chat_tab_is_left_alone_with_legacy_and_current_active_markers(active_selector):
    page = Page('chat', active_selector=active_selector)
    assert run(ui.leave_work_tab(page, 'acc140')) is False
    assert page.events == []


def test_unmarked_home_prefers_the_visible_chat_tab_before_submission():
    # A future style-only rollout should not silently leave the composer in Work.
    page = Page('work', active_selector='future-unknown-marker')
    assert run(ui.leave_work_tab(page, 'acc51')) is True
    assert page.tab == 'chat' and page.events == [('click', 'button')]


def test_enter_video_mode_switches_current_home_before_waiting_for_entry(monkeypatch):
    ready_when_clicked(monkeypatch)
    page = Page('work', active_selector='button.v4-home-active')
    run(ui.enter_video_mode(page, 'acc140'))
    assert page.video_on
    assert page.events.index(('click', 'button')) < page.events.index(('video_click',))


def test_composer_work_button_does_not_count_as_the_home_tab():
    assert not ui.HOME_WORK_TAB.search('ワーク 高')
    assert ui.HOME_WORK_TAB.search('ワーク') and ui.HOME_CHAT_TAB.search('チャット')


def test_enter_video_mode_succeeds_on_an_account_that_opens_on_work(monkeypatch):
    async def ready(page, timeout_ms=10000):
        return page.video_on
    monkeypatch.setattr(browser_video_params, 'video_mode_ready', ready)
    page = Page('work')
    run(ui.enter_video_mode(page, 'acc136'))
    assert page.video_on and page.events.index(('click', 'button')) < page.events.index(('video_click',))


def ready_when_clicked(monkeypatch):
    async def ready(page, timeout_ms=10000):
        return page.video_on
    monkeypatch.setattr(browser_video_params, 'video_mode_ready', ready)


def test_enter_video_mode_waits_for_a_late_video_entry_before_the_first_click(monkeypatch):
    ready_when_clicked(monkeypatch)
    page = Page('chat', entry='late')
    run(ui.enter_video_mode(page, 'acc139'))
    assert page.video_on
    assert page.events.index(('wait', ui.VIDEO_BTN, ui.VIDEO_ENTRY_WAIT_MS)) < page.events.index(('video_click',))
    assert ui.VIDEO_ENTRY_WAIT_MS >= 30000


def test_missing_video_entry_is_named_in_the_error(monkeypatch):
    ready_when_clicked(monkeypatch)
    with pytest.raises(PreSubmissionParametersError, match='没有出现「動画を作成」入口'):
        run(ui.enter_video_mode(Page('chat', entry='never'), 'acc15'))


def test_entry_present_but_no_controls_keeps_the_old_reason(monkeypatch):
    async def never(page, timeout_ms=10000):
        return False
    monkeypatch.setattr(browser_video_params, 'video_mode_ready', never)
    with pytest.raises(PreSubmissionParametersError, match='找不到模型按钮和参数入口'):
        run(ui.enter_video_mode(Page('chat'), 'acc15'))


class _NoopClickLoc(Loc):
    def filter(self, has_text=None, visible=None):
        return self

    async def click(self, timeout=None):
        self.page.events.append(('click', self.selector))


class _StuckHome(Page):
    def __init__(self, recover_on_reload=False):
        super().__init__('work', active_selector='button.v4-home-active')
        self.reloads = 0
        self.recover_on_reload = recover_on_reload

    async def goto(self, *args, **kwargs):
        self.reloads += 1
        self.events.append(('reload', kwargs.get('timeout')))
        if self.recover_on_reload:
            self.tab = 'chat'

    def locator(self, selector):
        if selector == 'button':
            return _NoopClickLoc(self, selector)
        if selector == ui.VIDEO_BTN:
            return Loc(self, selector)
        return super().locator(selector)

    def get_by_text(self, text, exact=False):
        return Loc(self, text if text in ('OK', '同意する', 'Accept All', '閉じる', 'Close') else ui.VIDEO_BTN)


def test_stuck_work_tab_fails_fast_after_one_bounded_reload(monkeypatch):
    ready_when_clicked(monkeypatch)
    page = _StuckHome()
    with pytest.raises(PreSubmissionParametersError, match='未能切换到「チャット」'):
        run(ui.enter_video_mode(page, 'acc140'))
    assert page.reloads == 1
    assert ('reload', 15000) in page.events
    assert not any(event[0] in ('wait', 'video_click') for event in page.events)


def test_one_reload_recovers_work_tab_before_any_submission(monkeypatch):
    ready_when_clicked(monkeypatch)
    page = _StuckHome(recover_on_reload=True)
    run(ui.enter_video_mode(page, 'acc140'))
    assert page.reloads == 1 and page.video_on
    assert page.events.index(('reload', 15000)) < page.events.index(('video_click',))


class _FallbackLoc(Loc):
    def filter(self, has_text=None, visible=None):
        return self

    async def click(self, timeout=None):
        raise TimeoutError('actionability timeout')

    async def evaluate(self, *args, **kwargs):
        self.page.events.append(('fallback_click',))
        self.page.tab = 'chat'


class _BusyClickHome(Page):
    def locator(self, selector):
        if selector == 'button':
            return _FallbackLoc(self, selector)
        return super().locator(selector)


def test_timed_out_click_uses_bounded_fallback_and_verifies_selection():
    page = _BusyClickHome('work', active_selector='button.v4-home-active')
    assert run(ui.leave_work_tab(page, 'acc140')) is True
    assert page.tab == 'chat'
    assert ('fallback_click',) in page.events
