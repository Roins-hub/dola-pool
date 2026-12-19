"""发送后 Dola 显示发送失败：确定没提交才换号（2026-12-04 acc136 两次「30s 未拿到 conversation_id」）。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from dola_pool.automation import video_worker_ui as ui   # 收集阶段导入真模块：其他测试会把它换成桩
from dola_pool.automation.browser_feedback import BrowserReplies, stream_outcome

URL = "https://www.dola.com/chat/completion"


class _Page:
    def on(self, *a):
        pass

    def remove_listener(self, *a):
        pass


def _request():
    return SimpleNamespace(url=URL, method="POST", failure=None)


def _response(request, status=200, body=""):
    async def read():
        return body.encode()
    return SimpleNamespace(url=URL, status=status, request=request, body=read)


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _run(coro):
    return asyncio.run(coro)


def _verdict(setup):
    async def scenario():
        replies = BrowserReplies(_Page(), None)
        replies.start()
        setup(replies)
        reason = await replies.unsent_reason(settle_seconds=1)
        await replies.close()
        return reason
    return _run(scenario())


def test_no_completion_request_means_not_sent():
    assert "没有发出" in _verdict(lambda r: None)


def test_network_failure_means_not_sent():
    def setup(r):
        req = _request()
        req.failure = "net::ERR_CONNECTION_RESET"
        r.on_request(req)
        r.on_request_failed(req)
    assert "ERR_CONNECTION_RESET" in _verdict(setup)


def test_http_5xx_response_is_ambiguous():
    def setup(r):
        req = _request()
        r.on_request(req)
        r.on_response(_response(req, status=500))
    assert _verdict(setup) is None


@pytest.mark.parametrize("status", [401, 403, 429])
def test_explicit_http_rejection_is_not_classified_as_ambiguous(status):
    def setup(r):
        req = _request()
        r.on_request(req)
        r.on_response(_response(req, status=status))
    reason = _verdict(setup)
    assert reason and f"HTTP {status}" in reason


def test_stream_error_without_ack_means_not_sent():
    def setup(r):
        req = _request()
        r.on_request(req)
        r.on_response(_response(req, body=_sse("STREAM_ERROR", {"error_code": 710012001, "error_msg": "busy"})))
    assert "710012001" in _verdict(setup)


def test_acked_request_is_never_treated_as_unsent():
    def setup(r):
        req = _request()
        r.on_request(req)
        r.on_response(_response(req, body=_sse("SSE_ACK", {"ack_client_meta": {"conversation_id": "123"}})
                                + _sse("STREAM_ERROR", {"error_code": 1})))
    assert _verdict(setup) is None


def test_unknown_stream_is_ambiguous():
    def setup(r):
        req = _request()
        r.on_request(req)
        r.on_response(_response(req, body=_sse("STREAM_CHUNK", {"x": 1})))
    assert _verdict(setup) is None


def test_one_failed_and_one_pending_is_ambiguous():
    def setup(r):
        bad, pending = _request(), _request()
        r.on_request(bad)
        r.on_request(pending)
        r.on_response(_response(bad, status=403))
    assert _verdict(setup) is None


def test_json_error_body():
    assert stream_outcome('{"code": 710022002, "msg": "频繁"}')[0] == "failed"
    assert stream_outcome('{"code": 0}') == ("unknown", "")


def test_send_failed_is_a_risk_error_without_cloak_retry():
    assert issubclass(ui.SendFailedError, ui.RiskControlError)
    assert not issubclass(ui.SendFailedError, ui.SubmitRejectedError)
