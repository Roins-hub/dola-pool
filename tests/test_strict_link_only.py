"""Tests for strict Doubao official link-only delivery policy (zero full-video download)."""
import asyncio
import json
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import config
from dola_pool.dialogue.generation_errors import OfficialDeliveryError, PreSubmissionParametersError
from dola_pool.generation import doubao_gen
from dola_pool.media import video_link
from dola_pool.tasks.store import TaskStore
from test_task_deadline import _run


class MemStore:
    def __init__(self, row):
        self.row = dict(row)
        self.updates = []

    def get(self, task_id):
        return dict(self.row)

    def update(self, task_id, **fields):
        self.updates.append(fields)
        self.row.update(fields)


def _official_url(expiry=None, extra=""):
    exp = int(time.time()) + 7200 if expiry is None else int(expiry)
    suffix = f"&{extra}" if extra else ""
    return f"https://v.example.douyinvod.com/clip.mp4?Expires={exp}{suffix}"


def _setup_fake_doubao(monkeypatch, tmp_path, *, resource_info, no_watermark=True):
    from test_doubao import _FakeDP

    dp = _FakeDP([], vid_after=0)
    dp.download_video = lambda *a, **k: (_ for _ in ()).throw(AssertionError("link_only must not download"))
    dp.find_video_urls = lambda *a, **k: (_ for _ in ()).throw(AssertionError("link_only must not fall back to chain URLs"))

    state = tmp_path / "cookie_state.json"
    state.write_text(json.dumps({"cookies_list": [{"name": "sessionid", "value": "s", "domain": ".doubao.com"}]}))
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _p: {})
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a, **_k: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(doubao_gen, "ensure_no_watermark", lambda *_a, **_k: no_watermark)
    monkeypatch.setattr(doubao_gen, "watermark_off", lambda *_a, **_k: no_watermark)
    monkeypatch.setattr(doubao_gen, "nowatermark_resource", lambda *_a, **_k: resource_info)
    monkeypatch.setattr(doubao_gen.time, "sleep", lambda *_a: None)
    monkeypatch.setattr(doubao_gen, "_media_duration", lambda _p: (_ for _ in ()).throw(AssertionError("no ffprobe on disk")))
    monkeypatch.setattr(video_link, "from_model", lambda *a, **k: (_ for _ in ()).throw(AssertionError("link_only must not call from_model")))
    return dp, state


def test_link_only_success_with_verified_official_unwatermarked_and_zero_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "link_only")
    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True)
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(dl_dir))

    url = _official_url()
    dp, state = _setup_fake_doubao(monkeypatch, tmp_path, resource_info={
        "url": url,
        "duration": 5.0,
        "info": {"download_url": url, "duration": 5.0, "width": 1280, "height": 720,
                 "codec": "h264", "has_watermark": False},
    })
    probes = []

    def fake_probe(source, *, allow_redirects):
        probes.append((source, allow_redirects))
        return {"size": 2_500_000, "content_type": "video/mp4", "accept_ranges": "bytes"}

    monkeypatch.setattr(video_link, "probe_direct", fake_probe)
    result = doubao_gen.generate_doubao_video(
        account="db1", prompt="cat", ratio="16:9", duration=5, model="doubao-seedance-2.0-mini",
        cookie_state_path=state, output_dir=dl_dir,
    )
    assert result["delivery"] == "link"
    assert result["delivery_policy"] == "link_only"
    assert result["delivery_status"] == "delivered"
    assert result["source_origin"] == "doubao_official_download"
    assert result["watermark_status"] == "unwatermarked"
    assert result["unwatermarked"] is True
    assert result["local_path"] == ""
    assert result["video_codec"] == "h264"
    assert result["video_width"] == 1280 and result["video_height"] == 720
    assert result["video_bitrate"] == int(2_500_000 * 8 / 5.0)
    assert result["video_bitrate_estimated"] == 1
    assert probes == [(url, False)]
    assert dp.downloaded == []
    assert list(dl_dir.iterdir()) == []


def test_upstream_reported_bitrate_is_not_marked_estimated(monkeypatch):
    url = _official_url()
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 1_000_000})
    checked = video_link.inspect_official_source(
        url,
        info={"has_watermark": False, "duration": 5.0, "bitrate": 3_123_456, "codec": "h264"},
        require_unwatermarked=True,
    )
    assert checked["ok"] is True
    assert checked["video_bitrate"] == 3_123_456
    assert checked["video_bitrate_estimated"] == 0


def test_watermarked_official_url_is_rejected_without_download(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "link_only")
    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True)
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()

    url = _official_url(extra="lr=video_gen_watermark_dyn")
    dp, state = _setup_fake_doubao(monkeypatch, tmp_path, resource_info={
        "url": url,
        "duration": 5.0,
        "info": {"download_url": url, "duration": 5.0, "has_watermark": False},
    })
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 500_000})
    with pytest.raises(OfficialDeliveryError) as caught:
        doubao_gen.generate_doubao_video(
            account="db1", prompt="cat", ratio="16:9", duration=5, model="doubao-seedance-2.0-mini",
            cookie_state_path=state, output_dir=dl_dir,
        )
    exc = caught.value
    assert exc.delivery_status == "watermark_rejected"
    assert exc.watermark_status == "watermarked"
    assert exc.doubao_download_vid == "v0abc"
    assert exc.conversation_id == "conv1"
    assert exc.allow_account_retry is False
    assert exc.generation_started is True
    assert dp.downloaded == []
    assert list(dl_dir.iterdir()) == []


@pytest.mark.parametrize("extra", ["", "lr=unwatermarked"])
def test_unknown_watermark_rejected_when_required_and_honestly_labeled_when_optional(monkeypatch, tmp_path, extra):
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "link_only")
    url = _official_url(extra=extra)
    dp, state = _setup_fake_doubao(monkeypatch, tmp_path, resource_info={
        "url": url,
        "duration": 5.0,
        "info": {"download_url": url, "duration": 5.0},
    }, no_watermark=True)
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 500_000})

    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True)
    with pytest.raises(OfficialDeliveryError) as caught:
        doubao_gen.generate_doubao_video(
            account="db1", prompt="cat", ratio="16:9", duration=5, model="doubao-seedance-2.0-mini",
            cookie_state_path=state, output_dir=tmp_path,
        )
    assert caught.value.delivery_status == "watermark_unverified"
    assert caught.value.watermark_status == "unknown"
    assert dp.downloaded == []

    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", False)
    result = doubao_gen.generate_doubao_video(
        account="db1", prompt="cat", ratio="16:9", duration=5, model="doubao-seedance-2.0-mini",
        cookie_state_path=state, output_dir=tmp_path,
    )
    assert result["delivery_status"] == "delivered"
    assert result["watermark_status"] == "unknown"
    assert result["unwatermarked"] is False
    assert dp.downloaded == []


def test_account_setting_off_prevents_claiming_unwatermarked():
    url = _official_url()
    status, reason = video_link.assess_official_watermark(
        url, info={"has_watermark": False}, account_setting=False)
    assert status == "unknown"
    assert "未开启" in reason


def test_invalid_official_urls_are_rejected(monkeypatch):
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 100})
    now = int(time.time())
    for bad in (
        "",
        f"http://v.douyinvod.com/a.mp4?Expires={now + 7200}",
        f"https://user:pass@v.douyinvod.com/a.mp4?Expires={now + 7200}",
        f"https://v.douyinvod.com:8443/a.mp4?Expires={now + 7200}",
        f"https://douyinvod.com.evil.invalid/a.mp4?Expires={now + 7200}",
        "https://v.douyinvod.com/a.mp4",
        f"https://v.douyinvod.com/a.mp4?Expires={now + 60}",
        f"https://v.douyinvod.com/a.mp4?Expires={now + 12 * 366 * 86400}",
    ):
        res = video_link.inspect_official_source(bad, info={"has_watermark": False}, require_unwatermarked=True)
        assert res["ok"] is False and res["delivery_status"] == "link_unavailable"


def test_concurrent_refresh_coalesced_and_no_decrypt_fallback(monkeypatch):
    old = _official_url(expiry=time.time() + 120)
    new = _official_url(expiry=time.time() + 7200)
    store = MemStore({
        "id": "strict_refresh",
        "account": "db1",
        "delivery_policy": "link_only",
        "require_unwatermarked": 1,
        "watermark_status": "unwatermarked",
        "doubao_download_vid": "v123",
        "video_link": old,
        "video_link_expires_at": time.time() + 120,
    })
    calls = []
    lock = threading.Lock()

    def refresh(account, vid):
        time.sleep(0.05)
        with lock:
            calls.append((account, vid))
        return {
            "ok": True, "video_url": new, "link_expires_at": time.time() + 7200,
            "video_size": 9999, "watermark_status": "unwatermarked",
            "watermark_reason": "ok", "source_origin": "doubao_official_download",
            "delivery_status": "delivered",
        }

    async def both():
        return await asyncio.gather(
            video_link.current_link(store.row, store, refresh_official=refresh),
            video_link.current_link(store.row, store, refresh_official=refresh),
        )

    assert _run(both()) == [new, new]
    assert calls == [("db1", "v123")]
    assert store.row["video_link"] == new

    # Refresh failure serves unexpired old link, returns None after expiry, never calls decrypt refresh.
    monkeypatch.setitem(sys.modules, "dola_pool.automation.video_worker_ui",
                        SimpleNamespace(fetch_higher_bitrate_url=lambda *a: (_ for _ in ()).throw(AssertionError("no decrypt"))))
    assert _run(video_link.current_link(store.row | {"video_link_expires_at": time.time() + 60}, store,
                                        refresh_official=lambda *a: None)) == new
    store.row["video_link_expires_at"] = time.time() - 10
    assert _run(video_link.current_link(store.row, store, refresh_official=lambda *a: None)) is None
    store.row["doubao_download_vid"] = ""
    assert _run(video_link.current_link(store.row, store, refresh_official=lambda *a: None)) is None


def test_short_link_get_head_blocks_relay_and_content_never_proxies(tmp_path, monkeypatch):
    import server
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_current_video_link", _async_const(_official_url()))
    url = _official_url()
    server.store.create("video_strict1", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                        account="db1", delivery_policy="link_only", require_unwatermarked=1)
    server.store.update("video_strict1", status="completed",
                        video_url=f"{config.PUBLIC_BASE}/v/video_strict1.mp4",
                        video_link=url, video_link_expires_at=time.time() + 7200,
                        watermark_status="unwatermarked", delivery_status="delivered")
    client = TestClient(server.app)
    for method in ("GET", "HEAD"):
        resp = client.request(method, "/v/video_strict1.mp4", follow_redirects=False)
        assert resp.status_code == 302 and resp.headers["location"] == url
    assert client.get("/v/video_strict1.mp4?relay=1", follow_redirects=False).status_code == 409

    # Even if video_link is cleared, /v1/videos/{id}/content must NOT fall through to aiohttp download.
    server.store.create("video_strict2", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                        account="db1", delivery_policy="link_only", require_unwatermarked=1)
    server.store.update("video_strict2", status="completed",
                        video_url="http://example.invalid/never-fetch.mp4", video_link="")
    monkeypatch.setattr(server, "_auth", lambda _a: {"api_key_hash": None, "api_key_name": "k"})
    monkeypatch.setattr(server.aiohttp, "ClientSession", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no proxy read")))
    assert client.get("/v1/videos/video_strict2/content", follow_redirects=False).status_code == 502


def _async_const(value):
    async def fn(_row):
        return value
    return fn


def test_storage_and_upscale_reject_or_skip_link_only(tmp_path, monkeypatch):
    import server
    from dola_pool.media import object_storage
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "_admin_auth", lambda _k: None)
    store.create("video_lo", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_lo", status="completed", video_url=f"{config.PUBLIC_BASE}/v/video_lo.mp4",
                 video_link=_official_url(), upscale_auto=1, finished_at=time.time())
    assert store.storage_pending(0) == []
    assert store.auto_upscale_pending() == []
    with pytest.raises(object_storage.StorageError, match="仅直链"):
        _run(server._transfer_to_storage("video_lo"))
    client = TestClient(server.app)
    assert client.post("/api/admin/tasks/video_lo/upscale", json={}).status_code == 409


def test_settings_endpoint_and_request_validation(tmp_path, monkeypatch):
    import server
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_admin_auth", lambda _k: None)
    from test_doubao import _pool
    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "_auth", lambda _a: {
        "api_key_hash": "h", "api_key_name": "k", "daily_limit": 0,
        "concurrency_limit": 0, "allowed_durations": [5, 10, 15, 30],
    })
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "")
    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True)

    client = TestClient(server.app)
    r = client.patch("/api/admin/settings/delivery", json={
        "video_delivery": "download", "doubao_video_delivery": "link_only", "doubao_require_unwatermarked": True,
    })
    assert r.status_code == 200 and r.json()["effective_doubao_delivery"] == "link_only"
    assert client.get("/api/admin/settings/delivery").json()["doubao_video_delivery"] == "link_only"

    # Incompatible combinations rejected with 422 before creating task.
    with pytest.raises(HTTPException) as e1:
        _run(server._submit_task(server._auth(""), "seedance-2.0-fast", "p", "16:9", 5, [], delivery_policy="link_only"))
    assert e1.value.status_code == 422
    with pytest.raises(HTTPException) as e2:
        _run(server._submit_task(server._auth(""), "doubao-seedance-2.0-fast", "p", "16:9", 15, [],
                                 execution_mode="work", video_count=2, delivery_policy="link_only"))
    assert e2.value.status_code == 422
    with pytest.raises(HTTPException) as e3:
        _run(server._submit_task(server._auth(""), "doubao-seedance-2.0-mini", "p", "16:9", 5, [],
                                 resolution="1080p", delivery_policy="link_only"))
    assert e3.value.status_code == 422


def test_restart_and_timeout_recovery_preserve_frozen_link_only_and_claim_once(tmp_path, monkeypatch):
    import server
    from test_auto_recover import FakePool, _server

    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "download")

    class StrictFakePool(FakePool):
        def __init__(self, responses):
            super().__init__(responses)
            self.seen_kwargs = []
            self.refresh_calls = 0

        def site_of(self, _account):
            return "doubao"

        def fetch_conversation_video(self, account, conv, **kwargs):
            self.seen_kwargs.append((account, conv, kwargs))
            return super().fetch_conversation_video(account, conv)

        def refresh_doubao_download(self, account, vid, *, require_unwatermarked=None, strict=False):
            self.refresh_calls += 1
            return {
                "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
                "video_size": 12345, "watermark_status": "unwatermarked",
                "watermark_reason": "官方明确无水印", "source_origin": "doubao_official_download",
                "delivery_status": "delivered", "video_duration": 5.0,
            }

    # Restart recovery with frozen link_only when global config switched back to download.
    pool = StrictFakePool([{
        "delivery": "link", "local_path": "", "video_url": _official_url(),
        "video_size": 12345, "video_duration": 5.0, "link_expires_at": time.time() + 7200,
        "doubao_download_vid": "v9", "watermark_status": "unwatermarked",
        "watermark_reason": "ok", "source_origin": "doubao_official_download",
        "delivery_status": "delivered", "video_bitrate": 19752, "video_bitrate_estimated": 1,
    }])
    srv = _server(tmp_path, monkeypatch, pool)
    srv.store.update("video_t1", model="doubao-seedance-2.0-mini",
                     delivery_policy="link_only", require_unwatermarked=1, quota_claimed=0)
    _run(srv._resume_pure_conversation(srv.store.get("video_t1")))
    row = srv.store.get("video_t1")
    assert row["status"] == "completed" and row["quota_claimed"] == 1
    assert pool.seen_kwargs[0][2]["delivery_policy"] == "link_only"
    assert pool.seen_kwargs[0][2]["require_unwatermarked"] is True
    assert len(pool.claimed) == 1

    # Manual delivery recovery uses saved vid without double-claiming quota and blocks blind retry.
    srv.store.create("video_fail", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_fail", status="failed", conversation_id="c1",
                     doubao_download_vid="v_saved", delivery_status="watermark_unverified",
                     watermark_status="unknown", quota_claimed=1, error="未通过水印校验")
    assert "不要重新提交生成" in srv._retry_block(srv.store.get("video_fail"))
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    client = TestClient(srv.app)
    assert client.post("/api/admin/tasks/video_fail/retry").status_code == 409
    resp = client.post("/api/admin/tasks/video_fail/recover")
    assert resp.status_code == 200 and resp.json()["recover_state"] == "recovered"
    assert pool.refresh_calls == 1 and len(pool.claimed) == 1


def test_admin_and_test_gen_responses_strip_sensitive_link_and_vid(tmp_path, monkeypatch):
    import server
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "_admin_auth", lambda _k: None)
    monkeypatch.setattr(server.pool, "site_of", lambda _n: "doubao")
    secret_url = _official_url(extra="sig=supersecret")
    store.create("video_priv", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_priv", status="completed",
                 video_url=f"{config.PUBLIC_BASE}/v/video_priv.mp4",
                 video_link=secret_url, doubao_download_vid="vid_secret_123",
                 video_model='{"secret":true}', video_link_expires_at=time.time() + 7200,
                 watermark_status="unwatermarked", delivery_status="delivered",
                 video_bitrate=2_000_000, video_bitrate_estimated=1)
    server.TEST_JOBS["test_priv"] = {
        "status": "done",
        "result": {"ok": False, "video_link": secret_url, "doubao_download_vid": "vid_secret_123",
                   "video_model": "{}", "video_url": secret_url, "watermark_status": "unknown"},
    }
    client = TestClient(server.app)
    tasks_data = client.get("/api/admin/tasks").json()["tasks"][0]
    videos_data = client.get("/api/admin/videos").json()["videos"][0]
    test_data = client.get("/api/admin/test-gen/test_priv").json()["result"]
    for payload in (tasks_data, videos_data):
        assert "video_link" not in payload
        assert "doubao_download_vid" not in payload
        assert "video_model" not in payload
        assert payload["has_official_vid"] is True
        assert payload["delivery_policy"] == "link_only"
        assert payload["watermark_status"] == "unwatermarked"
        assert "supersecret" not in json.dumps(payload)
    assert "video_link" not in test_data and "doubao_download_vid" not in test_data
    assert test_data["video_url"] == ""
    assert store.get("video_priv")["video_link"] == secret_url
    assert store.get("video_priv")["doubao_download_vid"] == "vid_secret_123"


def test_doubao_work_mode_link_only_success_reject_and_batch_block(monkeypatch):
    from test_work_session import load_agent
    agent = load_agent(monkeypatch)

    url = _official_url()
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 800_000})

    class FakePage:
        def __init__(self, res):
            self._res = res

        async def evaluate(self, _js, _args):
            return self._res

    async def fake_query(self):
        return "aid=497858"

    monkeypatch.setattr(agent._WorkSession, "chain_query", fake_query)
    monkeypatch.setattr(agent, "_download", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no work download")))
    monkeypatch.setattr(video_link, "from_model", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no decrypt")))

    vm = json.dumps({"vid": "v_work_1", "video_duration": 15.0})
    s_ok = agent._WorkSession("db1", FakePage({"download_url": url, "duration": 15.0, "has_watermark": False}),
                              None, duration=15, model="doubao-seedance-2.0-fast",
                              delivery_policy="link_only", require_unwatermarked=True)
    ok_res = _run(s_ok.deliver(vm, "conv_w1"))
    assert ok_res["delivery"] == "link" and ok_res["delivery_policy"] == "link_only"
    assert ok_res["source_origin"] == "doubao_work_official"
    assert ok_res["watermark_status"] == "unwatermarked" and ok_res["local_path"] == ""

    s_wm = agent._WorkSession("db1", FakePage({"download_url": _official_url(extra="lr=video_gen_watermark_dyn"), "duration": 15.0}),
                              None, duration=15, model="doubao-seedance-2.0-fast",
                              delivery_policy="link_only", require_unwatermarked=True)
    with pytest.raises(OfficialDeliveryError) as caught:
        _run(s_wm.deliver(vm, "conv_w2"))
    assert caught.value.watermark_status == "watermarked"
    assert caught.value.doubao_download_vid == "v_work_1"

    with pytest.raises(PreSubmissionParametersError):
        _run(agent.generate_work_video("db1", "p", model="doubao-seedance-2.0-fast",
                                       duration=15, video_count=2, delivery_policy="link_only"))


def test_pool_official_delivery_error_claims_once_and_never_switches(tmp_path, monkeypatch):
    from test_doubao import _pool
    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1", "db2"))
    claims = []
    attempts = []
    monkeypatch.setattr(bp, "_claim_for", lambda acc, cost, res: claims.append((acc, cost, res)) or cost)

    async def fail_delivery(account, *_a, **_k):
        attempts.append(account)
        raise OfficialDeliveryError(
            "视频已生成但未通过水印校验",
            delivery_status="watermark_unverified",
            watermark_status="unknown",
            doubao_download_vid="v_once",
            conversation_id="conv_once",
            account=account,
        )

    monkeypatch.setattr(bp, "_generate_effective", fail_delivery)
    res = _run(bp.test_generate("db1", "cat", duration=5, model="doubao-seedance-2.0-mini",
                                delivery_policy="link_only", require_unwatermarked=True))
    assert res["ok"] is False and res["quota_claimed"] is True
    assert res["doubao_download_vid"] == "v_once"
    assert len(claims) == 1 and attempts == ["db1"]

    claims.clear()
    attempts.clear()
    with pytest.raises(OfficialDeliveryError) as caught:
        _run(bp.generate_video("cat", "16:9", 5, "doubao-seedance-2.0-mini",
                               max_attempts=3, delivery_policy="link_only",
                               require_unwatermarked=True))
    assert caught.value.quota_claimed is True
    assert len(claims) == 1 and len(attempts) == 1
    rows = {a["name"]: a for a in bp.list_accounts()}
    assert not rows[attempts[0]]["risk_control"] and not rows[attempts[0]]["rate_limited"]


# ---- 独立验收复现与回归测试（问题 1 ~ 8） ----

def test_multipart_and_urlencoded_preserve_delivery_policy(tmp_path, monkeypatch):
    import server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "")
    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", False)
    monkeypatch.setattr(server, "_auth", lambda _a: {
        "api_key_hash": "h", "api_key_name": "k", "daily_limit": 0,
        "concurrency_limit": 0, "allowed_durations": [5, 10, 15, 30],
    })
    created = []

    async def noop_run(task_id, *a, **k):
        created.append(task_id)

    monkeypatch.setattr(server, "_run_task", noop_run)
    client = TestClient(server.app)

    r_json = client.post("/v1/videos/generations", json={
        "model": "doubao-seedance-2.0-mini", "prompt": "cat", "duration": 5,
        "delivery_policy": "link_only", "require_unwatermarked": True,
    })
    assert r_json.status_code == 200
    import base64
    tiny_png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    r_mp = client.post("/v1/videos/generations", data={
        "model": "doubao-seedance-2.0-mini", "prompt": "cat", "duration": "5",
        "delivery_policy": "link_only", "require_unwatermarked": "true",
    }, files={"image[]": ("ref.png", tiny_png, "image/png")})
    assert r_mp.status_code == 200
    r_url = client.post("/v1/videos/generations", data={
        "model": "doubao-seedance-2.0-mini", "prompt": "cat", "duration": "5",
        "delivery_policy": "link_only", "require_unwatermarked": "1",
    })
    assert r_url.status_code == 200
    for resp in (r_json, r_mp, r_url):
        row = store.get(resp.json()["id"])
        assert row["delivery_policy"] == "link_only"
        assert row["require_unwatermarked"] == 1

    # Invalid boolean / policy in form must fail with 422 just like JSON.
    r_bad = client.post("/v1/videos/generations", data={
        "model": "doubao-seedance-2.0-mini", "prompt": "cat", "duration": "5",
        "delivery_policy": "link_only", "require_unwatermarked": "maybe",
    })
    assert r_bad.status_code == 422


def test_admin_task_retry_preserves_original_delivery_policy(tmp_path, monkeypatch):
    import server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "_admin_auth", lambda _k: None)
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", False)

    async def noop_run(*_a, **_k):
        return None

    monkeypatch.setattr(server, "_run_task", noop_run)
    store.create("video_orig", "doubao-seedance-2.0-mini", "cat", "16:9", 5,
                 delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_orig", status="failed", error="upstream failed")

    client = TestClient(server.app)
    resp = client.post("/api/admin/tasks/video_orig/retry")
    assert resp.status_code == 200
    new_row = store.get(resp.json()["task_id"])
    assert new_row["retry_of"] == "video_orig"
    assert new_row["delivery_policy"] == "link_only"
    assert new_row["require_unwatermarked"] == 1


@pytest.mark.parametrize("db_no_wm,expected_setting", [(1, True), (0, False), (None, None)])
def test_real_browser_pool_refresh_doubao_download_handles_sqlite_row(tmp_path, monkeypatch, db_no_wm, expected_setting):
    from test_doubao import _pool
    from dola_pool.generation import doubao_gen

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    bp._conn.execute("UPDATE accounts_meta SET no_watermark=? WHERE name='db1'", (db_no_wm,))
    bp._conn.commit()
    seen = []
    fresh_url = _official_url(expiry=time.time() + 7200)

    def fake_refresh(state_file, proxy, vid, **kwargs):
        seen.append((Path(state_file).name, vid, kwargs))
        return {
            "ok": True, "video_url": fresh_url, "link_expires_at": time.time() + 7200,
            "video_size": 12345, "watermark_status": "unwatermarked",
            "watermark_reason": "ok", "source_origin": "doubao_official_download",
            "delivery_status": "delivered",
        }

    monkeypatch.setattr(doubao_gen, "refresh_download_source", fake_refresh)
    store = MemStore({
        "id": "video_real_refresh",
        "account": "db1",
        "delivery_policy": "link_only",
        "require_unwatermarked": 1,
        "watermark_status": "unwatermarked",
        "doubao_download_vid": "v_real_1",
        "video_link": _official_url(expiry=time.time() - 60),
        "video_link_expires_at": time.time() - 60,
    })

    def refresh_strict(account, vid):
        return bp.refresh_doubao_download(account, vid, require_unwatermarked=True, strict=True)

    got = _run(video_link.current_link(store.row, store, refresh_official=refresh_strict))
    assert got == fresh_url
    assert len(seen) == 1
    assert seen[0][1] == "v_real_1"
    assert seen[0][2]["strict"] is True
    assert seen[0][2]["require_unwatermarked"] is True
    assert seen[0][2]["account_setting"] is expected_setting
    assert store.row["video_link"] == fresh_url


def test_manual_recover_rejects_short_duration_or_validation_error_and_keeps_clip(tmp_path, monkeypatch):
    import server
    from test_auto_recover import FakePool, _server

    class ShortPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, account, vid, *, require_unwatermarked=None, strict=False):
            return {
                "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
                "video_size": 100_000, "video_duration": 5.0,
                "watermark_status": "unwatermarked", "watermark_reason": "ok",
                "source_origin": "doubao_official_download", "delivery_status": "delivered",
            }

    pool = ShortPool([])
    srv = _server(tmp_path, monkeypatch, pool)
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_short_rec", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_short_rec", status="failed", conversation_id="c1",
                     doubao_download_vid="v_short", delivery_status="link_unavailable",
                     watermark_status="unknown", quota_claimed=0, error="官方直链不可达")

    client = TestClient(srv.app)
    resp = client.post("/api/admin/tasks/video_short_rec/recover")
    assert resp.status_code == 409
    row = srv.store.get("video_short_rec")
    assert row["status"] == "failed"
    assert row["recover_state"] == "gave_up"
    assert "5.0" in row["error"] and "15" in row["error"]
    assert row["video_url"].endswith("/v/video_short_rec.mp4")
    assert row["doubao_download_vid"] == "v_short"
    assert row["quota_claimed"] == 1 and len(pool.claimed) == 1

    # Also test conversation fetch returning validation_error.
    class ValErrPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, *_a, **_k):
            return None

        def fetch_conversation_video(self, *_a, **_k):
            return {
                "delivery": "link", "local_path": "", "video_url": _official_url(),
                "video_size": 100_000, "video_duration": 15.0, "link_expires_at": time.time() + 7200,
                "doubao_download_vid": "v_ratio", "watermark_status": "unwatermarked",
                "watermark_reason": "ok", "source_origin": "doubao_official_download",
                "delivery_status": "delivered", "validation_error": "实际比例与请求不符",
            }

    srv.pool = ValErrPool([])
    srv.store.create("video_val_rec", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_val_rec", status="failed", conversation_id="c2",
                     delivery_status="link_unavailable", quota_claimed=0, error="old")
    r2 = client.post("/api/admin/tasks/video_val_rec/recover")
    assert r2.status_code == 409
    row2 = srv.store.get("video_val_rec")
    assert row2["status"] == "failed" and "比例" in row2["error"]
    assert row2["doubao_download_vid"] == "v_ratio" and row2["quota_claimed"] == 1


@pytest.mark.parametrize("concurrency", [2, 10])
def test_concurrent_manual_recover_claims_quota_once(tmp_path, monkeypatch, concurrency):
    from test_auto_recover import FakePool, _server

    class SlowPool(FakePool):
        def __init__(self):
            super().__init__([])
            self.refresh_calls = 0
            self.claim_lock = threading.Lock()

        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, account, vid, *, require_unwatermarked=None, strict=False):
            time.sleep(0.05)
            with self.claim_lock:
                self.refresh_calls += 1
            return {
                "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
                "video_size": 200_000, "video_duration": 5.0,
                "watermark_status": "unwatermarked", "watermark_reason": "ok",
                "source_origin": "doubao_official_download", "delivery_status": "delivered",
            }

    pool = SlowPool()
    srv = _server(tmp_path, monkeypatch, pool)
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_conc_rec", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_conc_rec", status="failed", conversation_id="c1",
                     doubao_download_vid="v_conc", delivery_status="link_unavailable", quota_claimed=0)

    async def burst():
        return await asyncio.gather(*(srv.admin_work_task_recover("video_conc_rec", None) for _ in range(concurrency)))

    results = _run(burst())
    assert all(r["ok"] is True for r in results)
    assert len(pool.claimed) == 1
    assert srv.store.get("video_conc_rec")["quota_claimed"] == 1
    assert pool.refresh_calls == 1

    # Simulate service restart (clear in-memory locks) and repeat request.
    if hasattr(srv, "_recover_locks"):
        srv._recover_locks.clear()
    again = _run(srv.admin_work_task_recover("video_conc_rec", None))
    assert again["ok"] is True and len(pool.claimed) == 1


def test_recover_accounting_failure_releases_claim_flag_honestly(tmp_path, monkeypatch):
    from test_auto_recover import FakePool, _server

    class FailClaimPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, *_a, **_k):
            return {
                "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
                "video_size": 200_000, "video_duration": 5.0,
                "watermark_status": "unwatermarked", "watermark_reason": "ok",
                "source_origin": "doubao_official_download", "delivery_status": "delivered",
            }

        def claim_recovered(self, *_a, **_k):
            raise RuntimeError("pool db locked")

    srv = _server(tmp_path, monkeypatch, FailClaimPool([]))
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_claim_err", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_claim_err", status="failed", conversation_id="c1",
                     doubao_download_vid="v_err", delivery_status="link_unavailable", quota_claimed=0)

    resp = _run(srv.admin_work_task_recover("video_claim_err", None))
    assert resp["ok"] is True and resp["recover_state"] == "recovered"
    row = srv.store.get("video_claim_err")
    assert row["status"] == "completed" and row["quota_claimed"] == 0


def test_conversation_only_normal_doubao_link_only_task_recovers(tmp_path, monkeypatch):
    from test_auto_recover import FakePool, _server

    class ConvOnlyPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def fetch_conversation_video(self, account, conv, **kwargs):
            assert (account, conv) == ("acc1", "conv_only_1")
            assert kwargs["delivery_policy"] == "link_only"
            return {
                "delivery": "link", "local_path": "", "video_url": _official_url(),
                "video_size": 250_000, "video_duration": 5.0, "link_expires_at": time.time() + 7200,
                "doubao_download_vid": "v_from_conv", "watermark_status": "unwatermarked",
                "watermark_reason": "ok", "source_origin": "doubao_official_download",
                "delivery_status": "delivered",
            }

    srv = _server(tmp_path, monkeypatch, ConvOnlyPool([]))
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_conv_only", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_conv_only", status="failed", conversation_id="conv_only_1",
                     doubao_download_vid=None, delivery_status="link_unavailable",
                     watermark_status="unknown", quota_claimed=0, error="接口临时失败")

    row = srv.store.get("video_conv_only")
    assert srv._can_recover_delivery(row) is True
    client = TestClient(srv.app)
    resp = client.post("/api/admin/tasks/video_conv_only/recover")
    assert resp.status_code == 200 and resp.json()["recover_state"] == "recovered"
    after = srv.store.get("video_conv_only")
    assert after["status"] == "completed" and after["doubao_download_vid"] == "v_from_conv"
    assert after["quota_claimed"] == 1


def test_official_quality_meta_never_copies_mismatched_candidate_bitrate(monkeypatch):
    from dola_pool.tasks import results as task_results

    url = _official_url()
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 1_000_000})
    vm = json.dumps({
        "video_duration": 10.0,
        "video_list": {
            "hd": {"vwidth": 1920, "vheight": 1080, "bitrate": 8_000_000, "codec_type": "h264", "size": 10_000_000},
            "sd": {"vwidth": 1280, "vheight": 720, "bitrate": 2_000_000, "codec_type": "h264", "size": 2_500_000},
        },
    })
    checked = video_link.inspect_official_source(
        url, info={"has_watermark": False, "duration": 10.0},
        require_unwatermarked=True, video_model=vm,
    )
    assert checked["ok"] is True
    assert checked["video_bitrate"] == 800_000
    assert checked["video_bitrate_estimated"] == 1
    assert checked["video_width"] is None and checked["video_height"] is None
    assert checked["video_codec"] == ""

    fields = _run(task_results._completion_fields("video_q", {
        **checked, "delivery": "link", "delivery_policy": "link_only",
        "video_model": vm, "doubao_download_vid": "v_q",
    }, 10, "16:9"))
    assert fields["video_bitrate"] == 800_000
    assert fields["video_bitrate_estimated"] == 1
    assert "video_width" not in fields and "video_height" not in fields


def test_global_and_doubao_delivery_policy_precedence_is_consistent(monkeypatch, tmp_path):
    from dola_pool.generation import doubao_gen
    from test_doubao import _FakeDP

    # Global=download, Doubao=link -> Doubao MUST try link mode!
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "link")
    assert video_link.delivery_settings_view()["effective_doubao_delivery"] == "link"
    assert video_link.resolve_policy("doubao-seedance-2.0-mini")[0] == "link"
    assert video_link.resolve_policy("seedance-2.0-fast")[0] == "download"

    dp = _FakeDP([], vid_after=0)
    vm = json.dumps({"vid": "v0abc", "video_duration": 5.05})
    orig_chain = dp.fetch_single_chain
    dp.fetch_single_chain = lambda *a, **k: {**orig_chain(*a, **k), "video_model": vm}
    from_model_calls = []

    async def fake_from_model(model, account, conv):
        assert video_link.enabled() is True
        from_model_calls.append((model, account, conv))
        return {"delivery": "link", "video_url": _official_url(), "local_path": "",
                "video_model": model, "video_duration": 5.05, "video_size": 12345,
                "account": account, "conversation_id": conv}

    monkeypatch.setattr(video_link, "from_model", fake_from_model)
    state = tmp_path / "cookie_state.json"
    state.write_text(json.dumps({"cookies_list": [{"name": "sessionid", "value": "s", "domain": ".doubao.com"}]}))
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _p: {})
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a, **_k: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(doubao_gen, "ensure_no_watermark", lambda *_a, **_k: True)
    monkeypatch.setattr(doubao_gen.time, "sleep", lambda *_a: None)
    res_link = doubao_gen.generate_doubao_video(
        account="d1", prompt="x", ratio="16:9", duration=5, model="doubao-seedance-2.0-mini",
        cookie_state_path=state, output_dir=tmp_path,
    )
    assert res_link["delivery"] == "link" and len(from_model_calls) == 1

    # Global=link, Doubao=download -> Doubao MUST download (never call from_model or official link)!
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "download")
    from_model_calls.clear()
    monkeypatch.setattr(doubao_gen, "nowatermark_url", lambda *a: (_official_url(), 5.05))
    monkeypatch.setattr(doubao_gen, "_media_duration", lambda _p: 5.05)
    monkeypatch.setattr(video_link, "official_source", lambda *a: (_ for _ in ()).throw(AssertionError("must download")))
    res_dl = doubao_gen.generate_doubao_video(
        account="d1", prompt="x", ratio="16:9", duration=5, model="doubao-seedance-2.0-mini",
        cookie_state_path=state, output_dir=tmp_path,
    )
    assert res_dl["local_path"] and from_model_calls == []
    assert dp.downloaded


def test_doubao_work_mode_precedence_and_exact_size_candidate_match(monkeypatch):
    from test_work_session import load_agent
    agent = load_agent(monkeypatch)
    url = _official_url()

    # Exact unique size match accepts candidate metadata; mismatched or ambiguous size does not.
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 2_500_000})
    vm = json.dumps({
        "video_duration": 10.0,
        "video_list": {
            "hd": {"vwidth": 1920, "vheight": 1080, "bitrate": 8_000_000, "codec_type": "h264", "size": 10_000_000},
            "sd": {"vwidth": 1280, "vheight": 720, "bitrate": 2_000_000, "codec_type": "h264", "size": 2_500_000},
        },
    })
    matched = video_link.inspect_official_source(
        url, info={"has_watermark": False, "duration": 10.0}, require_unwatermarked=True, video_model=vm)
    assert matched["video_width"] == 1280 and matched["video_height"] == 720
    assert matched["video_bitrate"] == 2_000_000 and matched["video_bitrate_estimated"] == 0

    # Global=download, Doubao=link -> work mode MUST call from_model with enabled()==True.
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "link")
    calls = []

    async def fake_fm(vm_s, acc, conv):
        assert video_link.enabled() is True
        calls.append((acc, conv))
        return {"delivery": "link", "local_path": "", "video_url": url,
                "video_duration": 15.0, "video_size": 1000, "video_model": vm_s,
                "account": acc, "conversation_id": conv}

    monkeypatch.setattr(video_link, "from_model", fake_fm)
    s1 = agent._WorkSession("db1", None, None, duration=15, model="doubao-seedance-2.0-fast")
    assert _run(s1.deliver(json.dumps({"vid": "v1", "video_duration": 15.0}), "c1"))["delivery"] == "link"
    assert calls == [("db1", "c1")]

    # Global=link, Doubao=download -> work mode MUST NOT call from_model (downloads instead).
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "download")
    calls.clear()

    class DLPage:
        async def evaluate(self, _js, _args):
            return {"download_url": url, "duration": 15.0}

    async def fake_query(self):
        return "aid=497858"

    async def fake_dl(_url, _acc):
        return Path("fake.mp4")

    monkeypatch.setattr(agent._WorkSession, "chain_query", fake_query)
    monkeypatch.setattr(agent, "_download", fake_dl)
    s2 = agent._WorkSession("db1", DLPage(), None, duration=15, model="doubao-seedance-2.0-fast")
    res2 = _run(s2.deliver(json.dumps({"vid": "v1", "video_duration": 15.0}), "c2"))
    assert res2["local_path"] == "fake.mp4" and calls == []


def test_multipart_video_count_two_is_rejected_under_link_only(tmp_path, monkeypatch):
    import server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "_auth", lambda _a: {
        "api_key_hash": "h", "api_key_name": "k", "daily_limit": 0,
        "concurrency_limit": 0, "allowed_durations": [5, 10, 15, 30],
    })
    client = TestClient(server.app)
    resp = client.post("/v1/videos/generations", data={
        "model": "doubao-seedance-2.0-fast", "prompt": "cat", "duration": "15",
        "execution_mode": "work", "video_count": "2", "delivery_policy": "link_only",
    })
    assert resp.status_code == 422


def test_dola_and_doubao_policy_matrix_all_combinations(monkeypatch):
    for g, d, exp_dola, exp_doubao in (
        ("download", "", "download", "download"),
        ("download", "link", "download", "link"),
        ("download", "link_only", "download", "link_only"),
        ("link", "", "link", "link"),
        ("link", "download", "link", "download"),
        ("link", "link_only", "link", "link_only"),
        ("link_only", "", "link_only", "link_only"),
        ("link_only", "download", "link_only", "download"),
        ("link_only", "link", "link_only", "link"),
    ):
        monkeypatch.setattr(config, "VIDEO_DELIVERY", g)
        monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", d)
        view = video_link.delivery_settings_view()
        assert view["effective_dola_delivery"] == exp_dola
        assert view["effective_doubao_delivery"] == exp_doubao
        assert video_link.resolve_policy("seedance-2.0-fast")[0] == exp_dola
        assert video_link.resolve_policy("doubao-seedance-2.0-mini")[0] == exp_doubao


# ---- 第二轮独立验收复现与回归测试（一 ~ 八） ----

def test_recover_rejects_mismatched_vid_from_conversation(tmp_path, monkeypatch):
    from test_auto_recover import FakePool, _server
    from dola_pool.generation import doubao_gen
    from test_doubao import _FakeDP

    # 1) server.admin_work_task_recover must reject got_vid != orig_vid and preserve orig_vid.
    class WrongVidPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, *_a, **_k):
            return None

        def fetch_conversation_video(self, account, conv, **kwargs):
            return {
                "delivery": "link", "local_path": "", "video_url": _official_url(),
                "video_size": 200_000, "video_duration": 5.0, "link_expires_at": time.time() + 7200,
                "doubao_download_vid": "other", "watermark_status": "unwatermarked",
                "watermark_reason": "ok", "source_origin": "doubao_official_download",
                "delivery_status": "delivered", "conversation_id": conv,
            }

    srv = _server(tmp_path, monkeypatch, WrongVidPool([]))
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_vid_mismatch", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_vid_mismatch", status="failed", conversation_id="conv_orig",
                     doubao_download_vid="orig", delivery_status="link_unavailable",
                     watermark_status="unknown", quota_claimed=0, error="原直链暂不可用")
    client = TestClient(srv.app)
    resp = client.post("/api/admin/tasks/video_vid_mismatch/recover")
    assert resp.status_code == 409
    row = srv.store.get("video_vid_mismatch")
    assert row["status"] == "failed" and row["doubao_download_vid"] == "orig"

    # 2) doubao_gen.fetch_conversation_video must enforce expected_vid and reject ambiguous multi-vid.
    dp = _FakeDP([], vid_after=0)
    dp.fetch_single_chain = lambda *_a, **_k: {
        "messages": [{"user_type": 2, "content_block": [
            {"content": {"video_block": {"vid": "other"}}},
        ]}]
    }
    state = tmp_path / "cookie_state.json"
    state.write_text(json.dumps({"cookies_list": [{"name": "sessionid", "value": "s", "domain": ".doubao.com"}]}))
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _p: {})
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a, **_k: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(doubao_gen, "_messages", lambda _c: [{"bot": True, "vids": ["other"], "text": ""}])
    with pytest.raises(OfficialDeliveryError) as caught:
        doubao_gen.fetch_conversation_video(
            state, "conv_orig", delivery_policy="link_only",
            require_unwatermarked=True, expected_vid="orig",
        )
    assert caught.value.doubao_download_vid == "orig"

    # Missing expected_vid with multiple candidate vids must fail honestly rather than picking [0].
    monkeypatch.setattr(doubao_gen, "_messages", lambda _c: [{"bot": True, "vids": ["v_a", "v_b"], "text": ""}])
    with pytest.raises(OfficialDeliveryError):
        doubao_gen.fetch_conversation_video(
            state, "conv_ambig", delivery_policy="link_only", require_unwatermarked=True,
        )


def test_current_link_rejects_inconsistent_refreshed_media_metadata():
    old_url = _official_url(expiry=time.time() + 120)
    new_url = _official_url(expiry=time.time() + 7200)
    store = MemStore({
        "id": "video_meta_drift",
        "account": "db1",
        "delivery_policy": "link_only",
        "require_unwatermarked": 1,
        "watermark_status": "unwatermarked",
        "doubao_download_vid": "v_same",
        "video_link": old_url,
        "video_link_expires_at": time.time() + 120,
        "video_duration": 15.0,
        "video_width": 1280,
        "video_height": 720,
        "video_size": 3_000_000,
        "video_codec": "h264",
    })

    def bad_refresh(_acc, _vid):
        return {
            "ok": True, "video_url": new_url, "link_expires_at": time.time() + 7200,
            "video_size": 900_000, "video_duration": 5.0, "video_width": 720, "video_height": 1280,
            "video_codec": "h264", "watermark_status": "unwatermarked",
            "watermark_reason": "ok", "source_origin": "doubao_official_download",
            "delivery_status": "delivered",
        }

    # Unexpired old link stays usable and original DB metadata is NOT overwritten.
    got = _run(video_link.current_link(store.row, store, refresh_official=bad_refresh))
    assert got == old_url
    assert store.row["video_duration"] == 15.0
    assert (store.row["video_width"], store.row["video_height"]) == (1280, 720)
    assert store.updates == []

    # Once old link expires, inconsistent refresh must fail (return None), not redirect to wrong clip.
    store.row["video_link_expires_at"] = time.time() - 10
    assert _run(video_link.current_link(store.row, store, refresh_official=bad_refresh)) is None
    assert store.row["video_duration"] == 15.0
    assert (store.row["video_width"], store.row["video_height"]) == (1280, 720)


def test_watermark_conflicting_fields_are_rejected(monkeypatch):
    url = _official_url()
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 100_000})
    checked = video_link.inspect_official_source(
        url,
        info={"watermark_status": "none", "logo_type": "watermarked", "duration": 5.0},
        require_unwatermarked=True,
    )
    assert checked["ok"] is False
    assert checked["watermark_status"] != "unwatermarked"
    assert "冲突" in checked["watermark_reason"]

    checked2 = video_link.inspect_official_source(
        url,
        info={"has_watermark": False, "watermark_free": False, "duration": 5.0},
        require_unwatermarked=True,
    )
    assert checked2["ok"] is False and checked2["watermark_status"] != "unwatermarked"

    checked3 = video_link.inspect_official_source(
        url,
        info={"watermark_status": "none", "logo_type": "mystery_tag", "duration": 5.0},
        require_unwatermarked=True,
    )
    assert checked3["ok"] is False and checked3["watermark_status"] == "unknown"


def test_validation_error_and_evidence_persist_across_delivery_failure_and_recover(tmp_path, monkeypatch):
    from test_auto_recover import FakePool, _server

    # 0) OfficialDeliveryError.internal_fields must persist validation_error.
    err = OfficialDeliveryError(
        "交付失败", validation_error="参考图未用于生成：资源缺失",
        doubao_download_vid="v_ref", conversation_id="c_ref",
    )
    assert "参考图未用于生成" in err.internal_fields()["validation_error"]
    assert err.internal_fields()["validation_status"] == "failed"

    class RefreshNoDurationPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, *_a, **_k):
            return {
                "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
                "video_size": 100_000, "watermark_status": "unwatermarked",
                "watermark_reason": "ok", "source_origin": "doubao_official_download",
                "delivery_status": "delivered",
            }

    srv = _server(tmp_path, monkeypatch, RefreshNoDurationPool([]))
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    client = TestClient(srv.app)

    # Case 1: Request 15s, stored row has video_duration=5, new refresh has NO duration -> MUST stay failed.
    srv.store.create("video_val_1", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_val_1", status="failed", conversation_id="c1",
                     doubao_download_vid="v1", delivery_status="link_unavailable",
                     video_duration=5.0, quota_claimed=0)
    assert client.post("/api/admin/tasks/video_val_1/recover").status_code == 409
    assert srv.store.get("video_val_1")["status"] == "failed"

    # Case 2: Reference image error persisted structurally across delivery failure -> preserved on recover.
    srv.store.create("video_val_2", "doubao-seedance-2.0-fast", "p", "16:9", 5,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_val_2", status="failed", conversation_id="c2",
                     doubao_download_vid="v2", delivery_status="link_unavailable",
                     validation_status="failed", validation_error="参考图未用于生成：无法读取",
                     error="官方直链超时", quota_claimed=0)
    assert client.post("/api/admin/tasks/video_val_2/recover").status_code == 409
    r2 = srv.store.get("video_val_2")
    assert r2["status"] == "failed" and "参考图未用于生成" in r2["error"]

    # Case 3: Request 16:9, refresh returns 720x1280 with NO video_model -> MUST stay failed.
    class PortraitRefreshPool(FakePool):
        def site_of(self, _account):
            return "doubao"

        def refresh_doubao_download(self, *_a, **_k):
            return {
                "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
                "video_size": 100_000, "video_duration": 15.0, "video_width": 720, "video_height": 1280,
                "watermark_status": "unwatermarked", "watermark_reason": "ok",
                "source_origin": "doubao_official_download", "delivery_status": "delivered",
            }

    srv.pool = PortraitRefreshPool([])
    srv.store.create("video_val_3", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                     account="acc1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_val_3", status="failed", conversation_id="c3",
                     doubao_download_vid="v3", delivery_status="link_unavailable", quota_claimed=0)
    assert client.post("/api/admin/tasks/video_val_3/recover").status_code == 409
    r3 = srv.store.get("video_val_3")
    assert r3["status"] == "failed" and "画幅" in r3["error"]


def test_pending_reconcile_accounting_retries_idempotently_across_restart(tmp_path, monkeypatch):
    from test_auto_recover import _server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    state = {"fail": True, "ledger_calls": 0}
    orig_claim = bp._claim

    def flaky_claim(account, cost):
        state["ledger_calls"] += 1
        if state["fail"]:
            raise RuntimeError("database is locked")
        return orig_claim(account, cost)

    monkeypatch.setattr(bp, "_claim", flaky_claim)
    monkeypatch.setattr(bp, "refresh_doubao_download", lambda *_a, **_k: {
        "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
        "video_size": 200_000, "video_duration": 5.0,
        "watermark_status": "unwatermarked", "watermark_reason": "ok",
        "source_origin": "doubao_official_download", "delivery_status": "delivered",
    })

    srv = _server(tmp_path, monkeypatch, bp)
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_rec_claim", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="db1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_rec_claim", status="failed", conversation_id="c1",
                     doubao_download_vid="v_rc", delivery_status="link_unavailable", quota_claimed=0)

    # First recover delivers clip, claim fails -> pending_reconcile (not falsely completed!).
    first = _run(srv.admin_work_task_recover("video_rec_claim", None))
    assert first["ok"] is True
    row1 = srv.store.get("video_rec_claim")
    assert row1["status"] == "completed"
    assert row1["quota_claimed"] == 0
    assert row1["quota_claim_state"] == "pending_reconcile"

    # Simulate DB recovery + restart (clear locks); second recover MUST reconcile and mark completed!
    state["fail"] = False
    srv._recover_locks.clear()
    second = _run(srv.admin_work_task_recover("video_rec_claim", None))
    assert second["quota_claim_state"] == "completed"
    row2 = srv.store.get("video_rec_claim")
    assert row2["quota_claimed"] == 1 and row2["quota_claim_state"] == "completed"

    # Third call and direct re-claim against pool.db must be idempotent (never charge twice).
    bp.claim_recovered("db1", "doubao-seedance-2.0-mini", 5, {"task_id": "video_rec_claim"})
    third = _run(srv.admin_work_task_recover("video_rec_claim", None))
    assert third["quota_claim_state"] == "completed"
    used = bp._conn.execute("SELECT used FROM usage WHERE account='db1'").fetchone()["used"]
    assert used == 1


def test_retained_mismatch_clip_allows_admin_preview_only_when_verified(tmp_path, monkeypatch):
    import server
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "_current_video_link", _async_const(_official_url()))
    monkeypatch.setattr(server, "ADMIN_SESSIONS", {"tok-admin": {"username": "owner", "role": "owner", "expires_at": time.time() + 3600}})
    monkeypatch.setattr(server, "user_get", lambda u: {"username": u, "enabled": 1} if u == "owner" else None)
    monkeypatch.setattr(server.pool, "site_of", lambda _n: "doubao")
    url = _official_url()

    # Verified retained clip with parameter mismatch: public 403, admin 302, relay 409.
    store.create("video_retained", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_retained", status="failed", validation_status="failed",
                 validation_error="实际 5 秒，请求 15 秒", delivery_status="delivered",
                 watermark_status="unwatermarked", video_url=f"{config.PUBLIC_BASE}/v/video_retained.mp4",
                 video_link=url, video_link_expires_at=time.time() + 7200,
                 error="实际 5 秒，请求 15 秒")

    # Unverified retained clip (watermark unknown with require_unwatermarked=1): 404 even for admin!
    store.create("video_unverified_clip", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_unverified_clip", status="failed", validation_status="failed",
                 delivery_status="delivered", watermark_status="unknown",
                 video_url=f"{config.PUBLIC_BASE}/v/video_unverified_clip.mp4",
                 video_link=url, video_link_expires_at=time.time() + 7200)

    client = TestClient(server.app)
    assert client.get("/v/video_retained.mp4", follow_redirects=False).status_code == 403
    assert client.get("/v/video_retained.mp4", headers={"X-Admin-Key": "tok-admin"}, follow_redirects=False).status_code == 403
    meta = client.get("/api/admin/tasks/video_retained/preview", headers={"X-Admin-Key": "tok-admin"}, follow_redirects=False)
    assert meta.status_code == 200
    tok_resp = client.post("/api/admin/tasks/video_retained/preview-token", headers={"X-Admin-Key": "tok-admin"})
    assert tok_resp.status_code == 200
    preview_url = tok_resp.json()["preview_url"]
    assert preview_url.startswith("/preview/") and "tok-admin" not in preview_url
    adm = client.get(preview_url, follow_redirects=False)
    assert adm.status_code == 302 and adm.headers["location"] == url
    assert adm.headers.get("referrer-policy") == "no-referrer"
    assert client.get(preview_url, headers={"X-Admin-Key": "tok-admin"}, follow_redirects=False).status_code == 403
    assert client.get(f"{preview_url}?relay=1", follow_redirects=False).status_code == 409
    assert client.post("/api/admin/tasks/video_unverified_clip/preview-token", headers={"X-Admin-Key": "tok-admin"}).status_code == 404
    assert client.get("/v/video_unverified_clip.mp4", headers={"X-Admin-Key": "tok-admin"}, follow_redirects=False).status_code == 404

    item = client.get("/api/admin/tasks", headers={"X-Admin-Key": "tok-admin"}).json()["tasks"]
    by_id = {t["id"]: t for t in item}
    assert by_id["video_retained"]["can_admin_preview"] is True
    assert by_id["video_unverified_clip"]["can_admin_preview"] is False


def test_run_task_forwards_frozen_policy_even_when_global_changes_and_mixed_pool_guard(tmp_path, monkeypatch):
    import server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, dola=("a1",), doubao=("db1",))
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_admin_auth", lambda _k: None)
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "")

    # Mixed pool: saving global link_only must be blocked with 422.
    client = TestClient(server.app)
    r_block = client.patch("/api/admin/settings/delivery", json={"video_delivery": "link_only"})
    assert r_block.status_code == 422

    # Task saved with link; global changes to download before _run_task runs -> MUST pass delivery_policy='link'.
    seen = []

    async def fake_gen(prompt, ratio, duration, model, **kwargs):
        seen.append((kwargs.get("delivery_policy"), kwargs.get("require_unwatermarked")))
        return {"account": "db1", "delivery": "link", "local_path": "",
                "video_url": _official_url(), "video_size": 1000, "video_duration": 5.0,
                "link_expires_at": time.time() + 7200}

    monkeypatch.setattr(bp, "generate_video", fake_gen)
    server.store.create("video_frozen_link", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                        delivery_policy="link", require_unwatermarked=0)
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "download")
    _run(server._run_task("video_frozen_link", "doubao-seedance-2.0-mini", "p", "16:9", 5, [],
                          {"api_key_hash": None, "api_key_name": "k", "concurrency_limit": 0}))
    assert seen == [("link", False)]


def test_info_size_mismatch_drops_untrusted_duration_and_refresh_avoids_mixing(monkeypatch):
    url = _official_url()
    monkeypatch.setattr(video_link, "probe_direct", lambda _u, allow_redirects=False: {"size": 1_000_000})
    checked = video_link.inspect_official_source(
        url,
        info={"has_watermark": False, "size": 5_000_000, "duration": 10.0,
              "width": 1920, "height": 1080, "bitrate": 4_000_000, "codec": "h264"},
        duration=10.0,
        require_unwatermarked=True,
    )
    assert checked["ok"] is False
    assert checked["watermark_status"] == "unknown"
    assert checked["delivery_status"] == "watermark_unverified"
    assert checked["video_duration"] is None
    assert checked["video_width"] is None and checked["video_height"] is None
    assert checked["video_codec"] == ""
    assert checked["video_bitrate"] is None and checked["video_bitrate_estimated"] == 0

    # Refresh carrying new size without bitrate must NOT keep stale old bitrate.
    store = MemStore({
        "id": "video_no_mix",
        "account": "db1",
        "delivery_policy": "link_only",
        "require_unwatermarked": 1,
        "watermark_status": "unwatermarked",
        "doubao_download_vid": "v_nm",
        "video_link": _official_url(expiry=time.time() + 100),
        "video_link_expires_at": time.time() + 100,
        "video_size": 1_000_000,
        "video_bitrate": 800_000,
        "video_bitrate_estimated": 1,
    })

    def fresh_no_bitrate(_a, _v):
        return {
            "ok": True, "video_url": _official_url(expiry=time.time() + 7200),
            "link_expires_at": time.time() + 7200, "video_size": 1_000_000,
            "watermark_status": "unwatermarked", "watermark_reason": "ok",
            "source_origin": "doubao_official_download", "delivery_status": "delivered",
            "video_duration": None, "video_width": None, "video_height": None,
            "video_codec": "", "video_bitrate": None, "video_bitrate_estimated": 0,
        }

    assert _run(video_link.current_link(store.row, store, refresh_official=fresh_no_bitrate))
    assert store.row["video_bitrate"] is None and store.row["video_bitrate_estimated"] == 0
