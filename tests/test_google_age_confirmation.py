"""Dola Google 回跳和面板确认。所有登录、页面和会话均为本地测试数据。"""
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from dola_pool.identity import add_account as login
from dola_pool.identity.login.interaction import LoginControl, LoginTimeout


def test_age_answer_is_explicit_single_use_and_expires():
    async def run():
        job = {}
        control = LoginControl(job.update)
        task = asyncio.create_task(control.ask("age", "确认年龄", 30))
        await asyncio.sleep(0)
        key = job["challenge"]["id"]
        for stale, code, answer in [(True, "", True), (False, "", False),
                                    (False, "123456", True), (False, "continue", False)]:
            with pytest.raises(ValueError):
                control.submit("wrong" if stale else key, code, age_confirmed=answer)
        control.submit(key, age_confirmed=True)
        with pytest.raises(ValueError):
            control.submit(key, age_confirmed=True)
        assert await task == "age"
        assert job["challenge"] is None
        with pytest.raises(LoginTimeout, match="年龄"):
            await control.ask("age", "确认年龄", 0)
        with pytest.raises(ValueError):
            control.submit(key, age_confirmed=True)
        otp = asyncio.create_task(control.ask("continue", "继续", 10))
        await asyncio.sleep(0)
        with pytest.raises(ValueError):
            control.submit(control.challenge_id, age_confirmed=True)
        control.submit(control.challenge_id)
        assert await otp == "continue"
    asyncio.run(run())


@pytest.mark.parametrize("action", ["submit", "cancel", "changed"])
def test_google_age_job_and_endpoint(monkeypatch, tmp_path, action):
    import server
    monkeypatch.chdir(tmp_path)
    for name in ["JOBS", "LOGIN_CONTROLS", "LOGIN_TASKS"]:
        monkeypatch.setattr(server, name, {})
    monkeypatch.setattr(server, "ADD_ACCOUNT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(server, "ADD_SEM_HOLDER", {"what": ""})
    monkeypatch.setattr(server, "pool", Mock(accounts=[], find_accounts_by_email=lambda _: []))
    monkeypatch.setattr(server, "validate_proxy_ids", lambda ids: None)
    monkeypatch.setattr(server.cred_store, "store", Mock())
    monkeypatch.setattr(server.cred_store, "delete", Mock())
    def auth(key):
        if key != "test":
            raise HTTPException(401)
    monkeypatch.setattr(server, "_admin_auth", auth)
    button = SimpleNamespace(click=AsyncMock())
    tab = SimpleNamespace(evaluate=AsyncMock(return_value=action != "changed"))
    async def google(name, *args, control):
        with login.account_profile(name):
            await login._confirm_age(tab, button, control)
    monkeypatch.setattr(server, "add_account_flow", google)

    async def run():
        await server.admin_account_add(server.AccountAdd(
            name="age_test", email="age@example.invalid", password="synthetic"), "test")
        await asyncio.sleep(0)
        job = server.JOBS["age_test"]
        task = server.LOGIN_TASKS["age_test"]
        assert job["method"] == "google" and job["cancellable"]
        key = job["challenge"]["id"]
        assert job["challenge"]["kind"] == "age" and "synthetic" not in str(job)
        button.click.assert_not_called()
        if action == "cancel":
            await server.admin_login_cancel("age_test", "test")
            assert not server.JOBS and not list((tmp_path / "accounts").iterdir())
            server.cred_store.delete.assert_called_once_with("age_test")
        else:
            with pytest.raises(ValidationError):
                server.LoginAnswer(challenge_id=key, age_confirmed="true")
            answer = server.LoginAnswer(challenge_id=key, age_confirmed=True)
            with pytest.raises(HTTPException) as error:
                await server.admin_login_answer("age_test", answer)
            assert error.value.status_code == 401
            with pytest.raises(HTTPException) as error:
                await server.admin_login_answer("age_test", server.LoginAnswer(challenge_id=key), "test")
            assert error.value.status_code == 409
            await server.admin_login_answer("age_test", answer, "test")
            await task
        assert not server.LOGIN_CONTROLS and not server.LOGIN_TASKS
        assert not server.ADD_ACCOUNT_SEM.locked()
        if action == "submit":
            button.click.assert_awaited_once()
            assert job["status"] == "success"
        else:
            button.click.assert_not_called()
            server.pool.ensure_account.assert_not_called()
            if action == "changed":
                assert job["status"] == "failed" and "页面已变化" in job["error"]
    asyncio.run(run())


def test_unattended_login_never_confirms():
    button = AsyncMock()
    with pytest.raises(RuntimeError, match="本人确认"):
        asyncio.run(login._confirm_age(None, button, None))
    button.click.assert_not_called()


def test_offline_dola_age_dialog_in_browser():
    """可在指定测试浏览器下运行。拦截全部外部请求，绝不连接真实账号。"""
    executable = os.getenv("DOLA_TEST_CHROMIUM")
    if not executable:
        pytest.skip("set DOLA_TEST_CHROMIUM to run offline Chromium interaction")
    # 其他测试会把浏览器替身写进 sys.modules，隔离进程确保使用真实内核。
    subprocess.run([sys.executable, "-B", "-m", "tests.test_google_age_confirmation"],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=45)


def _browser_scenario(executable):
    from patchright.async_api import async_playwright

    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=executable, headless=True,
                                               args=["--disable-background-networking"])
            ctx = await browser.new_context()
            await ctx.route("**/*", lambda route: route.fulfill(
                status=200, content_type="text/html", body="<html><body></body></html>"))
            page = await ctx.new_page()
            await page.goto("https://www.dola.com/chat")
            def dialog(text, choices):
                return f'<button>OK</button><div role="dialog"><p>{text}</p>{choices}</div>'
            jp = "年齢を確認してください 続行するには、あなたが18歳以上であることを確認してください。"
            for markup in ['<button>いいえ、違います</button>', '<button disabled>OK</button>',
                           '<button style="display:none">OK</button>', '<button>OK</button><button>Yes</button>']:
                await page.set_content(dialog(jp, markup))
                assert await page.evaluate(login._AGE_BUTTON) == "missing"
            for title, label in [(jp, "OK"), ("确认您的年龄 请确认您已年满 18 周岁", "确认"),
                                 ("Confirm your age. Are you 18 or older?", "Yes")]:
                await page.set_content(dialog(title, f"<button>{label}</button>"))
                h = await page.evaluate_handle(login._AGE_BUTTON)
                assert h.as_element() and await h.inner_text() == label
                await h.dispose()
            choices = """<button>いいえ、違います</button><button id="yes"
                onclick="document.cookie='sessionid=synthetic;path=/';this.parentElement.remove()">OK</button>"""
            await page.set_content(dialog(jp, choices))
            job = {}
            control = LoginControl(job.update)
            task = asyncio.create_task(login._wait_dola_session(ctx, control))
            for _ in range(50):
                if job.get("challenge"):
                    break
                await asyncio.sleep(.05)
            assert not await ctx.cookies()
            control.submit(job["challenge"]["id"], age_confirmed=True)
            await asyncio.wait_for(task, 6)
            assert login.DOLA.signed_in(await ctx.cookies())
            assert not await page.locator("#yes").count()
            assert job["phase"] == "saving"
            await page.goto("https://example.invalid/")
            await page.set_content(dialog(jp, choices))
            assert await page.evaluate(login._AGE_BUTTON) is None
            await browser.close()
    asyncio.run(run())


if __name__ == "__main__":
    _browser_scenario(os.environ["DOLA_TEST_CHROMIUM"])
