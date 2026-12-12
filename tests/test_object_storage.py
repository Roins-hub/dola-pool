"""云存储桶（S3 兼容）转存：签名、设置、上传请求、两种交付方式的转存、跳转和删除（2026-12-07）。"""
import asyncio
import datetime
import hashlib
import http.server
import json
import threading
import time
from pathlib import Path

import httpx
import pytest

import config
from dola_pool.media import object_storage as st
from dola_pool.tasks.store import TaskStore

READY = {"endpoint": "https://acc.r2.cloudflarestorage.com", "region": "auto", "bucket": "media",
         "access_key_id": "AKID", "secret_access_key": "SECRET-1234", "public_base": "https://media.example.com",
         "prefix": "dola-pool/", "path_style": True}


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_signature_matches_the_aws_documented_example():
    # AWS S3 文档「GET Object」示例（Range: bytes=0-9）的签名
    settings = {"secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                "access_key_id": "AKIAIOSFODNN7EXAMPLE", "region": "us-east-1"}
    headers = st.sign(settings, "GET", "examplebucket.s3.amazonaws.com", "/test.txt",
                      hashlib.sha256(b"").hexdigest(), {"Range": "bytes=0-9"},
                      now=datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc))
    assert headers["Authorization"].endswith(
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")
    assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date" in headers["Authorization"]


def test_path_style_and_virtual_host_addresses():
    assert st._target(READY, "dola-pool/2026/12/a b.mp4") == (
        "https://acc.r2.cloudflarestorage.com/media/dola-pool/2026/12/a%20b.mp4",
        "acc.r2.cloudflarestorage.com", "/media/dola-pool/2026/12/a%20b.mp4")
    tos = {**READY, "endpoint": "https://tos-s3-cn-beijing.volces.com", "path_style": False}
    assert st._target(tos, "k.mp4")[:2] == ("https://media.tos-s3-cn-beijing.volces.com/k.mp4",
                                           "media.tos-s3-cn-beijing.volces.com")
    created = datetime.datetime(2026, 12, 7, 12, tzinfo=datetime.timezone.utc).timestamp()
    key = st.object_key(READY, "/videos/t1.mp4", created)
    assert key == "dola-pool/2026/12/t1.mp4"
    assert st.public_url(READY, key) == "https://media.example.com/dola-pool/2026/12/t1.mp4"


def test_settings_keep_secret_need_full_config_to_enable_and_hide_the_secret(tmp_path):
    store = TaskStore(str(tmp_path / "tasks.db"))
    with pytest.raises(st.StorageError, match="不能开启"):
        st.save_settings(store, {"enabled": True, "bucket": "media"})
    assert st.load_settings(store)["enabled"] is False
    with pytest.raises(st.StorageError, match="http"):
        st.save_settings(store, {"endpoint": "https://<账户 ID>.r2.cloudflarestorage.com"})
    st.save_settings(store, {**READY, "prefix": "/videos//"})
    saved = st.save_settings(store, {"secret_access_key": None, "enabled": True})
    assert saved["secret_access_key"] == "SECRET-1234" and saved["prefix"] == "videos/"
    assert saved["enabled_at"] > time.time() - 5
    view = st.public_settings(saved)
    assert "secret_access_key" not in view and view["secret_access_key_hint"] == "••••1234" and view["ready"]
    with pytest.raises(st.StorageError, match="不能开启"):
        st.save_settings(store, {"secret_access_key": ""})


def test_put_file_sends_one_signed_non_chunked_request(tmp_path):
    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):
            seen["path"], seen["headers"] = self.path, dict(self.headers)
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 300_000)
    settings = {**READY, "endpoint": f"http://127.0.0.1:{server.server_port}"}
    try:
        assert st.put_file(settings, "dola-pool/2026/12/v.mp4", str(video)) == 300_000
    finally:
        server.server_close()
    assert seen["path"] == "/media/dola-pool/2026/12/v.mp4" and seen["body"] == video.read_bytes()
    assert "Transfer-Encoding" not in seen["headers"]
    assert seen["headers"]["x-amz-content-sha256"] == hashlib.sha256(video.read_bytes()).hexdigest()
    assert seen["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKID/")


def test_s3_errors_are_explained():
    class Resp:
        status_code = 403
        text = "<Error><Code>SignatureDoesNotMatch</Code></Error>"

    assert "Secret Access Key" in str(st._explain(Resp(), "上传"))


@pytest.fixture
def app(tmp_path, monkeypatch):
    import server
    storage = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", storage)
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(tmp_path / "downloads"))
    Path(config.DOWNLOAD_DIR).mkdir()
    monkeypatch.setattr(server, "ADMIN_SESSIONS", {"admin-test": {
        "username": "admin", "expires_at": time.time() + 3600}})
    monkeypatch.setattr(server, "user_get", lambda name: {"enabled": True})
    bucket, deleted = {}, []

    def fake_put(settings, key, path, content_type="video/mp4"):
        bucket[key] = Path(path).read_bytes()
        return len(bucket[key])

    monkeypatch.setattr(st, "put_file", fake_put)
    monkeypatch.setattr(st, "delete_object", lambda settings, key: deleted.append(key))

    monkeypatch.setattr(server, "_in_background", lambda fn: fn())   # 删桶里的文件：测试里同步执行
    st.save_settings(storage, READY)
    return server, storage, bucket, deleted


def completed(storage, task_id, **fields):
    storage.create(task_id, "seedance-2.0-fast", "prompt", "16:9", 5)
    storage.update(task_id, status="completed", finished_at=time.time(), **fields)


def test_download_delivery_uploads_the_local_file_and_old_urls_follow(app):
    server, storage, bucket, deleted = app
    st.save_settings(storage, {"delete_local": True})
    (Path(config.DOWNLOAD_DIR) / "zz_stored_t1.mp4").write_bytes(b"video-bytes")
    completed(storage, "t1", video_url=f"{config.PUBLIC_BASE}/videos/zz_stored_t1.mp4")
    row = run(server._transfer_to_storage("t1"))
    assert list(bucket.values()) == [b"video-bytes"]
    assert row["storage_url"].startswith("https://media.example.com/dola-pool/")
    assert not (Path(config.DOWNLOAD_DIR) / "zz_stored_t1.mp4").exists()
    assert server._client_video(row)[1] == row["storage_url"]

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            old = await c.get("/videos/zz_stored_t1.mp4")
            short = await c.get("/v/t1.mp4")
            missing = await c.get("/videos/zz_never_existed.mp4")
            videos = (await c.get("/api/admin/videos", headers={"X-Admin-Key": "admin-test"})).json()
            gone = await c.delete("/api/admin/videos/t1", headers={"X-Admin-Key": "admin-test"})
            return old, short, missing, videos, gone

    old, short, missing, videos, gone = run(scenario())
    assert old.status_code == 302 and old.headers["location"] == row["storage_url"]
    assert short.status_code == 302 and short.headers["location"] == row["storage_url"]
    assert missing.status_code == 404
    assert videos["videos"][0]["delivery"] == "bucket" and videos["storage"] == {"enabled": False, "ready": True}
    assert gone.status_code == 200 and deleted == [row["storage_key"]]


def test_link_delivery_fetches_the_original_first(app, monkeypatch):
    server, storage, bucket, _ = app
    completed(storage, "t2", video_url=f"{config.PUBLIC_BASE}/v/t2.mp4", video_link="https://cdn.example/x.mp4")

    async def link(row, store):
        return "https://cdn.example/signed.mp4"

    async def fetch(row, url, dest):
        assert url == "https://cdn.example/signed.mp4"
        Path(dest).write_bytes(b"original")

    monkeypatch.setattr(server.video_link, "current_link", link)
    monkeypatch.setattr(server, "_fetch_original", fetch)
    row = run(server._transfer_to_storage("t2"))
    assert bucket == {row["storage_key"]: b"original"} and row["storage_key"].endswith("/t2.mp4")
    assert row["video_size"] == 8
    assert not list(Path(config.DOWNLOAD_DIR).iterdir())     # 临时文件已删


def test_failures_are_recorded_and_not_picked_again_automatically(app, monkeypatch):
    server, storage, _, _ = app
    completed(storage, "t3", video_url=f"{config.PUBLIC_BASE}/videos/missing.mp4")
    with pytest.raises(st.StorageError, match="没有这个视频文件"):
        run(server._transfer_to_storage("t3"))
    assert "没有这个视频文件" in storage.get("t3")["storage_error"]
    assert storage.storage_pending(0) == []
    completed(storage, "t4", video_url=f"{config.PUBLIC_BASE}/videos/t4.mp4")
    assert [r["id"] for r in storage.storage_pending(0)] == ["t4"]
    assert storage.storage_pending(time.time() + 60) == []    # 开启之前完成的不自动转存


def test_admin_endpoints_need_login_and_validate(app):
    server, storage, _, _ = app

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            url = "/api/admin/settings/storage"
            anon = await c.get(url)
            headers = {"X-Admin-Key": "admin-test"}
            bad = await c.patch(url, json={"provider": "ftp"}, headers=headers)
            view = (await c.get(url, headers=headers)).json()
            return anon, bad, view

    anon, bad, view = run(scenario())
    assert anon.status_code == 401 and bad.status_code == 422
    assert view["bucket"] == "media" and "secret_access_key" not in view and "r2" in view["providers"]
