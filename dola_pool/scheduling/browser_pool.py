"""统一调度纯 API、浏览器和工作模式的生成任务。

账号互斥和并发限制由进程管理，账号状态与用量保存在 pool_usage.db。
分组规则见 groups，额度和重置时间见 quota。
"""
import asyncio
import logging
import re
import shutil
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

import config
from dola_pool.identity import cred_store
from dola_pool.automation.video_worker_ui import (
    AccountLimitedError,
    CreditInsufficientError,
    LoginExpiredError,
    RiskControlError,
    SendFailedError,
    SubmissionUnconfirmedError,
    generate_video,
    resume_video,
)
from dola_pool.core import service_state
from dola_pool.dialogue import dola_responder, failure_text, upstream_error
from dola_pool.dialogue.generation_errors import (
    AIAccountUnavailableError,
    CreditError,
    OfficialDeliveryError,
    PreSubmissionParametersError,
    PreSubmissionUploadError,
    RegionRestrictedError,
    UploadRouteError,
    UpstreamGenerationFailed,
    UpstreamReplyError,
    VideoSkillUnavailableError,
    WorkQuotaError,
    portrait_refusal,
)
from dola_pool.dialogue.work_reply import QUOTA_NOTE as WORK_QUOTA_NOTE
from dola_pool.dialogue.work_reply import (
    WORK_DURATION,
    WORK_LIMIT_RE,
    WORK_QUOTA_SECONDS,
    is_work_request,
    uses_work_mode,
    uses_work_pair,
    work_limit_until,
)
from dola_pool.generation import sites
from dola_pool.generation.doubao_gen import (
    DoubaoModelLockedError,
    DoubaoPlanUnavailableError,
    DoubaoQuotaError,
    looks_like_plan_unavailable,
    quota_recover_at,
)
from dola_pool.generation.pure_api_gen import (
    AbnormalNoAckError,
    ShortClipError,
    UnsupportedDurationError,
    ensure_web_playable,
    generate_pure_video,
    hello_probe,
    probe_login,
)
from dola_pool.network import proxy_store
from dola_pool.network.account_transport import diagnose_upload_route, egress_alive, redact_error
from dola_pool.scheduling.concurrency import AdjustableConcurrency
from dola_pool.scheduling.groups import ACTIVE_GROUPS as ACTIVE_GROUPS
from dola_pool.scheduling.groups import (
    DAILY_LIMIT,
    GROUP_ABNORMAL,
    GROUP_COOLING,
    GROUP_FULL,
    GROUP_HALF,
    GROUP_PENDING,
    GROUP_RISK,
    group_of,
)
from dola_pool.scheduling.groups import GROUP_BUSY as GROUP_BUSY
from dola_pool.scheduling.groups import GROUP_ORDER as GROUP_ORDER
from dola_pool.scheduling.pool import AccountConfig as _PoolAccountConfig
from dola_pool.scheduling.pool import AccountPool as _PoolEngine
from dola_pool.scheduling.quota import (
    _is_pair_duration,
    duration_cost,
    next_quota_reset_at,
    parse_quota_quote,
    reset_clock_text,
    start_need,
    usage_day,
)

try:
    from dola_pool.automation.browser import is_cloak_cookie_account
except ImportError:  # legacy test doubles / embedders that stub the old browser module
    is_cloak_cookie_account = lambda name: False
try:
    from dola_pool.automation.browser import upload_host_bypassed
except ImportError:  # 同上：测试替身里没有这个函数时按「上传走代理」处理
    upload_host_bypassed = lambda host: False

logger = logging.getLogger("dola-pool.browser_pool")

COOLDOWN_SEC = 1800  # 风控冷却 30 分钟
FAIL_COOLDOWN_SEC = 120   # 任一任务试号失败后的共享冷却：并发任务在此窗口内不再选同一账号
# 候选账号全被其他任务占用（出片中）时，没有任务时限的调用方最多等多久（秒）。
# 有任务时限（deadline）的调用方一直等到时限：一条片要几分钟，以前固定只等 15 秒，
# 能接这单的号恰好在出片时任务就被判「无可用账号」（2026-10-14 线上：2.0 的 15 秒被这样打死）。
WAIT_FREE_ACCOUNT_SEC = 15
GROUP_WAIT_STEP = 5       # 目标额度组暂时无号时的重扫步长（秒）
FAIL_STREAK_TO_ABNORMAL = 3   # 同号连续失败几次后进【异常】组（到期自动恢复）

WAIT_FREE_ACCOUNT_STEP = 2  # 等待重扫间隔（秒）

# 上游「访问频繁」类瞬时限流：只冷却一小段时间，不能按「失败」锁到次日重置。
TRANSIENT_COOLDOWN_SEC = config.TRANSIENT_COOLDOWN_SEC
TRANSIENT_THROTTLE_MARKERS = (
    "访问频繁", "710022002", "稍后重试", "服务繁忙", "系统繁忙", "请求过于频繁",
    "too many requests", "rate limit exceeded", "temporarily unavailable",
    "please try again later", "try again later",
)
# 上游明确的「当日次数用完」：等额度刷新（本地也按每日上限处理）。
DAILY_LIMIT_MARKERS = (
    "今天的生成次数已经达到上限", "今日次数已达上限", "达到每日上限",
    "每日上限", "每日次数", "daily limit",
    # 纯 API 轮询判出「额度用完」时的报错（status=quota_exceeded），以及 2026-10-13 的新话术
    "status=quota_exceeded", "免费数量用完", "免费次数用完", "免费额度用完",
)
# 账号还有额度、只是不够这一单（例如 10 秒要 4 点而当日只剩 2 点）。
# 上游原话：「本次视频生成需要消耗 N 个视频生成额度，今日剩余 M 个视频生成额度 ，无法生成该视频。」
# 注意**不能**用「剩余 0 个」/「剩余 2 个」当标记：链路播报里正常也会出现这句，
# 会把版权/内容拒稿误判成额度不足，把好号白锁到次日。
QUOTA_SHORT_MARKERS = (
    "额度不足", "积分不足", "无法生成该视频", "需要消耗",
)
# 内容/版权拒稿：与账号无关，换号也过不了，不能把号标记成失败或额度不足。
CONTENT_REFUSAL_MARKERS = (
    "版权限制", "涉及版权", "请更换输入内容", "内容违规", "违反社区",
    # 审核类拒稿的其余上游话术（2026-09-23 补：以前「肖像保护」没进这个表，
    # 被判成 other 后会把好号标成失败，且拒稿原文没人记录）。
    "肖像保护", "未认证人脸", "人脸暂不支持", "内容审核", "审核不通过",
    "不合规", "涉嫌侵权", "未授权使用",
    "copyright", "policy violation",
)
# 上游只给了短视频（例如 30 秒的请求只回 15 秒）：按「不拼接」策略换号重试，
# 属于上游行为，不该把号标记成失败/额度不足。
SHORT_CLIP_MARKERS = (
    "只给了", "不拼接",
)


def _beijing_clock(ts: float) -> str:
    """面板 / 报错里显示的恢复时刻（北京时间）。"""
    return time.strftime("%m-%d %H:%M", time.gmtime(ts + 8 * 3600)) + "（北京时间）"


def doubao_all_locked(rows: list[dict], model: str, member_only: bool, horizon: float) -> str:
    """可用豆包号都被额度锁定或因套餐拒绝暂停时返回原因，避免空转排队。

    2026-11-03：唯一的会员号 acc151「近 7 天额度已用完，预计11月5日 01:59 恢复」，
    2.5 的任务却一轮轮「稍后再来一轮」排到任务时限才失败。
    """
    usable = [a for a in rows if a.get("site") == sites.DOUBAO and a.get("scheduling", True)
              and not (member_only and a.get("tier") == "free")]
    if not usable:
        return ""
    locks, plans = [], []
    for a in usable:
        if (float(a.get("abnormal_until") or 0) > time.time()
                and looks_like_plan_unavailable(a.get("abnormal_reason") or "")):
            plans.append(f"{a['name']}（{a['abnormal_reason'][:180]}）")
            continue
        until = max(float(a.get("rate_limited_until") or 0), float(a.get("quota_blocked_until") or 0))
        if until <= horizon:
            return ""
        reason = (a.get("limit_reason") or a.get("quota_reason") or "额度已用完").replace(f"{a['name']} ", "", 1)
        locks.append(f"{a['name']}（{reason[:80]}，{_beijing_clock(until)}恢复）")
    who = "会员号" if member_only else "豆包号"
    if plans:
        return (f"能出 {model} 的{who}当前均不可用：" + "；".join(plans + locks)
                + "。请检查账号套餐或添加其他可用豆包号；本次未生成视频")
    return f"能出 {model} 的{who}额度都用完了：" + "；".join(locks) + "。尚未提交生成，未扣额度"


def _wait_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds} 秒" if seconds < 120 else f"{(seconds + 59) // 60} 分钟"


def _human_secs(seconds: float) -> str:
    """1800 → 30 分钟；7200 → 2 小时；5400 → 1.5 小时。"""
    seconds = int(seconds)
    if seconds < 3600:
        return f"{max(1, seconds // 60)} 分钟"
    hours = seconds / 3600
    return f"{int(hours)} 小时" if seconds % 3600 == 0 else f"{hours:.1f} 小时"


def classify_upstream_failure(message: str) -> str:
    """把上游失败文案归类：transient / daily / content / quota / other。"""
    blob = (message or "").lower()
    if any(marker.lower() in blob for marker in TRANSIENT_THROTTLE_MARKERS):
        return "transient"
    if any(marker.lower() in blob for marker in DAILY_LIMIT_MARKERS):
        return "daily"
    if any(marker.lower() in blob for marker in CONTENT_REFUSAL_MARKERS):
        return "content"
    if any(marker.lower() in blob for marker in SHORT_CLIP_MARKERS):
        return "short"
    if any(marker.lower() in blob for marker in QUOTA_SHORT_MARKERS):
        return "quota"
    return "other"


class AllAccountsLimitedError(RuntimeError):
    """所有已开启调度的账号都达到 Dola 每日视频上限。"""


class AllAccountsQuotaBlockedError(RuntimeError):
    """所有已开启调度的账号都已知积分不足。"""


class AllAccountsGroupEmptyError(RuntimeError):
    """目标额度组（如 seedance-2.0 需要的【满额】组）暂时没有可用账号，排队超时。"""


class BrowserPool:
    @asynccontextmanager
    async def _use_account(self, account, operation):
        lock = self._locks.setdefault(account, asyncio.Lock())
        async with lock:
            self._activities[account] = operation
            try:
                yield
            finally:
                self._activities.pop(account, None)
                self._phases.pop(account, None)

    @property
    def max_concurrency(self):
        return self.semaphore.limit

    def set_max_concurrency(self, value: int):
        self.semaphore.set_limit(value)

    def __init__(self, accounts_dir: str = "accounts", db_path: str | None = None,
                 max_concurrency: int = 1):
        if not db_path:
            db_path = config.POOL_DB_PATH
        self.accounts_dir = Path(accounts_dir)
        # 0（或负数）= 取消全局并发闸门。
        self.semaphore = AdjustableConcurrency(max_concurrency)
        self._locks: dict[str, asyncio.Lock] = {}
        self._activities = {}
        self._phases = {}
        self._upload_routes = {}
        self._work_suspect: dict[str, float] = {}   # 工作模式发出后结果不明的号 → 时间
        self._browser_probe_lock = asyncio.Lock()
        self._fail_until: dict[str, float] = {}
        self._egress_auto_rotated: dict[str, float] = {}   # 账号 -> 上次因出口不通自动换 IP 的时间
        self._fail_streak: dict[str, int] = {}   # 连续失败计数（内存，成功即清零）
        self._probe_cache: dict[str, tuple[float, dict]] = {}   # 你好探测结果缓存
        # 出口限流退避（内存）：egress -> {"until", "streak", "last", "reason"}。
        # 引擎每次 _sync_engine 都会重建，所以不能放进引擎的 _egress_unhealthy 里。
        self._egress_throttle: dict[str, dict] = {}
        # 出口上最近被限流的号：egress -> {account: 时间}（判断是号被限还是 IP 被限）
        self._egress_hits: dict[str, dict[str, float]] = {}
        # isolation_level=None（自动提交）：号池的 sqlite 连接是**多线程共用**的
        # （出片回调 on_balance、探测都在线程池里跑），sqlite3 模块的隐式事务会让
        # 两个线程的 BEGIN/COMMIT 互相踩，冒出 `cannot commit - no transaction is active`
        # 把任务判失败（2026-09-23 在并发用例里复现）。自动提交下每条语句各自原子，
        # 代码里原有的 commit() 变成无害的 no-op。
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS usage (account TEXT, day TEXT, used INTEGER, "
            "PRIMARY KEY(account, day))"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS quota_claims ("
            "task_id TEXT PRIMARY KEY, account TEXT, cost INTEGER, claimed_at REAL)"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts_meta (
                name TEXT PRIMARY KEY,
                scheduling INTEGER DEFAULT 1,
                note TEXT DEFAULT '',
                email TEXT DEFAULT '',
                created_at REAL,
                last_used_at REAL DEFAULT 0,
                login_ok INTEGER,
                login_checked_at REAL DEFAULT 0,
                cooldown_until REAL DEFAULT 0,
                rate_limited_until REAL DEFAULT 0,
                limit_reason TEXT DEFAULT '',
                quota_blocked_until REAL DEFAULT 0,
                quota_reason TEXT DEFAULT '',
                credit_balance INTEGER,
                credit_checked_at REAL DEFAULT 0,
                failed_at REAL DEFAULT 0,
                failed_reason TEXT DEFAULT '',
                weight INTEGER DEFAULT 1,
                preferred INTEGER DEFAULT 0,
                egress TEXT DEFAULT '',
                sessionid TEXT DEFAULT '',
                source TEXT DEFAULT '',
                risk_control INTEGER DEFAULT 0,
                risk_reason TEXT DEFAULT ''
            )
            """
        )
        self._conn.commit()
        # 旧库兼容：补新元数据列
        for column, definition in (
            ("email", "TEXT DEFAULT ''"),
            ("rate_limited_until", "REAL DEFAULT 0"),
            ("limit_reason", "TEXT DEFAULT ''"),
            ("quota_blocked_until", "REAL DEFAULT 0"),
            ("quota_reason", "TEXT DEFAULT ''"),
            ("credit_balance", "INTEGER"),
            ("credit_checked_at", "REAL DEFAULT 0"),
            ("failed_at", "REAL DEFAULT 0"),
            ("failed_reason", "TEXT DEFAULT ''"),
            ("weight", "INTEGER DEFAULT 1"),
            ("preferred", "INTEGER DEFAULT 0"),
            ("egress", "TEXT DEFAULT ''"),
            ("sessionid", "TEXT DEFAULT ''"),
            ("source", "TEXT DEFAULT ''"),
            ("risk_control", "INTEGER DEFAULT 0"),
            ("risk_reason", "TEXT DEFAULT ''"),
            # ---- 2026-09-23 分组大迭代新增 ----
            ("risk_since", "REAL DEFAULT 0"),          # 进风控组的时间（永久，人工恢复）
            ("abnormal_until", "REAL DEFAULT 0"),      # 异常组（5 分钟无回执）到期时间
            ("abnormal_reason", "TEXT DEFAULT ''"),
            ("activated_at", "REAL DEFAULT 0"),        # 首次激活探测通过的时间
            ("probe_ok_at", "REAL DEFAULT 0"),         # 最近一次「你好」探测通过时间
            ("probe_result", "TEXT DEFAULT ''"),       # 最近一次探测结论（面板/排障用）
            # ---- 2.1.7：号级限流暂停按连续次数递增 ----
            ("throttle_streak", "INTEGER DEFAULT 0"),  # 连续被上游限流的次数（成功即清零）
            ("throttle_last", "REAL DEFAULT 0"),       # 最近一次被限流的时间
            # ---- 2.3.0：豆包号会员档（member / free / 空=未知），决定能不能接 2.0 标准版、2.5 ----
            ("tier", "TEXT DEFAULT ''"),
            # 豆包号「AI 生成水印」设置：1 = 已关（无水印），0 = 没关，NULL = 还没读过
            ("no_watermark", "INTEGER"),
            # ---- 2.7.4：工作模式（2.0 的 15 秒）单独的额度：每号 7 天 1 条 ----
            ("work_blocked_until", "REAL DEFAULT 0"),
            ("work_block_reason", "TEXT DEFAULT ''"),
            ("doubao_account_type", "TEXT DEFAULT ''"),
        ):
            try:
                self._conn.execute(f"ALTER TABLE accounts_meta ADD COLUMN {column} {definition}")
                self._conn.commit()
            except sqlite3.OperationalError:
                pass
        # 一次性回填：老号当年验证通过的时点当作「激活时间」，免得它们被误判成【待激活】
        self._conn.execute(
            "UPDATE accounts_meta SET activated_at=COALESCE(NULLIF(login_checked_at, 0), created_at) "
            "WHERE login_ok=1 AND COALESCE(activated_at, 0)=0"
        )
        self._conn.commit()
        self._engine: _PoolEngine | None = None
        self.backfill_sources()
        for name in self.accounts:
            self.refresh_doubao_account_type(name)

    def backfill_sources(self) -> list[str]:
        """来源一栏为空的老账号补成「账号登录」：有浏览器资料、没有 cookie_state.json 的就是登录加的号。

        来源这一列是后来才有的，之前用 Google 登录加的号一直空着，面板上显示成「—」。
        Cookie 载入的号不猜：来源决定走不走纯 API，只补认得出来的这一种。
        """
        if not self.accounts_dir.exists():
            return []
        filled = []
        for row in self._conn.execute("SELECT name FROM accounts_meta WHERE COALESCE(source, '')=''").fetchall():
            root = self.accounts_dir / row["name"]
            if (root / "Default").is_dir() and not (root / "cookie_state.json").exists():
                self._conn.execute("UPDATE accounts_meta SET source='login' WHERE name=?", (row["name"],))
                filled.append(row["name"])
        self._conn.commit()
        return filled

    # ===== 账号发现/元数据 =====

    def _ensure_meta(self, name: str):
        self._conn.execute(
            "INSERT OR IGNORE INTO accounts_meta (name, created_at) VALUES (?, ?)",
            (name, time.time()),
        )
        self._conn.commit()

    @property
    def accounts(self) -> list:
        if not self.accounts_dir.exists():
            return []
        names = sorted(d.name for d in self.accounts_dir.iterdir()
                       if d.is_dir() and not d.name.startswith("."))
        for n in names:
            self._ensure_meta(n)
        return names

    def _meta(self, name: str):
        return self._conn.execute(
            "SELECT * FROM accounts_meta WHERE name=?", (name,)).fetchone()

    def find_accounts_by_email(self, email: str) -> list:
        """按邮箱（忽略大小写与首尾空格）反查已有账号名，用于添加账号时去重。"""
        norm = (email or "").strip().lower()
        if not norm:
            return []
        rows = self._conn.execute(
            "SELECT name FROM accounts_meta WHERE lower(trim(email))=?", (norm,)
        ).fetchall()
        return [r["name"] for r in rows]

    def set_sessionid(self, name: str, sessionid: str) -> None:
        self._conn.execute(
            "UPDATE accounts_meta SET sessionid=? WHERE name=?", (sessionid or "", name)
        )
        self._conn.commit()

    def set_source(self, name: str, source: str) -> None:
        """记录账号来源：login（Google） / apple（Apple 授权） / cookie（Cookie 载入）。"""
        self._conn.execute(
            "UPDATE accounts_meta SET source=? WHERE name=?", (source or "", name)
        )
        self._conn.commit()
        self.refresh_doubao_account_type(name)

    def refresh_doubao_account_type(self, name: str) -> str:
        from dola_pool.identity import doubao_account
        path = self.accounts_dir / name / "cookie_state.json"
        kind = doubao_account.from_file(path) if self.site_of(name) == sites.DOUBAO else ""
        row = self._meta(name)
        if row and row["doubao_account_type"] != kind:
            self._conn.execute("UPDATE accounts_meta SET doubao_account_type=? WHERE name=?", (kind, name))
            self._conn.commit()
        return kind

    def execution_mode_for(self, name: str, requested: str = "auto") -> str:
        """这个号实际用的执行方式。显式 chat / work 照办；auto 时豆包工作号走 work、其余走 chat。

        Dola 的 auto 不在这里展开：它看模型、时长和面板开关（uses_work_mode / uses_work_pair）。
        """
        if requested == "auto" and self.site_of(name) == sites.DOUBAO:
            return "work" if self._doubao_work_only(name) else "chat"
        return requested

    def _doubao_work_only(self, name: str) -> bool:
        """豆包工作号只有工作模式，没有普通创作入口。"""
        row = self._meta(name)
        return bool(row and row["doubao_account_type"] == "work")

    def ensure_account(self, name: str) -> None:
        """确保账号在 accounts_meta 有行（新账号打标/写邮箱前调用）。"""
        self._ensure_meta(name)

    def find_by_sessionid(self, sessionid: str) -> list:
        """按 sessionid 反查已有账号名（用于导入去重）。"""
        if not sessionid:
            return []
        rows = self._conn.execute(
            "SELECT name FROM accounts_meta WHERE sessionid=? AND sessionid<>''", (sessionid,)
        ).fetchall()
        return [r["name"] for r in rows]

    def used_today(self, account: str) -> int:
        row = self._conn.execute(
            "SELECT used FROM usage WHERE account=? AND day=?",
            (account, usage_day()),
        ).fetchone()
        return row[0] if row else 0

    def _claim(self, account: str, cost: int = 1):
        """按额度点数记账：出片/占额度事件扣除 cost 点（默认 1）。"""
        if cost <= 0:
            cost = 1
        self._conn.execute(
            "INSERT INTO usage(account, day, used) VALUES (?,?,?) "
            "ON CONFLICT(account, day) DO UPDATE SET used=used+?",
            (account, usage_day(), cost, cost),
        )
        self._conn.commit()

    def _claim_for(self, account: str, table_cost: int, result: dict | None) -> int:
        """按额度表记账（2.5 一条 2 点、2.0 一条 3 点）。

        上游回执里的「将消耗 N 个视频生成额度」是**报价**，与实际扣点不一致
        （30 秒报价 6 点、实扣 2 点），所以记账以额度表为准；表里查不到（未知模型/时长）
        才退回上游报价。上游真实余额由回执里的「今日剩余 N 个」回写校正。
        """
        quoted = int((result or {}).get("credits_used") or 0)
        segments = int((result or {}).get("pair_segments_charged") or 0)
        if segments > 1 and table_cost:
            table_cost *= segments                    # 30 秒只出了半截、补了后半段：扣了两次
        charge = table_cost or quoted or 1
        if quoted and quoted != charge:
            print(f"[pool] {account} 记账 {charge} 点（额度表）· 上游报价 {quoted} 点", flush=True)
        self._claim(account, charge)
        return charge

    def _duration_cost(self, model: str, duration: int = 0) -> int:
        """单次出片消耗的点数：只看模型，不看时长（对齐 dola-pool-cookie）。

        旧实现对白名单里查不到的 (模型, 时长) 组合默认返回 1 点，属于**少扣**：
        一旦放开任意时长，每个未登记时长都会被按 1 点记账，一个号一天能跑 4 条。
        duration 参数保留，仅为兼容既有调用方签名。
        """
        return duration_cost(model, duration)

    @staticmethod
    def _is_pair_job(duration) -> bool:
        return _is_pair_duration(duration)

    def _has_pure_candidate(self, cost: int) -> bool:
        """还有没有能接 pair 单的号：纯 API、不在冷却/风控/待激活/异常、开着调度、余额够。"""
        return any(
            a.get("group") not in self.BLOCKED_GROUPS and self._schedulable(a)
            and a["remaining"] >= cost and self.is_pure_account(a["name"])
            for a in self.list_accounts())

    # ---- 模型 → 候选额度组（2026-09-23 P2）----
    # 不派发的组：冷却（额度 ≤1）、风控（永久）、待激活（未探测）、异常（出片异常）
    BLOCKED_GROUPS = (GROUP_COOLING, GROUP_RISK, GROUP_PENDING, GROUP_ABNORMAL)

    @staticmethod
    def _quota_group(account_row: dict) -> str:
        """只按额度的分组（满额/半额/冷却），不含风控/生成中这类状态。

        面板上的 group 是"状态组"（风控/生成中优先），派发时需要的是"额度组"，
        两者分开算，免得一个正在出片的满额号被当成半额。
        """
        remaining = int(account_row.get("remaining") or 0)
        limit = int(account_row.get("limit") or config.DAILY_LIMIT or DAILY_LIMIT)
        if account_row.get("site") == sites.DOUBAO:
            return GROUP_FULL if remaining > 0 else GROUP_COOLING
        if remaining <= 1:
            return GROUP_COOLING
        if remaining < limit:
            return GROUP_HALF
        return GROUP_FULL

    def _allowed_quota_groups(self, model: str, duration: int = 0) -> tuple[str, ...]:
        """派号时按哪些额度组、什么顺序挑号。能不能接最终看「余额 ≥ 这单的价」（派号循环里校验）：

        - 贵的单（≥3 点）先用满额号，满额号没空时余额够的半额号也能接
          （2026-10-14：acc4 剩 3 点，2.0 的 15 秒正好 3 点，旧规则「只吃满额」让任务一直干等）；
        - 便宜的单先吃半额号，把满额号留给贵的单。
        """
        # 30 秒（pair）也先用满额号：万一只出了半截，满额号还有余额补后半段
        if self._duration_cost(model, duration) >= 3 or self._is_pair_job(duration):
            return (GROUP_FULL, GROUP_HALF)
        return (GROUP_HALF, GROUP_FULL)

    def _ordered_candidates(self, allowed: tuple[str, ...]) -> list:
        """按额度组优先级排序候选（2.5 先半额再满额），组内保持既有顺序（钉住 > weight > 名称）。"""
        rows = self._sorted_accounts()
        if len(allowed) < 2:
            return rows
        rank = {group: index for index, group in enumerate(allowed)}
        return sorted(rows, key=lambda a: rank.get(self._quota_group(a), len(allowed)))

    def _next_limit_reset(self) -> float:
        """下一次每日额度刷新时间（默认日本时间次日 00:00）。"""
        return next_quota_reset_at()

    def next_quota_reset_at(self) -> float:
        return next_quota_reset_at()

    def reset_daily_quotas(self) -> int:
        """每日额度重置：恢复所有被「额度不足/每日上限/失败」挡住的账号。

        风控冷却（cooldown_until）和登录态（login_ok）不动：
        前者是上游处罚窗口，后者要靠验证功能恢复。

        只重置实际存在的账号（accounts/<name> 目录）：这条 UPDATE 早先没有 WHERE，
        rowcount 会把已删除账号残留的元数据行一起算进来，面板就会出现
        「已重置 N 个账号」而实际账号数远没那么多（N = accounts_meta 的总行数）。
        """
        names = list(self.accounts)
        if not names:
            self._fail_until.clear()
            return 0
        placeholders = ",".join("?" for _ in names)
        cur = self._conn.execute(
            "UPDATE accounts_meta SET rate_limited_until=0, limit_reason='', "
            "quota_blocked_until=0, quota_reason='', "
            "credit_balance=NULL, credit_checked_at=0 "
            f"WHERE name IN ({placeholders})",
            names,
        )
        self._conn.commit()
        self._fail_until.clear()
        self._fail_streak.clear()
        return cur.rowcount

    def _clear_expired_rate_limits(self):
        now = time.time()
        self._conn.execute(
            "UPDATE accounts_meta SET rate_limited_until=0, limit_reason='', "
            "quota_blocked_until=0, quota_reason='' "
            "WHERE (rate_limited_until > 0 AND rate_limited_until <= ?) "
            "OR (quota_blocked_until > 0 AND quota_blocked_until <= ?)", (now, now))
        # 必须无条件 commit：即使一条都没命中，Python sqlite3 也已经为这条 UPDATE
        # 隐式开了写事务。不提交就把 pool_usage.db 的写锁一直攥在手里 ——
        # 之后所有写操作（建/删代理、导入 cookie、改账号元数据）都会 15s 超时
        # 报 "database is locked"。这个方法由 list_accounts() 调用，
        # 也就是「面板一打开就锁库」。
        self._conn.commit()

    def _sync_remaining(self, account: str, left: int, source: str = "") -> None:
        """按上游回执的「今日剩余 N 个」校正本地记账（只会往少里调，不会把用掉的加回来）。"""
        used = self.used_today(account)
        target = max(used, DAILY_LIMIT - max(0, int(left)))
        if target > used:
            self._claim(account, target - used)
        self._set_credit_balance(account, int(left), source)

    def _mark_quota_blocked(self, account: str, reason: str = ""):
        self._conn.execute(
            "UPDATE accounts_meta SET quota_blocked_until=?, quota_reason=?, last_used_at=? WHERE name=?",
            (self._next_limit_reset(), reason[:300], time.time(), account),
        )
        self._conn.commit()

    def same_login(self, account: str) -> list[str]:
        """和这个号同一个邮箱的其它号：登录的是同一个 Dola 用户，额度是共用的。

        2026-11-09：acc21 和 acc24 是同一个 Google 账号加了两遍，acc24 出过 15 秒后 acc21 照样被派出去，
        白等一轮「7 天上限」才换号。
        """
        row = self._meta(account)
        email = (row["email"] or "").strip().lower() if row else ""
        return [name for name in self.find_accounts_by_email(email)
                if name != account and self.site_of(name) == self.site_of(account)] if email else []

    def _duplicate_owners(self) -> dict[str, str]:
        """同站点、同邮箱只保留一个自动调度入口，不删除资料或改用户的调度开关。"""
        known, groups = set(self.accounts), {}
        rows = self._conn.execute(
            "SELECT name, email, scheduling, login_ok, created_at FROM accounts_meta "
            "WHERE trim(COALESCE(email, ''))<>''").fetchall()
        for row in rows:
            if row["name"] in known:
                key = (self.site_of(row["name"]), row["email"].strip().casefold())
                groups.setdefault(key, []).append(row)
        owners = {}
        for twins in groups.values():
            ordered = sorted(twins, key=lambda row: (not row["scheduling"], row["login_ok"] == 0,
                                                     float(row["created_at"] or 0), row["name"]))
            owners.update({row["name"]: ordered[0]["name"] for row in ordered[1:]})
        return owners

    def _mark_work_blocked(self, account: str, until: float | None, reason: str = "") -> None:
        """工作模式额度用完：只锁这个号的 15 秒，每日聊天额度照常可用。同邮箱的号一起锁。"""
        self._ensure_meta(account)
        until = until or time.time() + WORK_QUOTA_SECONDS
        self._conn.execute("UPDATE accounts_meta SET work_blocked_until=?, work_block_reason=? WHERE name=?",
                           (until, (reason or WORK_QUOTA_NOTE)[:300], account))
        for twin in self.same_login(account):
            self._conn.execute(
                "UPDATE accounts_meta SET work_blocked_until=?, work_block_reason=? "
                "WHERE name=? AND COALESCE(work_blocked_until, 0) < ?",
                (until, f"和 {account} 是同一个 Dola 账号（同邮箱），15 秒额度共用"[:300], twin, until))
        self._work_suspect.pop(account, None)
        self._conn.commit()

    def restore_work_limits(self, notes: list[tuple[str, str]]) -> list[str]:
        """按失败记录里 Dola 的原话补锁：「7 天上限…X月X日 HH:MM に再開」写明了恢复时间。

        出片成功的号由 restore_work_quota 补；这里补的是在别处用掉额度、号池只见过一次「上限」提示的号
        （旧版本没把这种提示记成锁）。
        """
        now, latest = time.time(), {}
        for account, text in notes:
            if account not in self.accounts or not WORK_LIMIT_RE.search(text or ""):
                continue
            until = work_limit_until(text)
            if until and until > now and until > latest.get(account, 0):
                latest[account] = until
        marked = []
        for account, until in latest.items():
            row = self._meta(account)
            if until > (float(row["work_blocked_until"] or 0) if row else 0):
                self._mark_work_blocked(account, until, WORK_QUOTA_NOTE + "（按失败记录里的恢复时间）")
                marked.append(account)
        return marked

    def share_work_locks(self) -> list[str]:
        """同邮箱的号把 15 秒额度锁对齐到最晚的那个（旧版本只锁了出片的那一个）。"""
        now, synced = time.time(), []
        for account in self.accounts:
            row = self._meta(account)
            until = float(row["work_blocked_until"] or 0) if row else 0
            if until <= now:
                continue
            for twin in self.same_login(account):
                other = self._meta(twin)
                if twin in self.accounts and float(other["work_blocked_until"] or 0 if other else 0) < until:
                    self._conn.execute(
                        "UPDATE accounts_meta SET work_blocked_until=?, work_block_reason=? WHERE name=?",
                        (until, f"和 {account} 是同一个 Dola 账号（同邮箱），15 秒额度共用"[:300], twin))
                    synced.append(twin)
        self._conn.commit()
        return synced

    def note_work_suspect(self, account: str) -> None:
        """工作模式发出去后没等到结果：片子可能还在做，额度可能已经用掉。不锁，派号时排到最后。"""
        self._work_suspect[account] = time.time()

    def clear_work_suspect(self, account: str, *, before: float | None = None) -> None:
        """原会话明确结束后清理可疑标记，保留之后新尝试留下的标记。"""
        if before is None or self._work_suspect.get(account, 0) <= before:
            self._work_suspect.pop(account, None)

    def restore_work_suspects(self, notes: list[tuple[str, str]]) -> list[str]:
        """重启后把「发出去后没等到结果」的号重新排到最后（这个标记只在内存里）。"""
        marked = []
        for account, text in notes:
            if account in self.accounts and "不换号重提" in (text or "") and account not in self._work_suspect:
                self.note_work_suspect(account)
                marked.append(account)
        return marked

    def _work_order(self, rows: list) -> list:
        """工作模式派号顺序：结果不明的号排最后（真用掉了也只是晚一点撞到「上限」提示）。"""
        fresh = time.time() - WORK_QUOTA_SECONDS
        return sorted(rows, key=lambda a: 1 if self._work_suspect.get(a["name"], 0) > fresh else 0)

    def restore_work_quota(self, used: list[tuple[str, float]]) -> list[str]:
        """按任务记录补上 15 秒额度锁：每个号取最早一次，锁到它 + 7 天；只延长、不缩短。"""
        first: dict[str, float] = {}
        for account, used_at in used:
            if account in self.accounts and used_at and (account not in first or used_at < first[account]):
                first[account] = used_at
        now, marked = time.time(), []
        for account, used_at in first.items():
            until = used_at + WORK_QUOTA_SECONDS
            row = self._meta(account)
            current = float(row["work_blocked_until"] or 0) if row else 0
            if until > now and until > current:
                self._mark_work_blocked(account, until, WORK_QUOTA_NOTE + "（按任务记录恢复）")
                marked.append(account)
        return marked

    @staticmethod
    def _work_ready(a: dict) -> bool:
        """能接工作模式：开着调度、没在风控冷却、登录没坏、7 天额度没锁。不看每日额度。"""
        return (bool(a.get("scheduling")) and not a.get("duplicate_of") and not a.get("cooling") and a.get("login_ok") != 0
                and float(a.get("work_blocked_until") or 0) <= time.time())

    def _work_all_blocked(self, site: str) -> str:
        """能用的号全被工作模式额度锁住时，返回给客户看的原因（含最早恢复时间）。"""
        rows = [a for a in self.list_accounts() if a.get("site", sites.DOLA) == site and a.get("scheduling")
                and a.get("login_ok") != 0 and a.get("group") not in (GROUP_RISK, GROUP_PENDING)]
        if not rows or any(self._work_ready(a) for a in rows):
            return ""
        locked = [float(a.get("work_blocked_until") or 0) for a in rows if float(a.get("work_blocked_until") or 0) > time.time()]
        if len(locked) < len(rows):
            return ""
        return (f"所有号的 15 秒（工作模式）免费额度都用完了（每号 7 天 1 条），"
                f"最早 {_beijing_clock(min(locked))} 恢复")

    def _mark_daily_limit(self, account: str, reason: str = "", until: float | None = None):
        """Dola 明确返回每日上限：未成功不扣本地点数（2026-09-02 规则），
        只把账号限流标记到次日零点，期间跳过该号。

        until：上游明说了更晚的恢复时刻（豆包体验套餐按 7 天算额度）就锁到那一刻。"""
        lock_until = self._next_limit_reset()
        if until and until > lock_until:
            lock_until = until
        self._conn.execute(
            "UPDATE accounts_meta SET last_used_at=?, rate_limited_until=?, limit_reason=? WHERE name=?",
            (time.time(), lock_until, reason[:300], account),
        )
        self._conn.commit()

    def _mark_failed(self, account: str, reason: str = ""):
        """【已废弃】旧的「叠加失败」概念（2.1.0 P3 删除）。

        它会把好号锁到「全池重置」为止，与新分组模型冲突；现在连续失败改走
        `_note_fail_streak()` → 异常组（到期自动恢复），不再有「失败(待全池重置)」状态。
        保留这个空壳只为兼容外部调用，不再写库。
        """
        return

    def _mark_abnormal(self, account: str, reason: str,
                       seconds: float | None = None) -> None:
        """把账号放进【异常】组：暂停派发，到期自动恢复（0 秒 = 立刻可恢复）。"""
        ttl = config.ABNORMAL_COOLDOWN_SEC if seconds is None else float(seconds)
        self._conn.execute(
            "UPDATE accounts_meta SET abnormal_until=?, abnormal_reason=? WHERE name=?",
            (time.time() + ttl, (reason or "生成过程异常")[:300], account),
        )
        self._conn.commit()

    def _note_fail_streak(self, account: str, reason: str) -> int:
        """连续失败计数：同号连续失败 3 次才进【异常】组，避免一次抖动就把号停掉。"""
        streak = self._fail_streak.get(account, 0) + 1
        self._fail_streak[account] = streak
        if streak >= FAIL_STREAK_TO_ABNORMAL:
            print(f"[pool] {account} 连续失败 {streak} 次 → 进【异常】组"
                  f"（{config.ABNORMAL_COOLDOWN_SEC // 60} 分钟后自动恢复）", flush=True)
            self._mark_abnormal(account, reason)
        return streak

    def _note_upstream_failure(self, account: str, message: str, attempt: int = 0) -> str:
        """按上游失败文案落状态，返回归类：transient / daily / quota / other。

        - transient：出口 IP/上游瞬时限流（如 710022002「当前服务访问频繁」）→ 只换号重试，
          「限流」概念已按用户要求删除，不冷却、不标状态；
        - daily：当日次数用完 → 标记到额度刷新；
        - quota：本单额度不够（如 30 秒需 3 点只剩 2 点）→ 标记到额度刷新；
        - other：普通生成失败 → 只换号重试；同号连续失败 3 次才进【异常】组（到期自动恢复）。
        """
        kind = classify_upstream_failure(message)
        if kind == "transient":
            print(f"[pool] {account} 上游拒绝本次提交（访问频繁），换号重试: {message[:160]}",
                  flush=True)
        elif kind == "daily":
            print(f"[pool] {account} 当日次数已用完，标记到额度刷新: {message[:160]}", flush=True)
            self._mark_daily_limit(account, message)
        elif kind == "quota":
            quote = parse_quota_quote(message)
            cheapest = min([c for t in config.DURATION_COSTS.values() for c in t.values()]
                           + list(config.MODEL_COSTS.values()))
            if quote and quote[1] >= cheapest:
                # 上游是「这单太贵、拒绝」，没有扣点：按回执把真实余额写回，这个号还能接更便宜的单，
                # 不能锁到明天（2026-10-14：一段 15 秒报价 12 点被拒，号还剩 4 点却被锁了一天）。
                need, left = quote
                self._sync_remaining(account, left, f"上游报价 {need} 点 > 余额 {left} 点（未扣点）")
                print(f"[pool] {account} 这单要 {need} 点、余额 {left} 点，上游拒绝（未扣点）→ "
                      f"余额回写为 {left}，不锁号", flush=True)
            else:
                print(f"[pool] {account} 本单额度不够，标记到额度刷新: {message[:160]}", flush=True)
                self._mark_quota_blocked(account, message)
        elif kind == "content":
            # 版权/内容拒稿：同一条提示词换号也过不了，不能把号标记成失败或额度不足。
            print(f"[pool] {account} 内容/版权拒稿（与账号无关，不标记账号）: {message[:160]}", flush=True)
            # 拒稿原文同时落到账号备注：面板上能直接看到上游原话（肖像保护/内容审核/侵权…），
            # 不用再去翻日志或截断的任务报错。
            label = failure_text.label_for(message) or "内容/版权"
            self.append_note(account, failure_text.account_note_line(label, message))
            print(f"[pool] {account} 拒稿原文已写入账号备注", flush=True)
        elif kind == "short":
            print(f"[pool] {account} 只出了短视频（不拼接，不标记账号）: {message[:160]}", flush=True)
        else:
            print(f"[pool] {account} 生成失败（第 {attempt} 次），换号重试: {message[:200]}", flush=True)
            self._note_fail_streak(account, message)
        return kind

    def _clear_all_failed(self) -> int:
        """清空所有账号的叠加失败标记（全池兜底重置用）。"""
        cur = self._conn.execute(
            "UPDATE accounts_meta SET failed_at=0, failed_reason='' WHERE failed_at>0"
        )
        self._conn.commit()
        return cur.rowcount

    def _overlay_unlockable(self, cost: int = 1) -> bool:
        """【已废弃】2.1.0 P3：叠加失败与「全池重置」概念一并删除，恒返回 False。"""
        return False

    def _clear_all_failed(self) -> int:
        """【已废弃】2.1.0 P3：不再有叠加失败标记，恒返回 0。"""
        return 0

    def list_accounts(self, *, processing_accounts: set | None = None) -> list:
        """面板视图：meta + 配额 + 分组 + 是否忙合并。

        processing_accounts：任务库里 status='processing' 的账号集合（server 侧传入），
        用于服务重启后仍能正确显示【生成中】（内存锁会丢，任务库不会）。
        """
        self._clear_expired_rate_limits()
        now = time.time()
        out = []
        by_email: dict[str, list[str]] = {}
        for row in self._conn.execute("SELECT name, email FROM accounts_meta WHERE trim(COALESCE(email, ''))<>''"):
            by_email.setdefault(row["email"].strip().lower(), []).append(row["name"])
        known = set(self.accounts)
        duplicate_owners = self._duplicate_owners()
        for a in self.accounts:
            m = self._meta(a)
            used = self.used_today(a)
            lock = self._locks.get(a)
            site = self.site_of(a)
            limit = config.DOUBAO_DAILY_LIMIT if site == sites.DOUBAO else DAILY_LIMIT
            out.append({
                "site": site,
                "doubao_account_type": m["doubao_account_type"] if m else "",
                "tier": (m["tier"] if m and "tier" in m.keys() else "") or "",
                "no_watermark": (m["no_watermark"] if m and "no_watermark" in m.keys() else None),
                "name": a,
                "scheduling": bool(m["scheduling"]) if m else True,
                "duplicate_of": duplicate_owners.get(a, ""),
                "note": m["note"] if m else "",
                "email": m["email"] if m else "",
                "created_at": m["created_at"] if m else 0,
                "last_used_at": m["last_used_at"] if m else 0,
                "login_ok": m["login_ok"] if m else None,
                "login_checked_at": m["login_checked_at"] if m else 0,
                "cooldown_until": m["cooldown_until"] if m else 0,
                "cooling": bool(m and m["cooldown_until"] > now),
                "rate_limited_until": m["rate_limited_until"] if m and m["rate_limited_until"] else 0,
                "rate_limited": bool(m and m["rate_limited_until"] > now),
                "limit_reason": m["limit_reason"] if m else "",
                "quota_blocked_until": m["quota_blocked_until"] if m and m["quota_blocked_until"] else 0,
                "quota_blocked": bool(m and m["quota_blocked_until"] > now),
                "quota_reason": m["quota_reason"] if m else "",
                "work_blocked_until": m["work_blocked_until"] if m and m["work_blocked_until"] else 0,
                "work_block_reason": m["work_block_reason"] if m else "",
                # 同一个邮箱加了两遍：同一个 Dola 用户，额度共用
                "same_login": [n for n in by_email.get((m["email"] or "").strip().lower(), [])
                               if n != a and n in known] if m and m["email"] else [],
                "credit_balance": m["credit_balance"] if m else None,
                "credit_checked_at": m["credit_checked_at"] if m else 0,
                "failed_at": m["failed_at"] if m else 0,
                "failed_reason": m["failed_reason"] if m else "",
                "failed": bool(m and m["failed_at"] > 0),
                "weight": m["weight"] if m and m["weight"] else 1,
                "preferred": bool(m and m["preferred"]),
                "source": m["source"] if m else "",
                "risk_control": bool(m and m["risk_control"]),
                "risk_reason": m["risk_reason"] if m else "",
                "status": self._derive_status(m, now),
                "effective_egress": self._egress_for(a),
                "used_today": used,
                "limit": limit,
                "remaining": max(0, limit - used),
                "busy": bool(lock and lock.locked()),
                "operation": self._activities.get(a, "occupied" if lock and lock.locked() else ""),
                "operation_phase": self._phases.get(a, ""),
                "risk_since": m["risk_since"] if m else 0,
                "abnormal_until": m["abnormal_until"] if m else 0,
                "abnormal_reason": m["abnormal_reason"] if m else "",
                "activated_at": m["activated_at"] if m else 0,
                "probe_ok_at": m["probe_ok_at"] if m else 0,
                "probe_result": m["probe_result"] if m else "",
            })
        for a in out:
            a["group"], a["group_reason"] = group_of(
                a, now, busy=a["busy"] and a["operation"] not in ("verifying", "probing", "recovering", "occupied"), processing_accounts=processing_accounts)
        return out

    def _derive_status(self, m, now: float) -> str:
        if not m or m["login_ok"] is None:
            return "unsigned"
        if m["cooldown_until"] and m["cooldown_until"] > now:
            return "cooldown"
        if m["rate_limited_until"] and m["rate_limited_until"] > now:
            return "cooldown"
        if m["quota_blocked_until"] and m["quota_blocked_until"] > now:
            return "cooldown"
        if m["login_ok"] == 0:
            return "expired"
        if not m["scheduling"]:
            return "standby"
        return "healthy"

    def set_scheduling(self, name: str, on: bool):
        self._conn.execute(
            "UPDATE accounts_meta SET scheduling=? WHERE name=?", (1 if on else 0, name))
        self._conn.commit()

    def set_email(self, name: str, email: str):
        self._conn.execute(
            "UPDATE accounts_meta SET email=? WHERE name=?", (email, name))
        self._conn.commit()

    def set_login_status(self, name: str, ok: bool):
        # 先确保 accounts_meta 有行：否则这条 UPDATE 会静默影响 0 行，
        # 账号永远停在「未验证/待激活」——加号流程之外（新号第一次验证）踩过这个坑。
        self._ensure_meta(name)
        self._conn.execute(
            "UPDATE accounts_meta SET login_ok=?, login_checked_at=?, "
            "activated_at=COALESCE(NULLIF(activated_at,0), ?) WHERE name=?",
            (1 if ok else 0, time.time(), time.time() if ok else 0, name),
        )
        self._conn.commit()

    def _set_risk(self, name: str, reason: str = "") -> None:
        """标记该账号被风控（登录态失效/生成即被踢），供账号管理面板显示「风控」。"""
        self._ensure_meta(name)
        self._conn.execute(
            "UPDATE accounts_meta SET risk_control=1, risk_reason=?, risk_since=? WHERE name=?",
            (str(reason)[:200], time.time(), name),
        )
        self._conn.commit()

    def _clear_risk(self, name: str) -> None:
        self._conn.execute(
            "UPDATE accounts_meta SET risk_control=0, risk_reason='', risk_since=0 WHERE name=?",
            (name,),
        )
        self._conn.commit()

    # ---- 「你好」风控探测（2026-09-23 P4）----
    def _probe_network(self, name: str, force: bool) -> dict:
        """只做网络探测，**不碰数据库**（会被丢进线程池执行）。

        带缓存（`DOLA_HELLO_PROBE_CACHE_SECONDS`，默认 300 秒），避免每个任务都多花
        3 秒、还和出片抢同一条上游提交通道；`force=True` 用于面板手动探测。
        非纯 API 账号（浏览器登录号）跳过探测，返回 ok=True 并注明原因。
        """
        now = time.time()
        ttl = config.HELLO_PROBE_CACHE_SECONDS
        cached = self._probe_cache.get(name)
        if cached and not force and ttl > 0 and now - cached[0] < ttl:
            return {**cached[1], "cached": True, "probed": False}

        # 严格 Cloak 模式下，Cookie 账号的探活也必须走浏览器；这里跳过
        # 纯 API 的「你好」请求，避免同一账号在 requests 与浏览器之间串环境，
        # 也避免探活本身额外触发 710022002。
        if is_cloak_cookie_account(name):
            return {"ok": True, "status": "skipped", "login_ok": True, "replied": True,
                    "cached": False, "probed": False,
                    "reason": "严格 Cloak Cookie 账号，跳过纯 API 探活",
                    "reply": "", "elapsed": 0.0}

        state = self._pure_state(name)
        throttled = self.egress_throttle_remaining(name) if state is not None else 0
        if throttled > 0:
            # 出口还在退避：这时候发「你好」只会再吃一次 710022002，还会把退避越拖越长
            return {"ok": False, "status": "error", "login_ok": None, "replied": False,
                    "cached": False, "probed": False, "throttled": True,
                    "reason": f"出口被上游限流中，还需 {int(throttled)} 秒，本次未发请求",
                    "reply": "", "elapsed": 0.0}
        if state is None:
            result = {"ok": True, "status": "skipped", "login_ok": True, "replied": True,
                      "cached": False, "probed": False,
                      "reason": "浏览器登录号没有轻量探测，未发「你好」；需确认登录请用「验证」",
                      "reply": "", "elapsed": 0.0}
        else:
            try:
                if self.site_of(name) == sites.DOUBAO:
                    from dola_pool.generation.doubao_gen import hello_probe as doubao_probe
                    result = doubao_probe(state, proxy=self._proxy_url_for(name))
                else:
                    result = hello_probe(
                        state, proxy=self._proxy_url_for(name),
                        prompt=config.HELLO_PROBE_PROMPT,
                        timeout_sec=config.HELLO_PROBE_TIMEOUT)
            except Exception as exc:  # 探测本身炸了也算不通过（宁可保守）
                result = {"ok": False, "status": "error", "login_ok": False, "replied": False,
                          "cached": False, "probed": True,
                          "reason": f"探测异常: {str(exc)[:180]}", "reply": "", "elapsed": 0.0}
            result.setdefault("cached", False)
            result.setdefault("probed", True)
        return result

    def _persist_probe(self, name: str, result: dict, *, apply_risk: bool = True) -> dict:
        """探测结论落库（只在事件循环线程里调用，SQLite 连接不跨线程写）。

        apply_risk=False：只记结论不判风控。批量探测的**第一次**用这个，
        重试仍失败才 apply_risk=True —— 单次「没回复」很可能是上游抖动，
        一次就锁号会把好号误封（线上实测踩过）。
        """
        remark = str(result.get("reason") or "")[:200]
        if result.get("throttled"):
            # 出口退避中、根本没发请求：不落库、不缓存，等出口恢复后再真探
            print(f"[pool] {name} 你好探测跳过（{remark}）", flush=True)
            return result
        if result.get("status") == "skipped":
            # 没真发「你好」（浏览器登录号 / 严格 Cloak）：0 秒、0 字的结果不算探测通过——
            # 不记通过时间、不确认登录、不清出口退避、不进缓存，只放行派单，由出片结果判断。
            print(f"[pool] {name} 未做你好探测（{remark}），不计为通过", flush=True)
            return result
        if (result.get("status") == "error"
                and classify_upstream_failure(remark) == "transient"):
            self.note_egress_throttle(name, remark)
            self.note_account_throttle(name, remark)
        else:
            # 限流类失败不进缓存：出口恢复后要能立刻重探，而不是被 5 分钟缓存挡住
            self._probe_cache[name] = (time.time(), result)
        self._ensure_meta(name)
        if result.get("no_watermark") is not None:
            self._conn.execute("UPDATE accounts_meta SET no_watermark=? WHERE name=?",
                               (1 if result["no_watermark"] else 0, name))
        if result.get("ok"):
            self.clear_egress_throttle(name)
            self._clear_throttle_abnormal(name)
            self._reset_throttle_streak(name)
            was_risk = bool(self._meta(name) and self._meta(name)["risk_control"])
            print(f"[pool] {name} 你好探测通过（{result.get('elapsed')}s，"
                  f"回复 {len(str(result.get('reply') or ''))} 字）"
                  + ("；该号仍在【风控】组（按规则要人工恢复才会重新派发）" if was_risk else ""),
                  flush=True)
            self._conn.execute(
                "UPDATE accounts_meta SET probe_ok_at=?, probe_result=?, login_ok=1, "
                "login_checked_at=?, activated_at=COALESCE(NULLIF(activated_at,0), ?) "
                "WHERE name=?",
                (time.time(), remark, time.time(), time.time(), name))
            self._conn.commit()
        else:
            self._conn.execute(
                "UPDATE accounts_meta SET probe_ok_at=0, probe_result=? WHERE name=?",
                (remark, name))
            self._conn.commit()
            # 只有"硬信号"才判风控：被登出（x-tt-agw-login != 1）或 一句回复都没有。
            # 软失败（网络不通 / 上游 710022002 拒绝）**不能**判风控 ——
            # 2026-09-23 线上实测：健康号也会被上游拒绝一次，按软失败判风控会把好号永久锁死。
            if apply_risk and result.get("status") in ("logged_out", "no_reply"):
                self._set_risk(name, f"你好探测：{remark}")
            else:
                print(f"[pool] {name} 你好探测未完成（{remark}）→ 本次跳过该号，不判风控",
                      flush=True)
        return result

    def apply_probe_risk(self, name: str, result: dict) -> None:
        """按探测结论把号判进【风控】组。

        批量探测用：第一次探测先不落风控（避免上游抖动误封），但「被登出」是强信号，
        批量流程会立刻调用这里把它判掉。
        """
        remark = str((result or {}).get("reason") or "探测未通过")[:200]
        self._set_risk(name, f"你好探测：{remark}")

    def probe_hello(self, name: str, *, force: bool = False,
                    apply_risk: bool = True) -> dict:
        """同步探测（网络 + 落库）。测试与同步调用方用；异步路径见 probe_hello_async。"""
        return self._persist_probe(name, self._probe_network(name, force),
                                   apply_risk=apply_risk)

    async def probe_hello_async(self, name: str, *, force: bool = False,
                                apply_risk: bool = True) -> dict:
        """派发门用的异步探测：网络在线程池，落库回到事件循环线程。"""
        if force and is_cloak_cookie_account(name):
            if name not in self.accounts:
                raise FileNotFoundError("账号不存在")
            lock = self._locks.setdefault(name, asyncio.Lock())
            def pending(reason):
                return {"ok": False, "status": "unconfirmed", "login_ok": None,
                        "replied": False, "probed": False, "cached": False,
                        "reason": reason, "reply": "", "elapsed": 0, "runtime": "cloak"}
            if lock.locked():
                return pending("账号正在出片、验证或探测，本次未启动浏览器")
            async with self._browser_probe_lock:
                if lock.locked():
                    return pending("账号已被其他任务占用，本次未启动浏览器")
                if self.egress_throttle_remaining(name) > 0:
                    return pending("账号出口仍在限流退避，本次未发送问候")
                async with self._use_account(name, "probing"):
                    from dola_pool.automation.browser_hello_probe import probe_browser_hello
                    result = await probe_browser_hello(name, timeout=config.HELLO_PROBE_TIMEOUT)
                    if result.get("status") == "unconfirmed":
                        return result
                    return self._persist_probe(name, result, apply_risk=apply_risk)
        result = await asyncio.to_thread(self._probe_network, name, force)
        return self._persist_probe(name, result, apply_risk=apply_risk)

    def recover_account(self, name: str, kind: str = "risk") -> dict:
        """人工恢复：把号从【风控】或【异常】组放回正常流程。

        风控恢复会同时把登录态清空（回到【待激活】），因为「被登出」是事实，
        得靠下一次探测/验证重新确认登录，不能靠按一下按钮就假定它又能出片。
        """
        self._ensure_meta(name)
        if kind == "abnormal":
            self._conn.execute(
                "UPDATE accounts_meta SET abnormal_until=0, abnormal_reason='' WHERE name=?",
                (name,))
            self._conn.commit()
        else:
            self._conn.execute(
                "UPDATE accounts_meta SET risk_control=0, risk_reason='', risk_since=0, "
                "login_ok=NULL, probe_ok_at=0 WHERE name=?",
                (name,))
            self._conn.commit()
        self._probe_cache.pop(name, None)
        self._fail_streak.pop(name, None)
        self._fail_until.pop(name, None)
        return {"ok": True, "name": name, "kind": kind}

    def set_note(self, name: str, note: str):
        self._conn.execute(
            "UPDATE accounts_meta SET note=? WHERE name=?", (note, name))
        self._conn.commit()

    def append_note(self, name: str, line: str, limit: int = 500) -> str:
        """把一行说明追加到账号备注末尾（保留人工写的备注，超长只留最新内容）。

        账号备注是人工字段，所以只在审核类拒稿时追加（见 _note_upstream_failure），
        用换行分隔，超长时从头部截断，保证面板里看到的最新一条始终完整。
        """
        if not line:
            return ""
        row = self._conn.execute(
            "SELECT note FROM accounts_meta WHERE name=?", (name,)).fetchone()
        old = (row["note"] if row and row["note"] else "").strip()
        note = f"{old}\n{line}" if old else line
        if len(note) > limit:
            note = note[-limit:]
        self.set_note(name, note)
        return note

    def rename_account(self, name: str, new_name: str) -> dict:
        """给账号改名：profile 目录 + 所有以账号名为主键的记录一起搬。

        账号名同时是 accounts_meta / account_proxy / proxy_sessions / usage 的主键，
        也是 accounts/<name> 目录名和加密凭据的 key，所以要整组搬迁；只改一处会让代理绑定、
        今日额度、cookie_state 全部对不上号。
        """
        name = (name or "").strip()
        new_name = (new_name or "").strip()
        if not new_name:
            raise ValueError("新账号名不能为空")
        if any(ch in new_name for ch in "/\\") or new_name.startswith("."):
            raise ValueError("账号名不能包含路径分隔符，也不能以点开头")
        if name not in self.accounts:
            raise FileNotFoundError(f"账号不存在: {name}")
        if new_name == name:
            return {"renamed": False, "name": name}
        if new_name in self.accounts or self._meta(new_name):
            raise ValueError(f"账号名已存在: {new_name}")
        lock = self._locks.get(name)
        if lock and lock.locked():
            raise RuntimeError("账号正在出片，不能改名")
        src = self.accounts_dir / name
        dst = self.accounts_dir / new_name
        src.rename(dst)
        try:
            self._conn.execute("UPDATE accounts_meta SET name=? WHERE name=?",
                               (new_name, name))
            self._conn.execute("UPDATE usage SET account=? WHERE account=?",
                               (new_name, name))
            self._conn.commit()
            proxy_store.rename_account(name, new_name)
        except Exception:
            dst.rename(src)  # 元数据搬迁失败就把目录挪回去，避免半搬状态
            raise
        cred_store.rename(name, new_name)
        if name in self._locks:
            self._locks[new_name] = self._locks.pop(name)
        if name in self._fail_until:
            self._fail_until[new_name] = self._fail_until.pop(name)
        self._sync_engine()
        return {"renamed": True, "name": new_name, "previous": name}

    def delete_account(self, name: str):
        lock = self._locks.get(name)
        if lock and lock.locked():
            # 账号锁不止出片会占：验证、重新登录、探测都会，提示要说实话
            doing = {"generating": "正在出片", "probing": "正在探测"}.get(
                self._activities.get(name), "正在验证或重新登录")
            raise RuntimeError(f"账号{doing}，完成后才能删除")
        d = self.accounts_dir / name
        for attempt in range(3):
            try:
                if d.exists():
                    shutil.rmtree(d)
                break
            except OSError as exc:
                # 浏览器刚退出时还会往 profile 里写几个文件；账号记录先留着，下次可以接着删
                if attempt == 2:
                    raise RuntimeError("账号目录还被浏览器占用，这次没删完，请稍后再点一次删除") from exc
                time.sleep(1)
        # 代理绑定 / 出口会话 / 今日额度都要一起清掉：否则同名新号（尤其是自动命名的 acc1）
        # 会继承旧状态 —— 表现为导入/出片时莫名套上一个旧代理（socks5 带鉴权时浏览器直接起不来），
        # 或者今天的额度一开始就被算掉。
        proxy_store.forget_account(name)
        self._conn.execute("DELETE FROM accounts_meta WHERE name=?", (name,))
        self._conn.execute("DELETE FROM usage WHERE account=?", (name,))
        self._conn.commit()

    async def verify_account(self, name: str) -> bool:
        """验证登录态并写回缓存。号忙抛 RuntimeError。"""
        ok, _reason = await self.verify_account_detail(name)
        return ok

    async def verify_account_detail(self, name: str) -> tuple[bool, str]:
        """验证登录态并写回缓存，同时返回失败原因（成功时为空串）。号忙抛 RuntimeError。

        cookie 账号走纯 API 探活（不开浏览器，避免 profile 被并发占用）；
        login 账号走浏览器 check_login_state。

        失败原因会落库到 failed_reason：原先纯 API 探活的原因只在函数内返回、被上层丢掉，
        面板只显示「失效」而说不出为什么（缺依赖 / 代理不通 / 上游拒绝长一个样）。
        """
        if name not in self.accounts:
            raise FileNotFoundError(f"profile 不存在: {name}")
        lock = self._locks.setdefault(name, asyncio.Lock())
        if lock.locked():
            raise RuntimeError("账号正在生成、验证或探测，稍后再验证")
        async with self._use_account(name, "verifying"):
            try:
                async with asyncio.timeout(90):
                    return await self._verify_account_detail_locked(name)
            except TimeoutError as exc:
                raise RuntimeError("验证超时：启动浏览器或代理连接过慢；请重试，未将账号标记为失效") from exc

    async def _verify_account_detail_locked(self, name: str) -> tuple[bool, str]:
        reason = ""
        pure_state = self._pure_state(name)
        if pure_state is not None and self._is_cookie_source(name) and not is_cloak_cookie_account(name):
            self._phases[name] = "正在检查登录接口"
            if self.site_of(name) == sites.DOUBAO:
                from dola_pool.generation.doubao_gen import probe_login as login_probe
            else:
                login_probe = probe_login
            ok, msg = await asyncio.to_thread(
                login_probe, pure_state, proxy=self._proxy_url_for(name),
            )
            if self.site_of(name) == sites.DOUBAO:
                self.refresh_doubao_account_type(name)
            if not ok:
                reason = str(msg or "")[:200]
                print(f"[verify] {name} pure_probe -> ok=False reason={reason}", flush=True)
        else:
            from dola_pool.automation.browser import chat_liveness_probe, check_login_state
            self._phases[name] = "正在启动账号浏览器"
            ok = await check_login_state(name, on_progress=lambda stage: self._phases.__setitem__(name, stage))
            if ok and config.VERIFY_CHAT_PROBE:
                self._phases[name] = "登录已确认，正在进行聊天探活"
                ok, chat_reason = await chat_liveness_probe(name)
                print(f"[verify] {name} chat_probe -> ok={ok} reason={chat_reason}", flush=True)
                if not ok:
                    reason = f"chat_probe:{chat_reason}"[:200]
                    self._conn.execute(
                        "UPDATE accounts_meta SET failed_at=? WHERE name=?",
                        (time.time(), name),
                    )
                    self._conn.commit()
        self._conn.execute(
            "UPDATE accounts_meta SET login_ok=?, login_checked_at=?, failed_reason=? "
            "WHERE name=?",
            (1 if ok else 0, time.time(), reason, name),
        )
        self._conn.commit()
        return bool(ok), reason

    # ===== 调度 =====

    def _set_credit_balance(self, account: str, balance: int, source: str = ""):
        self._conn.execute(
            "UPDATE accounts_meta SET credit_balance=?, credit_checked_at=? WHERE name=?",
            (max(0, int(balance)), time.time(), account),
        )
        if balance < 2:
            self._conn.execute(
                "UPDATE accounts_meta SET quota_blocked_until=?, quota_reason=? WHERE name=?",
                (self._next_limit_reset(), source[:300] or "积分不足", account),
            )
        else:
            # 上游已经报出可用余额 → 之前那条「积分不足」的阻塞立刻解除。
            self._conn.execute(
                "UPDATE accounts_meta SET quota_blocked_until=0, quota_reason='' "
                "WHERE name=? AND quota_blocked_until>0",
                (account,),
            )
        self._conn.commit()

    def _credit_available(self, account: str, required: int = 2) -> bool:
        row = self._meta(account)
        return not row or row["credit_balance"] is None or row["credit_balance"] >= required

    def _schedulable(self, a: dict) -> bool:
        return (a["scheduling"] and not a.get("duplicate_of") and not a["cooling"] and not a["rate_limited"]
                and not a["quota_blocked"] and a["login_ok"] != 0
                and a["used_today"] < int(a.get("limit") or DAILY_LIMIT)
                and (a["credit_balance"] is None or a["credit_balance"] >= 2))

    def _recently_failed(self, account: str) -> bool:
        """账号刚被任一任务尝试并失败：并发任务应跳过，避免 A 失败后 B 立刻重试同一账号。"""
        return self._fail_until.get(account, 0) > time.time()

    def _mark_attempt_failed(self, account: str) -> None:
        self._fail_until[account] = time.time() + FAIL_COOLDOWN_SEC

    @property
    def all_accounts_limited(self) -> bool:
        """所有开启调度且未处于风控冷却的账号都已达到每日上限。"""
        candidates = [a for a in self.list_accounts() if a["scheduling"] and not a["cooling"]]
        return bool(candidates) and all(
            a["rate_limited"] or a["used_today"] >= int(a.get("limit") or DAILY_LIMIT)
            for a in candidates
        )

    @property
    def all_accounts_quota_blocked(self) -> bool:
        candidates = [a for a in self.list_accounts() if a["scheduling"] and not a["cooling"]]
        return bool(candidates) and all(
            a["quota_blocked"] or a["rate_limited"]
            or a["used_today"] >= int(a.get("limit") or DAILY_LIMIT)
            for a in candidates
        ) and any(a["quota_blocked"] for a in candidates)

    @property
    def available(self) -> bool:
        return any(self._schedulable(a) for a in self.list_accounts())

    @property
    def cookie_count(self) -> int:  # 兼容 /health 旧字段
        return len(self.accounts)

    def account_status(self) -> list:
        return [{
            "account": a["name"], "used_today": a["used_today"], "limit": a["limit"],
            "rate_limited": a["rate_limited"], "rate_limited_until": a["rate_limited_until"],
            "quota_blocked": a["quota_blocked"], "quota_blocked_until": a["quota_blocked_until"],
        } for a in self.list_accounts()]

    @staticmethod
    def _egress_of(proxy_url: str) -> str:
        proxy_url = (proxy_url or "").strip()
        if not proxy_url or proxy_url == "direct":
            return "direct"
        if "://" not in proxy_url:
            proxy_url = "http://" + proxy_url
        from urllib.parse import urlsplit
        parts = urlsplit(proxy_url)
        if not parts.hostname:
            return "direct"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return f"{parts.scheme}://{parts.hostname}:{port}"

    def _egress_for(self, name: str) -> str:
        """账号出口身份。动态代理带上该号自己的 sticky session。"""
        return proxy_store.egress_key_for(name)

    # ===== 出口限流退避（2.1.5）=====

    def _safe_egress(self, name: str) -> str:
        try:
            return self._egress_for(name)
        except Exception:  # noqa: BLE001 - 出口解析失败按直连算，不能影响主流程
            return "direct"

    def egress_throttle_remaining(self, name: str) -> float:
        """该号所在出口还要被限流多少秒（0 = 没被限流）。线程安全：只读字典。"""
        rec = self._egress_throttle.get(self._safe_egress(name))
        if not rec:
            return 0.0
        return max(0.0, rec["until"] - time.time())

    def note_egress_throttle(self, name: str, reason: str = "") -> int:
        """该号的出口被上游判「访问频繁」：整个出口退避一段时间，返回退避秒数。

        同一出口上的号一起停：710022002 是按出口 IP 限的，换同出口的号继续提交只会
        越撞越久。连续被拒按 2 倍递增，封顶 EGRESS_THROTTLE_MAX_SECONDS。
        """
        base = config.EGRESS_THROTTLE_SECONDS
        if base <= 0:
            return 0
        egress = self._safe_egress(name)
        now = time.time()
        # 号级还是 IP 级：窗口内同出口被拒的不同号数达到门槛才整个出口退避
        hits = {a: t for a, t in self._egress_hits.get(egress, {}).items()
                if now - t <= config.EGRESS_THROTTLE_WINDOW_SECONDS}
        hits[name] = now
        self._egress_hits[egress] = hits
        need = max(1, config.EGRESS_THROTTLE_MIN_ACCOUNTS)
        if len(hits) < need:
            print(f"[pool] 出口 {egress} 上只有 {name} 被限流（{len(hits)}/{need}），先只暂停这个号，"
                  "同出口其它号照常派发", flush=True)
            return 0
        rec = self._egress_throttle.get(egress)
        if rec and now < rec["until"]:
            return int(rec["until"] - now)   # 已经在退避中：并发任务同时被拒，不重复加码
        streak = 1
        if rec and now - rec["last"] < config.EGRESS_THROTTLE_RESET_SECONDS:
            streak = rec["streak"] + 1
        seconds = min(base * (2 ** (streak - 1)), max(base, config.EGRESS_THROTTLE_MAX_SECONDS))
        self._egress_throttle[egress] = {"until": now + seconds, "streak": streak,
                                         "last": now, "reason": (reason or "")[:200]}
        sharing = sum(1 for n in self.accounts if self._safe_egress(n) == egress)
        print(f"[pool] 出口 {egress} 被上游限流（{(reason or '')[:80]}）→ 该出口 {sharing} 个号"
              f"暂停 {seconds} 秒（第 {streak} 次）", flush=True)
        if config.EGRESS_THROTTLE_ROTATE and egress != "direct":
            # 动态代理/提取节点：顺手换出口 IP，换完出口身份变了就不再受这条退避影响
            try:
                self._on_egress_unhealthy(egress, f"上游限流: {(reason or '')[:80]}")
            except Exception:  # noqa: BLE001
                pass
        return seconds

    THROTTLE_REASON_PREFIX = "上游限流"

    def note_account_throttle(self, name: str, reason: str = "") -> int:
        """该号吃到 710022002：放进【异常】组暂停派发（到期自动恢复），返回暂停秒数。

        出口级退避只管「同一 IP 别连着撞」；但线上见过直连和代理两个出口一起被拒，
        退避一结束又换同出口的下一个号去撞，任务一直循环。按号暂停后，被拒过的号
        不再参与轮询；全部被暂停时任务会直接报清楚原因，而不是转圈到超时。
        """
        base = config.THROTTLE_ACCOUNT_COOLDOWN_SECONDS
        if base <= 0:
            return 0
        self._ensure_meta(name)
        now = time.time()
        m = self._meta(name)
        # 还在限流暂停中又被拒（并发任务 / 手动强制探测）：不重复加码
        if (m and float(m["abnormal_until"] or 0) > now
                and str(m["abnormal_reason"] or "").startswith(self.THROTTLE_REASON_PREFIX)):
            return int(float(m["abnormal_until"]) - now)
        streak = int(m["throttle_streak"] or 0) if m else 0
        last = float(m["throttle_last"] or 0) if m else 0.0
        if last and now - last > config.THROTTLE_ACCOUNT_STREAK_RESET_SECONDS:
            streak = 0
        streak += 1
        cap = max(base, config.THROTTLE_ACCOUNT_COOLDOWN_MAX_SECONDS)
        seconds = int(min(base * (2 ** (streak - 1)), cap))
        self._conn.execute(
            "UPDATE accounts_meta SET throttle_streak=?, throttle_last=? WHERE name=?",
            (streak, now, name))
        self._conn.commit()
        until = time.strftime("%H:%M", time.localtime(now + seconds))
        # 暂时不可用和 HTTP 错误也会进入退避，不给它们补写业务码。
        if re.search(r"(?<!\d)710022002(?!\d)", reason or ""):
            detail = "710022002 当前服务访问频繁"
        elif re.search(r"\bHTTP\s+429\b", reason or "", re.I):
            detail = "HTTP 429"
        else:
            detail = "临时退避，未确认业务码"
        self._mark_abnormal(
            name, f"{self.THROTTLE_REASON_PREFIX} {detail}（连续第 {streak} 次）："
                  f"暂停 {_human_secs(seconds)}，{until} 自动恢复，探测通过可提前恢复",
            seconds=seconds)
        print(f"[pool] {name} 吃到上游限流（连续第 {streak} 次）→ 进【异常】组暂停 "
              f"{_human_secs(seconds)}，不参与派发", flush=True)
        return seconds

    def _reset_throttle_streak(self, name: str) -> None:
        """该号走通了（探测通过 / 出片成功）：连续限流计数清零。"""
        self._conn.execute(
            "UPDATE accounts_meta SET throttle_streak=0 WHERE name=? AND throttle_streak>0",
            (name,))
        self._conn.commit()

    def _clear_throttle_abnormal(self, name: str) -> None:
        """限流导致的【异常】在探测通过后提前解除（其它原因的异常不动）。"""
        m = self._meta(name)
        if m and m["abnormal_until"] and str(m["abnormal_reason"] or "").startswith(
                self.THROTTLE_REASON_PREFIX):
            self._conn.execute(
                "UPDATE accounts_meta SET abnormal_until=0, abnormal_reason='' WHERE name=?",
                (name,))
            self._conn.commit()
            print(f"[pool] {name} 已走通，解除限流暂停", flush=True)

    def clear_egress_throttle(self, name: str) -> None:
        """该号走通了（探测通过/出片成功）：出口恢复，递增计数清零。"""
        egress = self._safe_egress(name)
        self._egress_throttle.pop(egress, None)
        self._egress_hits.pop(egress, None)

    def egress_throttle_snapshot(self) -> list[dict]:
        """面板用：当前正在退避的出口（出口 key 已去掉代理凭据）。"""
        now = time.time()
        out = []
        for egress, rec in self._egress_throttle.items():
            if rec["until"] <= now:
                continue
            out.append({"egress": egress, "remaining": int(rec["until"] - now),
                        "streak": rec["streak"], "reason": rec["reason"],
                        "accounts": sorted(n for n in self.accounts
                                           if self._safe_egress(n) == egress)})
        return sorted(out, key=lambda x: -x["remaining"])

    def _egress_blocked(self, name: str) -> bool:
        """同出口隔离：该出口是否已被其它 in-flight 号占用，或已被标记为异常。"""
        egress = self._egress_for(name)
        engine = self._engine
        if engine and engine.egress_is_unhealthy(egress):
            return True
        if not config.ISOLATE_SHARED_EGRESS:
            return False
        for other in self.accounts:
            if other == name:
                continue
            if self._egress_for(other) != egress:
                continue
            lock = self._locks.get(other)
            if lock and lock.locked():
                return True
        return False

    def _sorted_accounts(self) -> list:
        """钉住账号优先，其次按 weight 降序，最后按名称；供派号扫描使用。"""
        rows = self.list_accounts()
        preferred = self._conn.execute(
            "SELECT name FROM accounts_meta WHERE preferred=1"
        ).fetchall()
        pref = {r["name"] for r in preferred}
        rows.sort(key=lambda a: (0 if a["name"] in pref else 1, -int(a.get("weight", 1)), a["name"]))
        return rows

    # ===== 选号引擎（移植自 api-pool 的 AccountPool）=====

    def _proxy_url_for(self, name: str) -> str:
        """账号实际使用的代理 URL（动态代理会自动带上独立的 sticky session）。

        这条路径只喂 requests（探测登录态 / 纯 API 出片 / 参考图上传），所以用 socks5h：
        把域名交给代理远端解析。socks5:// 会在本机解析 Akamai 域名并挑到代理连不上的地址，
        直接导致参考图上传失败（NewConnectionError）。浏览器路径不走这里，
        见 browser.proxy_kwargs_for() → 它用的仍是 socks5://。
        """
        from dola_pool.network.account_transport import requests_proxy
        return requests_proxy(name) or ""

    def _proxy_disabled(self, name: str) -> bool:
        """绑了代理但停用：不派单。读不到绑定时按停用处理，不冒险直连。"""
        try:
            return proxy_store.binding_disabled(name)
        except Exception:
            return True

    def _has_bound_proxy(self, name: str) -> bool:
        try:
            return bool(proxy_store.get_account_proxy(name))
        except Exception:
            return False

    async def ensure_live_egress(self, name: str) -> tuple[bool, str]:
        """派单前确认账号的代理出口连得上 Dola；粘性 IP 掉线时自动换一个再测。

        返回 (能用, 说明)。说明为空表示一切正常。静态代理换不了，只能本轮跳过。
        """
        if config.ISOLATE_SHARED_EGRESS and self._proxy_disabled(name):
            return False, "账号绑定的代理已停用，严格隔离模式禁止提交"
        if not config.EGRESS_PRECHECK or not self._has_bound_proxy(name):
            return True, ""      # 只检测绑定了代理的号；未绑定的走全局默认代理，换不了也不归它管
        try:
            kwargs = {"site": sites.DOUBAO} if self.site_of(name) == sites.DOUBAO else {}
            check = await asyncio.to_thread(egress_alive, name, **kwargs)
        except Exception as exc:
            return False, f"账号代理不可用（{type(exc).__name__}），尚未提交生成"
        if check["ok"]:
            return True, ""
        detail = check["detail"]
        now = time.time()
        if now - self._egress_auto_rotated.get(name, 0) >= config.EGRESS_AUTO_ROTATE_GAP:
            self._egress_auto_rotated[name] = now
            rotated = await asyncio.to_thread(self.rotate_account_ip, name, f"出口不通自动换 IP（{detail}）", True)
            if rotated.get("rotated"):
                print(f"[pool] {name} 代理出口连不上（{detail}）→ 已自动换 IP，重新检测", flush=True)
                again = await asyncio.to_thread(egress_alive, name, **kwargs)
                if again["ok"]:
                    return True, f"原出口连不上（{detail}），已自动换 IP"
                detail = f"换 IP 后仍连不上：{again['detail']}"
        return False, f"代理出口连不上（{detail}）"

    def rotate_account_ip(self, name: str, reason: str = "",
                          force: bool = False) -> dict:
        """给号换一个出口 IP（动态代理换 session；静态代理无操作）。

        force=True 是面板手动操作，不受「最小换IP间隔」限制。
        """
        new_session = proxy_store.rotate_account_session(
            name, reason=reason, force=force)
        if not new_session:
            info = proxy_store.get_account_proxy(name)
            if info and info.get("mode") == "dynamic":
                return {"ok": False, "account": name, "rotated": False,
                        "reason": "距上次轮换不足最小间隔"}
            return {"ok": False, "account": name, "rotated": False,
                    "reason": "该号未绑定动态代理"}
        if self._engine:
            self._engine.set_account_egress_key(name, proxy_store.egress_key_for(name))
        return {"ok": True, "account": name, "rotated": True,
                "session": new_session,
                "proxy_url": proxy_store.proxy_url_for(name)}

    async def generate_work_pair(self, prompt: str, ratio: str, model: str, *, on_poll=None, on_wait=None,
                                 reference_image_paths: list[str] | None = None,
                                 on_pair_state=None, pair_state: dict | None = None, **dispatch) -> dict:
        if dispatch.get("delivery_policy") == "link_only":
            raise PreSubmissionParametersError("仅直链模式不支持 30 秒分段拼接")
        """30 秒 = 两段 15 秒：第二段用第一段最后一帧做参考图「接着继续」，最后本地拼接。

        两段各是一次完整的 15 秒派单（换号、额度锁、失败处理都一样），一个号 7 天只能出
        一条。第二段发送后超时最多额外换号一次，保留第一段和所有超时会话供后台取回。
        """
        import uuid

        from dola_pool.automation import work_pair
        state = pair_state if pair_state is not None else {"pending": [], "second_retries": 0}
        state.setdefault("ai_switches", 0)
        if not state.get("stem"):
            state["stem"] = str(Path(config.DOWNLOAD_DIR) / f"pair_{uuid.uuid4().hex[:12]}")
        workspace = Path(config.DOWNLOAD_DIR) / ".work-pairs" / Path(state["stem"]).name
        workspace.mkdir(parents=True, exist_ok=True)
        excluded = set(dispatch.pop("excluded_accounts", None) or ())
        excluded.update(item["account"] for item in state.get("pending", []))

        def save():
            if on_pair_state:
                on_pair_state(state)

        def tagged(index):
            prefix = f"30 秒第 {index}/2 段："

            def poll(now, **fields):
                if fields.get("progress"):
                    fields["progress"] = prefix + fields["progress"]
                if on_poll:
                    on_poll(now, **fields)

            def wait(note):
                if on_wait:
                    on_wait(prefix + note)
            return poll, wait

        async def segment(index, paths):
            state["segment"], state["active"] = index, None
            if index == 2:
                state["second_attempts"] = state.get("second_attempts", 0) + 1
            started = time.time()
            current = {"segment": index, "submitted_at": started}
            save()
            options = dict(dispatch)
            account_callback = options.pop("on_account_try", None)
            conversation_callback = options.pop("on_conversation_id", None)

            def tried(account, attempt):
                current.update(account=account, submitted_at=time.time())
                if account_callback:
                    account_callback(account, attempt)

            def acknowledged(account, conv, deadline):
                current.update(account=account, conversation_id=conv)
                state["active"] = dict(current)
                save()
                if conversation_callback:
                    conversation_callback(account, conv, deadline)

            poll, wait = tagged(index)
            try:
                result = await self.generate_video(
                    work_pair.first_prompt(prompt) if index == 1 else work_pair.continue_prompt(prompt),
                    ratio, WORK_DURATION, model, on_poll=poll, on_wait=wait, reference_image_paths=paths,
                    on_account_try=tried, on_conversation_id=acknowledged,
                    excluded_accounts=excluded, work_context=True, _ai_retry_state=state,
                    _on_ai_switch=save, **options)
                state["active"] = None
                save()
                return result
            except TimeoutError as exc:
                if not isinstance(exc, (PreSubmissionUploadError, PreSubmissionParametersError)):
                    if current.get("account"):
                        excluded.update([current["account"], *self.same_login(current["account"])])
                    if current.get("conversation_id"):
                        current["suspect_at"] = time.time()
                        state.setdefault("pending", []).append(dict(current))
                    save()
                raise

        if not state.get("first"):
            first = await segment(1, reference_image_paths)
            first_path = await self._local_video(first)
            destination = workspace / "first.mp4"
            if Path(first_path) != destination:
                Path(first_path).replace(destination)
            state["first"] = {"account": first.get("account"), "local_path": str(destination),
                              "conversation_id": first.get("conversation_id")}
            save()
        first = state["first"]
        destination = workspace / "first.mp4"
        if Path(first["local_path"]) != destination:
            Path(first["local_path"]).replace(destination)
            first["local_path"] = str(destination)
            save()
        excluded.update([first["account"], *self.same_login(first["account"])])
        if not state.get("frame") or not Path(state["frame"]).is_file():
            state["frame"] = str(await asyncio.to_thread(work_pair.last_frame,
                                                       first["local_path"], workspace / "frame.png"))
            save()
        if state.get("second_attempts", 0) and not state.get("pending"):
            state["second_retries"] = 1
        while True:
            try:
                if state.get("second_attempts", 0) >= 2:
                    raise RuntimeError("第 2 段已达到最多两次发送尝试，保留原会话等待取回")
                second = await segment(2, [state["frame"]])
                break
            except Exception as exc:
                retry = (isinstance(exc, TimeoutError)
                         and not isinstance(exc, (PreSubmissionUploadError, PreSubmissionParametersError))
                         and state.get("second_retries", 0) < 1)
                if retry:
                    state["second_retries"] = state.get("second_retries", 0) + 1
                    save()
                    if on_wait:
                        on_wait("30 秒第 2 段等待超时，保留第 1 段，额外换号重做 1/1；原会话继续后台核对")
                    continue
                raise RuntimeError(f"30 秒第 2 段失败（第 1 段已用掉 {first.get('account')} 的 15 秒额度）：{exc}") from exc
        result = await self.finish_work_pair(state, second, on_poll=on_poll)
        save()
        return result

    async def finish_work_pair(self, state: dict, second: dict, *, on_poll=None) -> dict:
        """正常生成和超时取回都用保留的第一段拼接，交付完整的 30 秒。"""
        from dola_pool.automation import work_pair
        first = state.get("first") or {}
        if not first.get("local_path") or not Path(first["local_path"]).is_file():
            raise RuntimeError("30 秒任务缺少保留的第 1 段，已取回的 15 秒片段暂不交付")
        second_path = await self._local_video(second)
        if on_poll:
            from dola_pool.automation.browser_feedback import emit
            emit(on_poll, progress="30 秒：两段都已出片，正在拼接")
        merged = await asyncio.to_thread(work_pair.concat, first["local_path"], second_path, state["stem"] + ".mp4")
        for leftover in (state.get("frame"), first["local_path"], second_path):
            if leftover:
                Path(leftover).unlink(missing_ok=True)
        state["delivered"], state["active"] = True, None
        return {"video_url": "", "local_path": str(merged), "account": second.get("account"),
                "accounts": [first.get("account"), second.get("account")],
                "conversation_id": second.get("conversation_id"), "merge_mode": "work_pair"}

    @staticmethod
    def discard_work_pair(state: dict) -> None:
        """恢复结束后清理本任务保留的中间片段和末帧。"""
        first = state.get("first") or {}
        for raw in (first.get("local_path"), state.get("frame")):
            if raw:
                Path(raw).unlink(missing_ok=True)
        if state.get("stem"):
            workspace = Path(config.DOWNLOAD_DIR) / ".work-pairs" / Path(state["stem"]).name
            try:
                workspace.rmdir()
            except OSError:
                pass

    async def _local_video(self, result: dict) -> str:
        """直链交付的段落没有落地文件，拼接前先下载到本地。"""
        local = result.get("local_path")
        if local and Path(local).exists():
            return str(local)
        from dola_pool.automation.video_worker import _download
        return str(await _download(result["video_url"], result.get("account") or ""))

    def rotate_proxy_accounts(self, proxy_id: str) -> dict:
        """面板「换IP」：绑定在这条代理上的号全部换出口。

        绑定关系以 proxy_store 为准：list_accounts() 的行里没有 proxy_id。
        """
        rotated, skipped = [], []
        for acc in self.list_accounts():
            info = proxy_store.get_account_proxy(acc["name"])
            if not info or info.get("id") != proxy_id:
                continue
            result = self.rotate_account_ip(acc["name"], force=True)
            (rotated if result.get("rotated") else skipped).append(acc["name"])
        return {"rotated": rotated, "skipped": skipped}

    def _on_egress_unhealthy(self, egress: str, reason: str) -> None:
        """某个出口被上游判异常时：动态代理的号直接换 IP，而不是干等冷却。

        静态代理没有可换的出口，保持原有冷却行为。
        """
        for name in self.accounts:
            try:
                if proxy_store.egress_key_for(name) != egress:
                    continue
            except Exception:  # noqa: BLE001
                continue
            # 提取型：把当前节点标记废弃，否则轮换后可能又挑回同一个坏节点
            marked_dead = False
            try:
                sess = proxy_store.get_session(name)
                if sess and sess.get("node_id"):
                    proxy_store.mark_node_dead(
                        int(sess["node_id"]), reason or "egress unhealthy")
                    marked_dead = True
            except Exception:  # noqa: BLE001
                pass
            try:
                # 刚把这个节点判废，就必须换走 —— 否则号被钉死在一个已知坏节点上，
                # 还要等「最小换IP间隔」才动。这里 force 只用于「已判定为坏」的确定场景，
                # 自动轮换的防刷间隔对其它情况照旧生效。
                result = self.rotate_account_ip(name, reason=reason,
                                                force=marked_dead)
            except Exception:  # noqa: BLE001
                continue
            if result.get("rotated"):
                logger.info("出口 %s 异常，已为 %s 换出口 IP（%s）", egress, name, reason)

    def site_of(self, name: str) -> str:
        """账号属于哪个站点（看 cookie 域名）：dola / doubao。浏览器登录号一律 dola。"""
        p = Path(self.accounts_dir) / name / "cookie_state.json"
        return sites.site_of_state_file(p) if p.is_file() else sites.DOLA

    def set_tier(self, name: str, tier: str) -> None:
        """豆包号会员档：免费号请求会员模型被拒 → free；会员模型出片成功 → member。"""
        self._ensure_meta(name)
        self._conn.execute("UPDATE accounts_meta SET tier=? WHERE name=?", (tier or "", name))
        self._conn.commit()

    def _pure_state(self, name: str) -> str | None:
        """cookie 账号的纯 API 状态文件；不存在则返回 None（走浏览器出片）。"""
        if not config.PURE_API_ENABLED:
            return None
        p = Path(self.accounts_dir) / name / "cookie_state.json"
        return str(p) if p.is_file() else None

    def _is_cookie_source(self, name: str) -> bool:
        meta = self._meta(name)
        return bool(meta and meta["source"] == "cookie")

    def refresh_doubao_download(self, account: str, vid: str, *,
                                require_unwatermarked: bool | None = None,
                                strict: bool = False,
                                source_strategy: str | None = None,
                                allow_source_fallback: bool | None = None,
                                video_model: str = "",
                                expected_source_kind: str | None = None) -> dict | None:
        from dola_pool.generation.doubao_gen import refresh_download_source
        state = self._pure_state(account)
        if not state or self.site_of(account) != sites.DOUBAO:
            return None
        if not strict:
            return refresh_download_source(state, self._proxy_url_for(account), vid)
        meta = self._meta(account)
        setting = None
        if meta is not None and "no_watermark" in meta.keys() and meta["no_watermark"] is not None:
            setting = bool(meta["no_watermark"])
        extra = {}
        if source_strategy:
            extra["source_strategy"] = source_strategy
        if allow_source_fallback is not None:
            extra["allow_source_fallback"] = allow_source_fallback
        if video_model:
            extra["video_model"] = video_model
        if expected_source_kind:
            extra["expected_source_kind"] = expected_source_kind
        return refresh_download_source(
            state, self._proxy_url_for(account), vid,
            require_unwatermarked=bool(require_unwatermarked),
            account_setting=setting, strict=True, **extra,
        )

    def fetch_conversation_video(self, account: str, conversation_id: str, *, reference_count: int = 0,
                                 duration: int | None = None, ratio: str | None = None,
                                 delivery_policy: str | None = None,
                                 require_unwatermarked: bool | None = None,
                                 source_strategy: str | None = None,
                                 allow_source_fallback: bool | None = None,
                                 expected_vid: str | None = None) -> dict:
        """超时任务自动取回：用该号（含它的代理）查一次已有会话，出片后按任务交付策略交付。线程里调用。"""
        state = self._pure_state(account)
        if state is None:
            raise RuntimeError(f"{account} 不是纯 API 账号，无法自动取回")
        if self.site_of(account) == sites.DOUBAO:
            from dola_pool.generation.doubao_gen import fetch_conversation_video as fetch_doubao
            extra = {}
            if source_strategy:
                extra["source_strategy"] = source_strategy
            if allow_source_fallback is not None:
                extra["allow_source_fallback"] = allow_source_fallback
            return fetch_doubao(state, conversation_id, proxy=self._proxy_url_for(account),
                                output_dir=config.DOWNLOAD_DIR, reference_count=reference_count,
                                duration=duration, ratio=ratio,
                                delivery_policy=delivery_policy,
                                require_unwatermarked=require_unwatermarked,
                                account=account, expected_vid=expected_vid, **extra)
        if delivery_policy == "link_only":
            raise PreSubmissionParametersError("仅直链模式目前仅支持豆包官方直链来源")
        from dola_pool.generation.pure_api_gen import fetch_conversation_video
        return fetch_conversation_video(state, conversation_id,
                                        proxy=self._proxy_url_for(account),
                                        output_dir=config.DOWNLOAD_DIR)

    def claim_recovered(self, account: str, model: str, duration: int | None,
                        result: dict | None = None, *, task_id: str | None = None) -> int:
        """取回成功按正常出片记账（带 task_id 时通过 quota_claims 账本跨库幂等）。"""
        if not sites.is_doubao_model(model) and is_work_request(model, duration, (result or {}).get("execution_mode", "auto")):
            submitted = float((result or {}).get("submitted_at") or time.time())
            meta = self._meta(account)
            until = max(submitted + WORK_QUOTA_SECONDS, float(meta["work_blocked_until"] or 0) if meta else 0)
            self._mark_work_blocked(account, until, WORK_QUOTA_NOTE + "（超时原会话已出片）")
            return 0
        claim_id = str(task_id or (result or {}).get("task_id") or "").strip()
        cost = self._duration_cost(model or "", int(duration or 0))
        if claim_id:
            quoted = int((result or {}).get("credits_used") or 0)
            segments = int((result or {}).get("pair_segments_charged") or 0)
            charge = (cost * segments if segments > 1 and cost else cost) or quoted or 1
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO quota_claims (task_id, account, cost, claimed_at) VALUES (?, ?, ?, ?)",
                    (claim_id, account, charge, time.time()),
                )
                if cur.rowcount == 0:
                    self._conn.execute("COMMIT")
                    return 0
                if getattr(self._claim, "__func__", None) is BrowserPool._claim and getattr(self._claim, "__self__", None) is self:
                    self._conn.execute(
                        "INSERT INTO usage(account, day, used) VALUES (?,?,?) "
                        "ON CONFLICT(account, day) DO UPDATE SET used=used+?",
                        (account, usage_day(), charge, charge),
                    )
                else:
                    self._claim(account, charge)
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")
                return charge
            except Exception:
                try:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
                raise
        return self._claim_for(account, cost, result or {})

    async def fetch_work_conversation_video(self, account: str, conversation_id: str, *,
                                            model="seedance-2.0", duration=WORK_DURATION, video_count=1,
                                            reference_count=0, ratio=None,
                                            delivery_policy: str | None = None,
                                            require_unwatermarked: bool | None = None,
                                            source_strategy: str | None = None,
                                            allow_source_fallback: bool | None = None,
                                            expected_vid: str | None = None) -> dict:
        """恢复查询与生成共用全局并发和账号锁，浏览器名额由 worker 管理。"""
        from dola_pool.automation.video_worker_agent import fetch_work_conversation_video
        async with self.semaphore:
            async with self._use_account(account, "recovering"):
                self._phases[account] = "只读检查超时原会话"
                extra = {}
                if delivery_policy is not None:
                    extra["delivery_policy"] = delivery_policy
                if require_unwatermarked is not None:
                    extra["require_unwatermarked"] = require_unwatermarked
                if source_strategy:
                    extra["source_strategy"] = source_strategy
                if allow_source_fallback is not None:
                    extra["allow_source_fallback"] = allow_source_fallback
                if expected_vid:
                    extra["expected_vid"] = str(expected_vid).strip()
                return await self._web_playable(await fetch_work_conversation_video(
                    account, conversation_id, model=model, duration=duration, video_count=video_count,
                    **({"ratio": ratio} if ratio else {}),
                    **({"reference_count": reference_count} if reference_count else {}),
                    **extra))

    def is_pure_account(self, name: str) -> bool:
        """这个号能不能走纯 API（cookie 来源 + 有 cookie_state.json）。

        服务重启后 `_resume_task` 用它决定走纯 API 重新受理，而不是调浏览器 resume
        （本机没有可用的 Chromium，调了只会报 driver 错误）。
        """
        return (
            self._pure_state(name) is not None
            and self._is_cookie_source(name)
            and not is_cloak_cookie_account(name)
        )

    async def _generate_effective(self, account, prompt, ratio, duration, model, *,
                                  on_conversation_id, on_poll, on_balance,
                                  reference_image_paths, on_retry=None, work_mode=False, video_count=1,
                                  execution_mode="auto", delivery_policy=None, require_unwatermarked=None,
                                  source_strategy=None, allow_source_fallback=None,
                                  browser_runtime: str = "patchright"):
        """cookie 账号走纯 API；失败直接抛出真实原因（不再回退浏览器）。

        浏览器 profile 对 cookie 号不可靠（导入的浏览器会话常显示已登出），
        所以 cookie 号只用纯 API；login 号走浏览器出片。
        """
        original_poll = on_poll
        def report_poll(now, **fields):
            progress = fields.get("progress")
            if progress:
                if "下载" in progress:
                    phase = "下载 / 处理中"
                elif "查询视频" in progress or "等待上游" in progress:
                    phase = "等待上游结果"
                elif "上传" in progress:
                    phase = "上传参考图"
                else:
                    phase = "准备生成"
                self._phases[account] = phase
            if original_poll:
                original_poll(now, **fields)
        on_poll = report_poll

        pure_state = self._pure_state(account)
        site = self.site_of(account)
        mode = self.execution_mode_for(account, execution_mode)
        work_mode = mode != "chat" and (work_mode or mode == "work" or uses_work_mode(model, duration))
        if browser_runtime not in ("patchright", "cloak"):
            raise PreSubmissionParametersError(f"不支持的浏览器诊断运行时: {browser_runtime}；尚未提交生成")
        if browser_runtime == "cloak" and (
                site != sites.DOLA or mode != "chat" or work_mode or pure_state is not None
                or is_cloak_cookie_account(account)):
            raise PreSubmissionParametersError(
                "CloakBrowser 诊断只适用于 Dola 登录号的普通 chat 模式；"
                "API/工作/已导入 Cloak Cookie 的账号不走此路径，本次尚未提交生成")
        if mode == "chat" and site == sites.DOUBAO and self._doubao_work_only(account):
            raise PreSubmissionParametersError(f"{account} 是豆包工作号，没有普通模式（chat）；请用 work 或 auto")
        if site == sites.DOUBAO or sites.is_doubao_model(model):
            if site != sites.DOUBAO or not sites.is_doubao_model(model):
                raise RuntimeError(f"{account} 是 {sites.SITE_LABELS[site]} 号，接不了模型 {model}")
            if pure_state is None and not (work_mode and (Path(self.accounts_dir) / account / "cookie_state.json").is_file()):
                raise RuntimeError(f"{account} 缺少可用的 cookie_state.json")
            if not work_mode:
                from dola_pool.generation.doubao_gen import generate_doubao_video
                extra = {}
                if delivery_policy is not None:
                    extra["delivery_policy"] = delivery_policy
                if require_unwatermarked is not None:
                    extra["require_unwatermarked"] = require_unwatermarked
                if source_strategy:
                    extra["source_strategy"] = source_strategy
                if allow_source_fallback is not None:
                    extra["allow_source_fallback"] = allow_source_fallback
                result = await asyncio.to_thread(
                    generate_doubao_video,
                    account=account, prompt=prompt, ratio=ratio, duration=duration,
                    model=model, cookie_state_path=pure_state,
                    proxy=self._proxy_url_for(account),
                    on_conversation_id=on_conversation_id, on_poll=on_poll,
                    on_balance=on_balance,
                    reference_image_paths=reference_image_paths,
                    **extra,
                )
                if result.get("validation_error"):
                    from dola_pool.dialogue.generation_errors import WorkVideoMismatchError
                    self._claim_for(account, self._duration_cost(model, duration), result)
                    raise WorkVideoMismatchError(result["validation_error"], await self._web_playable(result))
                return await self._web_playable(result)
        if delivery_policy == "link_only" and site != sites.DOUBAO:
            raise PreSubmissionParametersError("仅直链模式目前仅支持豆包官方直链来源")
        pure_cookie = (pure_state is not None and self._is_cookie_source(account)
                       and not is_cloak_cookie_account(account))
        if work_mode and pure_cookie and site != sites.DOUBAO:
            raise PreSubmissionParametersError(f"{account} 是纯 API 号，跑不了工作模式")
        if work_mode:
            # Dola 工作模式使用独立的 7 天额度；豆包沿用自己的套餐和额度。
            from dola_pool.automation.video_worker_agent import generate_work_video
            extra = {}
            if delivery_policy is not None:
                extra["delivery_policy"] = delivery_policy
            if require_unwatermarked is not None:
                extra["require_unwatermarked"] = require_unwatermarked
            if source_strategy:
                extra["source_strategy"] = source_strategy
            if allow_source_fallback is not None:
                extra["allow_source_fallback"] = allow_source_fallback
            result = await generate_work_video(
                account, prompt, ratio, on_conversation_id=on_conversation_id, on_poll=on_poll,
                reference_image_paths=reference_image_paths, duration=duration, model=model,
                video_count=video_count, **extra)
            if site == sites.DOLA:
                self._mark_work_blocked(account, None, WORK_QUOTA_NOTE)
            if result.get("duration_error") or result.get("validation_error"):
                if site == sites.DOUBAO:
                    self._claim_for(account, self._duration_cost(model, duration), result)
                from dola_pool.dialogue.generation_errors import WorkVideoMismatchError
                raise WorkVideoMismatchError(result.get("validation_error") or result["duration_error"],
                                             await self._web_playable(result))
            return await self._web_playable(result)
        if pure_cookie:
            # cookie 号：纯 API 出片；失败抛真实错误，不再回退浏览器
            result = await asyncio.to_thread(
                generate_pure_video,
                account=account, prompt=prompt, ratio=ratio, duration=duration,
                model=model, cookie_state_path=pure_state,
                proxy=self._proxy_url_for(account),
                on_conversation_id=on_conversation_id, on_poll=on_poll,
                on_balance=on_balance,
                reference_image_paths=reference_image_paths,
            )
        else:
            # login 账号走浏览器出片
            result = await generate_video(
                account, prompt, ratio, duration, model=model,
                on_conversation_id=on_conversation_id, on_poll=on_poll,
                on_balance=on_balance, reference_image_paths=reference_image_paths,
                on_retry=on_retry, browser_runtime=browser_runtime)
        return await self._web_playable(result)

    async def _web_playable(self, result: dict) -> dict:
        """上游成片是 HEVC，转成 H.264 后浏览器（画布 <video>）才能直接预览。

        转码是同步 subprocess（libx264 全量重编码，几秒到几十秒）。老实现直接在
        事件循环上跑，高并发时每完成一条视频就把整个进程卡住几秒 —— 轮询、
        管理接口、/health 全停，健康看门狗甚至会判死重启。必须放线程池。
        """
        converted = {}
        for item in [result] + list((result or {}).get("videos") or []):
            local = (item or {}).get("local_path")
            if local and Path(local).exists():
                if local not in converted:
                    converted[local] = str(await asyncio.to_thread(ensure_web_playable, local))
                item["local_path"] = converted[local]
        return result

    def test_generate_warnings(self, account: str, model: str = "", duration: int = 0,
                                execution_mode="auto") -> list[str]:
        """「测试生成」会强制用这个号真出片（不看分组/暂停/额度）。这些情况下大概率白撞，先提醒：

        风控 / 异常（含限流暂停）/ 出口正被限流 / 没绑代理走直连 / 今日额度不够。
        """
        row = next((a for a in self.list_accounts() if a["name"] == account), None)
        if not row:
            return []
        now = time.time()
        out: list[str] = []
        if row.get("risk_control"):
            out.append(f"该号在【风控】组（{(row.get('risk_reason') or '被登出或没回复')[:60]}），测试多半失败")
        until = float(row.get("abnormal_until") or 0)
        reason = str(row.get("abnormal_reason") or "")
        if until > now:
            left = _human_secs(until - now)
            if reason.startswith(self.THROTTLE_REASON_PREFIX):
                out.append(f"该号因上游临时异常或限流暂停中，还剩约 {left}；现在测试大概率再被拒，"
                           "还会让 dola 继续把它当成异常流量")
            else:
                out.append(f"该号在【异常】组（{reason[:60] or '生成异常'}），还剩约 {left} 自动恢复")
        egress_left = self.egress_throttle_remaining(account)
        if egress_left > 0:
            out.append(f"该号的出口 IP 正被上游限流，还剩约 {_human_secs(egress_left)}")
        try:
            proxied = bool(self._proxy_url_for(account))
        except Exception:  # noqa: BLE001
            proxied = True
        execution_mode = self.execution_mode_for(account, execution_mode)
        if ((config.ISOLATE_SHARED_EGRESS or uses_work_mode(model, duration, execution_mode))
                and self._proxy_disabled(account)):
            out.append("该号绑定的代理已停用，不会提交；请启用、更换或解绑代理")
        elif not proxied and row.get("site") != sites.DOUBAO:
            out.append("该号没绑代理，会用服务器本机 IP 直连；服务器不在日本/韩国时 dola 会拒绝"
                       "（710022002 或地区限制）")
        weekly = not sites.is_doubao_model(model) and uses_work_mode(model, duration, execution_mode)
        need = start_need(model or "", int(duration or 0)) if model and not weekly else 0
        if weekly and float(row.get("work_blocked_until") or 0) > now:
            out.append("该号的工作模式免费额度尚未恢复")
        remaining = int(row.get("remaining") or 0)
        if need and remaining < need:
            out.append(f"该号今日额度不够（剩 {remaining} 点，这条至少要 {need} 点）")
        return out

    async def test_generate(self, account: str, prompt: str, ratio: str | None = None,
                            duration: int = 10, model: str = "seedance-2.0-fast",
                            on_poll=None, on_conversation_id=None, execution_mode="auto", video_count=1,
                            reference_image_paths: list[str] | None = None,
                            delivery_policy: str | None = None,
                            require_unwatermarked: bool | None = None,
                            source_strategy: str | None = None,
                            allow_source_fallback: bool | None = None,
                            browser_runtime: str = "patchright") -> dict:
        """账号级测试出片：强制用指定账号生成一条，返回成功/失败与成品 URL。

        不经过号池选号调度（跳过 _schedulable / 每日上限等），只验证该号本身能否出片。
        仍走该号的代理与 profile（cookie 号走纯 API，login 号走浏览器）。
        """
        if account not in self.accounts:
            raise FileNotFoundError(f"profile 不存在: {account}")
        if browser_runtime not in ("patchright", "cloak"):
            raise ValueError(f"不支持的浏览器诊断运行时: {browser_runtime}")
        if execution_mode != "work" and self.site_of(account) == sites.DOUBAO and not sites.is_doubao_model(model):
            # 面板「测试生成」默认是 dola 模型：豆包号换成免费号也能用的 Mini（时长夹到 15 秒内）
            model = "doubao-seedance-2.0-mini"
            duration = max(sites.DOUBAO_MIN_DURATION, min(15, int(duration or 5)))
        lock = self._locks.setdefault(account, asyncio.Lock())
        execution_mode = self.execution_mode_for(account, execution_mode)
        using_work = uses_work_mode(model, duration, execution_mode)
        weekly = using_work and not sites.is_doubao_model(model)
        async with self.semaphore, self._use_account(account, "generating"):
            cost = self._duration_cost(model, duration)

            def on_balance(balance, source=""):
                self._set_credit_balance(account, balance, source)

            try:
                extra_delivery = {}
                if delivery_policy is not None:
                    extra_delivery["delivery_policy"] = delivery_policy
                if require_unwatermarked is not None:
                    extra_delivery["require_unwatermarked"] = require_unwatermarked
                if source_strategy:
                    extra_delivery["source_strategy"] = source_strategy
                if allow_source_fallback is not None:
                    extra_delivery["allow_source_fallback"] = allow_source_fallback
                runtime_kwargs = {"browser_runtime": browser_runtime} if browser_runtime == "cloak" else {}
                result = await self._generate_effective(
                    account, prompt, ratio, duration, model,
                    on_conversation_id=on_conversation_id, on_poll=on_poll, on_balance=on_balance,
                    reference_image_paths=list(reference_image_paths or []),
                    work_mode=using_work,
                    video_count=video_count,
                    execution_mode=execution_mode,
                    **extra_delivery,
                    **runtime_kwargs,
                )
                local = result.get("local_path")
                linked = result.get("delivery") == "link" and result.get("video_url")
                if not linked and (not local or not Path(local).exists()):
                    raise RuntimeError("出片未产出本地视频文件")
                if not weekly:
                    self._claim_for(account, cost, result)
                self._conn.execute(
                    "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                    (time.time(), account))
                self._conn.commit()
                self._clear_risk(account)
                self._reset_throttle_streak(account)
                # 管理员强制测试走通后，也应解除此前由限流造成的暂停，而不是只清计数。
                self._clear_throttle_abnormal(account)
                self.clear_egress_throttle(account)
                if linked:
                    return {"ok": True, "account": account, **result}
                return {
                    **result,
                    "ok": True,
                    "account": account,
                    "local_path": str(local),
                    "video_url": f"{config.PUBLIC_BASE}/videos/{Path(local).name}",
                    "conversation_id": result.get("conversation_id"),
                }
            except (PreSubmissionUploadError, PreSubmissionParametersError) as exc:
                return {"ok": False, "account": account, "error": str(exc), **upstream_error.failure_fields(exc)}   # 没发出去，不是超时
            except SubmissionUnconfirmedError as exc:
                return {"ok": False, "account": account, "error": str(exc),
                        "submission_unconfirmed": True, "recoverable": False,
                        **upstream_error.failure_fields(exc)}
            except TimeoutError as exc:
                if weekly:
                    self.note_work_suspect(account)
                return {"ok": False, "account": account, "error": f"生成超时: {exc}", **upstream_error.failure_fields(exc), "recoverable": True}
            except ShortClipError as exc:
                # 只给了短视频（例如 30 秒只回 15 秒）：不拼接、也不把这个号标成失败。
                return {"ok": False, "account": account, "error": str(exc)[:300], **upstream_error.failure_fields(exc)}
            except LoginExpiredError as exc:
                self._set_risk(account, str(exc))
                return {"ok": False, "account": account, "error": f"登录态失效: {exc}"}
            except FileNotFoundError as exc:
                return {"ok": False, "account": account, "error": f"profile 缺失: {exc}"}
            except WorkQuotaError as exc:
                self._mark_work_blocked(account, exc.until, str(exc))
                return {"ok": False, "account": account, "error": str(exc)[:1500], **upstream_error.failure_fields(exc)}
            except DoubaoModelLockedError as exc:
                self.set_tier(account, "free")
                return {"ok": False, "account": account, "error": str(exc)[:300], **upstream_error.failure_fields(exc)}
            except DoubaoPlanUnavailableError as exc:
                self._mark_abnormal(account, str(exc))
                return {"ok": False, "account": account, "error": str(exc)[:500], **upstream_error.failure_fields(exc)}
            except (AIAccountUnavailableError, VideoSkillUnavailableError) as exc:
                self._mark_abnormal(account, str(exc))
                return {"ok": False, "account": account, "error": str(exc)[:1500], **upstream_error.failure_fields(exc)}
            except DoubaoQuotaError as exc:
                self._mark_daily_limit(account, str(exc), until=quota_recover_at(str(exc)))
                return {"ok": False, "account": account, "error": str(exc)[:300], **upstream_error.failure_fields(exc)}
            except OfficialDeliveryError as exc:
                if not exc.quota_claimed and not weekly:
                    self._claim_for(account, cost, {"doubao_paid": exc.doubao_paid})
                    exc.quota_claimed = True
                self._conn.execute(
                    "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                    (time.time(), account))
                if exc.no_watermark_setting is not None:
                    self._conn.execute("UPDATE accounts_meta SET no_watermark=? WHERE name=?",
                                       (1 if exc.no_watermark_setting else 0, account))
                self._conn.commit()
                return {**exc.public_result(), "account": account}
            except Exception as exc:
                from dola_pool.dialogue.generation_errors import WorkVideoMismatchError
                if isinstance(exc, WorkVideoMismatchError):
                    result = exc.result
                    local = result.get("local_path")
                    return {**result, "ok": False, "account": account, "error": str(exc), **upstream_error.failure_fields(exc),
                            "video_url": f"{config.PUBLIC_BASE}/videos/{Path(local).name}" if local else result.get("video_url", "")}
                if "登录态失效" in str(exc):
                    self._set_risk(account, str(exc))
                elif classify_upstream_failure(str(exc)) == "transient":
                    # 测试生成没有“换号重试”的调度层；明确限流必须在这里落保护，
                    # 否则测试失败后正式队列仍会继续派这个号/出口。这里只登记，不重提。
                    self.note_account_throttle(account, str(exc))
                    self.note_egress_throttle(account, str(exc))
                    print(f"[pool] {account} 测试生成收到限流回执：已暂停账号及所属出口，本次不重试", flush=True)
                else:
                    self._note_upstream_failure(account, str(exc))
                return {"ok": False, "account": account, "error": str(exc)[:300], **upstream_error.failure_fields(exc)}

    async def generate_image(self, prompt: str, model: str, *, ratio: str | None = None,
                             size: str | None = None, n: int | None = None,
                             reference_image_paths: list[str] | None = None,
                             max_attempts: int = 3, deadline: float | None = None) -> dict:
        """生图（只接豆包）：挑豆包的纯 API 号，失败换号（最多 max_attempts 个号）。

        生图额度和视频点数是否共用还没实测清楚，所以**不记视频点数、不按点数分组挑号**：
        只跳过风控 / 待激活 / 异常 / 调度关闭 / 出口限流中 / 正在出片（同号互斥）的号。
        上游拒绝出图（审核）换号也一样，直接失败。
        """
        from dola_pool.generation.image_gen import ImageRefusedError
        from dola_pool.generation.image_gen import generate_image as gen_image
        spec = sites.image_spec(model)
        if spec is None:
            raise RuntimeError(f"不是生图模型: {model}")
        site = spec[0]
        blocked = (GROUP_RISK, GROUP_PENDING, GROUP_ABNORMAL)
        async with self.semaphore:
            tried: list[str] = []
            last_err: Exception | None = None
            while len(tried) < max(1, max_attempts) and (deadline is None or time.time() < deadline):
                rows = [a for a in self._sorted_accounts()
                        if a.get("site") == site and a["name"] not in tried
                        and a.get("group") not in blocked and a["scheduling"] and a["login_ok"] != 0
                        and not a["cooling"] and self.is_pure_account(a["name"])
                        and self.egress_throttle_remaining(a["name"]) <= 0]
                if not rows:
                    break
                free = [a for a in rows if not self._locks.setdefault(a["name"], asyncio.Lock()).locked()]
                if not free:
                    await asyncio.sleep(WAIT_FREE_ACCOUNT_STEP)      # 能接的号都在出片：等一会儿再挑
                    continue
                account = free[0]["name"]
                async with self._use_account(account, "generating"):
                    tried.append(account)
                    probe = await self.probe_hello_async(account)
                    if not probe.get("ok"):
                        last_err = RuntimeError(f"{account} 派单前探测没过：{probe.get('reason') or probe.get('status')}")
                        continue
                    try:
                        result = await asyncio.to_thread(
                            gen_image, account=account, prompt=prompt, model=model,
                            cookie_state_path=self._pure_state(account), ratio=ratio, size=size, n=n,
                            reference_image_paths=reference_image_paths,
                            proxy=self._proxy_url_for(account), output_dir=config.DOWNLOAD_DIR)
                    except ImageRefusedError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        message = str(exc)
                        if classify_upstream_failure(message) == "transient":
                            self.note_egress_throttle(account, message)
                        print(f"[pool] {account} 生图失败，换号: {message[:200]}", flush=True)
                        last_err = exc
                        continue
                    self._conn.execute("UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                                       (time.time(), account))
                    self.clear_egress_throttle(account)
                    return result
            label = sites.SITE_LABELS[site]
            if not tried:
                raise RuntimeError(f"号池里没有能生图的{label}号（需要 Cookie 导入、已激活、未被风控/限流）")
            raise RuntimeError(f"生图失败（依次尝试：{'、'.join(tried)}）：{str(last_err or '')[:600]}")

    def _meta_weight(self, name: str) -> int:
        m = self._meta(name)
        return int(m["weight"]) if m and m["weight"] else 1

    def _sync_engine(self) -> _PoolEngine:
        """从 accounts + proxy_store + accounts_meta 重建/刷新共享选号引擎。"""
        now = time.time()
        cfg_list = []
        duplicates = self._duplicate_owners()
        for name in self.accounts:
            meta = self._meta(name)
            try:
                proxy = self._proxy_url_for(name)
                route_available = True
            except RuntimeError:
                proxy, route_available = "", False
            cfg_list.append(_PoolAccountConfig(
                id=name,
                state_file=Path(self.accounts_dir) / name / "state.json",
                profile_dir=str(Path(self.accounts_dir) / name),
                proxy=proxy,
                egress_key=self._egress_for(name),
                enabled=bool(meta["scheduling"] if meta else True) and name not in duplicates and route_available,
                weight=self._meta_weight(name),
            ))
        engine = _PoolEngine(
            cfg_list,
            daily_success_limit=DAILY_LIMIT,
            max_open_accounts=config.MAX_OPEN_ACCOUNTS,
            isolate_shared_egress=config.ISOLATE_SHARED_EGRESS,
            fail_score_cap=config.FAIL_SCORE_CAP,
            min_submit_interval_seconds=config.MIN_SUBMIT_INTERVAL_SECONDS,
            probe_interval_seconds=config.PROBE_INTERVAL_SECONDS,
        )
        # 出口被判异常时给动态代理换 IP（静态代理走原冷却逻辑）
        engine.on_egress_unhealthy = self._on_egress_unhealthy
        for name in self.accounts:
            st = engine.states.get(name)
            m = self._meta(name)
            if not st:
                continue
            st.successes_today = self.used_today(name)
            if m and m["preferred"]:
                engine.set_preferred(name)
            if m:
                if m["cooldown_until"] and m["cooldown_until"] > now:
                    st.status = "cooldown"
                    st.cooldown_until = m["cooldown_until"]
                if m["rate_limited_until"] and m["rate_limited_until"] > now:
                    st.status = "cooldown"
                    st.cooldown_until = max(st.cooldown_until, m["rate_limited_until"])
                if m["quota_blocked_until"] and m["quota_blocked_until"] > now:
                    st.status = "cooldown"
                    st.cooldown_until = max(st.cooldown_until, m["quota_blocked_until"])
                if m["login_ok"] == 0 and m["login_checked_at"]:
                    st.status = "expired"
                elif m["login_ok"] == 1:
                    st.status = "healthy"
                elif m["login_ok"] is None:
                    st.status = "standby"
                if m["failed_at"] and m["failed_at"] > 0:
                    st.consecutive_failures = max(st.consecutive_failures, 1)
        self._engine = engine
        return engine

    def preview_route(self) -> dict:
        return self._sync_engine().preview_route()

    def set_preferred(self, name: str | None) -> None:
        self._conn.execute(
            "UPDATE accounts_meta SET preferred=? WHERE name=?",
            (1 if name else 0, name or ""),
        )
        if name:
            self._conn.execute(
                "UPDATE accounts_meta SET preferred=0 WHERE name<>?", (name,)
            )
        self._conn.commit()
        engine = self._sync_engine()
        engine.set_preferred(name)

    def set_weight(self, name: str, weight: int) -> None:
        self._conn.execute(
            "UPDATE accounts_meta SET weight=? WHERE name=?", (max(1, int(weight)), name)
        )
        self._conn.commit()

    def mark_egress_unhealthy(self, egress: str, reason: str = "", seconds: int = 120):
        engine = self._sync_engine()
        engine.mark_egress_unhealthy(egress, reason, seconds)
        return engine.isolation_report()

    def rebalance_proxy_bindings(self) -> dict:
        from dola_pool.scheduling.pool import ProxyBindError
        proxy_ids = [p["id"] for p in proxy_store.list_proxies()
                     if p.get("enabled") is not False]
        if not proxy_ids:
            raise ProxyBindError("proxy_pool_empty")
        busy = {n for n in self.accounts if self._locks.get(n) and self._locks[n].locked()}
        idle = [n for n in self.accounts if n not in busy]
        moved = 0
        for i, name in enumerate(idle):
            pid = proxy_ids[i % len(proxy_ids)]
            if (proxy_store.get_account_proxy(name) or {}).get("id") == pid:
                continue
            proxy_store.set_account_proxy(name, pid)
            moved += 1
        distribution = {pid: 0 for pid in proxy_ids}
        for name in self.accounts:
            info = proxy_store.get_account_proxy(name)
            if info and info["id"] in distribution:
                distribution[info["id"]] += 1
        return {"moved_count": moved, "busy_count": len(busy), "distribution": distribution}

    def bind_proxies(self, proxies: list[str], force: bool = False, mode: str = "sticky") -> dict:
        from dola_pool.scheduling.pool import ProxyBindError
        if mode != "sticky":
            raise ProxyBindError("unsupported_mode", {"mode": mode})
        if not proxies:
            raise ProxyBindError("proxy_pool_empty")
        ids = [self._ensure_proxy_row(u) for u in proxies]
        needed = len(self.accounts)
        if len(ids) < needed:
            if not force:
                raise ProxyBindError(
                    "proxy_pool_short",
                    {"needed": needed, "got": len(ids), "short": needed - len(ids)},
                )
            ids = (ids * ((needed // len(ids)) + 1))[:needed]
        bound = []
        skipped = []
        for i, name in enumerate(self.accounts):
            if self._locks.get(name) and self._locks[name].locked():
                skipped.append({"id": name})
                continue
            pid = ids[i]
            proxy_store.set_account_proxy(name, pid)
            bound.append({"id": name, "proxy": proxies[i % len(proxies)]})
        return {"ok": True, "bound": bound, "skipped": skipped}

    @staticmethod
    def _ensure_proxy_row(url: str) -> str:
        from urllib.parse import unquote, urlsplit
        if "://" not in (url or ""):
            url = "http://" + url
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        user = unquote(parts.username or "")
        pwd = unquote(parts.password or "")
        for p in proxy_store.list_proxies():
            if p["host"] == host and p["port"] == port:
                return p["id"]
        name = f"auto-{host}-{port}"
        try:
            return proxy_store.create_proxy(name, parts.scheme, host, port, user, pwd)["id"]
        except ValueError:
            for p in proxy_store.list_proxies():
                if p["host"] == host and p["port"] == port:
                    return p["id"]
            raise

    def activate_standby(self, probe_fn, region: str, version: str):
        engine = self._sync_engine()
        activated = engine.activate_standby(probe_fn, region, version)
        if activated:
            self.set_login_status(activated, True)
        return activated

    def probe_all(self, probe_fn, region: str, version: str) -> list:
        engine = self._sync_engine()
        results = engine.probe_all(probe_fn, region, version)
        for account, ok, detail in results:
            self.set_login_status(account, ok)
        return results

    def engine_snapshot(self) -> dict:
        return self._sync_engine().snapshot_meta()

    async def resume_video(self, account: str, conversation_id: str, timeout: int,
                           on_poll=None, duration: int | None = None,
                           ratio: str | None = None, cost: int = 1) -> dict:
        """恢复已受理会话；不参与选号，也不因账号当前额度状态跳过。"""
        async with self.semaphore:
            lock = self._locks.setdefault(account, asyncio.Lock())
            async with self._use_account(account, "recovering"):
                def on_balance(balance, source=""):
                    self._set_credit_balance(account, balance, source)
                try:
                    result = await self._web_playable(await service_state.guard(resume_video(
                        account, conversation_id, timeout,
                        on_poll=on_poll, on_balance=on_balance,
                        duration=duration, ratio=ratio)))
                    self._claim_for(account, cost, result)
                    self._conn.execute(
                        "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                        (time.time(), account))
                    self._conn.commit()
                    return result
                except TimeoutError:
                    raise
                except LoginExpiredError as e:
                    print(f"[pool] {account} 登录态失效，标记需重新登录: {e}", flush=True)
                    self._set_risk(account, str(e))
                    self._conn.execute(
                        "UPDATE accounts_meta SET login_ok=0, login_checked_at=? WHERE name=?",
                        (time.time(), account))
                    self._conn.commit()
                    raise

    async def generate_video(self, prompt: str, ratio: str = None, duration: int = None,
                             model: str = "seedance_v2.0", on_conversation_id=None,
                             on_poll=None, on_balance=None,
                             reference_image_paths: list[str] | None = None,
                             on_account_try=None, max_attempts: int = 3,
                             deadline: float | None = None, on_wait=None,
                             attempt_timeout: float | None = None, on_dispatch=None,
                             on_attempt_end=None, on_pair_state=None, pair_state=None,
                             excluded_accounts: set[str] | None = None, work_context=False,
                             _ai_retry_state=None, _on_ai_switch=None, execution_mode="auto", video_count=1,
                             delivery_policy: str | None = None,
                             require_unwatermarked: bool | None = None,
                             source_strategy: str | None = None,
                             allow_source_fallback: bool | None = None) -> dict:
        """挑一个可调度且空闲的号出片；失败自动换号重试（最多 max_attempts 次）。

        2.0 的 30 秒（工作模式开着时）交给 generate_work_pair：两段 15 秒各走一遍这里。

        on_wait(note)：排队 / 换号时回传一句给人看的原因（含 dola 原话），面板「报错/备注」显示。

        - 按模型分流：seedance-2.0（3 点）只从【满额】组取号；seedance-2.5（2 点）
          先取【半额】、半额空了再用【满额】兜底；冷却/风控/待激活/异常 一律不派发。
        - 2.0 撞上「满额暂时用完」→ 排队等待（DOLA_V20_WAIT_SECONDS），超时才报错。
        - 失败换号继续（额度不足→冷却、每日上限→冷却、内容拒稿→只记备注、
          普通失败→连续 3 次进【异常】组）；2.1.0 P3 起不再有「叠加失败/全池重置」。
        - TimeoutError（已拿到 conversation_id 后轮询超时）→ 不换号直接失败：
          Dola 端可能仍在生成，换号重提会重复扣额度/重复出片。
        - max_attempts <= 0 表示不限次数：在 deadline（任务总时限）之前一轮轮换号重试，
          到点仍未出片才判失败。
        """
        if delivery_policy == "link_only":
            if not sites.is_doubao_model(model):
                raise PreSubmissionParametersError("仅直链模式目前仅支持豆包官方直链来源")
            if int(video_count or 1) > 1:
                raise PreSubmissionParametersError("仅直链模式不支持多条视频批量交付")
            if uses_work_pair(model, duration, execution_mode):
                raise PreSubmissionParametersError("仅直链模式不支持 30 秒分段拼接")
        if uses_work_pair(model, duration, execution_mode) or pair_state and is_work_request(model, duration, execution_mode) and int(duration) == 30:
            return await self.generate_work_pair(
                prompt, ratio, model, on_conversation_id=on_conversation_id, on_poll=on_poll,
                on_balance=on_balance, reference_image_paths=reference_image_paths,
                on_account_try=on_account_try, max_attempts=max_attempts, deadline=deadline,
                on_wait=on_wait, attempt_timeout=attempt_timeout, on_dispatch=on_dispatch,
                on_attempt_end=on_attempt_end, on_pair_state=on_pair_state, pair_state=pair_state,
                excluded_accounts=excluded_accounts)
        gate = self.semaphore
        limit, active = getattr(gate, "limit", 0), getattr(gate, "active", 0)
        if on_wait and limit and active >= limit:
            # 只在真的满了才这样写；「不限」或还有空位时不会在这里等
            on_wait(f"排队中：等待全局并发名额（上限 {limit}，占用 {active}）")
        async with gate:
            if on_wait:
                on_wait("排队中：正在挑选可用账号（派单前检查登录）")
            dispatched = False
            if attempt_timeout is not None:
                deadline = time.time() + max(1, config.MAX_QUEUE_WAIT_SECONDS)
            self._sync_engine()
            cost = self._duration_cost(model, duration)
            need = start_need(model, duration)      # 派号门槛（2.0 只要还有额度）；记账仍按 cost
            allowed_groups = self._allowed_quota_groups(model, duration)
            # 工作模式有自己的 7 天额度：不看、也不扣每日聊天额度
            browser_work = uses_work_mode(model, duration, execution_mode) or work_context and is_work_request(model, duration)
            work_job = browser_work and not sites.is_doubao_model(model)
            if work_job:
                need, allowed_groups = 0, (GROUP_FULL, GROUP_HALF, GROUP_COOLING)
            want_site = sites.site_for_model(model)
            member_only = sites.doubao_member_only(model)
            # 豆包 2.5 原生 30 秒：不走 dola 的两段拼接
            pair_job = self._is_pair_job(duration) and want_site == sites.DOLA and not browser_work
            if want_site == sites.DOUBAO:
                allowed_groups = (GROUP_FULL, GROUP_HALF)
                rows = [a for a in self.list_accounts() if a.get("site") == sites.DOUBAO]
                if not rows:
                    raise RuntimeError(f"号池里没有豆包号，接不了 {model}；请先在账号管理导入 doubao.com 的 Cookie")
                if execution_mode == "chat" and all(a.get("doubao_account_type") == "work" for a in rows):
                    raise RuntimeError("号池里的豆包号都是工作号，没有普通模式（chat）；请改用 execution_mode=work 或 auto")
                if member_only and all(a.get("tier") == "free" for a in rows):
                    raise RuntimeError(f"{model} 只有豆包会员号能用，号池里的豆包号都是免费号；"
                                       "免费号请用 doubao-seedance-2.0-mini 或 doubao-seedance-2.0-fast")
            last_err = None
            attempt = 0
            tried: set[str] = set()
            tried_order: list[str] = []
            wait_deadline = 0.0
            group_deadline = 0.0
            group_wait = False
            throttle_wait = False
            throttle_deadline = 0.0
            throttle_announced = False
            busy_announced = False
            busy_timeout = False
            temporary_wait_deadline = time.time() + max(1, config.MAX_QUEUE_WAIT_SECONDS)
            last_temporary_reason = ""
            non_pure_announced = False
            # max_attempts <= 0：不限次数，只要没到 deadline 就一轮轮换号重试。
            unlimited = max_attempts <= 0
            generation_retries = 0     # 已提交且上游确认失败后的换号重提次数
            creation_retries = 0
            portrait_retries = 0       # 肖像保护拒绝（未开始生成）后的换号重提次数
            ai_retry_state = _ai_retry_state if _ai_retry_state is not None else {"ai_switches": 0}
            last_note = [""]

            def say(note: str) -> None:
                """排队原因回传给任务（同一句不重复写库）。"""
                if not on_wait or not note or note == last_note[0]:
                    return
                last_note[0] = note
                try:
                    on_wait(note)
                except Exception:
                    pass

            def serves_mode(a) -> bool:
                """显式 chat 不派给豆包工作号（它们只有工作模式）。"""
                return not (execution_mode == "chat" and want_site == sites.DOUBAO
                            and a.get("doubao_account_type") == "work")

            def attempts_left() -> bool:
                return unlimited or attempt < max_attempts

            def time_left() -> bool:
                return deadline is None or time.time() < deadline

            while attempts_left() and time_left():
                if work_job:
                    exhausted = self._work_all_blocked(want_site)
                    if exhausted:
                        raise RuntimeError(exhausted)
                if want_site == sites.DOUBAO:
                    locked = doubao_all_locked([a for a in self.list_accounts() if serves_mode(a)], model, member_only,
                                               deadline if deadline is not None else time.time())
                    if locked:
                        raise RuntimeError(locked)
                picked = False
                temporary_reason = ""
                temporary_delay = WAIT_FREE_ACCOUNT_STEP
                waiting_possible = False
                group_wait = False
                throttle_wait = False
                throttle_min = float("inf")
                short_only = True          # 本轮没派出去的号是否「只是今日余额不够这一单」
                short_seen = 0
                non_pure: list[str] = []   # pair 单跳过的浏览器登录号（拼接只走纯 API）
                busy_names: list[str] = []  # 能接单、但正被别的任务占着出片的号
                disabled_proxies: list[str] = []
                candidates = self._ordered_candidates(allowed_groups)
                for a in (self._work_order(candidates) if work_job else candidates):
                    if a["name"] in tried or a["name"] in (excluded_accounts or ()):
                        continue
                    # 站点要对上：dola 模型只派 dola 号，豆包模型只派豆包号
                    if a.get("site", sites.DOLA) != want_site:
                        continue
                    if not serves_mode(a):
                        continue
                    account_work = browser_work
                    if want_site == sites.DOUBAO:
                        account_work = self.execution_mode_for(a["name"], execution_mode) == "work"
                    # 会员模型（豆包 2.0 标准版 / 2.5）不派给已知的免费号
                    if member_only and a.get("tier") == "free":
                        continue
                    if work_job:
                        # 每日额度用完（冷却组）的号照样能接 15 秒；风控/待激活/异常不派
                        if a.get("group") in self.BLOCKED_GROUPS and a.get("group") != GROUP_COOLING:
                            continue
                        if not self._work_ready(a):
                            continue
                    else:
                        # 冷却/风控/待激活/异常一律不派发
                        if a.get("group") in self.BLOCKED_GROUPS:
                            continue
                        # 额度组门槛：2.0 只吃满额；2.5 半额优先、满额兜底
                        if self._quota_group(a) not in allowed_groups:
                            if a["remaining"] < need:
                                short_seen += 1     # 余额本来就不够这一单：等也等不来（要到明天重置）
                            else:
                                group_wait = True
                            continue
                        if not self._schedulable(a):
                            continue
                        if a["remaining"] < need:
                            short_seen += 1
                            continue
                    if (config.ISOLATE_SHARED_EGRESS or account_work) and self._proxy_disabled(a["name"]):
                        disabled_proxies.append(a["name"])
                        continue
                    # 两段拼接只在纯 API 路径实现（浏览器号会按 30 秒原样提交，拿不到片）
                    if pair_job and not self.is_pure_account(a["name"]):
                        non_pure.append(a["name"])
                        continue
                    # 出口被上游限流（710022002）中：同出口的号都先别动，等出口恢复
                    throttled = self.egress_throttle_remaining(a["name"])
                    if throttled > 0:
                        throttle_wait = True
                        throttle_min = min(throttle_min, throttled)
                        continue
                    if config.ISOLATE_SHARED_EGRESS and self._egress_blocked(a["name"]):
                        temporary_reason = "共享代理出口正在被其他任务占用或暂时暂停，等待释放（保持同出口隔离）"
                        continue
                    account = a["name"]
                    route = self._upload_routes.get(self._safe_egress(account))
                    if reference_image_paths and route and route["until"] > time.time():
                        remaining = route["until"] - time.time()
                        temporary_reason = f"上传线路暂时暂停，约 {max(1, int(remaining))} 秒后重新检查；线路诊断：{route['reason']}"
                        temporary_delay = min(temporary_delay, max(.05, remaining))
                        continue
                    if self._recently_failed(account):
                        temporary_reason = "可用账号刚有失败尝试，等待短时冷却结束"
                        continue
                    lock = self._locks.setdefault(account, asyncio.Lock())
                    # 并发任务跳过已占用账号，避免多个请求排队到同一个 profile。
                    if lock.locked():
                        waiting_possible = True
                        busy_names.append(account)
                        continue
                    async with self._use_account(account, "generating"):
                        latest = next(x for x in self.list_accounts() if x['name'] == account)
                        if not (self._work_ready(latest) if work_job else self._schedulable(latest)):
                            continue  # 等待期间状态变化
                        if not dispatched:
                            dispatched = True
                            if attempt_timeout is not None:
                                window = max(attempt_timeout, config.WORK_RETRY_SECONDS) if account_work else attempt_timeout
                                deadline = time.time() + window
                            if on_dispatch:
                                on_dispatch()
                        # 先确认代理出口连得上（粘性住宅 IP 会掉线）：不通就自动换 IP，仍不通本轮跳过，
                        # 不记风控、不扣额度——此时还没打开浏览器，更没提交生成。
                        alive, egress_note = await self.ensure_live_egress(account)
                        if egress_note:
                            say(f"{account} {egress_note}" + ("" if alive else " → 换下一个号（尚未提交生成）"))
                        if not alive:
                            tried.add(account)
                            tried_order.append(account)
                            self._mark_attempt_failed(account)
                            continue
                        # 派发前先发一句「你好」：被登出/没回复 → 该号进【风控】组，换下一个号。
                        probe = await self.probe_hello_async(account)
                        if not probe.get("ok"):
                            print(f"[pool] {account} 你好探测未通过（{probe.get('reason')}）"
                                  f"（{probe.get('status')}）→ 本次跳过该号"
                                  + ("，已进【风控】组" if probe.get("status") in ("logged_out", "no_reply")
                                     else "（软失败，不判风控）"), flush=True)
                            say(f"{account} 派单前探测没过（dola：{probe.get('reason') or probe.get('status')}）→ 换下一个号")
                            tried.add(account)
                            tried_order.append(account)
                            self._mark_attempt_failed(account)
                            continue
                        # 探测和出片是同一条上游提交通道：真探过的话留出间隔再提交，
                        # 否则容易被上游判「访问频繁」(710022002)。
                        gap = config.HELLO_PROBE_SUBMIT_GAP_SECONDS
                        if gap > 0 and probe.get("probed"):
                            await asyncio.sleep(gap)
                        picked = True
                        wait_deadline = 0.0
                        group_deadline = 0.0
                        attempt += 1
                        if on_account_try:
                            on_account_try(account, attempt)
                        attempt_started = time.time()
                        attempt_error = None
                        last_err = None
                        try:
                            def on_balance(balance, source=""):
                                self._set_credit_balance(account, balance, source)

                            # Synchronous pure-API workers own their network timeouts;
                            # cancelling to_thread would not stop their submission.
                            # 工作模式要排队等名额、开浏览器，有自己的时限，不套提交准备超时
                            browser_preparation = (not self.is_pure_account(account) and want_site == sites.DOLA
                                                   and not work_job)
                            preparation = asyncio.timeout(config.PREPARE_TIMEOUT if browser_preparation else None)
                            def acknowledged(*args):
                                if browser_preparation and not preparation.expired():
                                    preparation.reschedule(None)
                                if on_conversation_id:
                                    on_conversation_id(*args)

                            def restarted():
                                # 被拒后改用 CloakBrowser 重发：重开浏览器要时间，提交准备时限重新计
                                if browser_preparation and not preparation.expired():
                                    preparation.reschedule(
                                        asyncio.get_running_loop().time() + config.PREPARE_TIMEOUT)
                            try:
                                async with preparation:
                                    extra_delivery = {}
                                    if delivery_policy is not None:
                                        extra_delivery["delivery_policy"] = delivery_policy
                                    if require_unwatermarked is not None:
                                        extra_delivery["require_unwatermarked"] = require_unwatermarked
                                    if source_strategy:
                                        extra_delivery["source_strategy"] = source_strategy
                                    if allow_source_fallback is not None:
                                        extra_delivery["allow_source_fallback"] = allow_source_fallback
                                    # 服务停止时浏览器随之被关，这时的报错是中断，不能换号重提、不能记到账号头上
                                    result = await service_state.guard(self._generate_effective(
                                        account, prompt, ratio, duration, model=model,
                                        on_conversation_id=acknowledged, on_poll=on_poll,
                                        on_balance=on_balance,
                                        reference_image_paths=reference_image_paths,
                                        on_retry=restarted, work_mode=account_work, video_count=video_count,
                                        execution_mode=execution_mode, **extra_delivery))
                            except TimeoutError:
                                if preparation.expired():
                                    raise TimeoutError(
                                        f"提交准备超时：{config.PREPARE_TIMEOUT}s 内未确认上游会话；"
                                        "提交结果不确定，未自动换号重提")
                                raise
                            if not work_job:
                                self._claim_for(account, cost, result)
                            self._conn.execute(
                                "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                                (time.time(), account))
                            self._conn.commit()
                            if member_only and a.get("tier") != "member":
                                self.set_tier(account, "member")
                            if result.get("no_watermark_setting") is not None:
                                self._conn.execute("UPDATE accounts_meta SET no_watermark=? WHERE name=?",
                                                   (1 if result["no_watermark_setting"] else 0, account))
                            self._fail_streak.pop(account, None)   # 出片成功 → 连续失败清零
                            self._reset_throttle_streak(account)   # 连续限流计数也清零
                            self.clear_egress_throttle(account)    # 出口走通 → 退避清零
                            return result
                        except DoubaoModelLockedError as e:
                            # 免费号请求会员模型：上游没扣额度，也不是号的毛病 → 记「免费号」，换号
                            print(f"[pool] {account} 不是豆包会员，接不了 {model} → 记为免费号、换号: {e}",
                                  flush=True)
                            self.set_tier(account, "free")
                            last_err = e
                            say(f"{account} 是豆包免费号，用不了 {model} → 换会员号")
                            tried.add(account)
                            tried_order.append(account)
                            continue
                        except DoubaoPlanUnavailableError as e:
                            self._mark_abnormal(account, str(e))
                            say(f"{account} 当前套餐不支持创作，暂停派发并检查其他豆包号")
                            last_err = e
                        except DoubaoQuotaError as e:
                            until = quota_recover_at(str(e))
                            print(f"[pool] {account} 豆包额度用完，锁到"
                                  f"{_beijing_clock(until) if until else '额度刷新'}: {e}", flush=True)
                            self._mark_daily_limit(account, str(e), until=until)
                            last_err = e
                        except CreditInsufficientError as e:
                            print(f"[pool] {account} 生成前积分不足，跳过: {e}", flush=True)
                            self._mark_quota_blocked(account, str(e))
                            last_err = e
                        except UnsupportedDurationError as e:
                            attempt_error = e
                            # 上游明确说这个时长不支持：换号也是同样回答，直接失败、别再挨个号白撞
                            print(f"[pool] {account} 时长不支持，任务直接失败: {e}", flush=True)
                            raise RuntimeError(str(e)) from e
                        except ShortClipError as e:
                            # 30 秒只要原生成片：上游这次只给了短视频就换号重试，不做两段拼接，
                            # 也不把号标成失败（短视频是上游行为，不是这个号的错）。
                            print(f"[pool] {account} 只出了短视频，不拼接，换号重试: {e}", flush=True)
                            last_err = e
                        except AbnormalNoAckError as e:
                            # 派发后 5 分钟一句回执都没有：这是账号侧异常 → 进【异常】组，换号重试
                            print(f"[pool] {account} 派发后无任何回执 → 进【异常】组，换号: {e}", flush=True)
                            self._mark_abnormal(account, str(e))
                            last_err = e
                        except WorkQuotaError as e:
                            print(f"[pool] {account} 工作模式额度用完，锁到"
                                  f"{_beijing_clock(e.until) if e.until else '7 天后'}，换号: {e}", flush=True)
                            self._mark_work_blocked(account, e.until, str(e))
                            say(f"{account} 的 15 秒免费额度已用完（每号 7 天 1 条）→ 换号")
                            last_err = e
                        except AccountLimitedError as e:
                            print(f"[pool] {account} 达到每日上限，立即换号: {e}", flush=True)
                            self._mark_daily_limit(account, str(e))
                            last_err = e
                        except CreditError as e:
                            print(f"[pool] {account} 额度不足，换号: {e}", flush=True)
                            # 额度不足 = 本次不可用，按额度口径落到冷却组（额度刷新时恢复）
                            self._mark_quota_blocked(account, f"额度不足: {e}")
                            last_err = e
                        except SendFailedError as e:
                            # 页面明确显示发送失败：会话没建成、没扣额度，换号重发不会重复出片。
                            # 这个号多半被 dola 限制了发送，冷却 30 分钟再派。
                            print(f"[pool] {account} 消息没发出去，冷却 {COOLDOWN_SEC // 60} 分钟后再派，换号: {e}",
                                  flush=True)
                            self._conn.execute(
                                "UPDATE accounts_meta SET cooldown_until=? WHERE name=?",
                                (time.time() + COOLDOWN_SEC, account))
                            self._conn.commit()
                            last_err = e
                        except SubmissionUnconfirmedError as e:
                            # The request may have been accepted even though no conversation ID
                            # was observed. Never replay it through CloakBrowser or another account.
                            self._conn.execute(
                                "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                                (time.time(), account))
                            self._conn.commit()
                            print(f"[pool] {account} 提交结果未确认，停止当前任务的所有自动重试: {e}", flush=True)
                            raise
                        except RiskControlError as e:
                            message = str(e)
                            # 浏览器提交路径也可能直接返回 710022002；它属于出口/账号
                            # 限流，不应只按通用滑块风控处理，否则下一个任务会立即重撞。
                            if classify_upstream_failure(message) == "transient":
                                self.note_egress_throttle(account, message)
                                self.note_account_throttle(account, message)
                            print(f"[pool] {account} 风控/限流，冷却后换号: {e}", flush=True)
                            self._conn.execute(
                                "UPDATE accounts_meta SET cooldown_until=? WHERE name=?",
                                (time.time() + COOLDOWN_SEC, account))
                            self._conn.commit()
                            last_err = e
                        except AIAccountUnavailableError as e:
                            attempt_error = e
                            self._mark_abnormal(account, str(e))
                            if ai_retry_state.get("ai_switches", 0) >= dola_responder.AI_SWITCH_LIMIT or not time_left():
                                raise
                            ai_retry_state["ai_switches"] = ai_retry_state.get("ai_switches", 0) + 1
                            if _on_ai_switch:
                                _on_ai_switch()
                            say(f"{account} {e} → 检查其他账号（AI 换号 {ai_retry_state['ai_switches']}/{dola_responder.AI_SWITCH_LIMIT}）")
                            last_err = e
                        except VideoSkillUnavailableError as e:
                            attempt_error = e
                            self._mark_abnormal(account, str(e))
                            if creation_retries >= 2 or not time_left():
                                raise
                            creation_retries += 1
                            say(f"{account} 未进入视频创作，暂停派发并检查其他账号（{creation_retries}/2）")
                            last_err = e
                        except OfficialDeliveryError as e:
                            attempt_error = e
                            if not e.quota_claimed and not work_job:
                                self._claim_for(account, cost, {"doubao_paid": e.doubao_paid})
                                e.quota_claimed = True
                            self._conn.execute(
                                "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                                (time.time(), account))
                            if e.no_watermark_setting is not None:
                                self._conn.execute("UPDATE accounts_meta SET no_watermark=? WHERE name=?",
                                                   (1 if e.no_watermark_setting else 0, account))
                            self._conn.commit()
                            raise
                        except UpstreamReplyError as e:
                            attempt_error = e
                            if not e.allow_account_retry:
                                raise
                            if (portrait_refusal(e) and portrait_retries < config.PORTRAIT_RETRIES
                                    and time_left()):
                                # 肖像保护的审核结果因号而异（2026-11-02 同图同词 4 个号 2 过 2 拒）；
                                # 拒绝时没开始生成、不扣点，换号重提不会重复出片
                                portrait_retries += 1
                                self._note_upstream_failure(account, str(e), attempt)
                                say(f"{account} 被 dola 以肖像保护拒绝（未生成、不扣点）→ 换号重提 "
                                    f"{portrait_retries}/{config.PORTRAIT_RETRIES}")
                                print(f"[pool] {account} 肖像保护拒绝（未生成）→ 换号重提 "
                                      f"{portrait_retries}/{config.PORTRAIT_RETRIES}", flush=True)
                                last_err = e
                            elif (isinstance(e, UpstreamGenerationFailed) and e.retryable
                                  and generation_retries < config.GENERATION_FAILURE_RETRIES and time_left()):
                                # The original conversation ended with a failed creation card and
                                # no video, so resubmitting elsewhere cannot duplicate a result.
                                generation_retries += 1
                                print(f"[pool] {account} 上游确认生成失败（fail_code={e.code}，会话 "
                                      f"{e.conversation_id} 已结束）→ 换号重提 {generation_retries}/"
                                      f"{config.GENERATION_FAILURE_RETRIES}", flush=True)
                                last_err = e
                            else:
                                raise
                        except (PreSubmissionUploadError, PreSubmissionParametersError) as e:
                            # Upload or parameter selection failed before the browser sent the generation prompt.
                            # Safe to try another account using its own profile/proxy.
                            # Do not consume quota or mark the account as risk-controlled.
                            last_err = e
                            if isinstance(e, UploadRouteError) and upload_host_bypassed(e.host):
                                # 上传本来就是服务器直连、不经该号代理：暂停这条代理线路没有意义
                                print(f"[pool] {account} 参考图直连上传失败（{e.host}）→ 换号重试", flush=True)
                            elif isinstance(e, UploadRouteError):
                                route_key = self._safe_egress(account)
                                # Pause first so concurrent dispatches do not stampede the same route.
                                record = {"until": time.time() + 300, "reason": redact_error(e)}
                                self._upload_routes[route_key] = record
                                diagnostic = await asyncio.to_thread(diagnose_upload_route, account, e.host)
                                record["reason"] += "；" + diagnostic["detail"]
                                record["until"] = time.time() + (300 if diagnostic['reachable'] is False else 30)
                                if on_poll:
                                    from dola_pool.automation.browser_feedback import emit
                                    emit(on_poll, progress=record["reason"])
                        except TimeoutError as e:
                            attempt_error = e
                            # 请求已拿到 conversation_id 后仍可能在 Dola 端继续生成。
                            # 未成功出片不扣点（2026-09-02 规则）；也绝不能换号重提
                            # （Dola 端可能仍在生成，会重复出片）。
                            self._conn.execute(
                                "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                                (time.time(), account))
                            self._conn.commit()
                            if work_job:
                                self.note_work_suspect(account)
                            raise
                        except RegionRestrictedError as e:
                            # 出口地区问题，不是账号掉登录：不标风控/不改登录态；动态代理换个出口。
                            rotated = None
                            try:
                                rotated = await asyncio.to_thread(
                                    proxy_store.rotate_account_session, account, reason="Dola 地区受限页")
                            except Exception as exc:  # noqa: BLE001 - 换出口失败不影响换号
                                print(f"[pool] {account} 换动态出口失败: {redact_error(exc)}", flush=True)
                            if rotated and self._engine:
                                self._engine.set_account_egress_key(account, proxy_store.egress_key_for(account))
                            print(f"[pool] {account} 出口被 Dola 地区限制 → "
                                  f"{'已换动态出口，' if rotated else ''}本任务换号", flush=True)
                            last_err = e
                        except LoginExpiredError as e:
                            print(f"[pool] {account} 登录态失效，标记需重新登录并换号: {e}", flush=True)
                            self._set_risk(account, str(e))
                            self._conn.execute(
                                "UPDATE accounts_meta SET login_ok=0, login_checked_at=? WHERE name=?",
                                (time.time(), account))
                            self._conn.commit()
                            last_err = e
                        except FileNotFoundError as e:
                            print(f"[pool] {account} profile 缺失，跳过: {e}", flush=True)
                            # profile 缺失不能一直重试：进【异常】组，到期自动恢复
                            self._mark_abnormal(account, f"profile 缺失: {e}")
                            last_err = e
                        except Exception as e:
                            message = str(e)
                            if self._note_upstream_failure(account, message, attempt) == "transient":
                                self.note_egress_throttle(account, message)
                                self.note_account_throttle(account, message)
                            last_err = e
                        finally:
                            if on_attempt_end:
                                import sys
                                error = attempt_error or sys.exc_info()[1] or last_err
                                detail = ("任务中断，已保留可恢复的会话" if isinstance(error, asyncio.CancelledError)
                                          else redact_error(error) if error else "")
                                on_attempt_end(account, attempt, attempt_started, detail)
                        self._mark_attempt_failed(account)
                        say(f"{account} 没出成（{str(last_err or '')[:150]}）→ 换下一个号")
                        tried.add(account)
                        tried_order.append(account)
                        if not attempts_left() or not time_left():
                            break
                if (not picked and disabled_proxies and not throttle_wait and not waiting_possible
                        and not temporary_reason and not group_wait):
                    reason = f"账号绑定的代理已停用，尚未提交生成：{'、'.join(disabled_proxies[:8])}；请在代理管理启用、更换或解绑后重试"
                    if last_err is None:
                        raise RuntimeError(reason)
                    say(reason)
                    break
                if (not picked and short_seen and not throttle_wait and not waiting_possible and not temporary_reason
                        and not tried_order):
                    # 号都在、只是今日余额都不够这一单：等下去要等到明天额度重置，直接说清楚
                    best = max((a["remaining"] for a in self.list_accounts()
                                if self._schedulable(a)), default=0)
                    raise RuntimeError(
                        f"号池里没有号付得起这一单：{model} {duration} 秒上游要扣 {cost} 点"
                        f"（需要剩余 ≥ {need} 点的号），"
                        f"可用账号今日最多只剩 {best} 点（每日 {DAILY_LIMIT} 点，"
                        f"{reset_clock_text()}重置）；可改用更短时长或 seedance-2.0-fast")
                if non_pure and not non_pure_announced:
                    non_pure_announced = True
                    print(f"[pool] 30 秒两段拼接只走纯 API（Cookie 导入的号），跳过浏览器登录号："
                          f"{'、'.join(non_pure)}", flush=True)
                if (not picked and pair_job and not waiting_possible and not throttle_wait and not temporary_reason
                        and not group_wait and not self._has_pure_candidate(cost)):
                    # 以前这里会静默空转到任务时限（2026-10-14 HK：只剩 Google 登录号，30 秒单卡在排队）
                    raise RuntimeError(
                        f"30 秒两段拼接只能用 Cookie 导入的号（纯 API），且要剩余 ≥ {cost} 点："
                        f"现在没有这样的号可派"
                        + (f"（{'、'.join(non_pure)} 是浏览器登录号，不能接）" if non_pure else "")
                        + "；可改用 15 秒以内，或等每日额度重置")
                if not picked and temporary_reason:
                    # A borrowed route failure is a queue reason, not this task's attempt.
                    # Never disable isolation or repeatedly reset the queue deadline.
                    last_temporary_reason = temporary_reason
                    limit = deadline if deadline is not None else temporary_wait_deadline
                    remaining = limit - time.time()
                    if remaining <= 0:
                        break
                    say(f"排队中：{temporary_reason}")
                    await asyncio.sleep(min(max(.05, temporary_delay), remaining))
                    continue
                if not picked and throttle_wait:
                    # 还有号，只是它们的出口都在被上游限流：原地排队等出口恢复，
                    # 而不是换号硬撞（越撞限得越久），也不是立刻判失败。
                    if deadline is not None:
                        limit = deadline
                    else:
                        if throttle_deadline == 0:
                            throttle_deadline = time.time() + config.EGRESS_THROTTLE_MAX_WAIT_SECONDS
                        limit = throttle_deadline
                    now = time.time()
                    if now < limit:
                        if not throttle_announced:
                            throttle_announced = True
                            print(f"[pool] 可用账号的出口都在被上游限流，排队等待出口恢复"
                                  f"（约 {int(throttle_min)} 秒）", flush=True)
                        say("排队中：可用账号的出口正在退避等待，"
                            f"约 {_wait_text(throttle_min)}后再试")
                        await asyncio.sleep(max(1.0, min(throttle_min, 10.0, limit - now)))
                        continue
                if not picked:
                    # 只剩被其他并发任务占用的账号：有界等待重扫，而不是立刻误判“无可用账号”。
                    if waiting_possible:
                        busy_timeout = True     # 循环可能因任务时限直接退出，先记下「是在等出片中的号」
                        if wait_deadline == 0:
                            wait_deadline = (deadline if deadline is not None
                                             else time.time() + WAIT_FREE_ACCOUNT_SEC)
                            if not busy_announced:
                                busy_announced = True
                                print("[pool] 能接这一单的号都在出片中，排队等它们空出来", flush=True)
                        say(f"排队中：能接这一单的号都在出片中（{'、'.join(busy_names[:6])}），等它们空出来")
                        if time.time() < wait_deadline:
                            await asyncio.sleep(WAIT_FREE_ACCOUNT_STEP)
                            continue
                    # seedance-2.0 要 3 点，只能用满额号：满额暂时用完时排队等，
                    # 而不是立刻判失败（2.5 会把满额号降到半额，过一会儿才有号空出来）。
                    if group_wait:
                        waited = int(config.V20_WAIT_SECONDS // 60)
                        if (config.V20_WAIT_SECONDS > 0
                                and not (self.all_accounts_limited
                                         or self.all_accounts_quota_blocked)):
                            if group_deadline == 0:
                                group_deadline = time.time() + config.V20_WAIT_SECONDS
                                print(f"[pool] {model} 暂无符合额度要求的账号，先排队等待"
                                     f"（上限 {waited} 分钟）", flush=True)
                            say(f"排队中：暂无剩余 ≥ {cost} 点、能接 {model} {duration} 秒的号，最多等 {waited} 分钟")
                            if time.time() < group_deadline:
                                await asyncio.sleep(GROUP_WAIT_STEP)
                                continue
                    # 2.1.0 P3：叠加失败 / 全池重置 概念删除，这里不再有"清标记重跑一轮"。
                    # 有时限且还没到点：这一轮号都试过了，等失败冷却结束后从头再来一轮。
                    # 全池都已达上限/积分不足时没有等待意义，直接走下方的 429 报错。
                    if (deadline is not None and unlimited and time_left() and tried_order
                            and not isinstance(last_err, AIAccountUnavailableError)
                            and not self.all_accounts_limited and not self.all_accounts_quota_blocked):
                        say(f"排队中：这一轮能用的号都试过了（{'、'.join(tried_order[-5:])}），稍后再来一轮"
                            + (f"；最近一次：{str(last_err)[:120]}" if last_err else ""))
                        tried.clear()
                        wait_deadline = 0.0
                        await asyncio.sleep(min(10.0, max(1.0, deadline - time.time())))
                        continue
                    break
            if self.all_accounts_quota_blocked:
                raise AllAccountsQuotaBlockedError(
                    f"429: 所有已开启调度的账号均已知积分不足: {last_err or '无号'}"
                ) from last_err
            if self.all_accounts_limited:
                raise AllAccountsLimitedError(
                    f"429: 所有已开启调度的账号均已达到 Dola 每日视频上限: {last_err or '无号'}"
                ) from last_err
            if group_wait:
                # 池子没到「全池上限/积分不足」，但符合本次模型额度要求的号一个都没有
                waited = int(config.V20_WAIT_SECONDS // 60)
                need = (f"【{GROUP_FULL}】账号（每条 {cost} 点）" if cost >= 3
                        else f"剩余 ≥ {cost} 点的账号（每条 {cost} 点）")
                raise AllAccountsGroupEmptyError(
                    f"{f'排队 {waited} 分钟仍' if waited and config.V20_WAIT_SECONDS > 0 else ''}"
                    f"没有可用的{need}，{model} 暂时无法开工，请稍后重试"
                )
            if throttle_wait and last_err is None:
                raise RuntimeError(
                    "可用账号的出口 IP 都被上游限流或暂时不可用，等待超时，"
                    "请稍后重试；长期出现请给账号绑定更多不同出口的代理")
            if attempt == 0 and last_temporary_reason:
                raise RuntimeError(
                    f"排队等待超时，未分配账号、尚未提交生成：{last_temporary_reason}")
            if last_err is not None:
                if attempt == 0:
                    raise RuntimeError(f"尚未提交生成，未能取得可用账号：{redact_error(last_err)}")
                chain = "、".join(tried_order) if tried_order else "无"
                timed_out = deadline is not None and time.time() >= deadline
                prefix = "超过任务时限仍未生成成功，" if timed_out else ""
                raise RuntimeError(
                    # 不在这里截断：上游拒稿原文（审核/肖像/侵权）本身可能上百字，
                    # 截成 300 字会把原因切掉。长度上限由 server 落库时统一处理。
                    f"{prefix}连续 {attempt} 次生成均失败（依次尝试账号: {chain}）: {str(last_err)[:1500]}"
                ) from last_err               # 保留原异常，落库时才取得到上游错误码
            if busy_timeout and last_err is None and not picked:
                raise RuntimeError(
                    "能接这一单的号都在出片中，排队到任务时限仍未空出；请稍后重试"
                    f"（{model} {duration} 秒要扣 {cost} 点，只有剩余 ≥ {cost} 点的号能接）")
            now = time.time()
            throttled = [a for a in self.list_accounts()
                         if str(a.get("abnormal_reason") or "").startswith(self.THROTTLE_REASON_PREFIX)
                         and float(a.get("abnormal_until") or 0) > now]
            if throttled:
                soonest = int(min(float(a["abnormal_until"]) for a in throttled) - now) // 60 + 1
                raise RuntimeError(
                    f"号池无可用账号：{len(throttled)} 个号因上游限流或临时异常暂停中，"
                    f"最早约 {soonest} 分钟后恢复；其余号在冷却/风控/待激活或调度关闭")
            raise RuntimeError(f"号池无可用账号（调度关闭/冷却/额度用完）: {last_err or '无号'}")
