"""Execute the actual browser poll parser with synthetic upstream responses."""
import ast
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def poll_messages(messages):
    node = shutil.which('node')
    if not node:
        pytest.skip('node required')
    tree = ast.parse((ROOT / 'dola_pool/automation/video_worker.py').read_text(encoding='utf-8'))
    code = next(ast.literal_eval(n.value) for n in tree.body
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == 'POLL_JS' for t in n.targets))
    payload = {'downlink_body': {'pull_singe_chain_downlink_body': {'messages': messages}}}
    script = (
        'globalThis.crypto = require("node:crypto").webcrypto;\n'
        'globalThis.fetch = async () => ({ok:true,status:200,json:async()=>('
        + json.dumps(payload) + ')});\n'
        + '(' + code + ')({conversationId:"test"})'
        '.then(r=>process.stdout.write(JSON.stringify(r)))'
        '.catch(e=>{console.error(e);process.exit(1)});'
    )
    result = subprocess.run([node], input=script, text=True, encoding='utf-8',
                            capture_output=True, check=True, timeout=15)
    return json.loads(result.stdout)


def text_block(text):
    return {'block_type': 10000, 'content': {'text_block': {'text': text}}}


def test_latest_assistant_uses_message_index_not_array_order_or_user_echo():
    result = poll_messages([
        {'user_type': 2, 'index_in_conv': '9007199254740994', 'content_block': [text_block('最新回复')]},
        {'user_type': 1, 'index_in_conv': '9007199254740992', 'content_block': [text_block('请选择 5 秒')]},
        {'user_type': 2, 'index_in_conv': '9007199254740993', 'content_block': [text_block('旧回复')]},
    ])
    assert result['latestAssistant']['text'] == '最新回复'


def test_new_user_turn_prevents_replaying_previous_assistant_question():
    result = poll_messages([
        {'user_type': 2, 'index_in_conv': 1, 'content_block': [text_block('请选择时长：A. 5秒 B. 10秒')]},
        {'user_type': 1, 'index_in_conv': 2, 'content_block': [text_block('A. 5秒')]},
    ])
    assert result['latestAssistant'] is None


def test_unordered_or_empty_latest_message_cannot_reuse_old_question():
    assert poll_messages([{'user_type': 2, 'content_block': [text_block('旧时长问题')]}])['latestAssistant'] is None
    result = poll_messages([
        {'user_type': 2, 'index_in_conv': 1, 'content_block': [text_block('旧时长问题')]},
        {'user_type': 2, 'index_in_conv': 2, 'content_block': []},
    ])
    assert result['latestAssistant']['text'] == ''


@pytest.mark.parametrize('message', [
    {'user_type': 2, 'content_block': [text_block('正在生成，预计等待 3 分钟')]},
    {'user_type': '2', 'content': '', 'content_block': [text_block('正在生成，预计等待 3 分钟')]},
    {'user_type': 2, 'content': '{invalid', 'content_block': [text_block('正在生成，预计等待 3 分钟')]},
    {'user_type': 2, 'content': json.dumps([text_block('正在生成，预计等待 3 分钟')])},
    {'role': 'assistant', 'content': [text_block('正在生成，预计等待 3 分钟')]},
    {'sender': {'role': 'assistant'}, 'content': [text_block('正在生成，预计等待 3 分钟')]},
    {'user_type': 2, 'brief': '正在生成，预计等待 3 分钟'},
    {'user_type': 2, 'ext': {'brief': '正在生成，预计等待 3 分钟'}},
])
def test_poll_recognizes_assistant_replies(message):
    result = poll_messages([message])
    assert result['assistantTexts'] == ['正在生成，预计等待 3 分钟']
    assert result['texts'] == result['assistantTexts']


def test_poll_excludes_user_and_unmarked_text_from_assistant_notes():
    result = poll_messages([
        {'user_type': 1, 'role': 'assistant', 'content_block': [text_block('用户提示词')]},
        {'content': [text_block('未标记文本')]},
        {'user_type': 1, 'brief': '用户摘要'},
        {'user_type': 2, 'content_block': [text_block('Dola 回复')], 'brief': '截断摘要'},
    ])
    assert result['assistantTexts'] == ['Dola 回复']
    assert '用户提示词' in result['texts']
    assert '截断摘要' not in result['texts']


def test_poll_keeps_videos_and_deduplicates_modern_and_legacy_blocks():
    def video(url, model):
        return {'block_type': 2074, 'content': {'creation_block': {'creations': [
            {'type': 2, 'video': {'download_url': url, 'video_model': model}}]}}}
    blocks = [text_block('已生成'), video('https://example.invalid/one.mp4', 'model-one')]
    result = poll_messages([{'user_type': 2, 'content_block': blocks,
                            'content': json.dumps(blocks + [video('https://example.invalid/two.mp4', 'model-two')])}])
    assert result['assistantTexts'] == ['已生成']
    assert result['texts'] == ['已生成']
    assert result['videos'] == ['https://example.invalid/one.mp4', 'https://example.invalid/two.mp4']
    assert result['videoModels'] == ['model-one', 'model-two']


def test_any_tool_reports_a_creation_card_anywhere_in_the_conversation():
    """10-28：受理（带卡片）在前面一条，最新一条是纯文字——anyTool 仍为真，兜底不能判「在等答话」。"""
    card = {'ai_creation_tool_list': json.dumps([{'status': 2, 'fail_code': '0'}]), 'is_finish': '1'}
    result = poll_messages([
        {'user_type': 2, 'index_in_conv': 3, 'ext': card, 'content_block': [text_block('5分後に生成されます')]},
        {'user_type': 2, 'index_in_conv': 4, 'ext': {'is_finish': '1'}, 'content_block': [text_block('補足です')]},
    ])
    assert result['anyTool'] is True and result['latestAssistant']['tools'] == []
    question = poll_messages([
        {'user_type': 2, 'index_in_conv': 3, 'ext': {'is_finish': '1'}, 'content_block': [text_block('どちらにしますか？')]},
    ])
    assert question['anyTool'] is False and question['latestAssistant']['finished'] is True


def test_video_gen_clarifying_flags_and_attachment_count():
    """2026-10-31 实测链：受理 has_video_gen=1；追问 is_creation_clarifying=1；附件是单独一条用户消息（10052）。"""
    result = poll_messages([
        {'user_type': 1, 'index_in_conv': 1, 'content_block': [{'block_type': 10052}, {'block_type': 10052}]},
        {'user_type': 1, 'index_in_conv': 2, 'content_block': [text_block('生成された動画：…')]},
        {'user_type': 2, 'index_in_conv': 4, 'ext': {'is_finish': '1', 'is_creation_clarifying': '1'},
         'content_block': [text_block('どちらにしますか？')]},
    ])
    assert result['userAttachments'] == 2 and result['anyVideoGen'] is False
    assert result['latestAssistant']['clarifying'] is True and result['latestAssistant']['videoGen'] is False
    accepted = poll_messages([
        {'user_type': 1, 'index_in_conv': 1, 'content_block': [text_block('生成された動画：…')]},
        {'user_type': 2, 'index_in_conv': 3, 'ext': {'is_finish': '1', 'has_video_gen': '1'},
         'content_block': [text_block('5分以内に生成されます')]},
    ])
    assert accepted['anyVideoGen'] is True and accepted['latestAssistant']['videoGen'] is True
    assert accepted['userAttachments'] == 0


def test_attachment_repeated_in_content_and_content_block_counts_once():
    """2026-11-29 video_5bbc805c：同一张图在 content_block 和旧字段 content 各出现一次，被数成 2 张，
    AI 代答于是回「使用已上传的两张参考图」，dola 说只收到一张，任务被判缺图结束。"""
    image = {'block_type': 10052, 'block_id': 'b1', 'content': {'attachment_block': {'attachments': [
        {'type': 1, 'identifier': 'f1', 'image': {'uri': 'tos/one.png'}}]}}}
    result = poll_messages([
        {'user_type': 1, 'index_in_conv': 1, 'content_block': [image], 'content': json.dumps([image])},
        {'user_type': 1, 'index_in_conv': 2, 'content_block': [text_block('笑起来')]},
    ])
    assert result['userAttachments'] == 1
    two = {'block_type': 10052, 'block_id': 'b2', 'content': {'attachment_block': {'attachments': [
        {'identifier': 'f1'}, {'identifier': 'f2'}]}}}
    both = poll_messages([{'user_type': 1, 'index_in_conv': 1, 'content_block': [two], 'content': [two]}])
    assert both['userAttachments'] == 2
