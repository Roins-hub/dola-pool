"""模型、时长、额度与提示词的请求校验。"""
from fastapi import HTTPException

import config
from dola_pool.dialogue import work_reply
from dola_pool.generation import sites
from dola_pool.scheduling.quota import duration_cost

SUPPORTED_DURATIONS = tuple(config.ALL_DURATIONS)  # (5, 10, 15, 30)


def _normalize_allowed_durations(values) -> list[int]:
    if values is None:
        return list(SUPPORTED_DURATIONS)
    try:
        normalized = sorted({int(value) for value in values})
    except (TypeError, ValueError):
        raise HTTPException(422, f"allowed_durations 必须是 {list(SUPPORTED_DURATIONS)} 的数组")
    if not normalized or any(value not in SUPPORTED_DURATIONS for value in normalized):
        raise HTTPException(
            422, f"allowed_durations 只能包含 {list(SUPPORTED_DURATIONS)}，且至少选择一个"
        )
    return normalized


# dola 网页上 2.0 只有「Seedance 2.0 Fast」（上游值 seedance_v2.0），对外就叫 seedance-2.0-fast；
# 旧名 seedance-2.0 仍然收（兼容老接法 / new-api 的模型重定向），按 2.0 Fast 处理，但不再列出。
# 内部的版本标识（计价表 MODEL_COSTS / DURATION_COSTS 的键）保持 "seedance-2.0" 不变。
DOLA_V20_PUBLIC = "seedance-2.0-fast"


def _public_model(version: str) -> str:
    """内部版本标识 → 对外模型名（落库、返回给调用方、面板显示）。"""
    return DOLA_V20_PUBLIC if version == "seedance-2.0" else version


def _model_version(model) -> str | None:
    """识别请求里显式声明的 seedance 版本；无法识别返回 None（交给时长规则选择）。"""
    m = (model or "").lower().replace("_", "-")
    if "2.5" in m or "2-5" in m:
        return "seedance-2.5"
    if "2.0" in m or "2-0" in m or "v2.0" in m:
        return "seedance-2.0"
    return None


def _v20_durations(execution_mode="auto"):
    """2.0 能下发的时长；15 / 30 秒是工作模式的，普通模式（chat）没有。"""
    return config.V20_BASE_DURATIONS if execution_mode == "chat" else config.V20_DURATIONS


def _resolve_model_for_duration(model, duration, execution_mode="auto") -> str | None:
    """模型-时长组合归一化；无法组合时返回 None。

    - 请求里写明了 2.5/2.0 版本 → 只允许该版本支持的时长，避免悄悄换型号。
    - 模型名无法识别（如 __schema_probe_invalid_model__）→ 按时长挑一个能生成的版本：
      5/10/15 秒走 seedance-2.0，30 秒与非原生时长走 seedance-2.5；
      10 秒两种都支持时默认 seedance-2.0（消耗点数更低）。
    """
    try:
        duration = int(duration)
    except (TypeError, ValueError):
        return None
    version = _model_version(model)
    if version is None:
        if duration in _v20_durations(execution_mode):
            version = "seedance-2.0"
        else:
            # 30 秒一直是 2.5；任意时长（非原生档位）也只有 2.5 能出。
            version = "seedance-2.5"
    if version == "seedance-2.0" and duration not in _v20_durations(execution_mode):
        return None   # 2.0-fast 只出 V20_DURATIONS 里的档位（2026-10-29 起只剩 5/10 秒）
    if not _duration_supported(version, duration):
        return None
    return version


def _supported_durations_for(version: str, execution_mode="auto") -> list[int]:
    """某个 seedance 版本当前能下发的时长。

    用 config.all_durations() 而不是模块级常量 ALL_DURATIONS：后者是 import 时
    求值的快照，运行期调整 NATIVE_DURATION_MAX 不会反映出来。
    """
    if version == "seedance-2.5":
        return config.all_durations()
    return list(_v20_durations(execution_mode))


def _duration_supported(version: str, duration: int) -> bool:
    """时长在当前白名单下是否可下发。

    原生档位**永远放行** —— 尤其 30 秒，绝不能被 NATIVE_DURATION_MAX 夹掉
    （夹了就是把 30 秒片悄悄变成 15 秒片，线上主力流量会崩）。
    非原生档位只在开了任意时长、落在区间内、且走 2.5 时才放行。
    """
    if duration in config.NATIVE_DURATIONS:
        return True
    if config.NATIVE_DURATION_MAX <= 0:
        return False
    if not (config.MIN_DURATION <= duration <= config.NATIVE_DURATION_MAX):
        return False
    return version == "seedance-2.5"


def _normalize_model(model: str) -> str:
    """宽松归一化：显式 2.5 → seedance-2.5，其余一律 seedance-2.0。"""
    return _model_version(model) or "seedance-2.0"


def _duration_cost(model: str, duration: int) -> int:
    """单次出片消耗的额度点数：只看模型，不看时长（对齐 dola-pool-cookie）。

    未知模型按最贵的 DEFAULT_CREDIT_COST 算。旧实现是「矩阵查不到就返回 1 点」，
    属于**少扣**：一旦放开任意时长，每个未登记的 (模型, 时长) 组合都会被按 1 点
    记账，一个号一天能跑 4 条。duration 参数保留仅为兼容调用方签名。
    """
    return config.MODEL_COSTS.get(_normalize_model(model), config.DEFAULT_CREDIT_COST)


def _pick_duration(requested, allowed: list[int]) -> int:
    """把 Ark 请求的时长映射到允许档位，优先取不小于请求值的档位。"""
    try:
        requested = max(1, int(requested or 0))
    except (TypeError, ValueError):
        requested = 10
    allowed = sorted(allowed) or list(SUPPORTED_DURATIONS)
    for duration in allowed:
        if duration >= requested:
            return duration
    return allowed[-1]


LONG_VIDEO_REJECT_MESSAGE = (
    "dola 自 2026-10-12 起单条视频最长 15 秒，{d} 秒无法直接生成。请改用 5/10/15 秒；"
    "如需 30 秒，请让管理员开启 DOLA_30S_MODE=pair（两段 15 秒拼接，消耗双倍额度）")


def _reject_unsupported_long(duration, model: str = "", execution_mode="auto") -> None:
    """DOLA_30S_MODE=reject（默认）：30 秒及以上受理时就拒，不派号、不占额度。

    2.0 的 30 秒在开着工作模式时用两段 15 秒拼，不受这个设置影响。
    """
    try:
        seconds = int(duration or 0)
    except (TypeError, ValueError):
        return
    if work_reply.uses_work_pair(model, seconds, execution_mode):
        return
    if seconds > 15 and config.LONG_VIDEO_MODE == "reject":
        raise HTTPException(422, LONG_VIDEO_REJECT_MESSAGE.format(d=seconds))


def _reject_unaffordable(model: str, duration, execution_mode="auto") -> None:
    """上游报价超过一个号一整天的额度：号池里没有任何号付得起，受理时直接拒（2.1.9）。

    工作模式（2.0 的 15 秒、两段 15 秒拼的 30 秒）用每号 7 天 1 条的单独额度，不扣每日点数，
    不按这里的报价拦（2.0 的 30 秒按报价是 8 点，曾被误拒）。
    """
    try:
        seconds = int(duration or 0)
    except (TypeError, ValueError):
        seconds = 0
    if (work_reply.uses_work_mode(model, seconds, execution_mode)
            or work_reply.uses_work_pair(model, seconds, execution_mode)):
        return
    cost = duration_cost(model, duration)
    if cost > config.DAILY_LIMIT:
        raise HTTPException(
            422,
            f"{model} 生成 {duration} 秒视频，dola 要扣 {cost} 个额度，超过每个号每日上限 "
            f"{config.DAILY_LIMIT} 个，号池无法生成；请改用更短时长"
            + ("或 seedance-2.0-fast" if "2.5" in model else ""))


def _check_doubao_model(model, duration) -> str:
    """豆包模型：只认 sites.DOUBAO_MODELS 里的精确名字，时长 4~15（2.5 到 30）任意整数。"""
    spec = sites.doubao_spec(model)
    try:
        seconds = int(duration)
    except (TypeError, ValueError):
        raise HTTPException(422, f"时长无效：{duration!r}")
    low, high = sites.DOUBAO_MIN_DURATION, spec[1]
    if not (low <= seconds <= high):
        raise HTTPException(422, f"{sites.canonical_doubao_model(model)} 支持 {low}~{high} 秒（收到 {seconds} 秒）")
    return sites.canonical_doubao_model(model)


def _check_prompt_encoding(prompt):
    """拦截客户端编码损坏后的问号串，保留正常问句、中文和英文提示词。"""
    text = str(prompt or "").strip()
    damaged = text.count('?') + text.count('？') + text.count('\ufffd')
    if damaged >= 6 and damaged > len(text) * .6 and sum(c.isalnum() for c in text) <= 8:
        raise HTTPException(422, "提示词疑似编码损坏（大部分字符已变成问号）；请使用 UTF-8 JSON 文件或 UTF-8 字节提交，检查脚本读取文件和请求正文的编码")
