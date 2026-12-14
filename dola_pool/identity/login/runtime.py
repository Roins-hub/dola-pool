"""登录窗口的生命周期。持久化资料与一次性授权窗口使用不同的存储策略。"""
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from .platforms import Platform


@contextmanager
def account_profile(name: str, *, allow_existing=False):
    """新账号先写隐藏目录，关闭浏览器并成功退出后才发布。重登保留原资料。"""
    root = Path("accounts")
    root.mkdir(exist_ok=True)
    target = root / name
    if target.exists():
        if not allow_existing:
            raise FileExistsError("账号资料目录已存在，请使用新的账号名")
        yield target
        return
    with tempfile.TemporaryDirectory(prefix=f".login-{name}-", dir=root) as staging:
        yield Path(staging)
        Path(staging).rename(target)


@asynccontextmanager
async def login_window(platform: Platform, proxy, *, profile: Path | None = None, headless: bool = False):
    from patchright.async_api import async_playwright
    from dola_pool.automation.browser import LAUNCH_ARGS

    settings = {"locale": platform.locale}
    if platform.timezone:
        settings["timezone_id"] = platform.timezone
    if platform.user_agent:
        settings["user_agent"] = platform.user_agent
    async with async_playwright() as pw:
        if profile is None:
            settings["viewport"] = {"width": 1280, "height": 800}
            browser = await pw.chromium.launch(headless=headless, proxy=proxy, args=LAUNCH_ARGS)
            try:
                yield await browser.new_context(**settings)
            finally:
                await browser.close()
        else:
            context = await pw.chromium.launch_persistent_context(
                str(profile), headless=headless, proxy=proxy, args=LAUNCH_ARGS, **settings)
            try:
                yield context
            finally:
                await context.close()
