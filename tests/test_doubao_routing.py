"""截图回归：创作参数、普通助手误接单、AI 原文格式和客户端问号编码。"""
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import dola_responder as r
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from test_ai_dialogue import bounded_gen, decision, stub_ai
from test_dola_responder import FakeResp, FakeSession
from test_doubao import FREE_ACCEPTED, _FakeDP, _pool, _run, _stubs


@pytest.fixture(autouse=True)
def settings_reset():
    r.apply_settings({})
    yield
    r.apply_settings({})


@pytest.mark.parametrize('model', ['seedance_v2.0_mini', 'seedance_v2.0', 'seedance_v2.0_std', 'seedance_v2.5'])
def test_doubao_video_ability_includes_resolution_for_original_and_followup(model):
    from protocol import doubao_site
    dp = doubao_site.load()
    for conv in ('', 'original-conversation'):
        payload, _, _ = dp.build_payload([], '清晨湖面', {'fp':'test'}, 10, model, '16:9', conversation_id=conv)
        param = json.loads(payload['chat_ability']['ability_param'])
        assert payload['chat_ability']['ability_type'] == 17
        assert param['resolution'] == '720p' and param['model'] == model
        assert param['duration'] == 10 and param['ratio'] == '16:9'
        assert payload['client_meta']['conversation_id'] == conv


def test_doubao_native_video_payload_includes_current_web_creation_routing_fields():
    from protocol import dola_pure_api, doubao_site

    dp = doubao_site.load()
    payload, _, _ = dp.build_payload([], '一只猫微笑', {'fp':'test'}, 10,
                                     'seedance_v2.0', 'auto')
    assert payload['client_meta']['bot_id'] == '7338286299411103781'
    assert payload['chat_ability']['ability_type'] == 17
    assert payload['option']['conversation_mode'] == 1
    assert payload['option']['is_old_user'] is True
    assert payload['option']['support_lazy_fetch_stream'] is True
    # 2026-12-05 网页（pc_version 3.48.5）：collect_id / collection_id 空串，ext 不带 fp，带定位权限状态
    assert payload['option']['collect_id'] == '' and payload['ext']['collection_id'] == ''
    assert 'fp' not in payload['ext'] and payload['ext']['commerce_credit_config_enable'] == '0'
    assert [p['permission_name'] for p in payload['client_meta']['local_permissions']] == [
        'ACCESS_COARSE_LOCATION', 'ACCESS_FINE_LOCATION', 'ACCESS_BACKGROUND_LOCATION']
    assert payload['messages'][-1]['content_block'][0]['extra_info'] == {}
    assert payload['messages'][-1]['content_block'][0]['content']['text_block']['text'] == '生成视频：一只猫微笑，10s，720p'
    assert doubao_site.PC_VERSION == '3.48.5'
    assert payload['option']['general_task_param'] == {'server_do_compare': True}
    assert payload['option']['queue_client_state']['queue_submit_mode'] == 2
    assert payload['option']['aggregate_params']['conversation_mode'] == '1'
    assert json.loads(payload['ext']['general_task_param']) == {'server_do_compare': True}
    assert payload['ext']['is_finish'] == '1'
    ability = json.loads(payload['chat_ability']['ability_param'])
    assert ability['model'] == 'seedance_v2.0' and ability['duration'] == 10
    assert ability['ratio'] == 'auto' and ability['resolution'] == '720p'

    dola_payload, _, _ = dola_pure_api.build_payload([], '一只猫微笑', {'fp':'test'}, 10,
                                                     'seedance_v2.0', '16:9')
    assert 'conversation_mode' not in dola_payload['option']
    assert 'general_task_param' not in dola_payload['ext']
    assert dola_payload['ext']['fp'] == 'test' and dola_payload['option']['collect_id']
    assert 'local_permissions' not in dola_payload['client_meta']
    assert 'extra_info' not in dola_payload['messages'][-1]['content_block'][0]


def test_markdown_removed_from_ai_evidence_is_still_the_same_original_quote():
    text = '很抱歉，我目前**不能直接生成视频文件**，只能提供提示词。'
    data = decision('stop', 'other', text='很抱歉，我目前不能直接生成视频文件')
    errors = []
    out = r.check_decision(data, text, errors=errors)
    assert out['action'] == 'stop' and not errors


def test_ai_evidence_ignores_line_wraps_but_still_rejects_invented_claim():
    text = '免费额度\n**已用完**，请稍后再试。'
    data = decision('switch_account', 'quota', text='免费额度已用完')
    assert r.check_decision(data,text)['action'] == 'switch_account'
    data['evidence'] = '已扣除20点额度'
    errors = []
    assert r.check_decision(data,text, errors=errors) is None
    assert '证据与上游原文不匹配' in errors[0]


def test_ai_validation_reason_distinguishes_unsupported_action_and_model_change():
    text = '请选择方案'
    data = decision(text=text)
    data['action'] = 'change_model'
    errors = []
    assert r.check_decision(data, text, errors=errors) is None
    assert errors == ['AI 判断的动作或分类不受支持']
    data.update(action='reply', reply='改用 Seedance 2.5')
    errors = []
    assert r.check_decision(data,text,model='Seedance 2.0 Fast',errors=errors) is None
    assert errors == ['AI 代答改变了请求模型，已停止发送']


def test_default_ratio_accepts_request_consistent_reply_and_explicit_ratio_is_strict():
    assert r.check_reply('请按16:9生成10秒视频','default',10)
    assert r.check_reply('请按16:9生成10秒视频','9:16',10) is None


def test_ai_receives_the_end_of_a_long_finished_reply_and_detailed_validation_error():
    text = '已整理提示词：' + '场景描述。' * 350 + '\n要不要我再帮你写一个中文版？'
    seen = []
    class Session(FakeSession):
        def post(self, url, data=None, headers=None):
            seen.append(json.loads(data))
            return super().post(url,data,headers)
    data = decision('stop', 'other', text='要不要我再帮你写一个中文版？')
    sess = Session(FakeResp(200, {'choices':[{'message':{'content':json.dumps(data)}}]}))
    cfg = {'base_url':'https://gw.example','api_key':'test','model':'m'}
    out,why = _run(r.ai_decision_detail(text,'16:9',15,settings=cfg,session=sess))
    assert out['action'] == 'stop' and not why
    assert '要不要我再帮你写一个中文版？' in json.loads(seen[0]['messages'][1]['content'])['assistant_text']
    data['evidence'] = '助手没有说的内容'
    bad = Session(FakeResp(200, {'choices':[{'message':{'content':json.dumps(data)}}]}))
    out,why = _run(r.ai_decision_detail(text,settings=cfg,session=bad))
    assert out is None and '证据与上游原文不匹配' in why


@pytest.mark.parametrize('enabled',[True,False])
@pytest.mark.parametrize('text',[
    '我目前**不能直接生成视频文件**，可以给你提示词。',
    'Seedance 2.5 仅向200元档和500元档会员开放，请升级套餐。',
    '好的，我先去看看今天的天气怎么样，要不要一起？',
])
def test_plain_assistant_reports_route_failure_without_claiming_quota_or_plan(tmp_path, monkeypatch, enabled, text):
    calls = stub_ai(monkeypatch,decision('switch_account','plan',text))
    monkeypatch.setattr(r,'enabled',lambda:enabled)
    plain = {'agent_name':'豆包','use_creation':'0','has_video_gen':'0'}
    dp = _FakeDP([(0,text,[],plain),(1,'好的，这是文字版的描述。',[],plain)])
    with pytest.raises(UpstreamReplyError) as caught:
        bounded_gen(monkeypatch,tmp_path,dp)
    assert caught.value.category == '视频技能未生效'
    from dola_pool.dialogue.generation_errors import VideoSkillUnavailableError
    assert isinstance(caught.value, VideoSkillUnavailableError)
    assert caught.value.generation_started is False
    # 以提问收尾的才请 AI 判断；AI 判了「不是回复」就照旧结束，不再用程序规则代答
    asked_ai = enabled and text.endswith('？')
    assert bool(calls) == asked_ai
    # 2026-12-05 起：自称不能生成 → 程序催一次直接生成；会员 / 升级不代答；AI 关闭时追问也催一次
    if '会员' in text or asked_ai:
        assert not dp.replies
    else:
        assert len(dp.replies) == 1 and '生成视频' in dp.replies[0]
    assert not dp.downloaded


ACC156 = ('✅ 视频生成提示词（可直接复制）\n> 16:9，时长5秒，电影感写实镜头，清晨湖面，一只白鹭低飞掠过\n'
          '你现在是要我直接帮你发起这个视频生成吗?')
PLAIN = {'agent_name':'豆包','use_creation':'0','has_video_gen':'0'}


@pytest.mark.parametrize('text,expected', [
    (ACC156, True),
    ('需要我现在帮你生成这个视频吗？', True),
    ('要不要我直接开始生成？', True),
    ('要不要我再帮你优化一版视频生成提示词？', False),
    ('我目前无法发起视频生成，可以给你提示词。', False),
    ('本次使用Seedance生成。以下是最终提示词，要不要中文版？', False),
])
def test_creation_offer_wording(text, expected):
    from dola_pool.generation import doubao_gen
    assert doubao_gen.wants_creation_confirmation(text) is expected


@pytest.mark.parametrize('enabled',[True,False])
def test_plain_assistant_offering_to_launch_gets_confirmed(tmp_path, monkeypatch, enabled):
    # 2026-12-04 acc156：豆包给出提示词后问「要我直接帮你发起这个视频生成吗」，被误判为视频技能未生效
    calls = stub_ai(monkeypatch, decision('stop','other',ACC156))
    monkeypatch.setattr(r,'enabled',lambda:enabled)
    dp = _FakeDP([(0,ACC156,[],PLAIN),(1,FREE_ACCEPTED,[])], vid_after=1)
    result = bounded_gen(monkeypatch,tmp_path,dp)
    assert result['site'] == 'doubao' and dp.replies == ['确认生成'] and not calls


def test_plain_question_is_answered_once_by_ai(tmp_path, monkeypatch):
    text = '提示词已经写好了，你想现在就用它出片吗？'
    calls = stub_ai(monkeypatch, decision('reply','other',text,reply='是的，请直接生成视频'))
    dp = _FakeDP([(0,text,[],PLAIN),(1,FREE_ACCEPTED,[])], vid_after=1)
    result = bounded_gen(monkeypatch,tmp_path,dp)
    assert result['site'] == 'doubao' and dp.replies == ['是的，请直接生成视频'] and len(calls) == 1


def test_plain_reply_after_ai_answer_keeps_conversation(tmp_path, monkeypatch):
    text = '提示词已经写好了，你想现在就用它出片吗？'
    stub_ai(monkeypatch, decision('reply','other',text,reply='是的，请直接生成视频'))
    dp = _FakeDP([(0,text,[],PLAIN),(1,'好的，这是另一版提示词。',[],PLAIN)])
    with pytest.raises(TimeoutError, match='确认回复被普通对话接走'):
        bounded_gen(monkeypatch,tmp_path,dp)
    assert dp.replies == ['是的，请直接生成视频'] and not dp.downloaded


def test_plain_assistant_reply_stops_dispatch_without_disabling_the_account(tmp_path, monkeypatch):
    _,pool = _pool(tmp_path,monkeypatch)
    calls = []
    async def generate(account,*args,**kwargs):
        calls.append(account)
        raise UpstreamReplyError('视频技能未生效','普通助手没有调用创作',
                                 generation_started=False,allow_account_retry=False)
    pool._generate_effective=generate
    with pytest.raises(UpstreamReplyError,match='视频技能未生效'):
        _run(pool.generate_video('猫','16:9',10,'doubao-seedance-2.0-fast'))
    row=next(a for a in pool.list_accounts() if a['name']=='db1')
    assert calls==['db1'] and row['login_ok']==1 and not row['abnormal_until'] and not row['rate_limited']
    assert pool.used_today('db1')==0


def test_readonly_recovery_ends_plain_chat_but_keeps_genuine_generation_pending(tmp_path,monkeypatch):
    from dola_pool.generation import doubao_gen as g
    state=tmp_path/'cookie_state.json'
    state.write_text(json.dumps({'cookies':{'sessionid':{'value':'test'}}}),encoding='utf-8')
    dp=_FakeDP([(0,'当前套餐不可用于创作使用。',[],{'agent_name':'豆包'})])
    monkeypatch.setattr(g,'_site',lambda:dp)
    monkeypatch.setattr(g,'_session',lambda *args:(SimpleNamespace(close=lambda:None),{},{}))
    out=g.fetch_conversation_video(state,'conv1',output_dir=tmp_path)
    assert out['final'] is True and not out['plan_unavailable'] and not dp.replies
    dp.script=[(0,FREE_ACCEPTED,[],{'agent_name':'Agent-Creation','use_creation':'1'})]
    assert g.fetch_conversation_video(state,'conv1',output_dir=tmp_path)['final'] is False
    dp.script=[(0,'仅整理提示词',[],{'agent_name':'豆包'})]
    dp.vid_after=0
    assert g.fetch_conversation_video(state,'conv1',output_dir=tmp_path)['local_path']
    assert not dp.replies


@pytest.mark.parametrize('prompt',[
    '???????????,????????????,??????????,????????,??????,????,???????',
    '??F-16??????????????,????????,?????????,????,??????,??????',
    '\ufffd'*25,
])
def test_corrupted_client_prompt_is_rejected_before_any_task_or_account_access(prompt):
    import server
    with pytest.raises(server.HTTPException) as caught:
        _run(server._submit_task({},'doubao-seedance-2.5',prompt,None,10,[]))
    assert caught.value.status_code==422 and 'UTF-8' in caught.value.detail


@pytest.mark.parametrize('prompt',['test','一只白鹭贴着水面起飞','What happens next? A bird flies away.',
                                  '人物问：“你去哪儿？”然后转身。','屏幕显示??????这六个问号，随后画面切换到海边'])
def test_valid_prompts_and_normal_questions_keep_their_text(prompt):
    import server
    assert server._check_prompt_encoding(prompt) is None


def test_doubao_images_are_registered_like_the_web_before_the_first_turn(monkeypatch):
    from protocol import doubao_site

    dp = doubao_site.load()
    calls = []
    monkeypatch.setattr(dp, 'dola_api_post_json', lambda _s, _c, endpoint, body, **_k: calls.append((endpoint, body)) or {'code': 0})
    image = {'name': 'a.jpg', 'uri': 'tos-cn-i-a9rns2rl98/x.jpg', 'width': 940, 'height': 940,
             'md5': 'm', 'size': 46597, 'ext': 'jpg', 'identifier': 'id-1'}
    assert dp.pre_handle_image_attachments(None, {}, [image], local_message_id='msg-1') == []
    endpoint, body = calls[0]
    assert endpoint == '/alice/message/pre_handle_v2_without_conv'
    assert body['local_message_id'] == 'msg-1' and body['uplink_entity']['identifier'] == 'id-1'
    entity = body['uplink_entity']
    assert entity['entity_type'] == 2 and entity['entity_content']['image'] == {'key': image['uri']}
    assert entity['entity_content']['file'] == {'file_name': 'a.jpg', 'key': image['uri'], 'file_type': 2,
                                                'image': {'key': image['uri']}, 'md5': 'm', 'size': 46597}
    # the attachment in the message carries the same identifier, and the web's file format
    payload, _, msg_id = dp.build_payload([image], '猫咪笑起来', {'fp': 't'}, 5, 'seedance_v2.0_mini', 'auto',
                                          local_message_id='msg-1')
    attachment = payload['messages'][0]['content_block'][0]['content']['attachment_block']['attachments'][0]
    assert msg_id == 'msg-1' and payload['messages'][0]['local_message_id'] == 'msg-1'
    assert attachment['identifier'] == 'id-1' and attachment['image']['image_ori']['format'] == 'jpg'
    # in an existing conversation the web uses pre_handle_v2 with the conversation ids
    calls.clear()
    dp.pre_handle_image_attachments(None, {}, [image], conversation_id='c', section_id='s', local_message_id='m2')
    assert calls[0][0] == '/alice/message/pre_handle_v2'
    assert calls[0][1]['conversation_id'] == 'c' and calls[0][1]['section_id'] == 's'


def test_doubao_image_registration_failure_is_only_a_warning(monkeypatch):
    from protocol import doubao_site

    dp = doubao_site.load()

    def boom(*_a, **_k):
        raise RuntimeError('code=710012001 bad')

    monkeypatch.setattr(dp, 'dola_api_post_json', boom)
    warnings = dp.pre_handle_image_attachments(None, {}, [{'name': 'a.jpg', 'uri': 'u', 'width': 1, 'height': 1}])
    assert len(warnings) == 1 and 'pre_handle_v2_without_conv failed' in warnings[0]


def test_dola_attachment_format_is_unchanged():
    from protocol import dola_pure_api

    attachment = dola_pure_api.build_attachment({'name': 'a.jpg', 'uri': 'u', 'width': 1, 'height': 1, 'ext': 'jpg'})
    assert attachment['image']['image_ori']['format'] == ''


def test_priority_setting_is_normalized():
    assert r.normalize({'priority': 'ai'})['priority'] == 'ai'
    assert r.normalize({'priority': 'whatever'})['priority'] == 'rules'
    assert r.normalize({})['priority'] == 'rules'


def test_ai_first_answers_before_the_rules(tmp_path, monkeypatch):
    calls = stub_ai(monkeypatch, decision('reply','other',ACC156,reply='是的，请直接发起这个视频生成'))
    monkeypatch.setitem(r.SETTINGS,'priority','ai')
    dp = _FakeDP([(0,ACC156,[],PLAIN),(1,FREE_ACCEPTED,[])], vid_after=1)
    result = bounded_gen(monkeypatch,tmp_path,dp)
    assert result['site'] == 'doubao' and dp.replies == ['是的，请直接发起这个视频生成'] and len(calls) == 1


def test_ai_first_falls_back_to_rules_when_ai_waits(tmp_path, monkeypatch):
    calls = stub_ai(monkeypatch, decision('wait','other',ACC156))
    monkeypatch.setitem(r.SETTINGS,'priority','ai')
    dp = _FakeDP([(0,ACC156,[],PLAIN),(1,FREE_ACCEPTED,[])], vid_after=1)
    result = bounded_gen(monkeypatch,tmp_path,dp)
    assert result['site'] == 'doubao' and dp.replies == ['确认生成'] and len(calls) == 1


def test_ai_first_can_stop_a_refusal(tmp_path, monkeypatch):
    text = '这个内容我没办法帮你生成哦，换个主题试试吧？'
    stub_ai(monkeypatch, decision('stop','content',text))
    monkeypatch.setitem(r.SETTINGS,'priority','ai')
    dp = _FakeDP([(0,text,[],PLAIN)])
    with pytest.raises(UpstreamReplyError) as caught:
        bounded_gen(monkeypatch,tmp_path,dp)
    assert 'AI 判断' in caught.value.reply and not dp.replies


def test_ai_first_cannot_accept_a_changed_duration(tmp_path, monkeypatch):
    # 2026-12-05 起参数被改也先给 AI；只回「确认」等于接受改动，不发送，交回程序按参数不符结束
    text = '好的，我按时长10秒、16:9 为你生成，请确认后我再开始。'
    calls = stub_ai(monkeypatch, decision('reply','other',text,reply='确认'))
    monkeypatch.setitem(r.SETTINGS,'priority','ai')
    dp = _FakeDP([(0,text,[])])
    with pytest.raises(Exception, match='时长'):
        bounded_gen(monkeypatch,tmp_path,dp)
    assert len(calls) == 1 and calls[0][1]['mismatch'] and not dp.replies


def test_ai_first_answers_a_changed_duration_with_the_original_parameters(tmp_path, monkeypatch):
    text = '好的，我按时长10秒、16:9 为你生成，请确认后我再开始。'
    reply = '不改时长，请按原请求 5 秒、16:9 直接生成视频。'
    calls = stub_ai(monkeypatch, decision('reply','other',text,reply=reply))
    monkeypatch.setitem(r.SETTINGS,'priority','ai')
    dp = _FakeDP([(0,text,[]),(1,FREE_ACCEPTED,[])], vid_after=1)
    assert bounded_gen(monkeypatch,tmp_path,dp)['site'] == 'doubao'
    assert dp.replies == [reply] and len(calls) == 1


@pytest.mark.parametrize('reply,ok', [
    ('请按 5 秒、16:9 生成', True), ('确认', False), ('请按 5 秒生成', False),
    ('请按 Seedance 2.0 Mini、5 秒、16:9 生成', True),
])
def test_restating_original_parameters(reply, ok):
    model = 'Seedance 2.0 Mini' if 'Seedance' in reply else ''
    assert r.restates_params(reply, '16:9', 5, model) is ok


# 2026-12-04 acc156：豆包只给了提示词并追问要不要补负面提示词；明确说「不要提示词，直接生成视频」后能出片
PROMPT_ONLY = ('✅ 视频生成提示词（可直接复制使用）\n> 清晨云海翻涌的连绵群山，第一缕朝阳越过山脊，宽屏16:9，时长15秒\n'
               '要不要我再帮你补一版**负面提示词**，用来避免画面模糊、畸变、伪影这类问题?')


@pytest.mark.parametrize('text,expected', [
    (PROMPT_ONLY, True),
    ('本次使用Seedance生成。以下是最终提示词，要不要中文版？', True),
    ('这是分镜脚本，需要我再细化吗？', True),
    ('我目前**不能直接生成视频文件**，可以给你提示词。', False),
    ('Seedance 2.5 需要开通会员，这里先给你提示词。', False),
    ('好的，我先去看看今天的天气。', False),
    (ACC156, False),                                  # 问要不要发起：走确认
    ('提示词已经写好了，你想现在就用它出片吗？', False),
])
def test_prompt_only_wording(text, expected):
    from dola_pool.generation import doubao_gen
    assert doubao_gen.offers_only_prompt(text) is expected


# 和任务参数一致的版本（任务 5 秒）：参数被改的回复始终由程序处理，不交给 AI
PROMPT_ONLY_5 = PROMPT_ONLY.replace('时长15秒', '时长5秒')


@pytest.mark.parametrize('mode', ['off', 'rules', 'ai_wait'])
def test_prompt_only_reply_is_pushed_to_generate_once(tmp_path, monkeypatch, mode):
    calls = stub_ai(monkeypatch, decision('wait', 'other', PROMPT_ONLY_5, reply=''))
    monkeypatch.setattr(r, 'enabled', lambda: mode != 'off')
    monkeypatch.setitem(r.SETTINGS, 'priority', 'ai' if mode == 'ai_wait' else 'rules')
    dp = _FakeDP([(0, PROMPT_ONLY_5, [], PLAIN), (1, FREE_ACCEPTED, [])], vid_after=1)
    result = bounded_gen(monkeypatch, tmp_path, dp)
    assert result['site'] == 'doubao' and len(dp.replies) == 1
    assert dp.replies[0].startswith('不需要提示词') and '生成视频' in dp.replies[0]
    # 程序优先不问 AI；AI 优先先问 AI，AI 判「继续等待」时由程序催
    assert bool(calls) == (mode == 'ai_wait')


def test_ai_first_prompt_only_is_answered_by_ai(tmp_path, monkeypatch):
    # 2026-12-05：AI 优先时只给提示词也先交给 AI，AI 的回复代替程序那句固定的话
    calls = stub_ai(monkeypatch, decision('reply', 'other', PROMPT_ONLY_5, reply='不用补充提示词，请立即生成视频。'))
    monkeypatch.setitem(r.SETTINGS, 'priority', 'ai')
    dp = _FakeDP([(0, PROMPT_ONLY_5, [], PLAIN), (1, FREE_ACCEPTED, [])], vid_after=1)
    result = bounded_gen(monkeypatch, tmp_path, dp)
    assert result['site'] == 'doubao' and dp.replies == ['不用补充提示词，请立即生成视频。'] and len(calls) == 1


@pytest.mark.parametrize('first', ['ai', 'program'])
def test_ai_first_retries_prompt_only_once_with_ai_then_ends(tmp_path, monkeypatch, first):
    # 催过一次仍只给文字：AI 优先时让 AI 换个说法再催一次，还不行才结束
    from dola_pool.dialogue.generation_errors import VideoSkillUnavailableError
    answers = iter([None if first == 'program' else '不用补充提示词，请立即生成视频。',
                    '这是新的生成请求，请现在调用视频生成功能出片。', '不该发出的第三次'])
    calls = []
    async def analyze(text, **kwargs):
        calls.append(kwargs.get('history'))
        reply = next(answers)
        if reply is None:
            return decision('wait', 'other', text, reply=''), ''
        return decision('reply', 'other', text, reply=reply), ''
    monkeypatch.setattr(r, 'enabled', lambda: True)
    monkeypatch.setattr(r, 'ai_decision_detail', analyze)
    monkeypatch.setitem(r.SETTINGS, 'priority', 'ai')
    again = '好的，这是优化后的提示词，要不要再补一版负面提示词？'
    third = '这是第三版提示词，需要我再改吗？'
    dp = _FakeDP([(0, PROMPT_ONLY_5, [], PLAIN), (1, again, [], PLAIN), (2, third, [], PLAIN)])
    with pytest.raises(VideoSkillUnavailableError):
        bounded_gen(monkeypatch, tmp_path, dp)
    assert len(dp.replies) == 2 and dp.replies[1] == '这是新的生成请求，请现在调用视频生成功能出片。'
    assert dp.replies[0].startswith('不需要提示词' if first == 'program' else '不用补充提示词')
    assert len(calls) == 2 and calls[1]                        # 第二次判断带着第一次的回复记录
    assert not dp.downloaded


def test_prompt_only_again_after_push_ends_without_a_second_push(tmp_path, monkeypatch):
    from dola_pool.dialogue.generation_errors import VideoSkillUnavailableError
    dp = _FakeDP([(0, PROMPT_ONLY, [], PLAIN), (1, '好的，这是优化后的提示词，要不要再补一版？', [], PLAIN)])
    with pytest.raises(VideoSkillUnavailableError, match='已要求豆包直接生成视频'):
        bounded_gen(monkeypatch, tmp_path, dp)
    assert len(dp.replies) == 1 and not dp.downloaded


def test_direct_video_reply_restates_parameters_only():
    out = r.direct_video_reply('16:9', 15, 2)
    assert out.startswith('不需要提示词') and '16:9' in out and '15 秒' in out and '2 张参考图' in out
    assert r.check_reply(out, '16:9', 15) == out
    assert r.direct_video_reply('default', None, 0).endswith('生成视频。')


@pytest.mark.parametrize('category,skill', [('other', True), ('model_unavailable', True), ('content', False)])
def test_ai_first_stop_on_plain_assistant_pauses_the_account(tmp_path, monkeypatch, category, skill):
    # 2026-12-05 acc156：网页端没开视频创作，普通助手说调不了、让去视频生成入口；AI 判结束时
    # 不能结束客户任务，要按「未进入视频创作」暂停这个号、换号重试
    from dola_pool.dialogue.generation_errors import UpstreamReplyError, VideoSkillUnavailableError
    text = '很抱歉，我没办法直接调用 Seedance 2.0 执行视频生成任务。你可以复制原始提示词，前往视频生成入口提交。'
    calls = stub_ai(monkeypatch, decision('stop', category, text, reply=''))
    monkeypatch.setitem(r.SETTINGS, 'priority', 'ai')
    dp = _FakeDP([(0, text, [], PLAIN)])
    with pytest.raises(VideoSkillUnavailableError if skill else UpstreamReplyError) as err:
        bounded_gen(monkeypatch, tmp_path, dp)
    assert isinstance(err.value, VideoSkillUnavailableError) is skill
    assert len(calls) == 1 and not dp.replies and not dp.downloaded


def test_plain_assistant_switch_can_be_turned_off(tmp_path, monkeypatch):
    # 面板关掉「豆包无法进入视频创作时换号」：AI 判结束就按 AI 判断结束任务，不暂停账号
    from dola_pool.dialogue.generation_errors import UpstreamReplyError, VideoSkillUnavailableError
    text = '很抱歉，我没办法直接调用 Seedance 2.0 执行视频生成任务。你可以复制原始提示词，前往视频生成入口提交。'
    stub_ai(monkeypatch, decision('stop', 'other', text, reply=''))
    monkeypatch.setitem(r.SETTINGS, 'priority', 'ai')
    monkeypatch.setitem(r.SETTINGS, 'plain_switch', False)
    dp = _FakeDP([(0, text, [], PLAIN)])
    with pytest.raises(UpstreamReplyError) as err:
        bounded_gen(monkeypatch, tmp_path, dp)
    assert not isinstance(err.value, VideoSkillUnavailableError)


def test_plain_switch_setting_defaults_on_and_saves():
    assert r.normalize({})['plain_switch'] is True
    assert r.normalize({'plain_switch': False})['plain_switch'] is False
    assert r.normalize({'plain_switch': None})['plain_switch'] is True
