"""各登录策略只负责自身校验、授权和登录态保存。"""
import inspect
import json

from dola_pool.generation import sites
from dola_pool.identity.cookie_import import parse_cookie_header_text
from dola_pool.identity.cookie_login import normalize_cookies, validate_cookie_site
from .models import LoginRequest, LoginResult
from .platforms import DOLA, DOUBAO
from .registry import LoginRegistry, Provider

_SESSION_COOKIE = "sessionid"


def cookie_payload(req) -> list[dict]:
    """Cookie 输入统一成 Cookie 列表。两种粘贴格式都接受：

    1. 浏览器扩展/DevTools 导出的 Cookie JSON（数组，或含 cookies 数组的对象）；
    2. Cookie 头文本 —— 可带 "Cookie: " 前缀，用 ; 分隔，一行一个账号。
       这种不带域名，按所选平台补 .dola.com / .doubao.com。
    """
    text = (req.cookies or "").strip()
    if not text:
        raise ValueError("请粘贴 Cookie JSON 或 Cookie 头（name=value; ...）")
    if text[0] in "[{":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # 形似 JSON 但被截断/带杂质时，退回按 Cookie 头解析。
            pass
    states = parse_cookie_header_text(text, req.site or DOLA.key)
    if not states:
        raise ValueError("Cookie 内容无法识别：请粘贴 Cookie JSON，或 name=value; ... 形式的 Cookie 头")
    return states[0]["cookies_list"]


def _require_session(cookies) -> None:
    """没有 sessionid 一定不是登录态；提前拦住，避免白等一轮在线验证。"""
    items = normalize_cookies(cookies)
    if any(str(c.get("name")) == _SESSION_COOKIE and str(c.get("value") or "").strip() for c in items):
        return
    raise ValueError(
        "Cookie 里没有 sessionid（登录凭证）。浏览器 Console 里 document.cookie 取不到 httpOnly 的 "
        "sessionid，请在 F12 → 网络(Network) → 点任一 www.doubao.com 请求 → 请求标头里的 cookie 整行复制。")


def normalize_request(body: LoginRequest) -> LoginRequest:
    """兼容未指定站点与登录方式的旧版请求。显式选择始终优先。"""
    req = body.model_copy(update={"email": body.email.strip(), "cookies": body.cookies.strip()})
    if req.login_method is None:
        req.login_method = "cookie" if req.cookies else "google"
    if req.site is None:
        req.site = DOLA.key
        if req.login_method == "cookie" and req.cookies:
            try:
                req.site = sites.site_of_cookies(normalize_cookies(cookie_payload(req)))
            except ValueError:
                req.site = DOLA.key
    return req


def _credentials(req):
    if req.cookies or req.cookie_skip_verify:
        raise ValueError("账号登录不能同时导入 Cookie 或跳过验证")
    if not req.email or not req.password:
        raise ValueError("请填写账号和密码")


def _apple_credentials(req):
    _credentials(req)
    if req.totp:
        raise ValueError("Apple 登录不接受 TOTP 密钥")


def _no_credentials(req):
    if req.email or req.password or req.totp:
        raise ValueError("该登录方式不能附带账号密码或 TOTP 密钥")


def _scan(req):
    _no_credentials(req)
    if req.cookies or req.cookie_skip_verify:
        raise ValueError("扫码登录不能附带 Cookie 或跳过验证")


def _cookie(req):
    # 兼容旧客户端传入的账号邮箱标签，禁止将密码与 Cookie 混用。
    if req.password or req.totp:
        raise ValueError("Cookie 导入不能附带密码或 TOTP 密钥")
    if not req.cookies:
        raise ValueError("请粘贴 Cookie JSON 或 Cookie 头（name=value; ...）")
    cookies = cookie_payload(req)
    validate_cookie_site(cookies, req.site)
    _require_session(cookies)


async def google(req, control, actions):
    control.stage("Google 登录中（打开浏览器走 OAuth，通常 1~3 分钟）")
    await actions.google(req.name, req.email, req.password, req.totp)
    return LoginResult("login", True)


async def apple(req, control, actions):
    control.stage("正在打开 Apple 授权页")
    await actions.apple(req.name, req.email, req.password, control)
    return LoginResult("apple", True)


async def cookie(req, control, actions):
    verify = not req.cookie_skip_verify
    control.stage("导入 Cookie" + (" 并在线验证登录态" if verify else ""), "verifying")
    result = await actions.import_cookies(
        req.name, cookie_payload(req), require_login=verify,
        **({"proxy_id": req.proxy_id} if req.proxy_id else {}))
    return LoginResult("cookie", bool(result.get("verified")))


async def doubao_qr(req, control, actions):
    control.stage("正在打开豆包官网")

    def progress(message):
        control.stage(message, "waiting_user")

    kwargs = {}
    try:
        params = inspect.signature(actions.qr).parameters
    except (TypeError, ValueError):
        params = {}
    if "on_qr" in params:
        kwargs["on_qr"] = control.set_qr
    if "refresh_requested" in params:
        kwargs["refresh_requested"] = control.consume_refresh
    cookies = await actions.qr(req.name, progress, **kwargs)
    # 登录完成后立即清理二维码并进入不可取消的入池阶段，避免在写入资料后留下半个账号。
    control.clear_qr()
    control.update(cancellable=False)
    control.stage("正在验证豆包登录态", "verifying")
    result = await actions.import_cookies(req.name, cookies, require_login=True)
    return LoginResult("cookie", bool(result.get("verified")))


def default_registry() -> LoginRegistry:
    registry = LoginRegistry(normalize_request)
    shared_cookie = Provider("cookie", "Cookie 导入", "cookie", "cookie", _cookie, cookie, bind_before_login=False)
    registry.register(DOLA,
        Provider("google", "Google 登录", "google", "login", _credentials, google, save_credentials=True),
        Provider("apple", "Apple 登录", "apple", "apple", _apple_credentials, apple,
                 requires_proxy=True, cancellable=True),
        shared_cookie)
    registry.register(DOUBAO,
        Provider("qr", "扫码登录", "qr", "qr", _scan, doubao_qr, cancellable=True),
        shared_cookie)
    return registry
