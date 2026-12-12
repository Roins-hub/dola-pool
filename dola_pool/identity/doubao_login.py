"""在服务主机的独立浏览器窗口中完成豆包官网登录。"""
import asyncio
import re
from pathlib import Path

from dola_pool.automation.browser import proxy_kwargs_for

from .login.interaction import LoginCancelled, LoginTimeout
from .login.platforms import DOUBAO
from .login.runtime import login_window

DOUBAO_CHAT = DOUBAO.chat_url
LOGIN_SECONDS = 300
OPEN_DIALOG_SECONDS = 90
FIRST_RESPONSE_SECONDS = 15
_INTERRUPTED = ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET",
                "ERR_NETWORK_CHANGED")


class DoubaoLoginError(RuntimeError):
    """仅向面板返回固定提示，避免暴露浏览器请求内容。"""


class WindowClosed(DoubaoLoginError, LoginCancelled):
    pass


async def _open_login(page, stage, *, via_proxy: bool):
    """等待主文档响应，页面脚本和登录入口在下一阶段异步加载。"""
    route = "当前代理" if via_proxy else "当前网络"
    suggestion = "请检查该节点能否访问豆包，或选择其他可用代理" if via_proxy else "请检查本机网络"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FIRST_RESPONSE_SECONDS
    for attempt in range(2):
        try:
            remaining = max(1, int((deadline - loop.time()) * 1000))
            response = await page.goto(DOUBAO_CHAT, wait_until="commit", timeout=remaining)
            break
        except Exception as exc:
            # 只处理主文档首响前的错误，登录开始后不刷新页面、不改变出口。
            detail = str(exc)
            interrupted = next((code for code in _INTERRUPTED if code in detail), None)
            if interrupted:
                if not attempt and deadline - loop.time() >= 3:
                    stage(f"{route}访问豆包时连接中断，正在用原线路重试一次")
                    continue
                raise DoubaoLoginError(
                    f"{route}访问豆包时连接中断，未收到网页内容（{interrupted}）。{suggestion}"
                ) from None
            if (isinstance(exc, TimeoutError) or getattr(exc, "name", None) == "TimeoutError"
                    or "ERR_TIMED_OUT" in detail or "ERR_CONNECTION_TIMED_OUT" in detail):
                raise DoubaoLoginError(
                    f"{route}等待豆包首页响应超时（上限 {FIRST_RESPONSE_SECONDS} 秒）。{suggestion}"
                ) from None
            if "ERR_NAME_NOT_RESOLVED" in detail:
                raise DoubaoLoginError(f"无法加载豆包登录页，{route}解析豆包域名失败") from None
            if "ERR_CERT_" in detail or "ERR_SSL_" in detail:
                raise DoubaoLoginError(f"{route}与豆包建立 HTTPS 安全连接失败。{suggestion}") from None
            raise
    if response and response.status >= 400:
        if response.status == 407:
            raise DoubaoLoginError("代理认证失败，请检查代理凭据或出口 IP 白名单")
        raise DoubaoLoginError(f"豆包登录页返回 HTTP {response.status}。{suggestion}")


async def _try_login_dialog(page, *, click_login: bool):
    """只操作官网的下载提示、登录入口和扫码切换，不点击协议或授权按钮。"""
    from patchright.async_api import TimeoutError as BrowserTimeout

    dialogs = page.locator('[role="dialog"]:visible')
    promo = dialogs.filter(has_text=re.compile("立即下载|下载电脑版")).first
    login = page.locator('[data-testid="login_content"]:visible').or_(
        dialogs.filter(has_text=re.compile("手机号登录|扫码登录|飞书一键登录"))
    ).first
    try:
        if await promo.is_visible():
            close = promo.get_by_role("button", name=re.compile("^(关闭|close)$", re.I)).first
            if await close.is_visible():
                await close.click(timeout=1500)
        if not await login.is_visible():
            if not click_login:
                return False
            button = page.locator('[data-testid="to_login_button"]:visible').first
            if not await button.is_visible():
                button = page.get_by_role("button", name=re.compile(r"^登录(?:\s*[/／]\s*注册)?$")).first
            if not await button.is_visible():
                return False
            await button.click(timeout=1500)
            # 按钮可能先于页面事件绑定出现。点击后要确认弹窗确实可见。
            await login.wait_for(state="visible", timeout=3000)
    except BrowserTimeout:
        return False

    # 窄窗口默认只显示手机号登录，扫码入口在弹窗右上角。
    switch = login.locator('[data-testid="qrcode_switcher"]:visible').first
    qr = login.locator('[data-testid="qrcode_image"]:visible').first
    if await switch.is_visible() and not await qr.is_visible():
        try:
            # 入口是右上角的三角折页，矩形中心落在下层表单上。
            box = await switch.bounding_box(timeout=1000)
            if box:
                await switch.click(position={"x": box["width"] * 0.8, "y": box["height"] * 0.2},
                                   timeout=1500)
                await qr.wait_for(state="visible", timeout=2000)
        except BrowserTimeout:
            pass  # 登录选择框已显示，保留用户手动切换的机会。
    return await login.is_visible() and not await promo.is_visible()


async def _wait_for_login(context, page=None, stage=None):
    clock = asyncio.get_running_loop().time
    started = clock()
    opened = page is None
    last_message = ""
    while context.pages:
        # 只使用本次新建的隔离上下文中属于豆包的登录态。
        cookies = await context.cookies(DOUBAO_CHAT)
        if DOUBAO.signed_in(cookies):
            return cookies
        if not opened:
            elapsed = clock() - started
            if elapsed < 12:
                message = "正在等待豆包页面加载并打开登录选择框"
            elif elapsed < OPEN_DIALOG_SECONDS:
                message = "登录框尚未出现，正在重试。也可以手动点击豆包页面的「登录」"
            else:
                message = "请手动点击豆包页面的「登录」。如页面仍未加载完整，请检查代理或刷新窗口"
            if stage and message != last_message:
                stage(message)
                last_message = message
            opened = await _try_login_dialog(page, click_login=elapsed < OPEN_DIALOG_SECONDS)
            if opened and stage:
                stage("豆包登录框已打开，请在官网窗口扫码确认。若只显示手机号登录，请切换到扫码登录")
        await asyncio.sleep(0.4 if not opened and clock() - started < 12 else 1)
    raise WindowClosed("豆包登录窗口已关闭，未添加账号")


async def doubao_login_flow(name: str, stage) -> list[dict]:
    if (Path("accounts") / name).exists():
        raise DoubaoLoginError("账号资料目录已存在，请使用新的账号名")
    failure = "无法获取豆包登录代理，请检查账号代理配置和可用节点"
    try:
        proxy = await asyncio.to_thread(proxy_kwargs_for, name)
        failure = "无法启动豆包登录窗口，请检查服务主机的桌面环境和 Chromium 安装"
        async with login_window(DOUBAO, proxy) as context:
            page = await context.new_page()
            failure = "无法加载豆包登录页，请检查服务主机的网络和代理"
            await _open_login(page, stage, via_proxy=bool(proxy))
            failure = "豆包登录窗口通信中断，请重新打开扫码窗口"
            try:
                return await asyncio.wait_for(_wait_for_login(context, page, stage), timeout=LOGIN_SECONDS)
            except TimeoutError:
                raise LoginTimeout("豆包扫码等待超时，请重新添加") from None
    except (DoubaoLoginError, LoginTimeout):
        raise
    except Exception as exc:
        # 浏览器异常可能包含完整 URL 或代理凭据，只识别错误类型，不转发原文。
        detail = str(exc)
        if "Target page, context or browser has been closed" in detail:
            raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
        if any(code in detail for code in ("ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
                                            "ERR_SOCKS_CONNECTION_FAILED", "ERR_NO_SUPPORTED_PROXIES")):
            failure = "代理连接失败，请在代理管理中探测所选代理，未指定代理时请检查 DOLA_PROXY"
        elif "ERR_INVALID_AUTH_CREDENTIALS" in detail:
            failure = "代理认证失败，请检查代理凭据或出口 IP 白名单"
        raise DoubaoLoginError(failure) from None
