"""在无浏览器和网络的环境下检查平台注册、任务状态和清理边界。"""
import asyncio
import json
from unittest.mock import Mock

import pytest

from dola_pool.identity.login.interaction import LoginTimeout
from dola_pool.identity.login.models import LoginRequest, LoginResult
from dola_pool.identity.login.platforms import Platform
from dola_pool.identity.login.registry import LoginRegistry, Provider
from dola_pool.identity.login.runtime import account_profile
from dola_pool.identity.login.service import LoginService


def make_service(handler):
    registry = LoginRegistry()
    platform = Platform("example", "测试平台", "https://example.invalid/", "zh-CN")
    provider = Provider("consent", "允许访问", "qr", "test", lambda req: None, handler, cancellable=True)
    registry.register(platform, provider)
    return LoginService(registry, Mock(), pool=Mock(), jobs={}, tasks={}, controls={},
                        semaphore=asyncio.Semaphore(1), holder={"what": ""})


def request(name="test"):
    return LoginRequest(name=name, site="example", login_method="consent", password="private-test")


def test_registered_provider_runs_without_changes_to_service():
    async def authorize(req, control, actions):
        assert await control.ask("continue", "请确认", 5) == "continue"
        return LoginResult("cookie", True)

    async def scenario():
        service = make_service(authorize)
        assert service.registry.catalog()["example"]["methods"]["consent"]["label"] == "允许访问"
        with pytest.raises(ValueError):
            service.prepare(LoginRequest(name="x", site="other", login_method="consent"))
        task = service.start(*service.prepare(request()))
        await asyncio.sleep(0)
        job = service.jobs["test"]
        assert job["phase"] == "waiting_user"
        assert "private-test" not in json.dumps(job) and "private-test" not in repr(request())
        service.answer("test", job["challenge"]["id"], "")
        await task
        assert job["phase"] == "success" and job["verified"]
        service.pool.set_source.assert_called_once_with("test", "cookie")
        assert not service.controls and not service.tasks and not service.holder["what"]

    asyncio.run(scenario())


@pytest.mark.parametrize("before_start", [True, False])
def test_cancel_queued_job_preserves_queue_owner(before_start):
    async def never_run(*args):
        pytest.fail("取消的排队任务不应打开浏览器")

    async def scenario():
        service = make_service(never_run)
        async with service.semaphore:
            service.holder["what"] = "other"
            service.start(*service.prepare(request()))
            if not before_start:
                await asyncio.sleep(0)
            with pytest.raises(ValueError):
                service.start(*service.prepare(request()))
            await service.cancel("test")
            assert "test" not in service.jobs
            assert service.holder["what"] == "other"
            assert not service.controls and not service.tasks

    asyncio.run(scenario())


@pytest.mark.parametrize("error,phase", [(LoginTimeout("超时"), "timeout"),
                                         (RuntimeError("bad private-test"), "failed")])
def test_failed_provider_does_not_publish_account(error, phase):
    async def fail(*args):
        raise error

    async def scenario():
        service = make_service(fail)
        await service.start(*service.prepare(request()))
        assert service.jobs["test"]["phase"] == phase
        assert "private-test" not in json.dumps(service.jobs)
        assert not service.controls and not service.tasks and not service.semaphore.locked()
        service.pool.ensure_account.assert_not_called()

    asyncio.run(scenario())


def test_old_cleanup_does_not_remove_replacement():
    async def scenario():
        service = make_service(Mock())
        old = {"phase": "cancelled"}
        new = {"phase": "pending"}
        replacement = object()
        service.jobs["test"] = new
        service.tasks["test"] = replacement
        service._finish("test", old, asyncio.current_task())
        assert service.jobs["test"] is new
        assert service.tasks["test"] is replacement

    asyncio.run(scenario())


def test_profile_staging_and_relogin(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "accounts" / "acc1"
    with pytest.raises(RuntimeError):
        with account_profile("acc1") as staging:
            assert staging.name.startswith(".") and not target.exists()
            raise RuntimeError("aborted")
    assert not target.exists() and not staging.exists()
    with account_profile("acc1") as staging:
        (staging / "marker").touch()
    with pytest.raises(FileExistsError):
        with account_profile("acc1"):
            pytest.fail("不能覆盖已有账号")
    with account_profile("acc1", allow_existing=True) as profile:
        assert (profile / "marker").exists()


def test_legacy_cookie_selection_and_explicit_method_conflict():
    from dola_pool.identity.login.providers import default_registry

    service = make_service(None)
    service.registry = default_registry()
    assert service.registry.resolve("dola", "cookie") is service.registry.resolve("doubao", "cookie")
    cookies = '[{"domain":".doubao.com","name":"sessionid","value":"dummy"}]'
    req, provider = service.prepare(LoginRequest(name="old", cookies=cookies))
    assert req.site == "doubao" and provider.key == "cookie" and not provider.save_credentials
    with pytest.raises(ValueError):
        service.prepare(LoginRequest(name="old", login_method="google", cookies=cookies))


def test_qr_refresh_control_and_cleanup():
    async def scenario():
        registry = LoginRegistry()
        platform = Platform("doubao", "豆包", "https://www.doubao.com/chat/", "zh-CN")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(req, control, actions):
            control.set_qr("data:image/png;base64,AAAA")
            entered.set()
            await release.wait()
            assert control.consume_refresh() is True
            assert control.consume_refresh() is False
            return LoginResult("cookie", True)

        provider = Provider("qr", "扫码登录", "qr", "qr", lambda req: None, handler, cancellable=True)
        registry.register(platform, provider)
        service = LoginService(registry, Mock(), pool=Mock(), jobs={}, tasks={}, controls={},
                               semaphore=asyncio.Semaphore(1), holder={"what": ""})
        task = service.start(*service.prepare(LoginRequest(name="qr1", site="doubao", login_method="qr")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert service.jobs["qr1"]["qr_image"] == "data:image/png;base64,AAAA"
        service.refresh_qr("qr1")
        release.set()
        await task
        assert service.jobs["qr1"]["qr_image"] is None
        with pytest.raises(ValueError):
            service.refresh_qr("qr1")

    asyncio.run(scenario())


@pytest.mark.parametrize("site", ["dola", "doubao"])
def test_single_header_requires_explicit_site_and_keeps_only_one_account(site):
    from dola_pool.identity.login.providers import cookie_payload, default_registry
    service = make_service(None)
    service.registry = default_registry()
    raw = "Cookie: sessionid=test-only; language=zh"
    req, _ = service.prepare(LoginRequest(name="sample", site=site, cookies=raw))
    assert {item["domain"] for item in cookie_payload(req)} == {f".{site}.com"}
    with pytest.raises(ValueError, match="平台"):
        service.prepare(LoginRequest(name="sample", cookies=raw))
    with pytest.raises(ValueError, match="一个账号"):
        service.prepare(LoginRequest(name="sample", site=site, cookies=raw + "\n" + raw))


@pytest.mark.parametrize("skip", [False, True])
def test_cookie_session_must_belong_to_selected_site(skip):
    from dola_pool.identity.login.providers import default_registry
    service = make_service(None)
    service.registry = default_registry()
    data = [{"domain": ".dola.com", "name": "lang", "value": "zh"},
            {"domain": "example.invalid", "name": "sessionid", "value": "dummy"}]
    for raw in ["language=zh", "sessionid=  ", json.dumps(data)]:
        with pytest.raises(ValueError, match="sessionid"):
            service.prepare(LoginRequest(name="sample", site="dola", cookies=raw, cookie_skip_verify=skip))
    with pytest.raises(json.JSONDecodeError):
        service.prepare(LoginRequest(name="sample", site="dola", cookies='[{"broken":'))
