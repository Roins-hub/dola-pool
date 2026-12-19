"""DOLA_VIDEO_DELIVERY=link: stable /v/<task>.mp4 redirects to the upstream CDN, re-signed before expiry."""
import asyncio
import json
import re
import sys
import time
import types
from types import SimpleNamespace

import pytest

from dola_pool.media import video_link
from dola_pool.tasks.store import TaskStore
from test_task_deadline import _run

SIGNED = "https://v16-dola.dola.com/0123456789abcdef0123456789abcdef/{:08x}/video/tos/mya/x/y/?a=1&lr=unwatermarked"
VIDEO_MODEL = json.dumps({"video_duration": 10.08, "video_list": {
    "video_1": {"vwidth": 1280, "vheight": 720, "bitrate": 1299506}}})


def test_expiry_is_read_from_the_cdn_path():
    at = int(time.time()) + 6 * 3600
    assert video_link.link_expiry(SIGNED.format(at)) == float(at)
    assert video_link.link_expiry("https://v16-dola.dola.com/videos/plain.mp4") is None


def test_metadata_comes_from_the_video_model_and_probed_size():
    meta = video_link.meta_from_model(VIDEO_MODEL, 5_897_617, 10, "16:9")
    assert (meta["video_width"], meta["video_height"], meta["video_duration"]) == (1280, 720, 10.08)
    assert meta["video_size"] == 5_897_617 and meta["video_bitrate"] == int(5_897_617 * 8 / 10.08)
    assert video_link.meta_from_model("", None, 5, None)["video_duration"] == 5.0


class Store:
    def __init__(self, row): self.row = dict(row); self.updates = []
    def get(self, task_id): return dict(self.row)
    def update(self, task_id, **fields): self.updates.append(fields); self.row.update(fields)


def _stub_worker(monkeypatch, new_url):
    calls = []
    async def fetch(vm, account):
        calls.append((vm, account))
        return new_url
    monkeypatch.setitem(sys.modules, "dola_pool.automation.video_worker_ui", types.SimpleNamespace(fetch_higher_bitrate_url=fetch))
    return calls


def test_fresh_link_is_served_as_is(monkeypatch):
    calls = _stub_worker(monkeypatch, "unused")
    link = SIGNED.format(int(time.time()) + 5 * 3600)
    store = Store({"id": "t1", "video_link": link, "video_link_expires_at": video_link.link_expiry(link)})
    assert _run(video_link.current_link(store.row, store)) == link
    assert calls == [] and store.updates == []


@pytest.mark.parametrize('reachable', [True, False])
def test_model_delivery_uses_account_source_and_requires_client_reachability(monkeypatch, reachable):
    import config
    monkeypatch.setattr(config, 'VIDEO_DELIVERY', 'link')
    link = SIGNED.format(int(time.time()) + 3600)
    calls = _stub_worker(monkeypatch, link)
    monkeypatch.setattr(video_link, 'probe_direct', lambda url: {'size':12345, 'expires_at':video_link.link_expiry(url)} if reachable else None)
    result = _run(video_link.from_model(VIDEO_MODEL, 'doubao-account', 'original-conv'))
    assert calls == [(VIDEO_MODEL, 'doubao-account')]
    if reachable:
        assert result['delivery'] == 'link' and not result['local_path']
        assert result['conversation_id'] == 'original-conv' and result['video_duration'] == 10.08
        assert result['video_model'] == VIDEO_MODEL and result['video_size'] == 12345
    else:
        assert result is None


def test_download_setting_skips_direct_source_requests(monkeypatch):
    import config
    monkeypatch.setattr(config, 'VIDEO_DELIVERY', 'download')
    calls = _stub_worker(monkeypatch, 'unused')
    assert _run(video_link.from_model(VIDEO_MODEL, 'doubao-account', 'conv')) is None
    assert calls == []


def test_link_close_to_expiry_is_re_signed_with_the_stored_model(monkeypatch):
    new = SIGNED.format(int(time.time()) + 6 * 3600)
    calls = _stub_worker(monkeypatch, new)
    old = SIGNED.format(int(time.time()) + 300)
    store = Store({"id": "t2", "video_link": old, "video_link_expires_at": video_link.link_expiry(old),
                   "video_model": VIDEO_MODEL, "account": "acc13"})
    assert _run(video_link.current_link(store.row, store)) == new
    assert calls == [(VIDEO_MODEL, "acc13")]
    assert store.row["video_link_expires_at"] == video_link.link_expiry(new)


def test_failed_re_sign_keeps_serving_the_old_link(monkeypatch):
    _stub_worker(monkeypatch, None)
    old = SIGNED.format(int(time.time()) + 300)
    store = Store({"id": "t3", "video_link": old, "video_link_expires_at": video_link.link_expiry(old),
                   "video_model": VIDEO_MODEL, "account": "acc13"})
    assert _run(video_link.current_link(store.row, store)) == old


def test_short_link_route_redirects_without_proxying(tmp_path, monkeypatch):
    import server
    from fastapi.testclient import TestClient
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    link = SIGNED.format(int(time.time()) + 5 * 3600)
    server.store.create("video_link1", "seedance-2.0-fast", "p", "16:9", 10)
    server.store.update("video_link1", status="completed", video_url="http://x/v/video_link1.mp4",
                        video_link=link, video_link_expires_at=video_link.link_expiry(link), video_model=VIDEO_MODEL)
    server.store.create("video_file1", "seedance-2.0-fast", "p", "16:9", 10)
    server.store.update("video_file1", status="completed", video_url="http://x/videos/a.mp4")
    client = TestClient(server.app)
    response = client.get("/v/video_link1.mp4", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == link
    assert client.get("/v/video_file1.mp4", follow_redirects=False).status_code == 404
    assert client.get("/v/missing.mp4", follow_redirects=False).status_code == 404


@pytest.mark.parametrize("method,status", [("GET", 206), ("HEAD", 206), ("GET", 416)])
def test_relay_route_preserves_range_and_uses_the_account_proxy(tmp_path, monkeypatch, method, status):
    import server
    from fastapi.testclient import TestClient
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    link = SIGNED.format(int(time.time()) + 5 * 3600)
    server.store.create("video_relay1", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                        account="acc154")
    server.store.update("video_relay1", status="completed", video_url="http://x/v/video_relay1.mp4",
                        video_link=link, video_link_expires_at=video_link.link_expiry(link),
                        video_model=VIDEO_MODEL)
    accounts = []

    def account_proxy(account):
        accounts.append(account)
        return "http://account-proxy"

    monkeypatch.setattr(server, "http_proxy", account_proxy)
    calls = []

    class Content:
        async def iter_chunked(self, _size):
            yield b"test"

    class Upstream:
        headers = {"Content-Type": "video/mp4", "Content-Length": "4",
                   "Content-Range": "bytes 0-3/2048", "Accept-Ranges": "bytes"}
        content = Content()

        def __init__(self):
            self.status = status

        def release(self):
            pass

    class Session:
        def __init__(self, **_kwargs):
            pass

        async def request(self, method, url, *, headers, proxy, allow_redirects):
            calls.append((method, headers, proxy, allow_redirects))
            return Upstream()

        async def close(self):
            pass

    monkeypatch.setattr(server.aiohttp, "ClientSession", Session)
    response = TestClient(server.app).request(
        method, "/v/video_relay1.mp4?relay=1",
        headers={"Range": "bytes=0-3", "If-Range": "video-etag"}, follow_redirects=False)
    assert response.status_code == status
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-range"] == "bytes 0-3/2048"
    assert response.content == (b"" if method == "HEAD" else b"test")
    assert accounts == ["acc154"]
    assert calls == [(method, {"Range": "bytes=0-3", "If-Range": "video-etag"}, "http://account-proxy", True)]


def test_relay_stops_before_connecting_when_account_proxy_is_unavailable(monkeypatch):
    import server
    from fastapi import HTTPException

    def unavailable(_account):
        raise RuntimeError("proxy unavailable")

    def must_not_connect(**_kwargs):
        raise AssertionError("must not connect without the account proxy")

    monkeypatch.setattr(server, "http_proxy", unavailable)
    monkeypatch.setattr(server.aiohttp, "ClientSession", must_not_connect)
    with pytest.raises(HTTPException) as caught:
        _run(server._relay_video_link({"account": "acc154"}, "unused", None))
    assert caught.value.status_code == 502


def test_link_delivery_returns_without_downloading(monkeypatch):
    from dola_pool.automation.browser_feedback import emit
    from test_task_ui_regressions import load_worker_function
    import config
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    link = SIGNED.format(int(time.time()) + 6 * 3600)
    monkeypatch.setattr(video_link, "probe_direct", lambda url: {"size": 123, "expires_at": video_link.link_expiry(url)})
    class Page:
        async def evaluate(self, *a):
            return {"latestAssistant": {"index": "7", "text": "", "finished": True, "resCode": "0",
                                        "tools": [{"status": 4, "failCode": "0"}]},
                    "videos": ["https://cdn.invalid/watermarked.mp4"], "videoModels": [VIDEO_MODEL],
                    "texts": [], "assistantTexts": []}
        async def cookies(self, *a): return []
    async def no_wait(*a): pass
    async def hi(vm, account): return link
    async def must_not_download(*a): raise AssertionError("link delivery must not download")
    fn = load_worker_function("poll_conversation", cookie_value=lambda *a: "", emit_feedback=emit,
        asyncio=SimpleNamespace(sleep=no_wait, wait_for=asyncio.wait_for, to_thread=asyncio.to_thread),
        POLL_JS="", DAILY_LIMIT_PATTERN=re.compile("x^"), FREE_LIMIT_REPLY=re.compile("x^"), _parse_balance_texts=lambda x: (None, None, ""),
        fetch_higher_bitrate_url=hi, extract_unwatermarked_url=lambda vm, url: url, _download=must_not_download,
        CreditError=RuntimeError, AccountLimitedError=RuntimeError)
    page = Page()
    result = _run(fn("acc13", page, page, "c1", 1800, duration=10))
    assert result["delivery"] == "link" and result["video_url"] == link and result["local_path"] == ""
    assert result["video_model"] == VIDEO_MODEL and result["video_size"] == 123


def test_doubao_official_link_and_download_fallback(monkeypatch, tmp_path):
    import config
    from test_doubao import _FakeDP, _gen
    from dola_pool.generation import doubao_gen
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    expiry = int(time.time()) + 7200
    url = f"https://v.example.douyinvod.com/file.mp4?Expires={expiry}"
    monkeypatch.setattr(doubao_gen, "nowatermark_url", lambda *a: (url, 5.05))
    probes = []

    def probe(source, *, allow_redirects):
        probes.append((source, allow_redirects))
        return {"size": 12345}

    monkeypatch.setattr(video_link, "probe_direct", probe)
    for bad in ("http://v.douyinvod.com/x", "https://douyinvod.com.invalid/x",
                "https://v.douyinvod.com/file.mp4", url.replace(str(expiry), "1")):
        assert video_link.official_source(bad) is None
    dp = _FakeDP([], vid_after=0)
    result = _gen(monkeypatch, tmp_path, dp)
    assert result["delivery"] == "link" and result["video_url"] == url and not dp.downloaded
    assert not result["unwatermarked"] and result["doubao_download_vid"] == "v0abc"
    assert probes == [(url, False)]
    monkeypatch.setattr(video_link, "probe_direct", lambda *a, **k: None)
    result = _gen(monkeypatch, tmp_path, dp)
    assert result["local_path"] and dp.downloaded == [url]


@pytest.mark.parametrize("restart", [True, False])
def test_recovered_official_link_and_refresh(tmp_path, monkeypatch, restart):
    from test_auto_recover import FakePool, _server
    result = {"local_path": "", "delivery": "link", "video_url": "https://cdn.invalid/old",
              "video_model": VIDEO_MODEL, "video_size": 1000, "link_expires_at": time.time() - 1,
              "doubao_download_vid": "v1"}
    pool = FakePool([result])
    server = _server(tmp_path, monkeypatch, pool)
    server.store.update("video_t1", model="doubao-seedance-2.0-fast",
                        recover_state="watching", recover_until=time.time() + 60)
    if restart:
        _run(server._resume_pure_conversation(server.store.get("video_t1")))
    else:
        _run(server._recover_loop("video_t1"))
    row = server.store.get("video_t1")
    assert row["status"] == "completed" and row["video_url"].endswith("/v/video_t1.mp4")
    assert row["doubao_download_vid"] == "v1" and len(pool.claimed) == 1 and pool.calls == 1
    pool.refresh_doubao_download = lambda *a: None
    assert _run(server._current_video_link(row)) is None

    def refresh(account, vid):
        assert (account, vid) == ("acc1", "v1")
        return {"video_url": "https://cdn.invalid/new", "video_size": 1000,
                "link_expires_at": time.time() + 7200}

    pool.refresh_doubao_download = refresh
    assert _run(server._current_video_link(row)) == "https://cdn.invalid/new"
    assert server.store.get("video_t1")["video_link"] == "https://cdn.invalid/new"
