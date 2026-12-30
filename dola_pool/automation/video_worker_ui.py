"""视频生成 worker v2（UI 流 + 滑块求解）——当前主线。

链路：点「创建视频」→ 输入 → 回车（前端自带 a_bogus 签名，协议正确）
     → 若弹 bdcaptcha 滑块：OpenCV 识别缺口 + 拟人轨迹拖动
     → 前端自动重试提交 → 轮询 /im/chain/single 出片 → 下载到 downloads/

为什么走 UI 而不是页面内裸 fetch：裸 fetch 缺 webmssdk 的 a_bogus 签名，
必触发 shark 滑块（710022004）；UI 流由前端自己签名，只需过滑块这一关。

用法：python -m dola_pool.automation.video_worker_ui <账号名> "提示词" [比例] [时长秒]
"""
import asyncio
import base64
import hashlib
import json
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

import aiohttp
from patchright.async_api import async_playwright

from dola_pool.automation.gap import find_gap_x

import config
from dola_pool.network import proxy_store
from dola_pool.automation.browser import cookie_value, launch_account_context
from dola_pool.automation.browser_feedback import BrowserReplies, emit as emit_feedback
from dola_pool.automation import cloak_retry
from dola_pool.dialogue.generation_errors import CreditError, PreSubmissionParametersError, SubmissionUnconfirmedError
from dola_pool.dialogue.upstream_reply import QUOTA_RE as CREDIT_FAIL_PATTERN
from dola_pool.automation.video_worker import POLL_JS, RiskControlError, _download, extract_unwatermarked_url

# Dola 返回的每日上限文案（当前日文 UI 实测：動画生成の 1 日あたりの上限に達しました。）
DAILY_LIMIT_PATTERN = re.compile(
    r"動画生成の\s*1日あたりの上限|每日(?:视频|影片)?生成.*(?:上限|限额|额度)|"
    r"daily.*(?:limit|quota)|(?:limit|quota).*per\s*day",
    re.IGNORECASE,
)
# 2026-10-29 起的话术：「動画生成の無料利用分（1日あたり）の上限に到達しました。…Dola Plus…」。
# 只用于本次会话的最新回复：生成前的余额预检读的是最近会话里的旧消息、不带时间，
# 用它会让收到过一次上限提示的号在额度刷新后仍被一直挡住。
FREE_LIMIT_REPLY = re.compile(
    r"1日あたり[)）]?\s*の上限に(?:到達|達)|無料利用分.{0,12}上限に(?:到達|達)")

# Dola 提交被拒绝/未真正出片时的终结性文字（2026-08-31 实测：提交后只回文字、永远无视频）：
# - 时长选择提问："A. 5 秒で生成 B. 10 秒で生成 ..." / "秒数は 4～15 秒から選んでください"
# - 无法生成视频："現時点では動画生成はできません" / "supports durations from ..."
# 注意：不要把 "生成された動画：..." 占位文字当终结信号——正常生成期间它也会出现。
TERMINAL_TEXT_PATTERNS = [
    re.compile(
        r"supports durations from|nearest supported duration|対応可能な時間|最寄りの対応可能|"
        r"動画生成には|秒で生成|秒数は|から選んで|選んでください|選んで下さい|A/B/C で選んで|"
        r"動画生成はできません|動画を生成できません|動画生成は現在|video generation (?:is )?not possible",
        re.IGNORECASE,
    ),
]
# Dola 通用失败文案（2026-09-01 实测：提交后对话返回「エラーが発生しました。もう一度お試しください。」
# 但页面一直卡"生成中"——这类通用报错不属于每日上限/额度不足/终结性提问，必须单独识别）。
# 连续 HARD_ERROR_TEXT_MAX_HITS 次命中且无视频 → 判失败（比终结文字 12 次更快）。
HARD_ERROR_TEXT_PATTERNS = [
    re.compile(
        r"エラーが発生しました|エラーが発生し|エラーが発生|もう一度お試しください|"
        r"サーバーエラー|内部エラー|通信エラー|システムエラー|予期しないエラー|"
        r"an error occurred|something went wrong|unexpected error|request failed|"
        r"please try again|try again later",
        re.IGNORECASE,
    ),
]
HARD_ERROR_TEXT_MAX_HITS = 3
# 正常受理文案：出现则说明 Dola 已开始生成，重置终结计数（避免把提问/占位文字误判为失败）
ACCEPTANCE_TEXT_PATTERN = re.compile(
    r"生成されます|5 分後に完成|ポイントを消費|を生成します|ビデオを生成|動画を生成|生成を開始",
    re.IGNORECASE,
)
# 连续 N 次轮询（每次约 5s）都只有终结性文字且无视频 → 判定提交失败，不再无限轮询
TERMINAL_TEXT_MAX_HITS = 12

# Dola 新版提交流程（2026-08-31 实测）：提交提示词后要求回复 A/B/C 选择时长，例如
# "A. 5 秒で生成  B. 10 秒で生成  C. 15 秒で生成  A/B/C で選んでください。"
DURATION_CHOICE_RE = re.compile(r"([A-Da-d])\s*[.．、)）\]]?\s*(\d+)\s*秒", re.IGNORECASE)
DURATION_CHOICE_QUESTION_RE = re.compile(
    r"動画生成には|秒で生成|A/B/C で選んで|supports durations from|nearest supported duration|"
    r"秒数は|から選んで|選んでください|選んで下さい|choose.*duration|select.*duration|"
    r"対応しています|別の秒数|秒数をご希望|秒数を指定",
    re.IGNORECASE,
)


def _build_duration_reply(text: str, duration: int | None, ratio: str | None) -> str | None:
    from dola_pool.dialogue.upstream_reply import duration_reply
    return duration_reply(text, duration, ratio)


class AccountLimitedError(Exception):
    """当前 Dola 账号达到每日视频生成上限，应立即换下一个账号。"""


class CreditInsufficientError(Exception):
    """生成前已知积分不足，不提交视频，换下一个账号。"""


UNCONFIRMED_SUBMISSION_NOTE = "提交结果未确认：页面请求退出登录，但没有取得 Dola 的明确拒绝回执或上游会话 ID。为避免重复生成，已停止自动重试，请先核查账号状态。"


def _confirmed_rejection(error: str) -> str:
    """Convert a parsed completion response into a bounded, explicit rejection."""
    status = re.fullmatch(r"HTTP (401|403|429)", str(error or ""))
    if status:
        code = status.group(1)
        if code == "401":
            return "Dola 明确返回 HTTP 401，账号登录认证失效"
        if code == "403":
            return "Dola 明确返回 HTTP 403，当前账号或请求被拒绝"
        return "Dola 明确返回 HTTP 429，请稍后再试"
    match = re.search(r"dola 返回错误\s+(\d{6,12})(?:[：:]\s*(.*))?$", str(error or ""))
    if not match:
        return ""
    code, detail = match.group(1), (match.group(2) or "").strip()
    if code == "710022002":
        return f"Dola 明确返回 710022002（当前服务访问频繁）{('：' + detail[:120]) if detail else ''}"
    if code in ("710012001", "401"):
        return f"Dola 明确返回认证错误 {code}，请检查账号登录状态"
    if code == "403":
        return "Dola 明确返回 HTTP 403，当前账号或请求被拒绝"
    if code == "429":
        return "Dola 明确返回 HTTP 429，请稍后再试"
    return f"Dola 明确返回拒绝码 {code}{('：' + detail[:120]) if detail else ''}"


class SubmitRejectedError(RiskControlError):
    """Dola 的响应明确包含拒绝码。"""


class SendFailedError(RiskControlError):
    """发送后 Dola 页面显示发送失败（红色感叹号），生成请求全部明确失败或根本没发出。

    会话没建成、没开始生成，换号重发不会重复出片；该号冷却一段时间再派。
    """


class LoginExpiredError(Exception):
    """Dola 会话已失效（页面出现登录入口），应立即换下一个账号并标记该号需重新登录。"""


UI_FAILURE_SHOT_KEEP = 100
UI_FAILURE_SHOT_DAYS = 7


async def _save_submission_failure_shot(account: str, page, browser_runtime: str) -> str:
    """截一张有界的本地排障图；失败只记异常类型，绝不覆盖原始提交异常。"""
    try:
        folder = Path(config.UI_FAILURE_SHOT_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        now = time.time()
        shots = sorted(folder.glob("*.png"), key=lambda p: p.stat().st_mtime)
        old = ([p for p in shots[:max(0, len(shots) - UI_FAILURE_SHOT_KEEP + 1)]]
               + [p for p in shots if now - p.stat().st_mtime > UI_FAILURE_SHOT_DAYS * 86400])
        for path in dict.fromkeys(old):
            try:
                path.unlink()
            except OSError:
                pass
        safe_account = re.sub(r"[^\w.-]", "_", account)[:48]
        target = folder / f"{int(now)}-{safe_account}-{browser_runtime}.png"
        await asyncio.wait_for(page.screenshot(path=str(target)), timeout=10)
        return str(target)
    except Exception as exc:  # noqa: BLE001 - 排障不能掩盖原始异常
        print(f"[{account}] UI 失败截图未保存: {type(exc).__name__}", flush=True)
        return ""


from dola_pool.dialogue.generation_errors import RegionRestrictedError  # noqa: E402 - re-exported for callers

REGION_RESTRICTED_PATH = "/security/region-restricted"


def raise_if_region_restricted(page, account: str) -> None:
    if REGION_RESTRICTED_PATH in (page.url or ""):
        raise RegionRestrictedError(
            f"{account} 代理出口所在地区被 Dola 限制（地区受限页），尚未提交生成；请检查该号代理的国家设置")


VIDEO_BTN = "text=動画を作成"          # ja-JP locale 下的入口文案
# 首页「チャット / ワーク」切换。部分账号每次打开首页都停在ワーク，而「動画を作成」只在チャット下出现。
HOME_CHAT_TAB = re.compile(r"^\s*(チャット|Chat|聊天)\s*$")
HOME_WORK_TAB = re.compile(r"^\s*(ワーク|Work|工作)\s*$")
VIDEO_ENTRY_WAIT_MS = 30000          # 首次点击前最多等「動画を作成」出现这么久
CAPTCHA_FRAME_KEY = "bdcaptcha.html"   # 字节 verifycenter 滑块 iframe


async def is_logged_out(page) -> bool:
    """Dola 登录态检测：未登录时页面右上角出现 ログイン/登录 按钮，正常会话没有。"""
    try:
        current = (page.url or "").lower()
        if "/login" in current or "/signin" in current:
            return True
    except Exception:
        pass
    try:
        loc = page.locator('[class*="login-btn-header"]').first
        if await loc.count() and await loc.is_visible():
            return True
    except Exception:
        pass
    try:
        loc = page.get_by_text("ログイン", exact=True).first
        if await loc.count() and await loc.is_visible():
            return True
    except Exception:
        pass
    return False


async def dismiss_popups(page):
    """Hide the extension resource window and dismiss page popups before UI actions."""
    # The extension's fixed resource window overlaps the model/parameter controls.
    # Hide its host for automation; its background hooks and listeners keep running.
    await page.evaluate("""() => {
        if (!document.getElementById('dola-pool-resource-panel-style')) {
            const style = document.createElement('style');
            style.id = 'dola-pool-resource-panel-style';
            style.textContent = '#watermark-free-media-panel { display: none !important; }';
            document.documentElement.appendChild(style);
        }
    }""")
    for sel in ("OK", "同意する", "Accept All", "閉じる", "Close"):
        try:
            loc = page.get_by_text(sel, exact=True).first
            if await loc.count() and await loc.is_visible():
                await loc.click(timeout=1500)
                break
        except Exception:
            continue
    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass
    await page.wait_for_timeout(500)


async def ensure_login_stable(page, account: str, min_wait: int = 22,
                              max_wait: int = 38, *, evidence=None,
                              has_session: bool = False, clock=None) -> None:
    """Dola 对失效会话不会立即显示登录入口（实测约 15-25s 后才出现“ログイン”）。

    提交前必须等待稳定窗口：min_wait 秒内持续无登录入口、输入框就绪才算有效；
    一旦出现登录入口立即判失效，避免把“匿名普通聊天”当成视频任务提交。
    """
    clock = clock or time.monotonic
    start = clock()
    clean_since = None
    while clock() - start < max_wait:
        await page.wait_for_timeout(2000)
        raise_if_region_restricted(page, account)   # 受限页没有输入框，别等到超时误判掉登录
        if evidence is not None and getattr(evidence, "logged_out", False):
            raise LoginExpiredError(
                f"{account} 登录态失效（上游明确返回未登录），请重新登录该账号")
        if await is_logged_out(page):
            raise LoginExpiredError(
                f"{account} 登录态失效（页面出现登录入口），请重新登录该账号")
        has_chat = bool(await page.evaluate(
            """() => !!(document.querySelector('textarea')
                    || document.querySelector('[contenteditable="true"]')
                    || document.querySelector('input[type="text"]'))"""
        ))
        now = clock()
        if has_chat:
            if clean_since is None:
                clean_since = now
            # 只有 cookie 与第一方接口的成功登录标记同时成立才走近路。
            # 无可信标记（包括匿名页暂时有输入框）仍走完整稳定窗口。
            if (has_session and evidence is not None
                    and getattr(evidence, "confirmed", False)
                    and now - clean_since >= 1.5):
                return
            if now - clean_since >= 6 and now - start >= min_wait:
                return
        else:
            clean_since = None
    raise LoginExpiredError(
        f"{account} 登录态不稳定（{int(max_wait)}s 内未确认有效），请重新登录该账号")


# 生成前只读检查：读取最近会话中的“剩余 N points/ポイント/积分”文案。
# 新账号如果没有历史余额文案，返回 balance=null，交给实际提交流程判断，不误拦截。
BALANCE_JS = r"""
async ({msToken, fp}) => {
  const params = new URLSearchParams({
    version_code: "20800", language: "ja", device_platform: "web",
    doubao_device_platform: "web", aid: "495671", real_aid: "495671",
    pkg_type: "release_version", pc_version: "3.32.62", doubao_pc_version: "3.32.62",
    region: "JP", sys_region: "JP", samantha_web: "1", web_platform: "browser",
    "use-olympus-account": "1", web_tab_id: crypto.randomUUID(),
  });
  if (msToken) params.set("msToken", msToken);
  if (fp) params.set("fp", fp);
  const headers = {
    "Content-Type": "application/json; encoding=utf-8",
    "agw-js-conv": "str", "Accept": "*/*",
  };
  const recent = await fetch("/im/chain/recent_conv?" + params.toString(), {
    method: "POST", headers,
    body: JSON.stringify({
      cmd: 3200,
      uplink_body: {pull_recent_conv_chain_uplink_body: {
        limit: 20, message_count_per_conv: 10, api_version: 1, conv_version: 0,
        direction: 3,
        option: {not_need_message: false, need_complete_conversation: true,
          need_coco_conversation: true, need_coco_bot: true,
          need_pc_pin_chain: true, pc_pin_query_type: 0},
      }},
      sequence_id: crypto.randomUUID(), channel: 2, version: "1",
    }), credentials: "include",
  });
  if (!recent.ok) return {ok: false, texts: []};
  const recentData = await recent.json();
  const body = recentData.downlink_body || {};
  const down = body.pull_recent_conv_chain_downlink_body || {};
  const cells = down.cells || [];
  const ids = cells.map(c => (c.conversation || {}).conversation_id || c.id)
    .filter(Boolean).slice(0, 10);
  if (!ids.length) return {ok: true, texts: []};

  const batch = await fetch("/im/chain/batch_single?" + params.toString(), {
    method: "POST", headers,
    body: JSON.stringify({
      cmd: 3101,
      uplink_body: {batch_pull_singe_chain_uplink_body: {
        conversation_type: 3, direction: 3, limit: 1,
        params: ids.map(conversation_id => ({conversation_id})),
        evaluate_ab_params: "", evaluate_common_params: "", ext: {},
      }},
      sequence_id: crypto.randomUUID(), channel: 2, version: "1",
    }), credentials: "include",
  });
  if (!batch.ok) return {ok: true, texts: []};
  const data = await batch.json();
  const texts = [];
  const seen = new Set();
  const walk = (v) => {
    if (typeof v === "string") {
      if ((v.includes("ポイント") || v.includes("积分") || v.toLowerCase().includes("points")
        || v.includes("上限") || v.includes("limit")) && v.length < 1200 && !seen.has(v)) {
        seen.add(v); texts.push(v);
      }
      try {
        const t = v.trim();
        if (t.startsWith("{") || t.startsWith("[")) walk(JSON.parse(t));
      } catch (e) {}
      return;
    }
    if (!v || typeof v !== "object") return;
    if (Array.isArray(v)) { for (const x of v) walk(x); return; }
    for (const x of Object.values(v)) walk(x);
  };
  walk(data);
  return {ok: true, texts: texts.slice(-80)};
}
""";


def find_captcha_frame(page):
    for f in page.frames:
        if CAPTCHA_FRAME_KEY in f.url:
            return f
    return None


async def _fetch_bytes(url: str, account: str | None = None) -> bytes:
    from dola_pool.network import account_transport

    proxy = account_transport.http_proxy(account) if account else (config.PROXY or None)
    async with aiohttp.ClientSession() as s:
        async with s.get(url, proxy=proxy or None) as r:
            return await r.read()


QAAB_SALT_HEX = (
    "4dd4c2e6b83162090e52b3c7a6733ba4"
    "1cb2462b829ab58a196b39db57177524"
    "f49baf7f08e8d68d26a72e37c1a95a2f"
    "1f05a51892aef2949732b62a38aadd58"
)


def _b64_decode_loose(text: str) -> bytes | None:
    t = (text or "").strip()
    if not t:
        return None
    variants = [
        t,
        t.replace("$", "_").replace("@", "/").replace("#", "."),
        t.replace("$", "+").replace("@", "/").replace("#", "="),
    ]
    pad = lambda s: s + "=" * ((4 - len(s) % 4) % 4)  # noqa: E731
    for cand in variants:
        if not cand:
            continue
        try:
            return base64.b64decode(pad(cand))
        except Exception:
            continue
    return None


def _aes_cbc_decrypt(payload: bytes, key: bytes, iv: bytes) -> str | None:
    from Crypto.Cipher import AES

    if len(payload) % 16 != 0 or len(key) not in (16, 24, 32) or len(iv) != 16:
        return None
    try:
        plain = AES.new(key, AES.MODE_CBC, iv).decrypt(payload)
    except Exception:
        return None
    if plain:
        pad = plain[-1]
        if 1 <= pad <= 16 and pad <= len(plain) and plain[-pad:] == bytes([pad]) * pad:
            plain = plain[:-pad]
    url = plain.decode("utf-8", "ignore")
    return url if url.startswith("http") else None


def _decode_qaab_url(token: str, key_seed: str) -> str | None:
    """解密 Dola vod 的 qAAB 加密 main_url（与 dola30 扩展同算法）。"""
    data = _b64_decode_loose(token)
    seed = _b64_decode_loose(key_seed)
    if not data or not seed:
        return None
    digest1 = hashlib.sha512(seed[:32]).digest()
    salt = bytes.fromhex(QAAB_SALT_HEX)
    digest2 = hashlib.sha512(digest1 + salt).digest()
    key = digest2[:16]
    iv = digest2[16:32]
    attempts = []
    if len(data) >= 4 and data[0] == 0xA8 and data[1] == 0x00 and data[2] == 0x01 and data[3] == 0x00:
        payload = data[4:]
        attempts.append((payload, key, iv))
        attempts.append((payload, iv, key))
        if len(data) > 36:
            attempts.append((data[36:], key, data[20:36]))
            attempts.append((data[36:], key, iv))
    else:
        attempts.append((data, key, iv))
    for payload, k, i in attempts:
        url = _aes_cbc_decrypt(payload, k, i)
        if url:
            return url
    return None


def _decode_main_token(mu: str, key_seed: str) -> str | None:
    if not mu:
        return None
    if mu.startswith("qAAB"):
        return _decode_qaab_url(mu, key_seed)
    try:
        dec = base64.b64decode(mu).decode("utf-8", "ignore")
    except Exception:
        return None
    return dec if dec.startswith("http") else None


async def fetch_higher_bitrate_url(video_model_str: str, account: str | None = None) -> str | None:
    """用 Dola vod fallback_api 取更高码率的 H.264 original 源（约 3Mbps）。

    Dola 默认下发 bytevc1/H.265 低码率源（720p 约 1Mbps）。fallback_api 是
    vod-urls 播放接口，把 codec_type 改成 8/0 会返回 h264 original（约 3.3Mbps、
    体积 3 倍）。失败返回 None，由调用方回退默认源。

    2026-10-30：这一步偶发失败（13 条里 2 条），任务就退回低码率源（5 秒 0.4 MB、转码后约 1.3 Mbps）
    且失去直链交付；以前只试一次、异常全吞掉。现在经同一出口重试 HIGH_BITRATE_ATTEMPTS 次，
    失败原因写日志（不含签名 URL）。仍不走直连：账号隔离不变。
    """
    reasons: list[str] = []
    try:
        vm = json.loads(video_model_str or "{}")
        fb = vm.get("fallback_api") or ""
        if not fb or not fb.startswith("http"):
            print(f"[{account}] 高码率原片：video_model 没有 fallback_api，用默认源", flush=True)
            return None
        parts = urlsplit(fb)
        q = dict(__import__("urllib.parse", fromlist=["parse_qsl"]).parse_qsl(
            parts.query, keep_blank_values=True))
        q["codec_type"] = "8"     # h264 original
        q["logo_type"] = "unwatermarked"
        url = urlunsplit((parts.scheme, parts.netloc, parts.path,
                          urlencode(q), parts.fragment))
        from dola_pool.network import account_transport

        proxy = account_transport.http_proxy(account) if account else (config.PROXY or None)
        async with aiohttp.ClientSession() as s:
            for attempt in range(1, max(1, config.HIGH_BITRATE_ATTEMPTS) + 1):
                if attempt > 1:
                    await asyncio.sleep(2 * (attempt - 1))
                try:
                    async with s.get(url, proxy=proxy,
                                     timeout=aiohttp.ClientTimeout(total=30)) as r:
                        if r.status != 200:
                            reasons.append(f"HTTP {r.status}")
                            continue
                        data = json.loads(await r.text())
                    best = _best_decoded_source(data, vm.get("key_seed") or "")
                    if best:
                        if attempt > 1:
                            print(f"[{account}] 高码率原片第 {attempt} 次取到（之前：{'；'.join(reasons)}）",
                                  flush=True)
                        return best
                    reasons.append("回包里没有可解码的源")
                except Exception as exc:  # noqa: BLE001 - 原因写日志，不带签名 URL
                    reasons.append(type(exc).__name__ + (f": {str(exc)[:80]}" if str(exc) else ""))
    except Exception as exc:  # noqa: BLE001
        reasons.append(f"准备请求失败 {type(exc).__name__}: {str(exc)[:80]}")
    print(f"[{account}] 高码率原片获取失败，退回默认低码率源："
          f"{'；'.join(reasons)[:400] or '原因不明'}", flush=True)
    return None


def _best_decoded_source(data: dict, key_seed: str) -> str | None:
    """vod-urls 回包里码率最高、能解码出 http 地址的源。"""
    vi = (((data.get("video_info") or {}).get("data")) or data.get("data") or data)
    best = None
    for v in (vi.get("video_list") or {}).values():
        mu = v.get("main_url") or ""
        if not mu:
            continue
        dec = _decode_main_token(mu, key_seed)
        if not dec or not dec.startswith("http"):
            continue
        rate = int(v.get("bitrate") or v.get("real_bitrate") or 0)
        if best is None or rate > best[0]:
            best = (rate, dec)
    return best[1] if best else None



async def attach_reference_images(page, image_paths: list[str]) -> None:
    """通过浏览器上传，记录 prepare / Apply / TOS / Commit 各阶段的失败。"""
    import re
    from urllib.parse import parse_qs, urlsplit
    from dola_pool.dialogue.generation_errors import PreSubmissionUploadError, UploadRouteError
    if not image_paths:
        return
    file_input = page.locator('input[type="file"]').first
    await file_input.wait_for(state="attached", timeout=10000)
    events = []
    checks = set()
    errors = []

    def stage_of(url):
        parts = urlsplit(url)
        action = parse_qs(parts.query).get("Action", [""])[0]
        if "/alice/resource/prepare_upload" in parts.path:
            return "prepare_upload"
        if action in ("ApplyImageUpload", "CommitImageUpload"):
            return action
        if "/upload/v1/" in parts.path:
            return "TOS"
        return None

    async def inspect_storage_api(response, stage):
        try:
            data = await response.json()
            error = (data.get("ResponseMetadata") or {}).get("Error") or {}
            if error:
                errors.append(f"{stage} 返回 {str(error.get('Code') or '服务错误')[:80]}")
            elif stage == "TOS" and data.get("code") not in (None, 0, "0", 2000, "2000"):
                errors.append(f"TOS 返回 {data.get('code')}")
            elif stage == "TOS":
                events.append((response.status, response.url))
        except Exception:
            errors.append(f"{stage} 返回无法解析的响应")

    def watch(coro):
        task = asyncio.create_task(coro)
        checks.add(task)
        task.add_done_callback(checks.discard)

    def on_request_failed(request):
        stage = stage_of(request.url)
        if not stage:
            return
        # Only expose the host and Chromium error code, never signed URLs/credentials.
        code = re.search(r"net::ERR_[A-Z0-9_]+", str(request.failure or ""))
        reason = code.group(0) if code else "网络连接失败"
        errors.append(UploadRouteError(urlsplit(request.url).hostname or "unknown", reason, stage))

    # Cross-origin ImageX calls need a CORS preflight. When it fails Chromium only
    # reports net::ERR_FAILED on the real request; CDP exposes the preflight cause.
    cdp_requests, cdp_failures = {}, []

    def on_cdp_request(params):
        request = params.get("request") or {}
        if stage_of(request.get("url", "")):
            cdp_requests[params.get("requestId")] = (stage_of(request["url"]), params.get("type") or "",
                                                    request.get("method") or "")

    def on_cdp_failed(params):
        known = cdp_requests.get(params.get("requestId"))
        if not known:
            return
        stage, kind, method = known
        cors = (params.get("corsErrorStatus") or {}).get("corsError")
        parts = [f"{'预检' if kind == 'Preflight' or method == 'OPTIONS' else stage}"
                 f" {params.get('errorText') or ''}".strip()]
        if cors:
            parts.append(f"CORS {cors}")
        if params.get("blockedReason"):
            parts.append(f"blocked {params['blockedReason']}")
        cdp_failures.append("，".join(parts)[:160])

    cdp = None
    try:
        cdp = await page.context.new_cdp_session(page)
        cdp.on("Network.requestWillBeSent", on_cdp_request)
        cdp.on("Network.loadingFailed", on_cdp_failed)
        await cdp.send("Network.enable")
    except Exception:
        cdp = None   # diagnostics only; uploads do not depend on CDP

    async def inspect_prepare(response):
        try:
            data = await response.json()
            if data.get("code") not in (None, 0, "0", 2000, "2000"):
                errors.append(f"prepare_upload 返回 {data.get('code')}：{str(data.get('msg') or data.get('message') or '')[:180]}")
                return
            events.append((response.status, response.url))
        except Exception:
            errors.append("prepare_upload 返回无法解析的响应")

    def on_response(response):
        url = response.url
        stage = stage_of(url)
        if not stage or getattr(getattr(response, "request", None), "method", "") == "OPTIONS":
            return
        if stage == "prepare_upload":
            if response.status >= 400:
                errors.append(f"prepare_upload HTTP {response.status}")
            else:
                watch(inspect_prepare(response))
        else:
            if response.status >= 400:
                errors.append(f"{stage} HTTP {response.status}")
            else:
                watch(inspect_storage_api(response, stage))

    page.on("response", on_response)
    page.on("requestfailed", on_request_failed)
    from dola_pool.network import socks_relay
    relay_before = dict(socks_relay.STATS)
    try:
        await file_input.set_input_files(image_paths)
        expected = len(image_paths)
        deadline = time.time() + max(60, expected * 20)
        while time.time() < deadline:
            if errors:
                if isinstance(errors[0], UploadRouteError):
                    if cdp is not None and not cdp_failures:
                        await page.wait_for_timeout(500)   # CDP events may trail requestfailed
                    first = errors[0]
                    # 本地 SOCKS 中转这段时间新增的上游连接失败：区分「代理连不上」和「浏览器侧失败」
                    relay = {k: v - relay_before.get(k, 0) for k, v in socks_relay.STATS.items()
                             if v > relay_before.get(k, 0)}
                    details = list(dict.fromkeys(cdp_failures))
                    if relay:
                        details.append("中转上游失败 " + "、".join(f"{k}×{n}" for k, n in relay.items()))
                    if details:
                        first = UploadRouteError(first.host, first.code, first.stage, "；".join(details)[:300])
                    raise first
                raise PreSubmissionUploadError("参考图片上传未完成（尚未提交生成）：" + errors[0])
            prepare_count = sum("/alice/resource/prepare_upload" in url and 200 <= status < 300
                                for status, url in events)
            tos_count = sum("/upload/v1/" in url and 200 <= status < 300
                            for status, url in events)
            # 缩略图出现且每个 prepare/TOS 都成功，才允许发送。
            thumb_count = await page.locator('img[alt]').count()
            # Dola 会把多张图合并成一次 prepare_upload（实测 2 张图 prepare=1、tos=2），
            # 因此 prepare 只要求至少 1 次，真正以 TOS 上传数和缩略图数为准。
            if prepare_count >= 1 and tos_count >= expected and thumb_count >= expected:
                await page.wait_for_timeout(800)
                print(f"[upload] 参考图片上传完成: {expected} 张", flush=True)
                return
            await page.wait_for_timeout(250)
        raise PreSubmissionUploadError(
            f"参考图片上传超时: prepare={prepare_count}/{expected}, "
            f"tos={tos_count}/{expected}, 页面图片={thumb_count}（页面图片数不代表上传成功）"
        )
    finally:
        page.remove_listener("response", on_response)
        page.remove_listener("requestfailed", on_request_failed)
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:
                pass
        pending = list(checks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def _gen_track(distance: float):
    """拟人轨迹：smootherstep 主行程 + 过冲回稳 + y 轴抖动。返回 [(dx,dy,dt_ms),...]"""
    steps = random.randint(45, 65)
    overshoot = random.uniform(3, 9)
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        s = 10 * t**3 - 15 * t**4 + 6 * t**5
        x = (distance + overshoot) * s
        y = random.uniform(-1.5, 1.5) if 0.1 < t < 0.95 else 0
        pts.append((x, y, random.randint(8, 22)))
    for i in range(1, random.randint(3, 5) + 1):
        pts.append((distance + overshoot * (1 - i / 5), random.uniform(-0.8, 0.8), random.randint(15, 30)))
    return pts


async def solve_slider(page, frame, attempt: int, account: str | None = None) -> bool:
    """在 bdcaptcha iframe 内识别缺口并拖动。成功返回 True。"""
    # 等两张图加载完成（naturalWidth>0），否则 scale 算错
    await frame.wait_for_selector("img", timeout=15000)
    await frame.evaluate("""async () => {
        const t0 = Date.now();
        while (Date.now() - t0 < 10000) {
            const imgs = [...document.images];
            if (imgs.length >= 2 && imgs.every(im => im.complete && im.naturalWidth > 0)) return;
            await new Promise(r => setTimeout(r, 200));
        }
        throw new Error("captcha images load timeout");
    }""")
    await page.wait_for_timeout(800)

    imgs = await frame.evaluate("""() => [...document.images].map(im => ({
        src: im.src, w: im.naturalWidth, h: im.naturalHeight,
        bw: im.getBoundingClientRect().width,
        left: im.getBoundingClientRect().left,
    }))""")
    bg = next((i for i in imgs if ".jpeg" in i["src"] or "-2." in i["src"]), None)
    piece = next((i for i in imgs if i is not bg and (".png" in i["src"] or "-1." in i["src"])), None)
    if not bg or not piece:
        print("  ✗ 未找到背景/滑块图", flush=True)
        return False

    bg_bytes = await _fetch_bytes(bg["src"], account)
    piece_bytes = await _fetch_bytes(piece["src"], account)
    Path("dbg_bg.jpg").write_bytes(bg_bytes)
    Path("dbg_piece.png").write_bytes(piece_bytes)

    gap_x, conf = find_gap_x(bg_bytes, piece_bytes)
    scale = bg["bw"] / bg["w"] if bg["w"] else 340 / 552
    distance = (gap_x - (piece["left"] - bg["left"]) / scale) * scale
    print(f"  [solve#{attempt}] gap_x={gap_x} conf={conf:.3f} scale={scale:.2f} distance={distance:.0f}px", flush=True)

    btn = frame.locator(".captcha-slider-btn")
    bb = await btn.bounding_box()
    if not bb:
        print("  ✗ 未找到拖动按钮 .captcha-slider-btn", flush=True)
        return False
    sx, sy = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
    await page.mouse.move(sx, sy)
    await page.wait_for_timeout(random.randint(150, 350))
    await page.mouse.down()
    await page.wait_for_timeout(random.randint(80, 180))
    for dx, dy, dt in _gen_track(distance):
        await page.mouse.move(sx + dx, sy + dy)
        await asyncio.sleep(dt / 1000)
    await page.wait_for_timeout(random.randint(120, 260))
    await page.mouse.up()

    for _ in range(10):
        await page.wait_for_timeout(700)
        if not find_captcha_frame(page):
            return True
    return False



_BALANCE_PATTERNS = (
    re.compile(r"(?:本日は|今日(?:还剩|剩余)?|今天).*?(\d+)\s*(?:ポイント|积分|points?)", re.I),
    re.compile(r"(?:remaining|left)\s*[:：]?\s*(\d+)\s*points?", re.I),
    re.compile(r"(?:还剩|剩余|还有)\s*(\d+)\s*(?:积分|点)", re.I),
)


def _parse_balance_texts(texts: list[str]) -> tuple[int | None, bool, str]:
    for text in texts:
        if DAILY_LIMIT_PATTERN.search(text):
            return None, True, text
    for text in texts:
        for pattern in _BALANCE_PATTERNS:
            match = pattern.search(text)
            if match:
                return int(match.group(1)), False, text
    return None, False, ""


async def _preflight_balance(page, ms_token: str, fp: str, required: int) -> dict:
    """尽力读取已知积分；未知时不误阻止新账号。"""
    try:
        result = await asyncio.wait_for(page.evaluate(
            BALANCE_JS, {"msToken": ms_token, "fp": fp}), timeout=30)
        balance, daily_limited, source = _parse_balance_texts(result.get("texts", []))
        if daily_limited:
            raise AccountLimitedError(f"账号每日生成上限: {source[:120]}")
        if balance is not None and balance < required:
            raise CreditInsufficientError(
                f"生成前积分不足: 当前 {balance}，本次至少需要 {required}（来源: {source[:120]}）"
            )
        return {"balance": balance, "source": source}
    except (AccountLimitedError, CreditInsufficientError):
        raise
    except Exception as e:
        print(f"  余额预检未知（继续提交，不误拦截）: {str(e)[:120]}", flush=True)
        return {"balance": None, "source": ""}


async def poll_conversation(account: str, page, context, conversation_id: str,
                            timeout: int, on_poll=None, on_balance=None,
                            duration: int | None = None,
                            ratio: str | None = None, prompt: str | None = None) -> dict:
    """轮询已受理会话直到出片（不限时）；可被初次提交和服务重启恢复流程共同调用。"""
    emit_feedback(on_poll, progress="已取得上游会话，正在查询视频结果")
    cookies = await context.cookies("https://www.dola.com")
    ms_token, fp = cookie_value(cookies, "msToken"), cookie_value(cookies, "s_v_web_id")
    start = time.time()
    deadline = start + timeout  # 出片超时上限（默认 30 分钟，dola.env DOLA_VIDEO_TIMEOUT）
    last_callback = 0.0
    last_note = ""
    choice_replied = False
    failure_seen = (None, 0)
    final_seen = (None, 0)
    limit_seen = 0
    stall_key, stall_since, stall_noted, stall_hits = None, 0.0, False, 0
    failure_reply_wait = 120  # 上游报错而 AI 判「继续等待」时，同一句话最多再等这么久
    answered = set()
    nudges, last_answer_at, tried_replies = 0, 0.0, []
    import config as _config
    from dola_pool.dialogue import dola_responder
    responder = dola_responder.DialogueResponder(
        prompt=prompt, ratio=ratio, duration=duration)

    async def _answer(text):
        """在会话输入框里回一句话（回复 dola 的追问）。"""
        nonlocal last_answer_at
        box = await page.query_selector("textarea") or await page.query_selector('[contenteditable="true"]')
        if not box:
            return False
        last_answer_at = time.time()
        try:
            await box.click()
            await page.keyboard.type(text, delay=120)
            await page.wait_for_timeout(300)
            await page.keyboard.press("Enter")
            print(f"[{account}] 已回复 dola: {text}", flush=True)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[{account}] 回复 dola 失败: {str(e)[:100]}", flush=True)
            return False
    last_shape = None
    last_wait = 0
    poll_errors = 0
    first_poll = True
    from dola_pool.dialogue.upstream_reply import wait_seconds_from_reply
    while True:
        # 发送/确认已经花掉一段真实等待；第一轮立即读已有会话，不必再空等五秒。
        if not first_poll:
            await asyncio.sleep(5)
        first_poll = False
        if time.time() > deadline:
            raise TimeoutError(
                f"出片超时：{int(timeout)}s 内未出片（conversation_id={conversation_id}）"
            )
        try:
            poll = await asyncio.wait_for(page.evaluate(
                POLL_JS, {"conversationId": conversation_id, "msToken": ms_token, "fp": fp}), timeout=30)
            if poll.get("ok") is False:
                raise ConnectionError(f"上游会话查询 HTTP {poll.get('status', 'unknown')}")
        except Exception as e:
            from dola_pool.dialogue.generation_errors import UpstreamReplyError
            poll_errors += 1
            if poll_errors >= 3:
                raise UpstreamReplyError("网络失败", "连续三次查询上游会话失败；未重新提交生成，请检查账号代理后查询原会话") from e
            continue
        poll_errors = 0
        now = time.time()
        from dola_pool.dialogue.upstream_reply import reply_failure, duration_reply, start_confirm_reply
        from dola_pool.dialogue.generation_errors import UpstreamReplyError
        latest = poll.get("latestAssistant")
        latest_text = (latest or {}).get("text", "")
        # Older test doubles may only expose assistantTexts; real ordered polls never
        # fall back to historical replies when the latest turn is empty/unknown.
        texts = ([latest_text] if latest_text else []) if "latestAssistant" in poll else (poll.get("assistantTexts") or [])
        note = (latest_text if "latestAssistant" in poll else "\n".join(dict.fromkeys(poll.get("assistantTexts") or [])))[:4000]
        if on_poll and (note != last_note or now - last_callback >= 30):
            emit_feedback(on_poll, note=note or None)
            last_callback = now
            last_note = note
            wait = wait_seconds_from_reply(note) if note else 0
            if wait and wait != last_wait:
                last_wait = wait
                emit_feedback(on_poll, progress=f"已取得上游会话，dola 预计约 {max(1, round(wait / 60))} 分钟出片，正在查询视频结果")
        videos = poll.get("videos") or []
        accepted = bool(videos or poll.get("anyTool") or poll.get("anyVideoGen")
                        or wait_seconds_from_reply("\n".join(poll.get("assistantTexts") or [latest_text])))
        # ---- 新版 Dola：提交后要求 A/B/C 选择时长，不回复则永远不出片 ----
        if duration and not choice_replied and not accepted:
            joined = "\n".join(texts)
            if latest and not videos:
                reply = duration_reply(joined, duration, ratio)
                # dola 问「按 N 秒直接开始生成吗？」（时长本来就在支持范围内）→ 回确认，否则永远不出片
                confirm = None if reply else start_confirm_reply(joined, duration)
                reply = reply or confirm
                if reply:
                    box = await page.query_selector("textarea") or await page.query_selector('[contenteditable="true"]')
                    if box:
                        try:
                            await box.click()
                            await page.keyboard.type(reply, delay=120)
                            await page.wait_for_timeout(300)
                            await page.keyboard.press("Enter")
                            choice_replied = True
                            print(f"[{account}] 已回复时长选择: {reply}（{duration}s）", flush=True)
                            if confirm:
                                emit_feedback(on_poll, progress=f"dola 询问是否按 {duration} 秒直接生成，已回复确认，等待出片")
                        except Exception as e:
                            print(f"[{account}] 回复时长选择失败: {str(e)[:100]}", flush=True)
        # ---- UI 把参考图单独发成一条附件消息，dola 偶尔当成「上一轮」的图，问用不用（A）：
        # 新会话里「上一轮的图」只能是我们刚传的，确实有附件就回 A；没有就交给下面判【需要补充信息】。
        if latest and not videos and not accepted and latest.get("index") not in answered:
            from dola_pool.dialogue.upstream_reply import reference_reuse_reply
            reuse = reference_reuse_reply("\n".join(texts), poll.get("userAttachments"))
            if reuse:
                answered.add(latest.get("index"))
                if await _answer(reuse):
                    emit_feedback(on_poll, progress=f"dola 问是否使用刚上传的 {poll.get('userAttachments')} 张参考图，"
                                                    "已回复「A」（使用），等待出片")
                    continue
            # 提示词和比例参数不一致时 dola 会问「用哪个比例（A/B/C）」：按请求参数答（客户端参数为准）
            from dola_pool.dialogue.upstream_reply import ratio_choice_reply
            pick = ratio_choice_reply("\n".join(texts), prompt, ratio)
            if pick:
                answered.add(latest.get("index"))
                if await _answer(pick):
                    emit_feedback(on_poll, progress=f"dola 问用哪个画面比例，已回复「{pick}」，等待出片")
                    continue
        joined = "\n".join(texts)
        # AI 优先：回复已说完、会话里没有视频 / 工具 / 生成标记、AI 还没判过这句时，先请 AI 判断，
        # 不等 45 秒、也不先按话术判失败。失败卡片仍由程序处理；AI 判等待或请求失败时走下面的程序规则。
        if (dola_responder.ai_first() and latest and latest_text and latest.get("finished")
                and not latest.get("tools") and not accepted and latest_text not in responder.seen
                and latest.get("index") not in answered):
            from dola_pool.dialogue.upstream_reply import final_generation_failure
            if not final_generation_failure(latest, False):
                responder.context["attachments"] = poll.get("userAttachments") or 0
                emit_feedback(on_poll, progress="dola：AI 优先，正在请 AI 判断上游回复")
                decision = await responder.decide(latest_text)
                if decision and decision["action"] != "wait":
                    emit_feedback(on_poll, progress=f"dola AI 判断：{dola_responder.DECISION_ACTIONS[decision['action']]}，{decision['reason']}")
                    if decision["action"] in ("switch_account", "stop"):
                        # 程序也认出了每日上限 / 额度不足：用程序的错误，保留锁号和换号规则
                        if (poll.get("assistantCount") == 1
                                and (DAILY_LIMIT_PATTERN.search(joined) or FREE_LIMIT_REPLY.search(joined))):
                            raise AccountLimitedError(f"账号每日生成上限: {joined[:1000]}")
                        if reply_failure(joined) == "额度不足":
                            raise CreditError(f"额度不足: {joined[:1000]}")
                    reply = dola_responder.decision_reply(decision, latest_text)
                    if reply and await _answer(reply):
                        tried_replies.append(f"AI 代答：{reply}")
                        answered.add(latest.get("index"))
                        emit_feedback(on_poll, progress=f"dola 未开始生成，已 AI 代答：{reply[:60]}，等待开始生成")
                        stall_key = None
                        continue
                elif decision:
                    emit_feedback(on_poll, progress=f"dola AI 判断：继续等待，{decision['reason']}；改用程序规则核对")
                elif responder.last_error:
                    emit_feedback(on_poll, progress=f"dola：AI 判断失败（{responder.last_error[:80]}），改用程序规则")
        category = None
        if not videos and (joined or latest):
            category = reply_failure(joined)
            if DAILY_LIMIT_PATTERN.search(joined) or FREE_LIMIT_REPLY.search(joined):
                # 定论条件：它是会话里唯一一条助手回复、已结束、没有生成卡片，并连续两轮不变。
                # 10-28 acc148「上限提示后仍出片」：提示词被换行拆成两条，第一条已被接单生成，
                # 第二条才收到上限提示 —— 视频属于更早那条回复。会话里只有这一条回复时，
                # 没有任何生成在进行，换号重提不会重复出片。
                if "latestAssistant" not in poll:
                    raise AccountLimitedError(f"账号每日生成上限: {joined[:1000]}")
                if (poll.get("assistantCount") == 1 and latest.get("finished")
                        and not latest.get("tools")):
                    limit_seen += 1
                    if limit_seen >= 2:
                        raise AccountLimitedError(f"账号每日生成上限: {joined[:1000]}")
                    continue
            limit_seen = 0
            if category == "额度不足":
                raise CreditError(f"额度不足: {joined[:1000]}")
            from dola_pool.dialogue.upstream_reply import final_generation_failure
            final = final_generation_failure(latest, bool(videos))
            if final:
                # The failed card must be the same latest message on two polls.
                key = ((latest or {}).get("index"), final["code"])
                final_seen = (key, final_seen[1] + 1 if final_seen[0] == key else 1)
                if final_seen[1] >= 2:
                    from dola_pool.dialogue.generation_errors import UpstreamGenerationFailed
                    raise UpstreamGenerationFailed(
                        final["category"], final["text"] or joined, code=final["code"],
                        conversation_id=conversation_id, retryable=final["retryable"],
                        not_charged=final["not_charged"])
                continue
            final_seen = (None, 0)
            if category:
                previous, hits = failure_seen
                failure_seen = (joined, hits + 1 if previous == joined else 1)
                nudgeable = ((category == "需要补充信息" and nudges < dola_responder.GENERIC_LIMIT)
                             or (category in {"需要补充信息", "网络失败", "上游生成失败"}
                                 and not accepted and dola_responder.enabled()))
                if failure_seen[1] >= 2 and not nudgeable:
                    # 记下会话里有没有开始生成（生成卡片 / 生成标记）：没开始的肖像拒绝才允许换号重提
                    started = bool(videos or poll.get("anyTool") or poll.get("anyVideoGen"))
                    raise UpstreamReplyError(category, joined, generation_started=started)
            else:
                failure_seen = (None, 0)
            balance, _, source = _parse_balance_texts(texts)
            if balance is not None and on_balance:
                on_balance(balance, source)
        else:
            failure_seen = (None, 0)
        if latest:
            shape = (latest.get("index"), bool(latest.get("finished")),
                     tuple(t.get("status") for t in latest.get("tools") or []), bool(latest.get("videoGen")),
                     bool(latest.get("clarifying")), bool(poll.get("anyTool")), bool(poll.get("anyVideoGen")),
                     len(videos))
            if shape != last_shape:
                last_shape = shape
                print(f"[{account}] 上游最新回复 idx={shape[0]} finished={shape[1]} tools={list(shape[2])} "
                      f"videoGen={shape[3]} clarifying={shape[4]} anyTool={shape[5]} anyVideoGen={shape[6]} "
                      f"videos={shape[7]}: {latest_text[:80]!r}", flush=True)
        # ---- 兜底：dola 在等我们答话（认不出的追问）就别空等到出片超时。
        # 2026-10-31 实测链：受理消息带 has_video_gen=1（之后才在新消息里挂生成卡片），
        # 追问带 is_creation_clarifying=1。会话里任何一条受理过 / 有卡片 / 报过预计时间，就绝不判卡住。
        #   - 追问标记 + 已说完 + 连续两轮不变 → 立即结束；
        #   - 没有标记、但同样「说完了却没开始生成」持续 STALL_REPLY_SECONDS → 结束。
        # 没开始生成就没扣点；结束时给出 dola 原话，不替客户乱答。
        waiting = (_config.STALL_REPLY_SECONDS > 0 and latest and latest_text and latest.get("finished")
                   and not latest.get("tools") and not accepted)
        if waiting:
            key = (latest.get("index"), latest_text)
            if key != stall_key:
                stall_key, stall_since, stall_noted, stall_hits = key, now, False, 0
            stall_hits += 1
            # dola 在等答话：带追问标记连续两轮，或没标记但说完后 45 秒不动。不再逐句识别话术——
            # 开启 AI 时先判断动作；未配置或调用失败时，最多发两次通用回复。
            # 「已经生成过了」（dola 跨会话记忆）不会自己开工，认出来就直接回，不必等 45 秒
            asking = ((latest.get("clarifying") and stall_hits >= 2) or now - stall_since >= 45
                      or (category in {"网络失败", "上游生成失败"} and stall_hits >= 2)
                      or (dola_responder.says_already_generated(latest_text)
                          and latest.get("index") not in answered))
            if asking:
                reply, how = None, ""
                if dola_responder.enabled():
                    responder.context["attachments"] = poll.get("userAttachments") or 0
                    emit_feedback(on_poll, progress="dola：正在请 AI 判断上游回复")
                    decision = await responder.decide(latest_text)
                    if decision:
                        emit_feedback(on_poll, progress=f"dola AI 判断：{dola_responder.DECISION_ACTIONS[decision['action']]}，{decision['reason']}")
                        reply, how = dola_responder.decision_reply(decision, latest_text), "AI 代答"
                        if decision["action"] == "wait":
                            # 2026-12-03 video_81deb2a133：「エラーが発生しました」后 AI 判了等待，同一句话
                            # 之后只回「已处理此条回复」，一直等到 30 分钟超时。通用报错不会自己恢复：
                            # 判等待后同一句话再停 failure_reply_wait 秒仍没开始生成，就结束换号。
                            if (category in {"网络失败", "上游生成失败"}
                                    and now - stall_since >= failure_reply_wait):
                                started = bool(videos or poll.get("anyTool") or poll.get("anyVideoGen"))
                                raise UpstreamReplyError(category, latest_text, generation_started=started)
                            continue
                if not reply and category in {"网络失败", "上游生成失败"}:
                    raise UpstreamReplyError(category, latest_text, generation_started=False)
                if not reply and nudges < dola_responder.GENERIC_LIMIT:
                    reply, how = dola_responder.generic_reply(ratio, duration, poll.get("userAttachments"), nudges,
                                                              latest_text), "通用回复"
                    nudges += 1
                if reply and await _answer(reply):
                    tried_replies.append(f"{how}：{reply}")
                    answered.add(latest.get("index"))
                    emit_feedback(on_poll, progress=f"dola 在追问，已{how}：{reply[:60]}，等待开始生成")
                    stall_key = None
                    continue
                raise UpstreamReplyError(
                    "上游在等待回复",
                    f"dola 在追问、等待答复（尚未开始生成，未扣点），已尝试 {len(tried_replies)} 次自动回复仍未开始："
                    f"{latest_text[:1200]}" + (f"（最后一次回复：{tried_replies[-1][:120]}）" if tried_replies else ""))
            if not stall_noted and now - stall_since >= 30:
                stall_noted = True
                emit_feedback(on_poll, progress="dola 已回复但没有开始生成，可能在等答复，正在自动回复")
        else:
            stall_key = None
            if (last_answer_at and not accepted and not videos and not latest
                    and now - last_answer_at > max(150, _config.STALL_REPLY_SECONDS)):
                raise UpstreamReplyError(
                    "上游在等待回复",
                    f"自动回复后 {int(now - last_answer_at)} 秒 dola 没有任何回应（尚未开始生成，未扣点）："
                    + (tried_replies[-1][:160] if tried_replies else ""))
        if videos:
            emit_feedback(on_poll, progress="上游已返回视频，正在获取下载地址")
            video_models = poll.get("videoModels", [])
            vm_str = video_models[0] if video_models else ""
            # 优先用 fallback_api 的 H.264 original 高码率源（约 3Mbps），
            # 失败再回退默认 bytevc1 低码率源。
            hi = await fetch_higher_bitrate_url(vm_str, account)
            from dola_pool.media import video_link
            if hi and video_link.enabled():
                probe = await asyncio.to_thread(video_link.probe_direct, hi)
                if probe:
                    # 直链交付：不下载到服务器，由 /v/<任务>.mp4 302 到上游
                    emit_feedback(on_poll, progress="视频已生成，直链交付（不经服务器下载）")
                    print(f"[{account}] 出片! 直链交付（不下载）", flush=True)
                    return {"video_url": hi, "local_path": "", "delivery": "link",
                            "video_model": vm_str, "video_size": probe["size"],
                            "link_expires_at": probe["expires_at"],
                            "conversation_id": conversation_id, "account": account}
                print(f"[{account}] 上游直链服务器直连不可用，改为下载", flush=True)
            url = hi or extract_unwatermarked_url(vm_str, videos[0])
            print(f"[{account}] 出片! 下载中（高码率优先）...", flush=True)
            emit_feedback(on_poll, progress="视频已生成，正在下载到服务器")
            local = await _download(url, account)
            emit_feedback(on_poll, progress="视频已下载，正在完成本地处理")
            print(f"[{account}] 已下载 {local}（{local.stat().st_size / 1e6:.1f} MB）", flush=True)
            return {"video_url": url, "local_path": str(local),
                    "conversation_id": conversation_id, "account": account}
        print(f"  ...生成中（{int(time.time() - start)}s）", flush=True)


def single_line_prompt(prompt: str) -> str:
    """The composer sends on Enter: a newline typed as a key press submits the message early.

    2026-10-29: the AI-source note joined to the prompt with a blank line went out as its
    own message; Dola answered both halves with a JSON plan (710082041) and never generated.
    Prompts that carry their own line breaks were split the same way.
    """
    return re.sub(r"\s*[\r\n]+\s*", " ", prompt or "").strip()


async def type_prompt(page, prompt: str, delay: int = 40) -> None:
    # 逐字输入仍用真实按键（React 输入框靠键盘事件同步状态）；100ms/字时 300 多字的剧本要打
    # 30 多秒，所以调快到 40ms。换行一律换成空格，否则回车会把半截提示词提前发出去。
    await page.keyboard.type(single_line_prompt(prompt), delay=delay)


async def _active_home_tab(page, text_pattern) -> bool:
    """Recognize the selected home tab across old and current Dola markup.

    The previous UI put data-active on the selected button.  The current
    public home uses the ``v4-home-active`` class and no ARIA selected state.
    Keep the semantic variants as well so a class rename is not the only
    signal we understand.
    """
    for selector in (
        "button.v4-home-active",
        'button[data-active="true"]',
        '[role="tab"][aria-selected="true"]',
        'button[aria-selected="true"]',
        'button[aria-pressed="true"]',
    ):
        try:
            loc = page.locator(selector).filter(has_text=text_pattern).filter(visible=True)
            if await loc.count():
                return True
        except Exception:
            continue
    return False


async def leave_work_tab(page, account: str) -> bool:
    """Switch the home page from ワーク back to チャット; True when a switch was made.

    2026-12-03 acc136: the home page opened on the ワーク tab, which has no 動画を作成
    entry, so both clicks found nothing. Dola resets the tab to ワーク on every load (a
    reload after switching showed ワーク again), so this runs before every click.
    """
    try:
        work_active = await _active_home_tab(page, HOME_WORK_TAB)
        chat_active = await _active_home_tab(page, HOME_CHAT_TAB)
        if chat_active and not work_active:
            return False
        chat = page.locator("button").filter(has_text=HOME_CHAT_TAB).filter(visible=True)
        # With a known Work selection always switch. If a future frontend
        # removes every selection marker, try the uniquely named home Chat
        # control rather than silently remaining in Work; this happens before
        # any upload or submission and does not touch account identity.
        if not work_active and not await chat.count():
            return False
        await chat.first.click(timeout=5000)
    except Exception as exc:
        # 首页可能只是主线程忙，常规动作性等待超时并不代表点击一定没有生效。
        # 仅在提交前尝试一次有界的页面内点击，再以选中状态确认，绝不猜成功。
        try:
            await asyncio.wait_for(
                chat.first.evaluate("(el) => el.click()"), timeout=3)
        except Exception as fallback_exc:
            print(f"[{account}] 首页切换到「チャット」失败"
                  f"（{type(exc).__name__} / {type(fallback_exc).__name__}）", flush=True)
            return False
    for _ in range(4):
        await page.wait_for_timeout(250)
        if (await _active_home_tab(page, HOME_CHAT_TAB)
                and not await _active_home_tab(page, HOME_WORK_TAB)):
            print(f"[{account}] 首页已切到「チャット」", flush=True)
            return True
        if not await _active_home_tab(page, HOME_WORK_TAB):
            # 未来标记改名时无法证明已选中，但原来的 Work 标记已经消失。
            # 后续以真实视频入口和参数栏作为最终就绪判据。
            print(f"[{account}] 已点击首页「チャット」，等待入口就绪", flush=True)
            return True
    print(f"[{account}] 已点击首页「チャット」，但页面仍停在「ワーク」", flush=True)
    return False


async def wait_for_video_entry(page, timeout_ms: int) -> bool:
    """Wait until the composer's 動画を作成 chip is visible.

    2026-12-03 acc136/acc139: the composer's skill bar rendered 10-30 s after the page
    looked ready (empty composer, no chips), longer than the 8 s click wait.
    """
    try:
        await page.locator(VIDEO_BTN).first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


async def enter_video_mode(page, account: str) -> None:
    """Click 動画を作成 and confirm the video actionbar rendered (at most two clicks)."""
    from dola_pool.automation.browser_video_params import video_mode_ready
    from dola_pool.dialogue.generation_errors import PreSubmissionParametersError
    reloaded = False
    for click in range(2):
        await leave_work_tab(page, account)
        if await _active_home_tab(page, HOME_WORK_TAB):
            # 之前会在这里等入口 30s + 15s，再报一个误导性的“没点到”。
            # 尚未上传或提交：只刷新一次（15s 上限），仍失败就明确、快速退出。
            if not reloaded:
                reloaded = True
                print(f"[{account}] 首页切换未生效，尚未提交，刷新首页重试一次", flush=True)
                try:
                    await page.goto("https://www.dola.com/chat", timeout=15000,
                                    wait_until="domcontentloaded")
                    await page.wait_for_timeout(1000)
                    await dismiss_popups(page)
                    await leave_work_tab(page, account)
                except Exception as exc:
                    raise PreSubmissionParametersError(
                        f"页面仍停在「ワーク」，刷新首页失败（{type(exc).__name__}），"
                        "尚未上传参考图或提交生成") from exc
            if await _active_home_tab(page, HOME_WORK_TAB):
                raise PreSubmissionParametersError(
                    "页面仍停在「ワーク」且未能切换到「チャット」，"
                    "尚未上传参考图或提交生成")
        entry_seen = await wait_for_video_entry(page, VIDEO_ENTRY_WAIT_MS if click == 0 else 15000)
        try:
            await page.click(VIDEO_BTN, timeout=8000)
        except Exception:
            entry = page.get_by_text("動画を作成", exact=False).first
            if await entry.count():
                await entry.evaluate("(el) => el.click()")
        await page.wait_for_timeout(1500)
        # A click is not enough: in plain chat mode images still upload, but the
        # model/params controls never appear and the prompt is not a video job.
        if await video_mode_ready(page, 10000):
            return
        if click:
            why = ("点击「動画を作成」后找不到模型按钮和参数入口" if entry_seen
                   else "输入框下方一直没有出现「動画を作成」入口")
            raise PreSubmissionParametersError(
                f"页面未进入视频创作模式（{why}），尚未上传参考图或提交生成")
        print(f"[{account}] 点击「動画を作成」后未进入视频模式，重试一次", flush=True)
        await dismiss_popups(page)


async def _select_video_model(page, account: str, model_key: str) -> None:
    """Select the requested Dola model when the page exposes its model menu."""
    from dola_pool.automation.browser_video_params import MODEL_BUTTON

    try:
        current_model = None
        for label in ("モデル 2.0高速", "モデル 2.5"):
            loc = page.get_by_text(label, exact=True).first
            if await loc.count() and await loc.is_visible():
                current_model = loc
                break
        if current_model is None:
            current_model = page.get_by_role("button", name=MODEL_BUTTON).first
        if not await current_model.count():
            raise RuntimeError("没有模型按钮")
        try:
            await current_model.click(timeout=5000)
        except Exception:
            await current_model.evaluate("(el) => el.click()", timeout=3000)
        await page.wait_for_timeout(500)
        options = (("Dreamina Seedance 2.5",)
                   if model_key == "seedance_v2.5"
                   else ("Dreamina Seedance 2.0高速", "Dreamina Seedance 2.0", "Seedance2.0Fast"))
        selected = False
        for option_text in options:
            loc = page.get_by_text(option_text, exact=False).first
            if await loc.count() and await loc.is_visible():
                try:
                    await loc.click(timeout=5000)
                except Exception:
                    await loc.evaluate("(el) => el.click()")
                    await page.wait_for_timeout(300)
                selected = True
                break
        if not selected:
            print(f"  (未找到模型选项，用 Dola 默认: {model_key})", flush=True)
        await page.wait_for_timeout(500)
    except Exception as exc:
        print(f"[{account}] 设置模型失败，用 Dola 默认 {model_key}（{type(exc).__name__}）", flush=True)


async def confirm_video_parameters_with_retry(page, account: str, model_key: str,
                                              duration: int, ratio: str | None,
                                              on_poll=None,
                                              reference_image_paths: list[str] | None = None) -> None:
    """Retry a timed-out parameter panel once on the same account before submission."""
    from dola_pool.automation.browser_video_params import select_video_parameters
    from dola_pool.dialogue.generation_errors import (PreSubmissionParameterTimeout, PreSubmissionParametersError,
                                   PreSubmissionUploadError)

    async def select_model_and_parameters():
        await _select_video_model(page, account, model_key)
        await select_video_parameters(page, duration, ratio)

    try:
        await select_model_and_parameters()
        return
    except PreSubmissionParameterTimeout:
        emit_feedback(on_poll, progress=f"{account} 参数面板响应超时，刷新同账号页面后重试（尚未提交生成）")

    try:
        await page.goto("https://www.dola.com/chat", timeout=60000, wait_until="domcontentloaded")
        await page.wait_for_timeout(1500)
        raise_if_region_restricted(page, account)
        await dismiss_popups(page)
        if await is_logged_out(page):
            raise LoginExpiredError(f"{account} 参数面板恢复时登录态失效，请重新登录该账号")
        await enter_video_mode(page, account)
        if reference_image_paths:
            await upload_with_retry(page, account, reference_image_paths, on_poll)
        await select_model_and_parameters()
    except PreSubmissionParameterTimeout as exc:
        raise PreSubmissionParameterTimeout(
            f"{account} 参数面板刷新后重试仍超时，尚未提交生成：{exc}") from None
    except PreSubmissionUploadError:
        raise
    except (PreSubmissionParametersError, LoginExpiredError):
        raise
    except Exception as exc:
        raise PreSubmissionParametersError(
            f"{account} 参数面板刷新恢复失败，尚未提交生成（{type(exc).__name__}）") from None


async def upload_with_retry(page, account: str, image_paths: list[str], on_poll=None) -> None:
    """Upload references; on a pre-submission failure reload and retry on the same account.

    Proxy links drop 20-40% of single connections (2026-10-29 probes), and one upload
    needs prepare/Apply/TOS/Commit. A reload is far cheaper than switching accounts
    (new browser + ~22s login check), clears the attachment stuck at 0% (screenshot
    verified), and nothing has been submitted, so it cannot duplicate a generation.
    """
    from dola_pool.network.account_transport import redact_error
    from dola_pool.dialogue.generation_errors import PreSubmissionUploadError
    tries = 1 + config.UPLOAD_RETRIES
    for upload_try in range(1, tries + 1):
        emit_feedback(on_poll, progress="正在上传参考图（尚未提交生成）" if upload_try == 1
                      else f"正在重新上传参考图（第 {upload_try}/{tries} 次，尚未提交生成）")
        try:
            await attach_reference_images(page, image_paths)
            return
        except PreSubmissionUploadError as exc:
            if upload_try == tries:
                raise
            emit_feedback(on_poll, progress=f"{redact_error(exc)[:200]}；刷新页面后同号重试上传")
        await page.goto("https://www.dola.com/chat", timeout=60000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        await dismiss_popups(page)
        raise_if_region_restricted(page, account)
        if await is_logged_out(page):
            raise LoginExpiredError(f"{account} 重新上传前页面出现登录入口，请重新登录该账号")
        await enter_video_mode(page, account)


async def resume_video(account: str, conversation_id: str, timeout: int,
                       on_poll=None, on_balance=None, duration: int | None = None,
                       ratio: str | None = None) -> dict:
    """服务重启后恢复一个已受理会话，不重新发送 prompt。"""
    async with async_playwright() as p:
        context = await launch_account_context(p, account, headless=False, use_extension=True)
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(f"https://www.dola.com/chat/{conversation_id}",
                            timeout=60000, wait_until="domcontentloaded")
            await page.wait_for_timeout(5000)
            await dismiss_popups(page)
            await ensure_login_stable(page, account)
            return await poll_conversation(
                account, page, context, conversation_id, timeout, on_poll, on_balance,
                duration, ratio)
        finally:
            await context.close()


async def generate_video(account: str, prompt: str, ratio: str = None,
                         duration: int = None, timeout: int = None,
                         model: str = "seedance_v2.0", use_extension: bool = True,
                         on_conversation_id=None, on_poll=None, on_balance=None,
                         reference_image_paths: list[str] | None = None,
                         on_retry=None, browser_runtime: str = "patchright") -> dict:
    """完整出片流程（UI 流）。返回 {"video_url","local_path","conversation_id","account"}。

    ratio/duration: None = 用 UI 默认（当前默认 10s）。
    异常：RiskControlError（滑块 3 次不过）、CreditError（额度不足）。出片轮询不限时。
    仅在页面没有明确拒绝或确认会话时报告提交结果未确认，不自动改用其他浏览器重发。
    browser_runtime="cloak" 是管理员显式选择的首次提交诊断：用临时 CloakBrowser
    profile 启动一次，不自动回退到 Patchright，也不在失败后重放。
    """
    timeout = timeout or config.VIDEO_TIMEOUT
    model_key = model.lower().replace("-", "_")
    if model_key in ("seedance_2.5", "seedance_v2.5", "seedance_25", "seedance_v25"):
        model_key = "seedance_v2.5"
    elif model_key in ("seedance_2.0", "seedance_v2.0", "seedance_20", "seedance_v20",
                       "seedance_2.0_fast", "seedance_v2.0_fast"):
        model_key = "seedance_v2.0"         # dola 网页上叫 Seedance 2.0 Fast
    else:
        raise ValueError(f"不支持的模型: {model}（当前支持 seedance-2.0-fast / seedance-2.5）")
    if duration is not None and duration not in (5, 10, 15, 30):
        raise ValueError("Dola 当前支持 5/10/15 秒和扩展注入的 30 秒")
    if duration == 30 and not use_extension:
        raise ValueError("30 秒生成需要启用 Dola30 扩展")
    if browser_runtime not in ("patchright", "cloak"):
        raise ValueError(f"不支持的浏览器诊断运行时: {browser_runtime}")
    if browser_runtime == "cloak":
        if duration == 30:
            raise PreSubmissionParametersError("CloakBrowser 诊断仅支持 5/10/15 秒；尚未提交生成")
        if reference_image_paths:
            raise PreSubmissionParametersError("CloakBrowser 诊断暂未验证参考图上传；尚未提交生成")
        reason = cloak_retry.runtime_unavailable_reason(account, duration)
        if reason:
            raise PreSubmissionParametersError(f"CloakBrowser 诊断无法启动：{reason}；尚未提交生成")
    # 30 秒视频（尤其 Seedance 2.5）页面会明确提示约 15 分钟，不能沿用 5 分钟默认值。
    if duration == 30:
        timeout = max(timeout, 1800)
    if reference_image_paths:
        timeout = max(timeout, config.REFERENCE_VIDEO_TIMEOUT)
    args = (account, prompt, ratio, duration, timeout, model_key,
            on_conversation_id, on_poll, on_balance, reference_image_paths, browser_runtime)
    if browser_runtime == "cloak":
        print(f"[{account}] 显式诊断：使用隔离 CloakBrowser 首次提交（不自动重试）", flush=True)
        async with cloak_retry.cloak_context(account, use_extension=False) as context:
            return await _submit_and_poll(context, *args)
    try:
        async with async_playwright() as p:
            context = await launch_account_context(
                p, account, headless=False if use_extension else None,
                use_extension=use_extension)
            try:
                return await _submit_and_poll(context, *args)
            finally:
                await context.close()
    except SubmitRejectedError:
        # Never replay a generation request after any explicit upstream rejection.
        raise


async def _submit_and_poll(context, account, prompt, ratio, duration, timeout, model_key,
                           on_conversation_id, on_poll, on_balance, reference_image_paths,
                           browser_runtime: str = "patchright") -> dict:
    """在已打开的浏览器里发送并等出片；浏览器由调用方关闭。"""
    replies = None
    page = None
    login_evidence = None
    runtime_label = "CloakBrowser 诊断" if browser_runtime == "cloak" else "Patchright"
    try:
        emit_feedback(on_poll, progress=f"正在通过 {runtime_label} 检查登录态（首次提交）")
        page = context.pages[0] if context.pages else await context.new_page()
        if hasattr(page, "on") and hasattr(page, "remove_listener"):
            from dola_pool.identity.login_verification import LoginEvidence
            login_evidence = LoginEvidence(page)
            login_evidence.start()
        await page.goto("https://www.dola.com/chat", timeout=60000, wait_until="domcontentloaded")
        # 不再先盲等五秒。后续每两秒的稳定检查会覆盖页面渲染；只有 cookie
        # 与第一方成功登录回包同时成立时提前结束，否则保留原最长等待。
        await page.wait_for_timeout(1500)
        raise_if_region_restricted(page, account)
        await dismiss_popups(page)
        cookies = await context.cookies("https://www.dola.com")
        await ensure_login_stable(
            page, account, evidence=login_evidence,
            has_session=bool(cookie_value(cookies, "sessionid")))
        if login_evidence is not None:
            await login_evidence.close()
            login_evidence = None
        cookies = await context.cookies("https://www.dola.com")
        ms_token, fp = cookie_value(cookies, "msToken"), cookie_value(cookies, "s_v_web_id")
        emit_feedback(on_poll, progress="登录检查完成，正在检查额度")
        await _preflight_balance(page, ms_token, fp, config.VIDEO_REQUIRED_POINTS)

        # ---- UI 发送 ----
        await enter_video_mode(page, account)
        if reference_image_paths:
            await upload_with_retry(page, account, reference_image_paths, on_poll)
        # Confirm both settings in the current combined slider panel (or legacy UI).
        emit_feedback(on_poll, progress="正在确认视频模型、时长和比例（尚未提交生成）")
        await confirm_video_parameters_with_retry(
            page, account, model_key, duration, ratio, on_poll, reference_image_paths)
        await dismiss_popups(page)
        box = await page.query_selector("textarea") or await page.query_selector('[contenteditable="true"]')
        try:
            await box.click()
        except Exception:
            await box.evaluate("(el) => el.focus()")
        emit_feedback(on_poll, progress=f"正在输入提示词（{len(prompt)} 字，尚未提交生成）")
        await type_prompt(page, prompt)
        await page.wait_for_timeout(300)
        # 被 710022002 拒绝时页面会自己调退出登录，放行就真掉线（工作模式同样拦截）。
        # 只在发送前才装：发送前的掉线仍按原逻辑由 ensure_login_stable 识别。
        logouts: list[str] = []

        async def stop_logout(route):
            if route.request.resource_type in ("xhr", "fetch", "document"):
                logouts.append(urlsplit(route.request.url).path)
                await route.abort()
            else:
                await route.continue_()
        await context.route(re.compile(r"logout", re.I), stop_logout)

        def raise_if_rejected():
            if logouts:
                explicit = getattr(replies, "last_explicit_error", "") if replies else ""
                if explicit:
                    message = _confirmed_rejection(explicit)
                    if message:
                        print(f"[{account}] {message[:180]}，退出登录请求已拦下", flush=True)
                    if getattr(replies, "last_explicit_error_kind", "") == "rejected":
                        emit_feedback(on_poll, progress=f"上游明确拒绝（{message[:180]}）；已拦截退出登录，本次不重试")
                        raise SubmitRejectedError(message)
                    raise SubmissionUnconfirmedError(
                        f"提交结果未确认：{message or '收到无法归类的上游错误回执'}。"
                        "为避免重复生成，已停止自动重试。")
                if replies and getattr(replies, "acknowledged", lambda: False)():
                    return
                print(f"[{account}] 提交后页面请求退出登录（{logouts[0]}），没有明确上游拒绝回执", flush=True)
                raise SubmissionUnconfirmedError(UNCONFIRMED_SUBMISSION_NOTE)

        replies = BrowserReplies(page, on_poll)
        replies.start()
        await page.keyboard.press("Enter")
        emit_feedback(on_poll, progress="已发送生成请求，等待上游会话确认")
        print(f"[{account}] UI 已发送: {prompt[:40]}", flush=True)
        await replies.settle(2.0)
        raise_if_rejected()

        # ---- 滑块求解（最多 3 次）----
        solved_or_absent = False
        conv_id = ""
        for attempt in range(1, 4):
            frame = None
            # 以更细的间隔同时观察滑块和会话 URL；成功会话已出现就无需把
            # 剩余固定等待走完。窗口仍为原来的 20 秒，迟到的滑块不会被跳过。
            for _ in range(80):
                await page.wait_for_timeout(250)
                raise_if_rejected()
                frame = find_captcha_frame(page)
                if frame:
                    break
                tail = page.url.rstrip("/").split("/")[-1]
                if tail.isdigit():
                    conv_id = tail
                    break
            if conv_id:
                break
            if not frame:
                solved_or_absent = True
                break
            print(f"[{account}] 滑块出现，第 {attempt} 次求解...", flush=True)
            if await solve_slider(page, frame, attempt, account):
                print(f"[{account}] 滑块通过 ✓", flush=True)
                await page.wait_for_timeout(3000)  # 等前端自动重试提交
                solved_or_absent = True
                break
            print(f"[{account}] 滑块未过，等刷新重试", flush=True)
        if not solved_or_absent and not conv_id:
            raise RiskControlError("滑块 3 次未通过")

        # ---- 等真实 conversation_id（URL 从 local_x 变成数字 id）----
        for _ in range(30 if not conv_id else 0):
            await page.wait_for_timeout(1000)
            raise_if_rejected()
            if await is_logged_out(page):
                if getattr(replies, "acknowledged", lambda: False)():
                    raise SubmissionUnconfirmedError(UNCONFIRMED_SUBMISSION_NOTE)
                raise LoginExpiredError(
                    f"{account} 登录态失效（发送后页面出现登录入口），请重新登录该账号")
            tail = page.url.rstrip("/").split("/")[-1]
            if tail.isdigit():
                conv_id = tail
                break
        if not conv_id:
            raise_if_rejected()
            explicit_raw = getattr(replies, "last_explicit_error", "")
            explicit = _confirmed_rejection(explicit_raw)
            if explicit and getattr(replies, "last_explicit_error_kind", "") == "rejected":
                print(f"[{account}] {explicit[:180]}", flush=True)
                emit_feedback(on_poll, progress=f"上游明确拒绝（{explicit[:180]}）；未取得会话，本次不重试")
                raise SubmitRejectedError(explicit)
            unsent = await replies.unsent_reason()
            if unsent:
                print(f"[{account}] 发送后 30s 没有会话，且{unsent} → 判为消息没发出去", flush=True)
                raise SendFailedError(f"Dola 显示消息发送失败（{unsent}），未提交生成")
            raise SubmissionUnconfirmedError(
                "提交结果未确认：请求已发出，但 30 秒内没有取得 Dola 会话或明确拒绝回执。"
                "为避免重复生成，已停止自动重试，请先核查任务记录。")
        print(f"[{account}] conversation_id={conv_id}，轮询出片...", flush=True)

        deadline = time.time() + timeout
        if on_conversation_id:
            on_conversation_id(account, conv_id, deadline)
        return await poll_conversation(
            account, page, context, conv_id, timeout, on_poll, on_balance,
            duration, ratio, prompt=prompt)
    except Exception:
        if page is not None:
            shot = await _save_submission_failure_shot(account, page, browser_runtime)
            if shot:
                print(f"[{account}] 失败现场已保存: {Path(shot).name}", flush=True)
                emit_feedback(on_poll, progress=f"已保存失败现场截图：{Path(shot).name}")
        raise
    finally:
        if login_evidence is not None:
            await login_evidence.close()
        if replies is not None:
            await replies.close()


async def _main():
    account = sys.argv[1] if len(sys.argv) > 1 else "acc1"
    prompt = sys.argv[2] if len(sys.argv) > 2 else "一只橘猫在窗台上打盹，阳光洒进来"
    ratio = sys.argv[3] if len(sys.argv) > 3 else None
    duration = int(sys.argv[4]) if len(sys.argv) > 4 else None
    model = sys.argv[5] if len(sys.argv) > 5 else "seedance_v2.0"
    result = await generate_video(account, prompt, ratio, duration, model=model)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except Exception:
        import traceback
        traceback.print_exc()
