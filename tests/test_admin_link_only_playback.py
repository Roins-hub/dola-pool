"""Strict link-only tasks keep anonymous relay off, while an explicit admin preview
may stream the same fresh upstream link without saving it or forwarding admin credentials.
"""
import hashlib
import time

from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

from dola_pool.media import video_link
from dola_pool.tasks.store import TaskStore
from test_video_link import SIGNED, VIDEO_MODEL


def test_admin_link_only_playback_requires_scoped_token_and_relays_ranges(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_PREVIEW_TOKENS", {})

    def admin_only(key):
        if key != "tok-admin":
            raise HTTPException(401, "admin required")

    monkeypatch.setattr(server, "_admin_auth", admin_only)
    link = SIGNED.format(int(time.time()) + 5 * 3600)
    for task_id, policy in (("video_stream1", "link_only"), ("video_plain", "link")):
        server.store.create(task_id, "doubao-seedance-2.0-mini", "p", "16:9", 5,
                            account="acc158", delivery_policy=policy, require_unwatermarked=1)
        server.store.update(task_id, status="completed", video_url=f"http://x/v/{task_id}.mp4",
                            delivery_status="delivered", video_link=link,
                            video_link_expires_at=video_link.link_expiry(link), video_model=VIDEO_MODEL)

    async def current(_row):
        return link

    monkeypatch.setattr(server, "_current_video_link", current)
    calls = []

    async def relay(row, fresh_link, request):
        calls.append((row["id"], fresh_link, request.method, request.headers.get("range")))
        return Response(content=b"\x00\x00\x00\x18ftyp", status_code=206,
                        headers={"Content-Type": "video/mp4", "Content-Range": "bytes 0-7/9445646"})

    monkeypatch.setattr(server, "_relay_video_link", relay)
    client = TestClient(server.app)
    payload = {"prompt": "unused", "model": "seedance-2.0-fast", "duration": 10}
    assert client.post("/api/admin/tasks/video_stream1/playback-token", json=payload).status_code == 401
    assert client.post("/api/admin/tasks/video_stream1/playback-token", json=payload,
                       headers={"X-Admin-Key": "wrong"}).status_code == 401
    plain = client.post("/api/admin/tasks/video_plain/playback-token", json=payload,
                        headers={"X-Admin-Key": "tok-admin"})
    assert plain.status_code == 409
    assert client.post("/api/admin/tasks/missing/playback-token", json=payload,
                       headers={"X-Admin-Key": "tok-admin"}).status_code == 404

    issued = client.post("/api/admin/tasks/video_stream1/playback-token", json=payload,
                         headers={"X-Admin-Key": "tok-admin"})
    assert issued.status_code == 200
    data = issued.json()
    assert data["ok"] is True and data["task_id"] == "video_stream1"
    assert data["expires_in"] == server._PLAYBACK_TOKEN_TTL
    assert issued.headers["cache-control"] == "no-store"
    assert "tok-admin" not in issued.text
    prefix = "/preview/"
    raw = data["playback_url"].removeprefix(prefix).removesuffix(".mp4?relay=1")
    assert data["playback_url"] == f"/preview/{raw}.mp4?relay=1"
    assert len(raw) >= 32

    # The media request carries only its scoped capability, never the admin key.
    media = client.get(data["playback_url"], headers={"Range": "bytes=0-7"}, follow_redirects=False)
    assert media.status_code == 206
    assert media.content == b"\x00\x00\x00\x18ftyp"
    assert media.headers["content-type"] == "video/mp4"
    assert calls == [("video_stream1", link, "GET", "bytes=0-7")]
    # A player may issue HEAD/tail probes using the same capability.
    assert client.head(data["playback_url"]).status_code == 206
    assert calls[-1] == ("video_stream1", link, "HEAD", None)
    # Admin credentials are forbidden on the capability URL itself.
    assert client.get(data["playback_url"], headers={"X-Admin-Key": "tok-admin"}).status_code == 403

    # Ordinary /v and the legacy 120s preview capability cannot enable relay on link_only.
    assert client.get("/v/video_stream1.mp4?relay=1", follow_redirects=False).status_code == 409
    preview = client.post("/api/admin/tasks/video_stream1/preview-token", json=payload,
                          headers={"X-Admin-Key": "tok-admin"})
    assert preview.status_code == 200
    assert client.get(preview.json()["preview_url"] + "?relay=1", follow_redirects=False).status_code == 409
    assert len(calls) == 2

    # This capability is bound to its relay route and expires; arbitrary tokens fail.
    assert client.get(f"/preview/{raw}.mp4", follow_redirects=False).status_code == 403
    assert client.get("/preview/not-a-token.mp4?relay=1", follow_redirects=False).status_code == 403
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert server._PREVIEW_TOKENS[digest]["scope"] == "playback"
    server._PREVIEW_TOKENS[digest]["expires_at"] = time.time() - 1
    assert client.get(data["playback_url"], follow_redirects=False).status_code == 403
    assert len(calls) == 2


def test_admin_playback_token_requires_current_video_link(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_PREVIEW_TOKENS", {})
    monkeypatch.setattr(server, "_admin_auth", lambda _key: None)
    server.store.create("video_incomplete", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                        account="acc158", delivery_policy="link_only")
    client = TestClient(server.app)
    url = "/api/admin/tasks/video_incomplete/playback-token"
    assert client.post(url, headers={"X-Admin-Key": "anything"}).status_code == 404
    server.store.update("video_incomplete", status="completed")
    assert client.post(url, headers={"X-Admin-Key": "anything"}).status_code == 404
