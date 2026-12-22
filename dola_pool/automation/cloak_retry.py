"""用隔离的临时 CloakBrowser profile 做显式诊断，或承载工作模式复用。

2026-11-07 工作模式观察到 CloakBrowser 可以避开一类 Patchright 提交拒绝。
普通生成绝不能在收到明确拒绝后自动重放：这里只提供隔离 profile 的打开能力，
普通路径由管理员显式指定 browser_runtime=cloak 时才会在首次提交前使用。
账号自己的 Patchright profile 不动，临时 profile 用完即删。
"""
import shutil
import tempfile
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path

import config


def runtime_unavailable_reason(account: str, duration) -> str:
    """显式 CloakBrowser 诊断能否启动；不受已停用的自动重试开关影响。"""
    if duration == 30:
        return "30 秒走扩展注入，CloakBrowser 里没测过"
    if find_spec("cloakbrowser") is None:
        return "未安装 CloakBrowser"
    from dola_pool.network.account_transport import browser_proxy
    try:
        browser_proxy(account)
    except Exception as exc:
        return str(exc)[:80]
    return ""


def unavailable_reason(account: str, duration) -> str:
    """旧自动重试的兼容门控；普通生成已不再调用它进行任何重放。"""
    if not config.CLOAK_RETRY:
        return "DOLA_CLOAK_RETRY=0"
    return runtime_unavailable_reason(account, duration)


@asynccontextmanager
async def cloak_context(account: str, use_extension: bool):
    """带着账号登录态的临时 CloakBrowser；退出时关浏览器、删 profile。"""
    from patchright.async_api import async_playwright
    from dola_pool.automation.video_worker_agent import _copied_session, _launch_cloak

    extensions = None
    if use_extension and config.EXTENSION_ENABLED and Path(config.EXTENSION_DIR).exists():
        extensions = [str(Path(config.EXTENSION_DIR).resolve())]
    profile = tempfile.mkdtemp(prefix="dola-retry-")
    context = None
    try:
        async with async_playwright() as p:
            cookies = await _copied_session(p, account)
        context = await _launch_cloak(account, profile, extensions)
        await context.add_cookies(cookies)
        yield context
    finally:
        try:
            if context is not None:
                await context.close()
        finally:
            shutil.rmtree(profile, ignore_errors=True)
