"""用真实快代理 SDK 构造请求，拦截网络传输以免消耗订单。"""
import asyncio
import base64
import hashlib
import hmac
import json
import sqlite3
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import requests
from cryptography.fernet import Fernet

from dola_pool.network import proxy_kdl, proxy_store

LINK = proxy_kdl.ENDPOINT + "/?secret_id=test-order&signature=test-token&num=1&format=text&sep=1"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DOLA_CRED_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(proxy_store, "DB_PATH", tmp_path / "pool.db")
    calls = []
    replies = []

    def send(session, request, **kwargs):
        calls.append(request)
        outcome = replies.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        response = requests.Response()
        response.status_code = 200
        response._content = outcome.encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    return calls, replies


def test_legacy_link_is_editable_with_no_exposed_credentials(isolated, tmp_path):
    calls, replies = isolated
    pid = proxy_store.create_proxy("旧", "http", "", 0, mode="extract",
                                   extract_url="https://example.invalid")["id"]
    with sqlite3.connect(proxy_store.DB_PATH) as db:
        db.execute("UPDATE proxies SET extract_url=?,extract_last_error=? WHERE id=?", (LINK, LINK, pid))
    item, = proxy_store.list_proxies()
    assert "test-token" not in str(item) and "test-order" not in str(item)
    assert item["kdl"]["sign_type"] == "token" and not item["kdl"]["f_auth"]
    updated = proxy_store.update_proxy(pid, kdl=proxy_kdl.KdlPreset(**item["kdl"]))
    assert "test-token" not in str(updated)
    assert not calls
    inner = proxy_store.get_proxy(pid)
    assert "test-token" not in inner["extract_url"] and "test-token" not in inner["extract_auth"]
    replies.append("192.0.2.4:12345\r\n")
    assert proxy_store.fetch_extract_nodes(pid)["added"] == 1
    req, = calls
    assert req.method == "GET" and req.url.startswith(proxy_kdl.ENDPOINT + "?")
    assert dict(parse_qsl(urlsplit(req.url).query)) == dict(parse_qsl(urlsplit(LINK).query))
    assert not (tmp_path / ".secret").exists()


def test_sdk_signs_each_request_and_uses_returned_auth(isolated):
    calls, replies = isolated
    config = proxy_kdl.KdlPreset(secret_id="test-order", secret="test-key", sign_type="hmacsha1",
                                 format="json", area="成都,济南", f_auth=True, dedup=True, carrier="1")
    pid = proxy_store.create_proxy("新", "http", "", 0, mode="extract", kdl=config)["id"]
    for password in ["pwd", "updated"]:
        replies.append(json.dumps({"code": 0, "msg": "", "data": {
            "proxy_list": ["192.0.2.2:12121:alice:" + password, "192.0.2.3:22"]}}))
        assert proxy_store.fetch_extract_nodes(pid)["ok"]
        query = dict(parse_qsl(urlsplit(calls[-1].url).query))
        signature = query.pop("signature")
        assert query["f_auth"] == "1" and query["generateType"] == "1"
        assert query["area"] == config.area and query["dedup"] == query["carrier"] == "1"
        assert int(query["timestamp"]) > 0 and int(query["nonce"]) > 0
        raw = "GET/api/getdps?" + "&".join(f"{k}={v}" for k, v in sorted(query.items()))
        assert signature == base64.b64encode(hmac.digest(b"test-key", raw.encode(), hashlib.sha1)).decode()
        assert "test-key" not in calls[-1].url
    assert len(calls) == 2
    proxy_store.set_account_proxy("user", pid)
    assert proxy_store.proxy_url_for("user") == "http://alice:updated@192.0.2.2:12121"


@pytest.mark.parametrize(("reply", "hint"), [
    ("ERROR(-6): test-token", "白名单"),
    ("ERROR(-102): test-token", "订单无效或已过期"),
    ('{"code":1,"msg":"test-token","data":""}', "今日"),
    (requests.ConnectionError(LINK), "网络"),
    ("invalid result test-token", "有效节点"),
])
def test_failures_do_not_leak_urls_or_create_nodes(isolated, reply, hint):
    calls, replies = isolated
    item = proxy_store.create_proxy("单", "http", "", 0, mode="extract", extract_url=LINK)
    replies.append(reply)
    result = proxy_store.fetch_extract_nodes(item["id"])
    assert not result["ok"] and hint in result["error"]
    assert "test-token" not in str(result) + str(proxy_store.list_proxies())
    assert len(calls) == 1 and not proxy_store.list_nodes(item["id"])


def test_credentials_cannot_be_reused_for_other_order_or_type(isolated):
    pid = proxy_store.create_proxy("单", "http", "", 0, mode="extract", extract_url=LINK)["id"]
    for change in ({"secret_id": "other-order"}, {"sign_type": "hmacsha1"}):
        with pytest.raises(ValueError, match="密钥"):
            proxy_store.update_proxy(pid, kdl=proxy_kdl.KdlPreset(**change))
    proxy_store.update_proxy(pid, extract_url="https://example.invalid")
    assert not proxy_store.get_proxy(pid)["extract_auth"]


def test_admin_preset_create_edit_and_refresh(isolated, monkeypatch):
    import server
    calls, replies = isolated
    monkeypatch.setattr(server, "_admin_auth", lambda key: None)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            base = "/api/admin/proxies"
            options = {"secret_id": "test-order", "secret": "test-token", "f_auth": True}
            res = await c.post(base, json={"name": "快代理", "mode": "extract", "kdl": options})
            assert res.status_code == 200
            path = base + "/" + res.json()["created"]["id"]
            public = res.json()["created"]["kdl"]
            assert "secret" not in public and public["f_auth"]
            edit = await c.patch(path, json={"kdl": {**public, "num": 2}})
            assert edit.json()["updated"]["kdl"]["num"] == 2
            assert (await c.get(base)).json()["kdl_supported"] is True
            empty = (await c.get(path + "/nodes")).json()
            assert empty["free"] == 0 and empty["can_extract"] and empty["batch_size"] == 2
            for response in (res, edit, await c.get(base), await c.patch(path, json={})):
                assert "test-token" not in response.text and "test-order" not in response.text
                assert "extract_auth" not in response.text
            assert not calls
            replies.append("192.0.2.10:23456:alice:node-pass")
            assert (await c.post(path + "/refresh-nodes")).json()["added"] == 1
            snapshot = await c.get(path + "/nodes")
            assert "node-pass" not in snapshot.text
            assert snapshot.json()["free"] == 1
            assert len(calls) == 1

    asyncio.run(check())


def test_previous_error_and_node_availability(isolated):
    calls, replies = isolated
    pid = proxy_store.create_proxy("单", "http", "", 0, mode="extract", extract_url=LINK)["id"]
    proxy_store._record_extract_result(pid, 0, "快代理提取失败（-102），请检查订单、鉴权方式及令牌有效期")
    assert "订单无效" in proxy_store.node_pool_info(pid)["last_error"]
    assert not calls
    replies.extend(["192.0.2.1:11111"] * 2)
    proxy_store.set_account_proxy("acc", pid)
    assert proxy_store.proxy_url_for("acc") == "http://192.0.2.1:11111"
    snapshot = proxy_store.node_pool_info(pid)
    assert (snapshot["free"], snapshot["assigned"], snapshot["last_error"]) == (0, 1, "")
    with sqlite3.connect(proxy_store.DB_PATH) as db:
        db.execute("UPDATE proxy_nodes SET expires_at=1")
    assert proxy_store.node_pool_info(pid)["expired"] == 1
    assert proxy_store.proxy_url_for("acc") == "http://192.0.2.1:11111"
    assert len(calls) == 2
    assert proxy_store.node_pool_info(pid)["assigned"] == 1
