"""账号分组和面板状态判断。"""
import config
from dola_pool.generation import sites
from dola_pool.scheduling.quota import reset_clock_text


DAILY_LIMIT = config.DAILY_LIMIT


# ===== 账号分组（2026-09-23 大迭代）=====
# 满额 = 剩余 == 每日上限（能出 1 条 2.0 / 2 条 2.5）；
# 半额 = 2 ≤ 剩余 < 上限（只够 1 条 2.5）；
# 冷却 = 剩余 ≤ 1（0 或 1 点一律如此，1 点是 2.0 用剩的碎片）→ 不参与派发，额度日重置（默认 UTC 0 点 = 北京 8 点）后自动回满额。
GROUP_FULL = "满额"
GROUP_HALF = "半额"
GROUP_COOLING = "冷却"
GROUP_BUSY = "生成中"
GROUP_RISK = "风控"
GROUP_PENDING = "待激活"
GROUP_ABNORMAL = "异常"
# 【有效】= 【正常】：能参与派发的四个组（含正在出片与当日冷却）
ACTIVE_GROUPS = (GROUP_FULL, GROUP_HALF, GROUP_COOLING, GROUP_BUSY)
GROUP_ORDER = (GROUP_FULL, GROUP_HALF, GROUP_COOLING, GROUP_BUSY,
               GROUP_RISK, GROUP_PENDING, GROUP_ABNORMAL)


def group_of(a: dict, now: float, *, busy: bool = False,
             processing_accounts: set | None = None) -> tuple[str, str]:
    """账号所属分组 + 原因。优先级：风控 > 待激活 > 异常 > 生成中 > 冷却 > 半额 > 满额。

    纯函数，便于单测；`busy` 是内存锁，`processing_accounts` 是任务库里正在跑该号的集合
    （服务重启后内存锁会丢，靠任务库兜底）。
    """
    # 风控 = 你好探测不通过（被登出/没回复）或已被标记风控；永久停留，人工恢复才出组。
    # login_ok == 0（验证过的账号掉登录）也按「被登出」处理，进风控而不是悄悄失效。
    if a.get("risk_control") or a.get("login_ok") == 0:
        return GROUP_RISK, str(a.get("risk_reason") or "登录态失效")
    if a.get("login_ok") is None:
        return GROUP_PENDING, "尚未完成首次激活探测"
    if float(a.get("abnormal_until") or 0) > now:
        return GROUP_ABNORMAL, str(a.get("abnormal_reason") or "生成过程异常")
    if busy or (processing_accounts and a.get("name") in processing_accounts):
        return GROUP_BUSY, "正在生成"
    remaining = int(a.get("remaining") or 0)
    # 上限以该号自己的上限为准（面板 dict 里带 limit），拿不到才退回全局配置
    limit = int(a.get("limit") or config.DAILY_LIMIT or DAILY_LIMIT)
    # 上游自己报「今日次数用完 / 积分不足」的号同样不能出片，一并算进冷却组
    # （不新增「限流」概念，只在原因里写清楚）
    if a.get("rate_limited"):
        return GROUP_COOLING, str(a.get("limit_reason") or "上游报今日次数已用完")
    if a.get("quota_blocked"):
        # quota_reason 有时只是来源标记（upstream/local），不是给人看的解释
        reason = str(a.get("quota_reason") or "")
        if reason and reason not in ("upstream", "local"):
            return GROUP_COOLING, reason
        balance = a.get("credit_balance")
        detail = f"（今日剩余 {balance}）" if balance is not None else ""
        return GROUP_COOLING, f"上游报额度不足{detail}"
    if a.get("site") == sites.DOUBAO:
        # 豆包号不报剩余条数：额度用完由上游话术判（进上面的冷却），这里不按点数分组
        if remaining <= 0:
            return GROUP_COOLING, f"今日已派满 {limit} 条（DOUBAO_DAILY_LIMIT）"
        tier = {"member": "会员", "free": "免费号"}.get(str(a.get("tier") or ""), "")
        return GROUP_FULL, f"豆包{tier}号，今日已出 {int(a.get('used_today') or 0)} 条"
    if remaining <= 1:
        return GROUP_COOLING, f"剩余 {remaining} 点（{reset_clock_text()}重置）"
    if remaining < limit:
        return GROUP_HALF, f"剩余 {remaining} 点，按模型和时长所需额度派发"
    return GROUP_FULL, f"剩余 {remaining} 点"
