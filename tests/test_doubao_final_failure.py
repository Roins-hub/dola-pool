"""Issue #24：豆包普通模式的失败卡片（工具 status=5 + fail_code）要当场结束任务，不能等到超时。"""
import json
import types
from pathlib import Path

import pytest

from dola_pool.generation import doubao_gen
from dola_pool.dialogue.generation_errors import UpstreamGenerationFailed
from test_doubao import CONFIRM, FREE_ACCEPTED, _FakeDP, _gen

VOIDED = "视频生成失败，生成额度未扣除。"


def failed_ext(code=710082023, status=5, *, as_json=True, **extra):
    tools = [{"status": status, "fail_code": code, **extra}]
    return {"agent_name": "Agent-Creation", "has_video_gen": "1", "ai_creation_res_code": str(code),
            "ai_creation_tool_list": json.dumps(tools) if as_json else tools}


def short_timeout(monkeypatch):
    """没有识别到终态时让轮询很快到点，避免测试空转。"""
    now = [0.0]
    def tick():
        now[0] += 1
        return now[0]
    monkeypatch.setattr(doubao_gen.time, "time", tick)


@pytest.mark.parametrize("as_json", [True, False])
def test_reported_voided_reply_ends_the_task_with_its_code(monkeypatch, tmp_path, as_json):
    short_timeout(monkeypatch)
    dp = _FakeDP([(0, FREE_ACCEPTED, []), (0, VOIDED, [], failed_ext(as_json=as_json))])
    with pytest.raises(UpstreamGenerationFailed) as failure:
        _gen(monkeypatch, tmp_path, dp)
    error = failure.value
    assert error.code == "710082023" and error.not_charged and error.conversation_id == "conv1"
    assert "710082023" in str(error) and VOIDED in str(error)
    assert not error.retryable and not error.allow_account_retry     # 不自动换号重提
    assert dp.replies == [] and dp.downloaded == []


def test_failed_card_is_never_confirmed_or_answered(monkeypatch, tmp_path):
    short_timeout(monkeypatch)
    dp = _FakeDP([(0, CONFIRM + VOIDED, [], failed_ext())])
    with pytest.raises(UpstreamGenerationFailed):
        _gen(monkeypatch, tmp_path, dp)
    assert dp.replies == []


def test_failure_must_be_read_twice(monkeypatch, tmp_path):
    """第一次读到失败、下一次已经有视频：以视频为准。"""
    dp = _FakeDP([(0, FREE_ACCEPTED, []), (0, VOIDED, [], failed_ext())])
    reads, real = [], dp.fetch_single_chain
    def fetch(*a, **k):
        reads.append(1)
        dp.vid_after = 0 if len(reads) > 1 else None
        return real(*a, **k)
    dp.fetch_single_chain = fetch
    assert _gen(monkeypatch, tmp_path, dp)["unwatermarked"] is True


@pytest.mark.parametrize("ext", [
    failed_ext(status=4), failed_ext(code=0), failed_ext(status=2),
    failed_ext(file_type="image", tool_name="text_to_image"),
    {"ai_creation_res_code": "710082041"},                  # 前置确认的码，不是失败
    {"ai_creation_tool_list": "{"}, {"ai_creation_tool_list": "[" * 5000},
    {"ai_creation_tool_list": [None, "x"]}, {},
])
def test_unconfirmed_states_are_not_final(ext):
    chain = {"messages": [{"message_id": "m3", "index_in_conv": 3, "user_type": 2, "ext": ext, "content_block": [
        {"content": {"text_block": {"text": VOIDED}}, "is_finish": True}]}]}
    msgs = doubao_gen._messages(chain)
    assert [m["text"] for m in msgs] == [VOIDED]
    assert doubao_gen.final_failure(msgs) is None


def test_mixed_tools_and_later_user_reply_are_not_final():
    def rows(*extra, tools):
        return doubao_gen._messages({"messages": [
            {"message_id": "m3", "index_in_conv": 3, "user_type": 2, "ext": {"ai_creation_tool_list": tools}, "content_block": [
                {"content": {"text_block": {"text": VOIDED}}, "is_finish": True}]}, *extra]})
    failed = {"status": 5, "fail_code": 710082023}
    assert doubao_gen.final_failure(rows(tools=[failed]))["code"] == "710082023"
    assert doubao_gen.final_failure(rows(tools=[failed, {"status": 2, "fail_code": 0}])) is None
    # 用户随后在官方 App 里重新确认（issue 案例 E）：不能拿旧失败判定新的尝试
    retry = {"message_id": "m4", "index_in_conv": 4, "user_type": 1, "content_block": [
        {"content": {"text_block": {"text": "确认生成"}}, "is_finish": True}]}
    assert doubao_gen.final_failure(rows(retry, tools=[failed])) is None


def test_reason_enum_is_kept_but_free_text_is_not():
    chain = lambda reason: doubao_gen._messages({"messages": [
        {"message_id": "m3", "index_in_conv": 3, "user_type": 2, "ext": failed_ext(failure_reason=reason), "content_block": []}]})
    assert doubao_gen.final_failure(chain("internal_error"))["reason"] == "internal_error"
    assert doubao_gen.final_failure(chain("cookie=secret https://x"))["reason"] == ""


def test_background_retrieval_stops_on_failed_card(monkeypatch, tmp_path):
    dp = _FakeDP([(0, FREE_ACCEPTED, []), (0, VOIDED, [], failed_ext())])
    state = tmp_path / "cookie_state.json"
    state.write_text("{}")
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _p: {})
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a, **_k: (types.SimpleNamespace(close=lambda: None), {}, {}))
    result = doubao_gen.fetch_conversation_video(state, "conv1", output_dir=tmp_path)
    assert result["final"] is True and result["status"] == "failed"
    assert "710082023" in result["detail"][:80]          # 任务报错只取前 80 字
    dp.script = [(0, FREE_ACCEPTED, []), (0, VOIDED, [])]        # 只有文案、没有结构化状态：继续盯
    assert doubao_gen.fetch_conversation_video(state, "conv1", output_dir=tmp_path)["final"] is False


def test_failure_text_does_not_lock_the_account():
    from dola_pool.scheduling.browser_pool import classify_upstream_failure
    error = UpstreamGenerationFailed("上游生成失败", VOIDED, code="710082023", conversation_id="c",
                                     retryable=False, not_charged=True)
    assert classify_upstream_failure(str(error)) == "other"


def test_reported_reply_keeps_the_real_diagnostic(monkeypatch, tmp_path):
    """Issue 原文端到端：错误码来自异常，诊断来自会话里的真实卡片。"""
    from dola_pool.dialogue import upstream_error
    short_timeout(monkeypatch)
    dp = _FakeDP([(0, FREE_ACCEPTED, []), (0, VOIDED, [], failed_ext(failure_reason="cta_limit"))])
    with pytest.raises(UpstreamGenerationFailed) as failure:
        _gen(monkeypatch, tmp_path, dp)
    fields = upstream_error.failure_fields(failure.value)
    assert fields["failure_code"] == "710082023"
    assert json.loads(fields["upstream_error"]) == {"ai_creation_res_code": "710082023", "ai_creation_tool_list": [
        {"status": "5", "fail_code": "710082023", "failure_reason": "cta_limit"}]}


# 2026-11-23 线上会话：确认参数后弹出的肖像/素材授权卡
AUTH_TEXT = ("你在本功能中上传、使用的素材，均已获充分授权，无侵权违法风险。"
             "违反前述承诺或存在不当使用本功能等违反《豆包使用规范》")
AUTH_BUTTON = {"display_text": "确认生成", "command": 3, "scene": "creation_portrait_video_auth_confirm"}
AUTH_EXT = {"agent_name": "Agent-Creation", "use_creation": "1", "ai_creation_res_code": "710082041",
            "ai_creation_tool_list": "[]"}


RELY = json.dumps({"raw_req_msg_id": 631, "raw_req_msg_id_str": "631", "scene": AUTH_BUTTON["scene"],
                   "attach_message_ids": [631], "attach_message_id_str_list": ["631"]})
CARD_BUTTON = {**AUTH_BUTTON, "extra": {"creation_btn_rely_info": RELY}}
RAW_ABILITY = {"ability_type": 17, "ability_param": json.dumps(
    {"ratio": "16:9", "model": "seedance_v2.0_mini", "duration": 5,
     "input_box_content": {"user_input_content": "确认生成", "reply_message_format": "生成视频：%s"}})}


def with_raw_request(dp):
    """线上会话里卡片指向的原请求：用户回的那条「确认生成」（2026-11-25 acc154，第 7 条）。"""
    real = dp.fetch_single_chain

    def fetch(*a, **k):
        chain = real(*a, **k)
        if dp.replies:                                   # 回过参数确认之后才有这条
            chain["downlink_body"]["pull_singe_chain_downlink_body"]["messages"].append(
                {"message_id": "631", "index_in_conv": 4, "user_type": 1, "ext": {"chat_ability": json.dumps(RAW_ABILITY)},
                 "content_block": [{"content": {"text_block": {"text": "确认生成"}}, "is_finish": True}]})
        return chain
    dp.fetch_single_chain = fetch
    return dp


def no_ai(monkeypatch):
    from dola_pool.dialogue import dola_responder
    monkeypatch.setattr(dola_responder, "enabled", lambda: True)

    async def never(*a, **k):
        raise AssertionError("授权卡不能交给 AI 判断")
    monkeypatch.setattr(dola_responder.DialogueResponder, "decide", never)


@pytest.mark.parametrize("text", [AUTH_TEXT, "我将为你生成一条 15 秒、16:9 横屏的视频。\n" + AUTH_TEXT])
def test_authorization_card_is_confirmed_like_the_web_button(monkeypatch, tmp_path, text):
    no_ai(monkeypatch)
    monkeypatch.setattr(doubao_gen.config, "DOUBAO_CONFIRM_MATERIAL_AUTH", True)
    dp = with_raw_request(_FakeDP([(0, CONFIRM, []), (1, text, [CARD_BUTTON], AUTH_EXT),
                                   (2, FREE_ACCEPTED, [])], vid_after=2))
    assert _gen(monkeypatch, tmp_path, dp)["unwatermarked"] is True
    assert dp.replies == ["确认生成", "确认生成"]
    sent = dp.reply_payloads[1]
    assert all(m["message_status"] == 1 for m in sent["messages"])          # 隐藏消息，和网页按钮一致
    assert sent["ext"]["creation_btn_rely_info"] == RELY and sent["chat_ability"] == RAW_ABILITY
    assert "creation_btn_rely_info" not in dp.reply_payloads[0].get("ext", {})


def authorization_failure(monkeypatch, tmp_path, script, *, enabled=True):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError, portrait_refusal
    from dola_pool.dialogue import failure_text
    short_timeout(monkeypatch)
    no_ai(monkeypatch)
    monkeypatch.setattr(doubao_gen.config, "DOUBAO_CONFIRM_MATERIAL_AUTH", enabled)
    dp = with_raw_request(_FakeDP(script))
    with pytest.raises(UpstreamReplyError) as failure:
        _gen(monkeypatch, tmp_path, dp)
    error = failure.value
    assert error.category == "素材授权待确认" and AUTH_TEXT in str(error)
    assert error.generation_started is False and not error.allow_account_retry and not portrait_refusal(error)
    assert failure_text.label_for(str(error)) == "素材授权待确认"
    return error, dp


def test_authorization_card_is_not_confirmed_when_disabled(monkeypatch, tmp_path):
    error, dp = authorization_failure(monkeypatch, tmp_path, [(0, CONFIRM, []), (1, AUTH_TEXT, [CARD_BUTTON], AUTH_EXT)],
                                      enabled=False)
    assert "DOUBAO_CONFIRM_MATERIAL_AUTH=0" in str(error) and len(dp.replies) == 1


def test_second_authorization_card_is_not_confirmed_again(monkeypatch, tmp_path):
    error, dp = authorization_failure(monkeypatch, tmp_path, [
        (0, CONFIRM, []), (1, AUTH_TEXT, [CARD_BUTTON], AUTH_EXT), (2, AUTH_TEXT, [CARD_BUTTON], AUTH_EXT)])
    assert "已确认过一次" in str(error) and len(dp.replies) == 2


def test_authorization_card_without_its_credential_is_not_guessed(monkeypatch, tmp_path):
    error, dp = authorization_failure(monkeypatch, tmp_path, [(0, CONFIRM, []), (1, AUTH_TEXT, [AUTH_BUTTON], AUTH_EXT)])
    assert "缺少确认凭据" in str(error) and len(dp.replies) == 1


def test_only_the_button_scene_marks_an_authorization_card():
    assert not doubao_gen.wants_authorization({"buttons": []})
    assert not doubao_gen.wants_authorization({"buttons": [{"scene": doubao_gen.PAID_SCENE}]})
    assert doubao_gen.wants_authorization({"buttons": [AUTH_BUTTON]})


def test_recovery_stops_on_the_authorization_card(monkeypatch, tmp_path):
    dp = _FakeDP([(0, AUTH_TEXT, [AUTH_BUTTON], AUTH_EXT)])
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda *_a: {})
    monkeypatch.setattr(doubao_gen, "_session",
                        lambda *_a, **_k: (types.SimpleNamespace(close=lambda: None), {}, {}))
    result = doubao_gen.fetch_conversation_video(tmp_path / "s.json", "conv1", output_dir=tmp_path)
    assert result["final"] and result["status"] == "failed" and result["failure_code"] is None
    assert result["detail"].startswith("停在素材授权确认")
    assert dp.replies == []


def test_authorization_confirmation_resends_the_task_reference_images(monkeypatch, tmp_path):
    """卡片指向后来回的「确认生成」（不带图）时，只重发文字豆包会回「需要你上传图1」（2026-11-27 acc154）。"""
    no_ai(monkeypatch)
    monkeypatch.setattr(doubao_gen.config, "DOUBAO_CONFIRM_MATERIAL_AUTH", True)
    reference = tmp_path / "ref.jpg"
    reference.write_bytes(b"jpg")
    uploaded = {"uri": "tos-ref", "image_ori": {"width": 1, "height": 1}}
    dp = with_raw_request(_FakeDP([(0, CONFIRM, []), (1, AUTH_TEXT, [CARD_BUTTON], AUTH_EXT),
                                   (2, FREE_ACCEPTED, [])], vid_after=2))
    dp.normalize_image_paths = lambda paths: [Path(p) for p in paths]
    dp.upload_image = lambda *a, **k: dict(uploaded)
    assert _gen(monkeypatch, tmp_path, dp, reference_image_paths=[str(reference)])["unwatermarked"] is True
    assert dp.reply_images == [[], [uploaded]]                   # 普通确认不带图；授权确认带上本任务的参考图


@pytest.mark.parametrize("action", ["stop", "wait"])
def test_ai_first_judges_the_authorization_card_before_the_program_confirms(monkeypatch, tmp_path, action):
    # 2026-12-05：AI 优先时授权卡先给 AI 判断能否继续；判结束就不点确认，判等待由程序点确认
    from dola_pool.dialogue import dola_responder
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    seen = []
    async def analyze(text, **kwargs):
        seen.append(kwargs)
        if "授权卡" not in kwargs.get("situation", ""):
            return {"action": "wait", "category": "other", "reply": "", "reason": "", "evidence": ""}, ""
        return {"action": action, "category": "content" if action == "stop" else "other",
                "reply": "", "reason": "授权卡", "evidence": text[:20]}, ""
    monkeypatch.setattr(dola_responder, "enabled", lambda: True)
    monkeypatch.setattr(dola_responder, "ai_decision_detail", analyze)
    monkeypatch.setitem(dola_responder.SETTINGS, "priority", "ai")
    monkeypatch.setattr(doubao_gen.config, "DOUBAO_CONFIRM_MATERIAL_AUTH", True)
    dp = with_raw_request(_FakeDP([(0, CONFIRM, []), (1, AUTH_TEXT, [CARD_BUTTON], AUTH_EXT),
                                   (2, FREE_ACCEPTED, [])], vid_after=2))
    try:
        if action == "stop":
            with pytest.raises(UpstreamReplyError):
                _gen(monkeypatch, tmp_path, dp)
            assert len(dp.replies) <= 1                       # 授权卡没点
        else:
            _gen(monkeypatch, tmp_path, dp)
            assert dp.replies[-1] == "确认生成" and "creation_btn_rely_info" in dp.reply_payloads[-1]["ext"]
    finally:
        dola_responder.apply_settings({})
    assert any("授权卡" in k.get("situation", "") for k in seen)
