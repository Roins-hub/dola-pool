"""在服务主机的独立浏览器上下文中完成豆包官网扫码登录，并将二维码同步到管理面板。"""
import asyncio
import base64
import hashlib
import inspect
import os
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
QR_POLL_SECONDS = 2.0
SETTLE_MIN_SECONDS = 1.5
SETTLE_MAX_SECONDS = 4.5
_SETTLE_COOKIES = ("sessionid", "sessionid_ss", "s_v_web_id", "ttwid")
MAX_QR_BYTES = 512 * 1024
_INTERRUPTED = ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET",
                "ERR_NETWORK_CHANGED")
_EXPIRED_RE = re.compile("二维码已过期|二维码已失效|点击刷新|重新获取")
_REFRESH_BTN_RE = re.compile("刷新|重新获取|重试")
_SCANNED_RE = re.compile("扫码成功|请在手机上确认|已扫描")
_GET_QRCODE_PATH = "/passport/web/get_qrcode"
_CHECK_QRCODE_PATH = "/passport/web/check_qrconnect"


def _normalize_qr_data_url(raw: str) -> str | None:
    """校验官方 get_qrcode 返回的 Base64 PNG，统一输出 data:image/png;base64,...。"""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("data:image/"):
        if "," not in text:
            return None
        text = text.split(",", 1)[1].strip()
    try:
        decoded = base64.b64decode(text, validate=True)
    except Exception:
        return None
    if not decoded.startswith(b"\x89PNG\r\n\x1a\n") or len(decoded) > MAX_QR_BYTES:
        return None
    return "data:image/png;base64," + base64.b64encode(decoded).decode("ascii")


def use_headless() -> bool:
    """默认无头运行，使无桌面 Linux 服务器也能直接向网页管理面板推送二维码。"""
    raw = os.getenv("DOLA_DOUBAO_QR_HEADLESS", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _is_closed_error(exc: Exception) -> bool:
    return "Target page, context or browser has been closed" in str(exc)


async def _safe_visible(locator) -> bool:
    try:
        return bool(await locator.is_visible())
    except Exception as exc:
        if _is_closed_error(exc):
            raise
        return False


async def _find_login_dialog(page):
    """避免 Patchright 中 .or_(filter(...)) 在页面加载期触发 expected boolean 异常。"""
    primary = page.locator('[data-testid="login_content"]:visible').first
    if await _safe_visible(primary):
        return primary
    fallback = page.locator('[role="dialog"]:visible').filter(
        has_text=re.compile("手机号登录|扫码登录|飞书一键登录")
    ).first
    if await _safe_visible(fallback):
        return fallback
    return None


def _login_dialog(page):
    return page.locator('[data-testid="login_content"]:visible').first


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
    try:
        if await _safe_visible(promo):
            close = promo.get_by_role("button", name=re.compile("^(关闭|close)$", re.I)).first
            if await _safe_visible(close):
                await close.click(timeout=1500)
        login = await _find_login_dialog(page)
        if login is None:
            if not click_login:
                return False
            button = page.locator('[data-testid="to_login_button"]:visible').first
            if not await _safe_visible(button):
                button = page.get_by_role("button", name=re.compile(r"^登录(?:\s*[/／]\s*注册)?$")).first
            if not await _safe_visible(button):
                return False
            await button.click(timeout=3000)
            # 按钮可能先于页面事件绑定出现。点击后要确认弹窗确实可见（慢代理需留足渲染时间）。
            await page.locator('[data-testid="login_content"]:visible').first.wait_for(
                state="visible", timeout=8000
            )
            login = await _find_login_dialog(page)
            if login is None:
                return False
    except BrowserTimeout:
        return False
    except Exception as exc:
        if _is_closed_error(exc):
            raise
        return False

    # 窄窗口默认只显示手机号登录，扫码入口在弹窗右上角。
    switch = login.locator('[data-testid="qrcode_switcher"]:visible').first
    qr = login.locator('[data-testid="qrcode_image"]:visible').first
    if await _safe_visible(switch) and not await _safe_visible(qr):
        try:
            # 入口是右上角的三角折页，矩形中心落在下层表单上。
            box = await switch.bounding_box(timeout=1500)
            if box:
                await switch.click(position={"x": box["width"] * 0.8, "y": box["height"] * 0.2},
                                   timeout=2500)
                await qr.wait_for(state="visible", timeout=4000)
        except BrowserTimeout:
            pass  # 登录选择框已显示，保留用户手动切换的机会。
        except Exception as exc:
            if _is_closed_error(exc):
                raise
    return await _safe_visible(login) and not await _safe_visible(promo)


async def _capture_qr_image(page) -> bytes | None:
    """回退抓取：仅读取 [data-testid="qrcode_image"] 内原始图片 src 或精确截图，绝不误截侧边栏。"""
    login = await _find_login_dialog(page)
    if login is None:
        return None
    target = login.locator('[data-testid="qrcode_image"]:visible').first
    try:
        if not await _safe_visible(target):
            return None
        # 优先直接读取内部 <img src="data:image/png;base64,...">，避免动画/遮罩导致截图模糊。
        img = target.locator('img[src^="data:image/"]:visible').first
        if await _safe_visible(img):
            src = await img.get_attribute("src", timeout=1000)
            normalized = _normalize_qr_data_url(src or "")
            if normalized:
                return base64.b64decode(normalized.split(",", 1)[1])
        box = await target.bounding_box(timeout=1000)
        if not box or box["width"] < 80 or box["height"] < 80:
            return None
        raw = await target.screenshot(type="png", timeout=3000)
        if raw and len(raw) <= MAX_QR_BYTES:
            return raw
    except Exception:
        return None
    return None


async def _refresh_qr(page, *, force: bool = False) -> str:
    """刷新过期二维码或响应手动刷新请求。返回 '' / 'clicked' / 'reloaded'。"""
    login = await _find_login_dialog(page)
    if login is not None:
        expired = login.get_by_text(_EXPIRED_RE).first
        if not force and not await _safe_visible(expired):
            return ""
        triggers = (
            login.locator('[data-testid*="refresh"]:visible, [data-testid*="reload"]:visible').first,
            login.get_by_role("button", name=_REFRESH_BTN_RE).first,
            expired,
        )
        for trigger in triggers:
            try:
                if await _safe_visible(trigger):
                    await trigger.click(timeout=1500)
                    return "clicked"
            except Exception:
                continue
    elif not force:
        return ""
    if force:
        try:
            await page.reload(wait_until="commit", timeout=FIRST_RESPONSE_SECONDS * 1000)
            return "reloaded"
        except Exception:
            return ""
    return ""


async def _is_qr_scanned(page) -> bool:
    login = await _find_login_dialog(page)
    if login is None:
        return False
    return await _safe_visible(login.get_by_text(_SCANNED_RE).first)


def _is_doubao_cookie(cookie: dict) -> bool:
    host = str(cookie.get("domain") or "").lower().lstrip(".")
    return host == "doubao.com" or host.endswith(".doubao.com")


async def _read_doubao_cookies(context) -> list[dict]:
    """优先读取上下文全部 Cookie 并过滤豆包域，回退到首页 URL 范围。"""
    try:
        all_cookies = await context.cookies()
    except TypeError:
        all_cookies = await context.cookies(DOUBAO_CHAT)
    filtered = [c for c in all_cookies if isinstance(c, dict) and _is_doubao_cookie(c)]
    return filtered or [c for c in all_cookies if isinstance(c, dict)]


async def _collect_settled_cookies(context, page, initial_cookies: list[dict], notify=None) -> list[dict]:
    """检测到 sessionid 后等待登录跳转与关键 Cookie（s_v_web_id/ttwid/sessionid_ss）落齐。"""
    if page is None or not hasattr(page, "wait_for_load_state"):
        return initial_cookies
    if notify:
        notify("已确认登录，正在同步完整登录态")
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=3000)
    except Exception:
        pass
    clock = asyncio.get_running_loop().time
    started = clock()
    best = initial_cookies
    while True:
        try:
            current = await _read_doubao_cookies(context)
            if DOUBAO.signed_in(current):
                best = current
        except Exception:
            break
        elapsed = clock() - started
        names = {str(c.get("name") or "") for c in best if c.get("value")}
        if elapsed >= SETTLE_MAX_SECONDS:
            break
        if elapsed >= SETTLE_MIN_SECONDS and all(k in names for k in _SETTLE_COOKIES):
            break
        await asyncio.sleep(0.5)
    return best


def _attach_qr_network_hooks(page, qr_state: dict):
    """直接监听官方 /passport/web/get_qrcode 与 check_qrconnect 响应，获取无损原图二维码与精准扫码状态。"""
    if page is None or not hasattr(page, "on"):
        return
    pending: set[asyncio.Task] = set()

    async def handle_response(response):
        url = getattr(response, "url", "") or ""
        if _GET_QRCODE_PATH not in url and _CHECK_QRCODE_PATH not in url:
            return
        if getattr(response, "status", 0) != 200:
            return
        try:
            payload = await response.json()
        except Exception:
            return
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return
        if _GET_QRCODE_PATH in url:
            qr_url = _normalize_qr_data_url(str(data.get("qrcode") or ""))
            if qr_url:
                qr_state["data_url"] = qr_url
                qr_state["status"] = "waiting"
        elif _CHECK_QRCODE_PATH in url:
            status = str(data.get("status") or "")
            if status:
                qr_state["status"] = status

    def on_response(response):
        url = getattr(response, "url", "") or ""
        if _GET_QRCODE_PATH in url or _CHECK_QRCODE_PATH in url:
            task = asyncio.create_task(handle_response(response))
            pending.add(task)
            task.add_done_callback(pending.discard)

    page.on("response", on_response)


async def _wait_for_login(context, page=None, stage=None, *, on_qr=None, refresh_requested=None, qr_state=None):
    clock = asyncio.get_running_loop().time
    started = clock()
    opened = page is None
    last_message = ""
    last_qr_digest = b""
    last_qr_check = 0.0
    can_inspect = page is not None and hasattr(page, "locator")
    qr_state = qr_state if qr_state is not None else {}

    def notify(message: str):
        nonlocal last_message
        if stage and message != last_message:
            stage(message)
            last_message = message

    def push_qr_url(data_url: str):
        nonlocal last_qr_digest
        if not on_qr or not data_url:
            return
        digest = hashlib.sha256(data_url.encode("ascii", errors="ignore")).digest()
        if digest != last_qr_digest:
            last_qr_digest = digest
            on_qr(data_url)
            notify("请用豆包或飞书 App 扫描下方二维码并确认登录")

    while context.pages:
        # 只使用本次新建的隔离上下文中属于豆包的登录态。
        cookies = await context.cookies(DOUBAO_CHAT)
        if DOUBAO.signed_in(cookies):
            return await _collect_settled_cookies(context, page, cookies, notify=notify)
        # 优先推送官方 get_qrcode 接口返回的无损原图二维码，无需等待 DOM 截图。
        if on_qr and qr_state.get("data_url"):
            push_qr_url(qr_state["data_url"])
        net_status = qr_state.get("status")
        if net_status == "2":
            notify("已扫码，请在豆包或飞书 App 上确认登录")
        elif net_status == "4":
            notify("已在手机端取消授权，请点击刷新二维码重试")
        elif net_status == "5" and can_inspect:
            qr_state["status"] = ""
            qr_state["data_url"] = ""
            last_qr_digest = b""
            last_qr_check = 0.0
            notify("二维码已过期，正在自动刷新")
            await _refresh_qr(page, force=True)
        if refresh_requested and can_inspect and refresh_requested():
            qr_state["data_url"] = ""
            qr_state["status"] = ""
            last_qr_digest = b""
            last_qr_check = 0.0
            notify("正在刷新豆包登录二维码")
            outcome = await _refresh_qr(page, force=True)
            if outcome == "reloaded":
                opened = False
                started = clock()
        if not opened:
            elapsed = clock() - started
            if elapsed < 12:
                notify("正在等待豆包页面加载并打开登录选择框")
            elif elapsed < OPEN_DIALOG_SECONDS:
                notify("登录框尚未出现，正在重试。也可以稍候或点击取消重试")
            else:
                notify("登录框加载较慢，请检查代理线路或点击取消后重试")
            opened = await _try_login_dialog(page, click_login=elapsed < OPEN_DIALOG_SECONDS)
            if opened and not on_qr:
                notify("豆包登录框已打开，请在官网窗口扫码确认。若只显示手机号登录，请切换到扫码登录")
        if opened and can_inspect:
            if await _refresh_qr(page, force=False):
                qr_state["data_url"] = ""
                qr_state["status"] = ""
                last_qr_digest = b""
                last_qr_check = 0.0
                notify("二维码已过期，正在自动刷新")
            elif on_qr and not qr_state.get("data_url"):
                now = clock()
                if not last_qr_digest or now - last_qr_check >= QR_POLL_SECONDS:
                    last_qr_check = now
                    png = await _capture_qr_image(page)
                    if png:
                        push_qr_url("data:image/png;base64," + base64.b64encode(png).decode("ascii"))
                    elif not last_qr_digest:
                        notify("正在加载豆包登录二维码")
            if net_status != "2" and await _is_qr_scanned(page):
                notify("已扫码，请在豆包或飞书 App 上确认登录")
        await asyncio.sleep(0.4 if (not opened or (on_qr and not last_qr_digest)) and clock() - started < 12 else 1)
    raise WindowClosed("豆包登录窗口已关闭，未添加账号")


async def doubao_login_flow(name: str, stage, *, on_qr=None, refresh_requested=None) -> list[dict]:
    if (Path("accounts") / name).exists():
        raise DoubaoLoginError("账号资料目录已存在，请使用新的账号名")
    failure = "无法获取豆包登录代理，请检查账号代理配置和可用节点"
    try:
        proxy = await asyncio.to_thread(proxy_kwargs_for, name)
        failure = "无法启动豆包扫码浏览器，请检查服务主机的 Chromium 安装及运行库"
        window_kwargs = {}
        try:
            if "headless" in inspect.signature(login_window).parameters:
                window_kwargs["headless"] = use_headless()
        except (TypeError, ValueError):
            pass
        async with login_window(DOUBAO, proxy, **window_kwargs) as context:
            page = await context.new_page()
            qr_state: dict = {}
            _attach_qr_network_hooks(page, qr_state)
            if hasattr(page, "route"):
                async def _abort_media(route):
                    if route.request.resource_type == "media":
                        await route.abort()
                    else:
                        await route.continue_()
                await page.route("**/*", _abort_media)
            failure = "无法加载豆包登录页，请检查服务主机的网络和代理"
            await _open_login(page, stage, via_proxy=bool(proxy))
            failure = "豆包登录窗口通信中断，请重新打开扫码窗口"
            try:
                return await asyncio.wait_for(
                    _wait_for_login(context, page, stage, on_qr=on_qr,
                                    refresh_requested=refresh_requested, qr_state=qr_state),
                    timeout=LOGIN_SECONDS,
                )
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
