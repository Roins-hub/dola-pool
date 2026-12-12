"""dola 追问的兜底答话：通用回复、AI 代答（安全检查、出错放弃）、轮询里的先后顺序、设置接口。"""
import asyncio
import re
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import dola_responder as r
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from test_task_deadline import _run
from test_start_confirm import _poll, _stall_run, UNKNOWN_Q


@pytest.fixture(autouse=True)
def reset_settings():
    r.apply_settings({})
    yield
    r.apply_settings({})


def test_generic_reply_restates_parameters_and_says_new():
    first, second = r.generic_reply('16:9', 10, 2, 0), r.generic_reply('16:9', 10, 0, 1)
    assert '16:9' in first and '10 秒' in first and '2 张参考图' in first and '新的视频' in first
    assert '新的生成请求' in second and '参考图' not in second
    assert r.generic_reply(None, None, 0, 0).endswith('提示词。')


ALREADY = 'この動画はすでに生成されています。別の内容で作成しますか？'   # 2026-11-01 15:51 原话


@pytest.mark.parametrize('text,hit', [
    (ALREADY, True), ('既に作成済みです', True), ('这个视频已经生成过了', True),
    ('This video has already been generated.', True),
    (UNKNOWN_Q, False), ('動画を生成しています', False), ('', False), (None, False),
])
def test_says_already_generated(text, hit):
    assert r.says_already_generated(text) is hit


def test_already_generated_gets_a_new_request_reply():
    first = r.generic_reply('16:9', 10, 0, 0, ALREADY)
    second = r.generic_reply('16:9', 10, 0, 1, ALREADY)
    assert '和之前生成过的视频无关' in first and '重新生成' in first and '16:9' in first
    assert '全新的视频' in second and second != first
    assert '无关' not in r.generic_reply('16:9', 10, 0, 0, UNKNOWN_Q)


def test_poll_answers_already_generated_with_the_new_request_wording():
    err, typed = _stall_run([_poll(ALREADY)] * 8, ratio='16:9', with_typed=True)
    replies = [t for t in typed if t != 'Enter']
    assert replies and '和之前生成过的视频无关' in replies[0]


@pytest.mark.parametrize('reply,ok', [
    ('B. 16:9，请直接生成 10 秒视频', True),
    ('好的，改成 9:16 竖幅', False),        # 改了比例
    ('请生成 15 秒', False),                # 改了时长
    ('GIVE_UP', False),
    ('', False),
    ('长' * 300, False),
])
def test_ai_reply_must_match_the_parameters(reply, ok):
    assert (r.check_reply(reply, '16:9', 10) is not None) is ok


class FakeResp:
    def __init__(self, status, data): self.status, self.data = status, data
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def json(self, content_type=None): return self.data


class FakeSession:
    def __init__(self, resp): self.resp, self.calls = resp, []
    def post(self, url, data=None, headers=None):
        self.calls.append((url, headers))
        return self.resp


def test_ai_reply_calls_an_openai_compatible_endpoint_and_checks_the_answer():
    r.apply_settings({'enabled': True, 'base_url': 'https://gw.example/v1', 'api_key': 'sk-abcdef123456', 'model': 'm'})
    good = FakeSession(FakeResp(200, {'choices': [{'message': {'content': '这是新请求，请按 16:9、10 秒重新生成一条。'}}]}))
    assert _run(r.ai_reply('すでに生成されています', '16:9', 10, 1, session=good)).startswith('这是新请求')
    assert good.calls[0][0] == 'https://gw.example/v1/chat/completions'
    assert good.calls[0][1]['Authorization'] == 'Bearer sk-abcdef123456'
    bad = FakeSession(FakeResp(200, {'choices': [{'message': {'content': '那就改成 9:16 吧'}}]}))
    assert _run(r.ai_reply('どちら？', '16:9', 10, 0, session=bad)) is None
    down = FakeSession(FakeResp(500, {}))
    assert _run(r.ai_reply('どちら？', '16:9', 10, 0, session=down)) is None


def test_ai_is_skipped_when_not_configured():
    assert not r.enabled()
    assert _run(r.ai_reply('どちら？', '16:9', 10)) is None
    r.apply_settings({'enabled': True, 'base_url': 'https://gw.example', 'api_key': '', 'model': 'm'})
    assert not r.enabled()


def test_poll_uses_ai_first_and_does_not_repeat_the_same_reply(monkeypatch):
    calls = []
    async def fake_ai(text, ratio, duration, attachments, **kw):
        calls.append((text, ratio, duration))
        return {'action': 'reply', 'category': 'other', 'reply': 'AI：请按 16:9 直接生成', 'reason': '已按原要求选择'}, ''
    monkeypatch.setattr(r, 'ai_decision_detail', fake_ai)
    monkeypatch.setattr(r, 'enabled', lambda: True)
    err, typed = _stall_run([_poll(UNKNOWN_Q, clarifying=True)] * 10, ratio='16:9', with_typed=True)
    assert typed == ['AI：请按 16:9 直接生成']
    assert calls == [(UNKNOWN_Q, '16:9', 10)]
    assert err.category == '网络失败'  # 假上游结束脚本；没有把旧问题再发一遍


def test_settings_endpoint_masks_the_key_and_keeps_it(tmp_path, monkeypatch):
    import server
    from dola_pool.tasks.store import TaskStore
    monkeypatch.setattr(server, 'store', TaskStore(str(tmp_path / 'tasks.db')))
    monkeypatch.setattr(server, '_admin_auth', lambda key: None)
    saved = _run(server.admin_responder_settings_save(server.ResponderPatch(
        enabled=True, base_url='https://gw.example/v1', api_key='sk-secret-9876', model='m'), None))
    assert saved['ready'] and saved['api_key_hint'] == '••••9876' and 'api_key' not in saved
    again = _run(server.admin_responder_settings_save(server.ResponderPatch(model='m2'), None))
    assert again['api_key_set'] and r.SETTINGS['api_key'] == 'sk-secret-9876' and r.SETTINGS['model'] == 'm2'
    r.apply_settings({})
    assert server._load_responder()['api_key'] == 'sk-secret-9876'                # 重启后从库里读回
    with pytest.raises(server.HTTPException):
        _run(server.admin_responder_settings_save(server.ResponderPatch(base_url='gw.example'), None))


class FakeErrResp(FakeResp):
    async def text(self): return '{"error":{"message":"invalid api key"}}'


def test_ai_reply_detail_explains_failures_and_strips_thinking():
    s = r.normalize({'base_url': 'https://gw.example', 'api_key': 'sk-abcdef123456', 'model': 'm'})
    reply, why = _run(r.ai_reply_detail('どちら？', '16:9', 10, 0, settings=s, session=FakeSession(FakeErrResp(401, {}))))
    assert reply is None and 'HTTP 401' in why and 'invalid api key' in why
    think = FakeSession(FakeResp(200, {'choices': [{'message': {'content': '<think>想一想 9:16？</think>请按 16:9 直接生成。'}}]}))
    reply, why = _run(r.ai_reply_detail('どちら？', '16:9', 10, 0, settings=s, session=think))
    assert reply == '请按 16:9 直接生成。' and not why
    reply, why = _run(r.ai_reply_detail('どちら？', '16:9', 10, 0, settings=r.normalize({'base_url': 'https://x'})))
    assert reply is None and '没填全' in why


def test_test_endpoint_uses_the_unsaved_form_values(tmp_path, monkeypatch):
    # 2026-11-01：填完直接点「测试」报「未开启或配置不全」——测试读的是已保存的空设置
    import server
    from dola_pool.tasks.store import TaskStore
    monkeypatch.setattr(server, 'store', TaskStore(str(tmp_path / 'tasks.db')))
    monkeypatch.setattr(server, '_admin_auth', lambda key: None)
    seen = {}
    async def fake_detail(text, ratio, duration, attachments, *, settings=None, **kwargs):
        seen.update(settings)
        seen['kwargs'] = kwargs
        return {'action': 'reply', 'category': 'other', 'reply': '不需要提示词，请直接生成视频。',
                'reason': '只给了提示词', 'evidence': ''}, ''
    monkeypatch.setattr(server.dola_responder, 'ai_decision_detail', fake_detail)
    out = _run(server.admin_responder_test(server.ResponderPatch(
        enabled=False, base_url='https://gw.example/', api_key='sk-typed-1234', model='deepseek'), None))
    assert seen['base_url'] == 'https://gw.example' and seen['api_key'] == 'sk-typed-1234' and seen['model'] == 'deepseek'
    # 测试走真实的判断流程：示例是只给提示词的回复，返回判断和将要发出的回复
    assert seen['kwargs']['site'] == '豆包' and seen['kwargs']['prompt']
    assert out['action'] == '回复追问' and out['reply'].startswith('不需要提示词') and out['saved'] is False
    assert not r.configured()                                   # 测试不保存
    with pytest.raises(server.HTTPException):
        _run(server.admin_responder_test(server.ResponderPatch(base_url='gw.example', api_key='k', model='m'), None))


class FakeGetSession:
    def __init__(self, resp): self.resp, self.calls = resp, []
    def get(self, url, headers=None):
        self.calls.append((url, headers))
        return self.resp


def test_list_models_reads_v1_models_and_explains_failures():
    s = r.normalize({'base_url': 'https://gw.example', 'api_key': 'sk-abcdef123456'})
    sess = FakeGetSession(FakeResp(200, {'data': [{'id': 'gpt-4o-mini'}, {'id': 'DeepSeek-V4'}, {'id': 'gpt-4o-mini'}]}))
    models, why = _run(r.list_models(s, session=sess))
    assert models == ['DeepSeek-V4', 'gpt-4o-mini'] and not why
    assert sess.calls[0][0] == 'https://gw.example/v1/models'
    assert sess.calls[0][1]['Authorization'] == 'Bearer sk-abcdef123456'
    models, why = _run(r.list_models(s, session=FakeGetSession(FakeErrResp(401, {}))))
    assert models == [] and 'HTTP 401' in why
    models, why = _run(r.list_models(r.normalize({'base_url': 'https://gw.example'})))
    assert models == [] and 'API Key' in why


def test_models_endpoint_uses_form_values(tmp_path, monkeypatch):
    import server
    monkeypatch.setattr(server, '_admin_auth', lambda key: None)
    seen = {}
    async def fake_list(settings, **kw):
        seen.update(settings)
        return ['m1', 'm2'], ''
    monkeypatch.setattr(server.dola_responder, 'list_models', fake_list)
    out = _run(server.admin_responder_models(server.ResponderPatch(base_url='https://gw.example/v1', api_key='sk-typed'), None))
    assert out == {'models': ['m1', 'm2']} and seen['api_key'] == 'sk-typed'
    async def failing(settings, **kw):
        return [], '接口返回 HTTP 401（https://gw.example/v1/models）'
    monkeypatch.setattr(server.dola_responder, 'list_models', failing)
    with pytest.raises(server.HTTPException) as err:
        _run(server.admin_responder_models(server.ResponderPatch(base_url='https://gw.example', api_key='k'), None))
    assert err.value.status_code == 502 and 'HTTP 401' in err.value.detail


GENERIC_ERROR = 'エラーが発生しました。もう一度お試しください。'


def test_ai_wait_on_a_generic_error_ends_instead_of_waiting_for_the_timeout(monkeypatch):
    # 2026-12-03 video_81deb2a133: the AI said wait on Dola's generic error, the same reply then
    # came back as 「已处理此条回复」 every poll, and the task sat until the 30-minute timeout.
    calls = []
    async def fake_ai(text, ratio, duration, attachments, **kw):
        calls.append(text)
        return {'action': 'wait', 'category': 'other', 'reply': '', 'reason': '可能在处理'}, ''
    monkeypatch.setattr(r, 'ai_decision_detail', fake_ai)
    monkeypatch.setattr(r, 'enabled', lambda: True)
    err, typed = _stall_run([_poll(GENERIC_ERROR)] * 10, ratio='16:9', with_typed=True)
    assert err.category == '上游生成失败' and GENERIC_ERROR in str(err)
    assert err.generation_started is False
    assert calls == [GENERIC_ERROR] and typed == []


def test_ai_wait_on_an_ordinary_question_keeps_waiting(monkeypatch):
    async def fake_ai(text, ratio, duration, attachments, **kw):
        return {'action': 'wait', 'category': 'other', 'reply': '', 'reason': '在生成'}, ''
    monkeypatch.setattr(r, 'ai_decision_detail', fake_ai)
    monkeypatch.setattr(r, 'enabled', lambda: True)
    err = _stall_run([_poll(UNKNOWN_Q)] * 10, ratio='16:9')
    assert err.category == '网络失败'   # only the scripted end stops it


def test_plain_switch_saves_through_the_settings_endpoint(tmp_path, monkeypatch):
    import server
    from dola_pool.tasks.store import TaskStore
    monkeypatch.setattr(server, 'store', TaskStore(str(tmp_path / 'tasks.db')))
    monkeypatch.setattr(server, '_admin_auth', lambda key: None)
    try:
        assert _run(server.admin_responder_settings(None))['plain_switch'] is True
        saved = _run(server.admin_responder_settings_save(server.ResponderPatch(plain_switch=False), None))
        assert saved['plain_switch'] is False and r.plain_switch() is False
        r.apply_settings({})
        assert server._load_responder()['plain_switch'] is False                    # 重启后从库里读回
    finally:
        r.apply_settings({})
