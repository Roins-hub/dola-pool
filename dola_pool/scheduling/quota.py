"""计算派单所需额度、实际计费点数以及额度日边界。"""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config
from dola_pool.generation import sites


def duration_cost(model: str, duration: int = 0) -> int:
    """出一条视频上游要扣（报价）的点数：按「模型 + 时长」（2.1.9 起，见 config.credit_cost）。

    DOLA_30S_MODE=pair 的 30 秒按「请求一次 PAIR_SEGMENT_SECONDS 秒」的价派号（2.5 = 2 点）：
    实测多数一次就出满 30 秒；只出了半截要补后半段时，出片路径自己再查余额。
    认不出的模型一律按 2.0 计（宁可少派，也不要拿号去白撞额度）。
    """
    if sites.is_doubao_model(model):
        return 1        # 豆包不按点数扣：每条记 1（真实额度看上游话术）
    m = (model or "").lower().replace("_", "-")
    if "2.5" in m or "2-5" in m:
        version = "seedance-2.5"
    elif "2.0" in m or "2-0" in m:
        version = "seedance-2.0"
    else:
        return config.DEFAULT_CREDIT_COST
    if _is_pair_duration(duration):
        return config.credit_cost(version, config.PAIR_SEGMENT_SECONDS)
    return config.credit_cost(version, duration)


def start_need(model: str, duration: int = 0) -> int:
    """派号门槛：号里至少剩多少点才派这一单（见 config.start_cost；2.0 不按这一单的价卡）。"""
    cost = duration_cost(model, duration)
    if sites.is_doubao_model(model) or _is_pair_duration(duration):
        return cost
    m = (model or "").lower().replace("_", "-")
    if "2.0" in m or "2-0" in m:
        return config.start_cost("seedance-2.0", duration)
    return cost


_QUOTE_RE = re.compile(r"需要消耗\s*(\d+)\s*个.*?剩余\s*(\d+)\s*个")


def parse_quota_quote(message: str) -> tuple[int, int] | None:
    """「本次视频生成需要消耗 N 个视频生成额度，今日剩余 M 个…无法生成」→ (N, M)。"""
    m = _QUOTE_RE.search(message or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _is_pair_duration(duration) -> bool:
    """这个时长在 DOLA_30S_MODE=pair 下要走「两段 15 秒拼接」（额度按两条算）。"""
    try:
        return int(duration or 0) > 15 and config.LONG_VIDEO_MODE == "pair"
    except (TypeError, ValueError):
        return False


def _reset_tz():
    """额度重置时区：config.LIMIT_RESET_TZ，缺 tzdata 时用固定偏移兜底。"""
    try:
        return ZoneInfo(config.LIMIT_RESET_TZ)
    except Exception:
        offsets = {"Asia/Tokyo": 9, "Asia/Hong_Kong": 8, "UTC": 0}
        return timezone(timedelta(hours=offsets.get(config.LIMIT_RESET_TZ, 9)))


def quota_day_anchor(now: datetime | None = None) -> datetime:
    """now 所属「额度日」的起点：当地 LIMIT_RESET_HOUR:00（默认日本时间 00:00）。"""
    now = now or datetime.now(_reset_tz())
    anchor = now.replace(hour=config.LIMIT_RESET_HOUR, minute=0, second=0, microsecond=0)
    if now < anchor:
        anchor -= timedelta(days=1)
    return anchor


def usage_day() -> str:
    """当前额度「日」：以 config.LIMIT_RESET_HOUR 为界的当地日期。

    Dola 的每日免费额度按当地零点滚动（2026-09-15 实测修正，原先按 11:00 记界偏晚），
    号池的计数日必须与它一致，否则会出现「额度已刷新但本地计数仍挡着」或
    「本地还有额度、上游已经用完」。上游回执里的「今日剩余 N 个」会实时回写校正。
    """
    return quota_day_anchor().date().isoformat()


def reset_clock_text() -> str:
    """「每天 UTC 0:00（北京时间 8:00）」：面板和报错里说清额度几点刷新。"""
    anchor = quota_day_anchor()
    beijing = anchor.astimezone(timezone(timedelta(hours=8)))
    return f"每天 {config.LIMIT_RESET_TZ} {anchor.hour}:00（北京时间 {beijing.hour}:00）"


def next_quota_reset_at() -> float:
    """下一次额度重置的时间戳（当地 LIMIT_RESET_HOUR:00）。"""
    return (quota_day_anchor() + timedelta(days=1)).timestamp()
