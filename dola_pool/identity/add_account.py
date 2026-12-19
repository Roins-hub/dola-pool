"""自动添加账号：Google OAuth 自动登录（邮箱----密码----TOTP 密钥），存 profile。

用法：python add_account.py <账号名> "email----password----totp_secret"

只登录存 profile，不发送任何视频请求。失败抛 RuntimeError（供面板 jobs 捕获）。
"""
import asyncio
import base64
import hashlib
import hmac
import struct
import sys
import time
from urllib.parse import urlsplit

from dola_pool.automation.browser import proxy_kwargs_for
from .login.platforms import DOLA
from .login.runtime import account_profile, login_window


def _google_page(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname == "accounts.google.com"


def totp(secret: str, period: int = 30, digits: int = 6) -> str:
    """标准 TOTP（RFC 6238），Google Authenticator 兼容。"""
    secret = secret.replace(" ", "").upper()
    key = base64.b32decode(secret + "=" * ((8 - len(secret) % 8) % 8))
    counter = int(time.time() // period)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[19] & 15
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7fffffff) % (10 ** digits)
    return str(code).zfill(digits)


async def google_login(g, email: str, password: str, secret: str, control=None):
    """状态机跑完 Google 登录：选账号/邮箱/密码/2FA/授权同意页，直到离开 accounts.google.com。"""
    for step in range(20):
        await asyncio.sleep(2.5)
        if g.is_closed():
            return
        if not _google_page(g.url):
            print("[google] 已离开 Google 域（OAuth 回跳）", flush=True)
            return
        # 1) 选择账号页（严格用 URL 判定，同意页也显示邮箱会误判）
        if "accountchooser" in g.url:
            acc = g.locator(f"text={email}").first
            if await acc.count() and await acc.is_visible():
                await acc.click(timeout=5000)
                print("[google] 选择账号页 → 点账号", flush=True)
                continue
        # 2) 邮箱页：Google 在跳转过渡时会保留一个隐藏的 identifierId，必须只处理可见输入框。
        identifier = g.locator("#identifierId").first
        if await identifier.count() and await identifier.is_visible():
            if control:
                control.stage("正在提交 Google 邮箱")
            await identifier.fill(email)
            # Google 新版页面偶尔有过渡层拦截鼠标，DOM click 可安全触发同一提交事件。
            await g.locator("#identifierNext").evaluate("e => e.click()")
            print("[google] 邮箱页 → 提交", flush=True)
            await g.wait_for_timeout(1500)
            continue
        # 3) 密码页
        pwd = g.locator('input[name="Passwd"]').first
        if await pwd.count() and await pwd.is_visible():
            if control:
                control.stage("正在验证 Google 账号")
            await g.wait_for_timeout(600)
            await pwd.fill(password)
            await g.locator("#passwordNext").evaluate("e => e.click()")
            print("[google] 密码页 → 提交", flush=True)
            await g.wait_for_timeout(1500)
            continue
        # 4) 授权同意页（继续/続行/Continue）——优先于 2FA 检测，同意页无输入框
        clicked = False
        for sel in ["#submit_button",
                    "[role='button']:has-text('続行')", "button:has-text('続行')",
                    "[role='button']:has-text('继续')", "button:has-text('继续')",
                    "[role='button']:has-text('Continue')", "button:has-text('Continue')"]:
            try:
                loc = g.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    if control:
                        control.stage("正在等待 Google 授权回跳")
                    await loc.click(timeout=3000)
                    print(f"[google] 同意页 → 点击 {sel}", flush=True)
                    clicked = True
                    break
            except Exception:
                continue
        if clicked:
            continue
        # 5) 2FA 页
        if await g.locator('input[type="tel"]').count():
            if control:
                control.stage("正在进行 Google 两步验证")
            if not secret:
                raise RuntimeError("Google 要求两步验证，但未提供 TOTP 密钥")
            code = totp(secret)
            await g.fill('input[type="tel"]', code)
            await g.click("#totpNext")
            continue
    if not g.is_closed() and _google_page(g.url):
        raise RuntimeError("Google 登录未完成，请检查账号是否需要额外确认")


# 只识别 Dola 官方页面上的明确年龄声明。不得在聊天正文、Google 页面
# 或没有肯定选项的弹窗中猜测按钮位置。返回原节点以便用户应答后复核。
_AGE_BUTTON = r"""() => {
    if (location.origin !== 'https://www.dola.com') return null;
    const visible = el => el.getClientRects().length > 0 &&
        !el.closest('[hidden],[aria-hidden=true],[inert]') &&
        el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
    const text = el => (el.innerText || '').replace(/\s+/g, ' ').trim();
    const title = /年齢を確認|年齢確認|确认(?:您|你)?的?年龄|年龄确认|確認(?:您|你)?的?年齡|年齡確認|(?:confirm|verify) your age|age (?:confirmation|verification)/i;
    const adult = /18\s*(?:歳以上|岁(?:或以上|以上)|周岁|歲(?:或以上|以上)|週歲|\+|years? (?:old|of age)|or older)|(?:at least|over|年满|年滿)\s*18/i;
    const yes = /^(?:OK|Yes|Yes,? I am|I am (?:at least )?18(?: or older|\+)|Confirm|はい|はい、そうです|(?:はい、)?18歳以上です|確認する|是|是的|确认|确定|確認|確定|我已年[满滿]\s*18\s*(?:周岁|週歲|岁|歲))[.!。！]?$/i;
    const selector = '[role="dialog"],[role="alertdialog"],[aria-modal="true"],dialog,.semi-modal,.arco-modal,[class*="modal" i],[class*="dialog" i]';
    const dialogs = [...document.querySelectorAll(selector)].filter(el => {
        if (!visible(el) || el.closest('[contenteditable=true],article,[role=log]')) return false;
        const s = text(el);
        return s.length <= 450 && title.test(s) && adult.test(s) &&
            !/(?:under\s*18|younger than\s*18|18\s*歳未満|未[满滿]\s*18)/i.test(s);
    });
    const inner = dialogs.filter(d => !dialogs.some(other => other !== d && d.contains(other) &&
        other.querySelector('button,[role=button]')));
    if (!inner.length) return null;
    if (inner.length !== 1) return 'ambiguous';
    const buttons = [...inner[0].querySelectorAll('button,[role=button]')].filter(b =>
        visible(b) && !b.disabled && b.getAttribute('aria-disabled') !== 'true' && yes.test(text(b)) &&
        (!b.hasAttribute('aria-label') || yes.test(b.getAttribute('aria-label').trim())));
    return buttons.length === 1 ? buttons[0] : 'missing';
}"""


async def _confirm_age(tab, button, control):
    if control is None:
        raise RuntimeError("Dola 要求本人确认年龄，请使用交互式登录")
    control.update(cancellable=True)
    try:
        answer = await control.ask("age", "Dola 需要本人确认年龄", 180)
    finally:
        control.update(cancellable=False)
    if answer != "age":
        raise RuntimeError("未收到本人年龄确认")
    control.stage("正在提交年龄确认", "verifying")
    try:
        # 等待期间可能发生重定向、弹窗重建或按钮含义变化，禁止复用旧确认。
        same = await tab.evaluate("button => (" + _AGE_BUTTON + ")() === button", button)
        if not same:
            raise RuntimeError("dialog changed")
        await button.click(timeout=4000)
    except Exception:
        raise RuntimeError("Dola 年龄确认页面已变化或按钮不可用，请重新检查登录状态") from None


async def _wait_dola_session(context, control=None):
    if control:
        control.stage("Google 授权页已关闭或跳转，正在检查 Dola 登录状态", "verifying")
    deadline = time.monotonic() + 180
    submitted = False
    blocked_since = None
    blocked_reason = None
    while time.monotonic() < deadline:
        if not context.pages:
            raise RuntimeError("登录窗口已关闭，未收到 Dola 登录确认")
        blocked = None
        for tab in list(context.pages):
            if tab.is_closed() or urlsplit(tab.url).hostname != "www.dola.com":
                continue
            try:
                handle = await tab.evaluate_handle(_AGE_BUTTON)
            except Exception:
                # OAuth 导航中的页面会短暂销毁执行上下文。
                blocked = "Dola 授权回跳页面仍未就绪，请在官网检查登录状态"
                continue
            try:
                button = handle.as_element()
                if button is None and await handle.json_value() is None:
                    continue
                blocked = "Dola 要求确认年龄，但未找到唯一可用的肯定按钮，请在官网由本人确认"
                if button is not None and not submitted:
                    await _confirm_age(tab, button, control)
                    submitted = True
                    deadline = time.monotonic() + 60
                    blocked_since = None
                    control.stage("已点击确认，正在等待 Dola 登录结果", "verifying")
                    break
            finally:
                try:
                    await handle.dispose()
                except Exception:
                    pass  # 回跳已关闭窗口时句柄随页面一同销毁。
        if blocked:
            if blocked != blocked_reason or blocked_since is None:
                blocked_since = time.monotonic()
                blocked_reason = blocked
            if time.monotonic() - blocked_since > 8:
                if submitted:
                    raise RuntimeError("确认后 Dola 仍未关闭年龄提示，请在官网检查，不会重复点击")
                raise RuntimeError(blocked)
        else:
            blocked_since = None
            if DOLA.signed_in(await context.cookies("https://www.dola.com")):
                if control:
                    control.stage("已验证 Dola 登录状态，正在保存账号", "saving")
                return
        await asyncio.sleep(1)
    if submitted:
        raise RuntimeError("年龄已确认，但 Dola 未返回登录状态，请在官网检查")
    raise RuntimeError("3 分钟内未收到 Dola 登录确认，请检查授权回跳和官网提示")


async def add_account_flow(account: str, email: str, password: str, secret: str,
                           force_login: bool = False, *, control=None) -> bool:
    """完整加号流程；成功返回 True，任何失败抛 RuntimeError。"""
    proxy = await asyncio.to_thread(proxy_kwargs_for, account)
    with account_profile(account, allow_existing=True) as profile_dir:
        async with login_window(DOLA, proxy, profile=profile_dir) as context:
            if force_login:
                # 强制重新登录：先清掉旧的 dola 会话 cookie，避免“已有登录态”跳过
                await context.clear_cookies()
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(DOLA.chat_url, timeout=60000)
            await page.wait_for_timeout(4000)

            cookies = await context.cookies("https://www.dola.com")
            if not force_login and DOLA.signed_in(cookies):
                print(f"[{account}] 已有登录态，无需登录", flush=True)
                return True

            # 点登录入口 -> Google 选项。Dola 现行登录弹窗不再是 .semi-modal-wrap，
            # 直接等“Googleで続ける”按钮可见即可（失效会话下头部ログイン约 16-25s 才渲染）。
            google_opt = page.get_by_text("Googleで続ける", exact=False).first
            try:
                await google_opt.wait_for(state="visible", timeout=12000)
            except Exception:
                await page.get_by_text("ログイン", exact=True).first.click(timeout=25000)
                await google_opt.wait_for(state="visible", timeout=15000)
            if control:
                control.stage("正在打开 Google 授权页")
            await google_opt.click(timeout=10000)

            # Google 页可能在 popup 或当前 tab，轮询最多 25s 等它出现
            g = None
            deadline = time.time() + 25
            while time.time() < deadline:
                if _google_page(page.url):
                    g = page
                    break
                g = next(
                    (pg for pg in context.pages if _google_page(pg.url)),
                    None,
                )
                if g is not None:
                    break
                await page.wait_for_timeout(1000)
            if g is None:
                raise RuntimeError("未跳转到 Google 登录页")

            await google_login(g, email, password, secret, control)
            await _wait_dola_session(context, control)
            print(f"[{account}] ✓ 登录成功，sessionid 已写入", flush=True)
            await asyncio.sleep(3)
            return True


async def main():
    account = sys.argv[1]
    email, password, secret = sys.argv[2].split("----")
    await add_account_flow(account, email, password, secret)
    print(f"[{account}] 加号完成，跑 verify_login.py {account} 可复核")
