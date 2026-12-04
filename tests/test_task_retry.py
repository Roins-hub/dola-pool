"""面板「重试生成」：失败任务按原参数提交一条新任务；失败任务保留参考图供重试。"""
import json
from types import SimpleNamespace

import pytest

import config
from test_auto_recover import FakePool, _run, _server, _stubs  # noqa: F401 - _stubs 是 fixture


@pytest.fixture
def srv(tmp_path, monkeypatch, _stubs):
    server = _server(tmp_path, monkeypatch, FakePool([]))
    monkeypatch.setattr(server, "_admin_auth", lambda key: "owner")
    monkeypatch.setitem(server.ADMIN_SESSIONS, "k", {"username": "boss", "role": "owner"})
    calls = []

    async def fake_submit(client, model, prompt, ratio, duration, refs, **kw):
        calls.append({"client": client, "model": model, "prompt": prompt, "ratio": ratio,
                      "duration": duration, "refs": refs, **kw})
        server.store.create("video_new", model, prompt, ratio or "default", duration)
        return SimpleNamespace(id="video_new")

    monkeypatch.setattr(server, "_submit_task", fake_submit)
    return server, calls


def test_retry_resubmits_with_the_original_parameters(srv, tmp_path):
    server, calls = srv
    ref = tmp_path / "ref.png"
    ref.write_bytes(b"x")
    server.store.update("video_t1", reference_images=json.dumps([str(ref), "https://e.com/a.png"]),
                        reference_thumbs=json.dumps(["t.jpg"]), reference_source="ai_generated",
                        requested_mode="chat", execution_mode="work", requested_resolution="1080p",
                        api_key_hash="h", api_key_name="客户A")
    out = _run(server.admin_task_retry("video_t1", "k"))
    assert out == {"ok": True, "task_id": "video_new", "retry_of": "video_t1"}
    call = calls[0]
    assert (call["model"], call["prompt"], call["ratio"], call["duration"]) == ("seedance-2.5", "p", "9:16", 5)
    assert call["refs"] == [str(ref), "https://e.com/a.png"]
    assert call["execution_mode"] == "chat" and call["resolution"] == "1080p"
    assert call["reference_source"] == "ai_generated"
    # 记在面板名下，不占原客户 Key 的用量和并发
    assert call["client"]["api_key_hash"] is None and "boss" in call["client"]["api_key_name"]
    assert server.store.get("video_new")["retry_of"] == "video_t1"
    assert server.store.get("video_t1")["status"] == "failed"


@pytest.mark.parametrize("updates, reason", [
    ({"status": "completed"}, "只有失败"),
    ({"status": "processing"}, "只有失败"),
    ({"reference_thumbs": json.dumps(["t.jpg"]), "reference_images": "[]"}, "参考图已清理"),
    ({"recover_state": "watching"}, "正在取回"),
])
def test_retry_is_refused_when_it_cannot_reproduce_the_task(srv, updates, reason):
    server, calls = srv
    server.store.update("video_t1", **updates)
    with pytest.raises(server.HTTPException) as caught:
        _run(server.admin_task_retry("video_t1", "k"))
    assert caught.value.status_code == 409 and reason in caught.value.detail and not calls


def test_task_list_reports_retry_block_and_hides_local_paths(srv):
    server, _ = srv
    server.store.update("video_t1", reference_images=json.dumps(["/srv/refs/ref_a.png"]))
    tasks = {t["id"]: t for t in _run(server.admin_tasks(50, "", "k"))["tasks"]}
    assert tasks["video_t1"]["retry_block"] == "" and "reference_images" not in tasks["video_t1"]


def test_pruned_and_deleted_tasks_remove_kept_references(srv, tmp_path, monkeypatch):
    server, _ = srv
    refs_dir = tmp_path / "refs"
    refs_dir.mkdir()
    monkeypatch.setattr(config, "REFERENCE_FILE_DIR", str(refs_dir))
    kept = refs_dir / "ref_keep_0.png"
    kept.write_bytes(b"x")
    server.store.update("video_t1", reference_images=json.dumps([str(kept)]))
    server._delete_task_files_and_record(server.store.get("video_t1"))
    assert not kept.exists() and server.store.get("video_t1") is None
