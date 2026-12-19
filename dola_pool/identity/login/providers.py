"""各登录策略只负责自身校验、授权和登录态保存。"""
import inspect
import json

from dola_pool.generation import sites
from dola_pool.identity.cookie_import import parse_cookie_header_text
from dola_pool.identity.cookie_login import normalize_cookies, validate_cookie_site
from .models import LoginRequest, LoginResult
from .platforms import DOLA, DOUBAO
from .registry import LoginRegistry, Provider


def cookie_payload(req: LoginRequest) -> list[dict] | dict:
    """单账号只接受一份数据。保留 JSON 对象中的本地存储信息。"""
    raw = req.cookies.strip()
    if not raw:
        raise ValueError("请粘贴 Cookie JSON 或单行 Cookie 请求头")
    if raw.startswith(("[", "{")):
        return json.loads(raw)
    if not req.site:
        raise ValueError("Cookie 请求头不包含域名，请明确选择账号平台")
    if len(raw.splitlines()) != 1:
        raise ValueError("一次只能导入一个账号，请使用单行 Cookie 请求头")
    states = parse_cookie_header_text(raw, req.site)
    if len(states) != 1:
        raise ValueError("Cookie 请求头格式错误")
    return states[0]["cookies_list"]


def normalize_request(body: LoginRequest) -> LoginRequest:
    """兼容旧版 JSON 自动识别。无域名的请求头不能推断来源平台。"""
    req = body.model_copy(update={"email": body.email.strip(), "cookies": body.cookies.strip()})
    if req.login_method is None:
        req.login_method = "cookie" if req.cookies else "google"
    if req.site is None:
        if req.login_method == "cookie" and req.cookies:
            req.site = sites.site_of_cookies(normalize_cookies(cookie_payload(req)))
        else:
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
    payload = cookie_payload(req)
    validate_cookie_site(payload, req.site)
    domain = f"{req.site}.com"
    for item in normalize_cookies(payload):
        host = str(item.get("domain") or "").lower().lstrip(".")
        if (item["name"] == "sessionid" and str(item["value"] or "").strip()
                and (host == domain or host.endswith("." + domain))):
            return
    raise ValueError("所选平台的 Cookie 缺少有效的 sessionid，请检查登录状态及导出内容")


async def google(req, control, actions):
    control.stage("正在打开 Dola 登录页")
    kwargs = {"control": control} if "control" in inspect.signature(actions.google).parameters else {}
    await actions.google(req.name, req.email, req.password, req.totp, **kwargs)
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
