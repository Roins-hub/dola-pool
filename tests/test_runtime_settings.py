"""面板「设置」页的运行参数：校验、保存、立即生效、重启后套用、清除回到默认（2026-12-07）。"""
import asyncio
import json
import time

import httpx
import pytest

import config
from dola_pool.core import runtime_settings as rs
from dola_pool.tasks.store import TaskStore


@pytest.fixture(autouse=True)
def restore_config():
    before = {key: getattr(config, key) for key in rs.BY_KEY}
    saved = dict(rs._saved)
    yield
    for key, value in before.items():
        setattr(config, key, value)
    rs._saved = saved


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def item(view, key):
    return next(entry for entry in view["items"] if entry["key"] == key)


def test_every_listed_setting_exists_in_config_with_a_matching_type():
    for entry in rs.ITEMS:
        value = getattr(config, entry["key"])
        assert isinstance(value, bool) if entry["kind"] == "bool" else isinstance(value, (int, float))
        assert entry["group"] and entry["label"] and entry["hint"]


def test_minutes_are_shown_and_saved_in_panel_units():
    saved, staged = rs.update({"MAX_QUEUE_WAIT_SECONDS": 45, "DOUBAO_ALLOW_PAID": False})
    rs.commit(saved, staged)
    assert config.MAX_QUEUE_WAIT_SECONDS == 2700 and config.DOUBAO_ALLOW_PAID is False
    view = rs.view()
    assert item(view, "MAX_QUEUE_WAIT_SECONDS")["value"] == 45
    assert item(view, "MAX_QUEUE_WAIT_SECONDS")["customized"] is True
    assert json.loads(saved) == {"DOUBAO_ALLOW_PAID": False, "MAX_QUEUE_WAIT_SECONDS": 45}


@pytest.mark.parametrize("values, message", [
    ({"GENERATION_FAILURE_RETRIES": 11}, "0～10"),
    ({"GENERATION_FAILURE_RETRIES": 1.5}, "整数"),
    ({"EGRESS_PRECHECK": 1}, "开或关"),
    ({"DOUBAO_DAILY_LIMIT": True}, "数字"),
    ({"DOLA_ADMIN_KEY": "x"}, "不认识"),
])
def test_invalid_values_change_nothing(values, message):
    before = {key: getattr(config, key) for key in rs.BY_KEY}
    with pytest.raises(ValueError, match=message):
        rs.update({"PORTRAIT_RETRIES": 1, **values})
    assert {key: getattr(config, key) for key in rs.BY_KEY} == before


def test_clearing_returns_to_the_environment_default():
    rs.commit(*rs.update({"PORTRAIT_RETRIES": 0}))
    assert config.PORTRAIT_RETRIES == 0
    saved, staged = rs.update({"PORTRAIT_RETRIES": None})
    rs.commit(saved, staged)
    assert config.PORTRAIT_RETRIES == rs.DEFAULTS["PORTRAIT_RETRIES"] and json.loads(saved) == {}


def test_saved_values_are_applied_at_startup_and_bad_entries_are_skipped():
    problems = rs.apply_saved(json.dumps({"RECOVER_TIMEOUT_SECONDS": 30, "MAX_PENDING_TASKS": -1, "GONE": 1}))
    assert config.RECOVER_TIMEOUT_SECONDS == 1800
    assert config.MAX_PENDING_TASKS == rs.DEFAULTS["MAX_PENDING_TASKS"]
    assert len(problems) == 1 and "待处理任务上限" in problems[0]
    assert rs.apply_saved("not json") == []


def test_admin_endpoint_saves_applies_and_needs_login(tmp_path, monkeypatch):
    import server
    storage = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", storage)
    monkeypatch.setattr(server, "ADMIN_SESSIONS", {"admin-test": {
        "username": "admin", "expires_at": time.time() + 3600}})
    monkeypatch.setattr(server, "user_get", lambda name: {"enabled": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            url = "/api/admin/settings/runtime"
            assert (await client.get(url)).status_code == 401
            headers = {"X-Admin-Key": "admin-test"}
            bad = await client.patch(url, json={"values": {"TASK_RETENTION_DAYS": -1}}, headers=headers)
            assert bad.status_code == 422 and "保留天数" in bad.json()["detail"]
            ok = await client.patch(url, json={"values": {"TASK_RETENTION_DAYS": 30, "DOUBAO_ALLOW_PAID": False}},
                                    headers=headers)
            assert ok.status_code == 200
            return ok.json(), (await client.get(url, headers=headers)).json()

    saved, read = run(scenario())
    assert item(saved, "TASK_RETENTION_DAYS")["value"] == 30 == item(read, "TASK_RETENTION_DAYS")["value"]
    assert config.TASK_RETENTION_DAYS == 30.0 and config.DOUBAO_ALLOW_PAID is False
    assert json.loads(storage.get_setting(rs.STORE_KEY)) == {"DOUBAO_ALLOW_PAID": False, "TASK_RETENTION_DAYS": 30}


def test_panel_list_limits_follow_the_runtime_setting(tmp_path, monkeypatch):
    import server
    storage = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", storage)
    monkeypatch.setattr(server, "ADMIN_SESSIONS", {"admin-test": {
        "username": "admin", "expires_at": time.time() + 3600}})
    monkeypatch.setattr(server, "user_get", lambda name: {"enabled": True})
    for i in range(30):
        storage.create(f"t{i:02d}", "seedance-2.0-fast", f"prompt {i}", "16:9", 5)
        if i % 2 == 0:
            storage.update(f"t{i:02d}", status="completed")
    rs.commit(*rs.update({"PANEL_TASK_LIMIT": 12, "PANEL_VIDEO_LIMIT": 10}))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            headers = {"X-Admin-Key": "admin-test"}
            tasks = (await client.get("/api/admin/tasks", headers=headers)).json()
            videos = (await client.get("/api/admin/videos", headers=headers)).json()
            found = (await client.get("/api/admin/tasks", params={"q": "prompt"}, headers=headers)).json()
            return tasks, videos, found

    tasks, videos, found = run(scenario())
    assert tasks["limit"] == 12 and len(tasks["tasks"]) == 12
    # 视频管理按已完成任务计数，不是「最近 N 条任务里碰巧完成的」
    assert videos["limit"] == 10 and len(videos["videos"]) == 10 and videos["total"] == 15
    assert found["limit"] == 200 and len(found["tasks"]) == 30
