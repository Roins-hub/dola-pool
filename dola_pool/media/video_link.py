"""Deliver Dola and Doubao videos as a stable /v/<task>.mp4 link to the upstream CDN.

DOLA_VIDEO_DELIVERY=link returns PUBLIC_BASE/v/<task_id>.mp4 and redirects clients to
the upstream H.264 file (falling back to download if unavailable).
DOLA_VIDEO_DELIVERY=link_only (or DOLA_DOUBAO_VIDEO_DELIVERY=link_only) strictly uses
verified official Doubao direct links with zero full-video downloads, no relay, no
object-storage transfer, and no auto-upscale.
"""
import asyncio
import base64
import contextlib
import contextvars
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import config

REFRESH_MARGIN = 15 * 60          # sign a new URL when less than this is left
MAX_LINK_EXPIRY_SECONDS = 11 * 366 * 86400   # 兼容豆包官方约 10 年真实链接有效期，仍拦截异常超大值
DELIVERY_POLICIES = ("download", "link", "link_only")
DOUBAO_DELIVERY_OPTIONS = ("", "download", "link", "link_only")
DOUBAO_SOURCE_STRATEGIES = (
    "high_bitrate_preferred",
    "official_download_preferred",
    "high_bitrate_only",
    "official_download_only",
)
ONLY_SOURCE_STRATEGIES = ("high_bitrate_only", "official_download_only")
NATIVE_SOURCE_ORIGIN = "doubao_native_high_bitrate"
NATIVE_SOURCE_STRATEGIES = ("high_bitrate_preferred", "high_bitrate_only")
SOURCE_STRATEGY_META = (
    {
        "value": "high_bitrate_preferred",
        "label": "高码率优先（推荐）",
        "short_label": "高码率优先",
        "description": "优先选择当前账号获准交付的高码率成片。开启回退后，首选源不可用时会尝试同一成片的其他合格官方直链。",
        "fallback_label": "高码率源不可用时允许回退其他合格官方直链",
        "is_only": False,
        "preferred_kind": "high_bitrate",
    },
    {
        "value": "official_download_preferred",
        "label": "官方下载源优先",
        "short_label": "官方下载源优先",
        "description": "优先选择官方下载接口提供的成片。开启回退后，首选源不可用时会尝试同一成片的其他合格官方直链。",
        "fallback_label": "官方下载源不可用时允许回退其他合格官方直链",
        "is_only": False,
        "preferred_kind": "official_download",
    },
    {
        "value": "high_bitrate_only",
        "label": "仅使用高码率源",
        "short_label": "仅高码率源",
        "description": "只使用符合要求的高码率成片。找不到时提示“没有符合要求的高码率直链”，不切换来源。",
        "fallback_label": "仅使用指定来源，不会切换",
        "is_only": True,
        "preferred_kind": "high_bitrate",
    },
    {
        "value": "official_download_only",
        "label": "仅使用官方下载源",
        "short_label": "仅官方下载源",
        "description": "只使用官方下载接口明确提供的成片地址。找不到时提示“没有符合要求的官方下载直链”，不切换来源。",
        "fallback_label": "仅使用指定来源，不会切换",
        "is_only": True,
        "preferred_kind": "official_download",
    },
)
_SOURCE_STRATEGY_MAP = {item["value"]: item for item in SOURCE_STRATEGY_META}
OFFICIAL_HOSTS = (".douyinvod.com", ".doubao.com", ".doubaocdn.com")
_EXPIRY_SEGMENT = re.compile(r"^[0-9a-f]{8}$")
_refresh_locks: dict[str, asyncio.Lock] = {}
_POLICY_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("video_link_policy", default=None)


@contextlib.contextmanager
def policy_scope(policy: str | None):
    """临时按任务生效的交付策略覆盖 video_link.enabled()，不改变全局 config。"""
    token = _POLICY_OVERRIDE.set(policy if policy in DELIVERY_POLICIES else None)
    try:
        yield
    finally:
        _POLICY_OVERRIDE.reset(token)


def normalize_policy(value: str | None, *, allow_empty: bool = False) -> str:
    raw = str(value or "").strip().lower()
    if allow_empty and raw == "":
        return ""
    if raw not in DELIVERY_POLICIES:
        allowed = " / ".join(DELIVERY_POLICIES)
        raise ValueError(f"交付策略仅支持 {allowed}" + ("（或留空继承全局）" if allow_empty else ""))
    return raw


def is_link_only(policy: str | None) -> bool:
    return str(policy or "").strip().lower() == "link_only"


def normalize_source_strategy(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw not in DOUBAO_SOURCE_STRATEGIES:
        allowed = " / ".join(DOUBAO_SOURCE_STRATEGIES)
        raise ValueError(f"豆包视频来源策略仅支持 {allowed}")
    return raw


def is_only_source_strategy(strategy: str | None) -> bool:
    return str(strategy or "").strip().lower() in ONLY_SOURCE_STRATEGIES


def source_origin_kind(source_origin: str | None) -> str:
    raw = str(source_origin or "").strip().lower()
    if "high_bitrate" in raw:
        return "high_bitrate"
    if raw in ("doubao_official_download", "doubao_work_official") or "official_download" in raw:
        return "official_download"
    return ""


def normalize_source_options(strategy: str | None, allow_fallback: bool | None = None, *,
                             strict_mutex: bool = False) -> tuple[str, bool]:
    """归一并约束豆包来源策略与回退开关互斥关系。"""
    norm = normalize_source_strategy(strategy or getattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred"))
    if is_only_source_strategy(norm):
        if strict_mutex and allow_fallback is True:
            raise ValueError("“仅使用指定来源”策略禁止开启来源回退")
        return norm, False
    if allow_fallback is None:
        return norm, bool(getattr(config, "DOUBAO_ALLOW_SOURCE_FALLBACK", True))
    return norm, bool(allow_fallback)


def resolve_delivery_options(model: str | None = None, *, requested_policy: str | None = None,
                             require_unwatermarked: bool | None = None,
                             source_strategy: str | None = None,
                             allow_source_fallback: bool | None = None) -> dict:
    """解析任务生效的完整交付策略快照（含豆包来源策略与互斥后的回退开关）。"""
    from dola_pool.generation import sites
    is_doubao = sites.is_doubao_model(model)
    policy, req_unwm = resolve_policy(
        model, requested=requested_policy, require_unwatermarked=require_unwatermarked,
    )
    if is_doubao and policy == "link_only":
        strat, fb = normalize_source_options(
            source_strategy if source_strategy not in (None, "") else getattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred"),
            allow_source_fallback,
            strict_mutex=(allow_source_fallback is True),
        )
    else:
        strat, fb = "", False
    return {
        "delivery_policy": policy,
        "require_unwatermarked": req_unwm,
        "source_strategy": strat,
        "allow_source_fallback": fb,
    }


def resolve_policy(model: str | None = None, *, requested: str | None = None,
                   require_unwatermarked: bool | None = None) -> tuple[str, bool]:
    """解析任务生效的 (delivery_policy, require_unwatermarked) 快照。"""
    from dola_pool.generation import sites
    is_doubao = sites.is_doubao_model(model)
    if requested is not None and str(requested).strip() != "":
        policy = normalize_policy(requested)
    elif is_doubao and str(getattr(config, "DOUBAO_VIDEO_DELIVERY", "") or "").strip():
        policy = normalize_policy(config.DOUBAO_VIDEO_DELIVERY)
    else:
        raw_global = str(getattr(config, "VIDEO_DELIVERY", "download") or "download").strip().lower()
        policy = raw_global if raw_global in DELIVERY_POLICIES else "download"
    if require_unwatermarked is not None:
        req_unwm = bool(require_unwatermarked)
    elif is_doubao and policy == "link_only":
        req_unwm = bool(getattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True))
    else:
        req_unwm = False
    return policy, req_unwm


def delivery_settings_view() -> dict:
    global_policy = str(getattr(config, "VIDEO_DELIVERY", "download") or "download").strip().lower()
    if global_policy not in DELIVERY_POLICIES:
        global_policy = "download"
    doubao_policy = str(getattr(config, "DOUBAO_VIDEO_DELIVERY", "") or "").strip().lower()
    if doubao_policy not in DOUBAO_DELIVERY_OPTIONS:
        doubao_policy = ""
    raw_strat = str(getattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred") or "high_bitrate_preferred").strip().lower()
    if raw_strat not in DOUBAO_SOURCE_STRATEGIES:
        raw_strat = "high_bitrate_preferred"
    saved_req_unwm = bool(getattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True))
    saved_fallback = False if is_only_source_strategy(raw_strat) else bool(getattr(config, "DOUBAO_ALLOW_SOURCE_FALLBACK", True))
    saved_native_unknown = bool(getattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False))
    native_enabled = bool(getattr(config, "DOUBAO_NATIVE_LINK_ENABLED", False))
    eff_doubao = doubao_policy or global_policy
    controls_enabled = eff_doubao == "link_only"
    native_slot_enabled = controls_enabled and native_enabled and raw_strat in (
        "high_bitrate_preferred", "high_bitrate_only",
    )
    return {
        "video_delivery": global_policy,
        "doubao_video_delivery": doubao_policy,
        "doubao_require_unwatermarked": saved_req_unwm,
        "doubao_source_strategy": raw_strat,
        "doubao_allow_source_fallback": saved_fallback,
        "doubao_native_link_enabled": native_enabled,
        "doubao_native_allow_unknown": saved_native_unknown,
        "effective_dola_delivery": global_policy,
        "effective_doubao_delivery": eff_doubao,
        "effective_doubao_source_strategy": raw_strat if controls_enabled else "",
        "effective_doubao_require_unwatermarked": saved_req_unwm if controls_enabled else False,
        "effective_doubao_allow_source_fallback": saved_fallback if controls_enabled else False,
        "effective_doubao_native_allow_unknown": saved_native_unknown and native_slot_enabled,
        "source_controls_enabled": controls_enabled,
        "source_options": list(SOURCE_STRATEGY_META),
    }


def enabled() -> bool:
    override = _POLICY_OVERRIDE.get()
    if override is not None:
        return override == "link"
    return config.VIDEO_DELIVERY == "link"


async def from_model(video_model: str, account: str, conversation_id: str) -> dict | None:
    """取账号代理下的高码率H.264源；客户端可访问时按统一直链协议交付。"""
    if not enabled():
        return None
    from dola_pool.automation.video_worker_ui import fetch_higher_bitrate_url
    try:
        url = await fetch_higher_bitrate_url(video_model, account)
        probe = await asyncio.to_thread(probe_direct, url) if url else None
    except Exception:
        return None
    if not probe:
        return None
    metadata = meta_from_model(video_model, probe["size"], None, None)
    if not metadata.get("video_duration"):
        return None
    return {"video_url": url, "local_path": "", "delivery": "link", "video_model": video_model,
            "video_size": probe["size"], "video_duration": metadata["video_duration"],
            "link_expires_at": probe["expires_at"], "account": account, "conversation_id": conversation_id}


def link_expiry(url: str) -> float | None:
    """Expiry encoded in the CDN path (/<sig>/<hex unix time>/video/...), or None."""
    now = time.time()
    for segment in urlsplit(url or "").path.split("/"):
        if _EXPIRY_SEGMENT.fullmatch(segment):
            value = int(segment, 16)
            if now - 86400 < value < now + 20 * 365 * 86400:
                return float(value)
    return None


def _url_expiry(url: str) -> float | None:
    parts = urlsplit(url or "")
    query = parse_qs(parts.query)
    expiry = link_expiry(url)
    for name in ("Expires", "expires", "x-expires", "X-Expires"):
        if name in query:
            at = int(query[name][0])
            expiry = min(expiry or at, at)
    return expiry


def info_vid_mismatch(info: dict | None, expected_vid: str | None) -> str:
    """若官方响应条目携带了非空视频 ID 且与 expected_vid 不一致，返回该不一致值。"""
    want = str(expected_vid or "").strip()
    if not want or not isinstance(info, dict):
        return ""
    for key in ("vid", "video_id", "VideoID", "videoId"):
        got = str(info.get(key) or "").strip()
        if got and got != want:
            return got
    return ""


def _info_matches_size(info: dict | None, size: int | None) -> bool:
    data = info if isinstance(info, dict) else {}
    if not data:
        return False
    info_size = _int_pos(data.get("size"))
    if not info_size or not size:
        return True
    return abs(info_size - int(size)) / max(int(size), 1) <= 0.05


def assess_official_watermark(url: str, *, info: dict | None = None,
                              account_setting: bool | None = None) -> tuple[str, str]:
    """独立检查全部官方水印证据；URL 参数仅作风险或辅助提示，不可独立证明无水印。"""
    watermarked: list[str] = []
    unwatermarked: list[str] = []
    weak_url_unwm: list[str] = []
    unrecognized: list[str] = []

    parts = urlsplit(url or "")
    query = {k.lower(): [str(v).strip().lower() for v in vals] for k, vals in parse_qs(parts.query).items()}
    path_lower = (parts.path or "").lower()
    if "video_gen_watermark" in path_lower:
        watermarked.append("URL 路径含 video_gen_watermark")
    for val in query.get("lr", ()):
        if val.startswith("video_gen_watermark") or val in ("watermarked", "watermark"):
            watermarked.append(f"lr={val}")
        elif val == "unwatermarked":
            weak_url_unwm.append(f"lr={val}")
    for val in query.get("logo_type", ()):
        if val in ("watermarked", "watermark", "with_watermark"):
            watermarked.append(f"URL logo_type={val}")
        elif val in ("none", "unwatermarked", "no_watermark", "clean"):
            weak_url_unwm.append(f"URL logo_type={val}")
        elif val:
            unrecognized.append(f"URL logo_type={val}")
    for key in ("watermark", "has_watermark", "is_watermark"):
        for val in query.get(key, ()):
            if val in ("1", "true", "yes", "on", "watermarked"):
                watermarked.append(f"URL {key}={val}")
            elif val in ("0", "false", "no", "off", "none", "unwatermarked"):
                weak_url_unwm.append(f"URL {key}={val}")
    for val in query.get("watermark_free", ()):
        if val in ("0", "false", "no"):
            watermarked.append(f"URL watermark_free={val}")
        elif val in ("1", "true", "yes"):
            weak_url_unwm.append(f"URL watermark_free={val}")

    meta = info if isinstance(info, dict) else {}
    for key in ("has_watermark", "is_watermark", "with_watermark"):
        if key not in meta or meta.get(key) is None:
            continue
        raw = meta.get(key)
        tok = str(raw).strip().lower()
        if raw is True or tok in ("1", "true", "yes"):
            watermarked.append(f"{key}=true")
        elif raw is False or tok in ("0", "false", "no"):
            unwatermarked.append(f"{key}=false")
        elif tok:
            unrecognized.append(f"{key}={tok}")
    if "watermark_free" in meta and meta.get("watermark_free") is not None:
        raw = meta.get("watermark_free")
        tok = str(raw).strip().lower()
        if raw is False or tok in ("0", "false", "no"):
            watermarked.append("watermark_free=false")
        elif raw is True or tok in ("1", "true", "yes"):
            unwatermarked.append("watermark_free=true")
        elif tok:
            unrecognized.append(f"watermark_free={tok}")
    if "watermark" in meta and meta.get("watermark") is not None:
        raw = meta.get("watermark")
        tok = str(raw).strip().lower()
        if raw is True or tok in ("1", "true", "yes", "watermarked"):
            watermarked.append(f"watermark={tok}")
        elif raw is False or tok in ("0", "false", "no", "none", "unwatermarked"):
            unwatermarked.append(f"watermark={tok}")
        elif tok:
            unrecognized.append(f"watermark={tok}")
    for key in ("watermark_status", "logo_type"):
        if key not in meta or meta.get(key) is None:
            continue
        tok = str(meta.get(key)).strip().lower()
        if not tok:
            continue
        if tok in ("watermarked", "with_watermark", "dynamic_watermark", "visible", "watermark"):
            watermarked.append(f"{key}={tok}")
        elif tok in ("none", "unwatermarked", "no_watermark", "clean"):
            unwatermarked.append(f"{key}={tok}")
        else:
            unrecognized.append(f"{key}={tok}")

    if watermarked and (unwatermarked or weak_url_unwm):
        positives = unwatermarked + weak_url_unwm
        return "watermarked", f"官方水印字段存在冲突（含水印：{'、'.join(watermarked)}；无水印：{'、'.join(positives)}），拒绝视为无水印"
    if watermarked:
        return "watermarked", f"官方响应标明含水印（{'、'.join(watermarked)}）"
    if unrecognized:
        return "unknown", f"官方水印字段存在未识别或冲突值（{'、'.join(unrecognized)}），无法确认无水印"
    if account_setting is False:
        return "unknown", "当前账号未开启无水印设置，且官方接口未提供可验证的无水印凭证"
    if unwatermarked:
        return "unwatermarked", f"官方结构化响应一致返回无水印标记（{'、'.join(unwatermarked)}）"
    if weak_url_unwm:
        return "unknown", f"官方直链仅在 URL 查询参数含辅助无水印提示（{'、'.join(weak_url_unwm)}），缺少可验证的结构化水印元数据"
    return "unknown", "官方接口未返回可验证的无水印状态字段，无法确认实际水印情况"


def _int_pos(value) -> int | None:
    try:
        num = int(float(value))
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _float_pos(value) -> float | None:
    try:
        num = float(value)
        return round(num, 2) if 0 < num < 86400 else None
    except (TypeError, ValueError):
        return None


def official_quality_meta(info: dict | None, size: int | None, *, duration: float | None = None,
                          video_model: str = "") -> dict:
    """提取与实际交付文件对应的官方质量元数据；info 与探活大小冲突时整体丢弃该 info。"""
    data = info if isinstance(info, dict) else {}
    info_matches = _info_matches_size(data, size)

    vm_duration = None
    matched_candidate = {}
    try:
        parsed_vm = json.loads(video_model or "{}")
        vm_duration = _float_pos(parsed_vm.get("video_duration"))
        if size:
            candidates = [
                v for v in (parsed_vm.get("video_list") or {}).values()
                if isinstance(v, dict) and _int_pos(v.get("size")) == int(size)
            ]
            # 仅当候选条目与实际探活文件大小唯一完全匹配时才用作补充依据。
            if len(candidates) == 1:
                matched_candidate = candidates[0]
    except (TypeError, ValueError):
        vm_duration = None
        matched_candidate = {}

    info_dur = _float_pos(data.get("duration"))
    caller_dur = _float_pos(duration)
    if not info_matches and caller_dur is not None and info_dur is not None and caller_dur == info_dur:
        caller_dur = None

    if info_matches:
        sec = info_dur or caller_dur or _float_pos(matched_candidate.get("duration")) or vm_duration
        width = _int_pos(data.get("width") or data.get("vwidth"))
        height = _int_pos(data.get("height") or data.get("vheight"))
        codec = str(data.get("codec") or data.get("vcodec") or data.get("codec_type") or "").strip()[:64]
        upstream_bitrate = _int_pos(data.get("bitrate") or data.get("bit_rate"))
    else:
        sec = _float_pos(matched_candidate.get("duration")) or caller_dur or vm_duration
        width = None
        height = None
        codec = ""
        upstream_bitrate = None

    if matched_candidate:
        width = width or _int_pos(matched_candidate.get("vwidth") or matched_candidate.get("width"))
        height = height or _int_pos(matched_candidate.get("vheight") or matched_candidate.get("height"))
        codec = codec or str(matched_candidate.get("codec_type") or matched_candidate.get("codec") or "").strip()[:64]
        upstream_bitrate = upstream_bitrate or _int_pos(matched_candidate.get("bitrate"))

    if upstream_bitrate:
        bitrate, estimated = upstream_bitrate, 0
    elif size and sec:
        bitrate, estimated = int(size * 8 / sec), 1
    else:
        bitrate, estimated = None, 0
    return {
        "video_size": size,
        "video_width": width,
        "video_height": height,
        "video_duration": sec,
        "video_codec": codec,
        "video_bitrate": bitrate,
        "video_bitrate_estimated": estimated,
    }


def inspect_official_source(url: str, *, info: dict | None = None, account_setting: bool | None = None,
                            require_unwatermarked: bool = False, duration: float | None = None,
                            video_model: str = "", source_origin: str = "doubao_official_download",
                            expected_vid: str | None = None) -> dict:
    """严格校验豆包官方直链；返回结构化结果 {ok, delivery_status, reason, watermark_status, ...}。"""
    wm_status, wm_reason = assess_official_watermark(url or "", info=info, account_setting=account_setting)
    base = {
        "ok": False,
        "source_origin": source_origin,
        "watermark_status": wm_status,
        "watermark_reason": wm_reason,
    }
    mismatch = info_vid_mismatch(info, expected_vid)
    if mismatch:
        return {
            **base,
            "doubao_download_vid": mismatch,
            "delivery_status": "link_unavailable",
            "reason": f"官方响应内部视频标识（{mismatch}）与原任务（{expected_vid}）不一致，已拒绝交付",
        }
    if not url:
        return {**base, "delivery_status": "link_unavailable", "reason": "官方接口未返回视频直链"}
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https":
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链不是 HTTPS"}
        if parts.username is not None or parts.password is not None:
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链含非法认证信息"}
        if parts.port not in (None, 443):
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链端口不是 443"}
        if not host.endswith(OFFICIAL_HOSTS):
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链域名不在允许列表"}
        expiry = _url_expiry(url)
        now = time.time()
        if not expiry:
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链缺少明确过期时间"}
        if expiry <= now + REFRESH_MARGIN:
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链已过期或即将过期"}
        if expiry >= now + MAX_LINK_EXPIRY_SECONDS:
            return {**base, "delivery_status": "link_unavailable", "reason": "官方直链过期时间超出安全范围"}
    except (ValueError, TypeError, OverflowError):
        return {**base, "delivery_status": "link_unavailable", "reason": "官方直链格式无效"}

    probe = probe_direct(url, allow_redirects=False)
    if not probe or not (probe.get("size") or 0):
        return {**base, "delivery_status": "link_unavailable",
                "reason": "官方直链不可无代理直连、返回了重定向或非视频内容"}

    # info 文件大小与实际探活大小明显不符时，统一丢弃该 info 的质量与水印证据并重新评估。
    if isinstance(info, dict) and info and not _info_matches_size(info, probe["size"]):
        url_wm_status, url_wm_reason = assess_official_watermark(url, info=None, account_setting=account_setting)
        prev_wm_status = wm_status
        if prev_wm_status == "watermarked" or url_wm_status == "watermarked":
            wm_status = "watermarked"
            detail_reason = wm_reason if prev_wm_status == "watermarked" else url_wm_reason
            wm_reason = f"官方 info 文件大小与探活结果明显不符，且存在含水印证据（{detail_reason}）"
        else:
            wm_status = "unknown"
            wm_reason = "官方 info 文件大小与探活结果明显不符，已丢弃该 info 的质量与水印证据，无法确认无水印"
        base["watermark_status"] = wm_status
        base["watermark_reason"] = wm_reason

    quality = official_quality_meta(info, probe["size"], duration=duration, video_model=video_model)
    valid_link = {
        **base,
        "video_url": url,
        "link_expires_at": expiry,
        **quality,
    }
    if wm_status == "watermarked":
        return {**valid_link, "delivery_status": "watermark_rejected", "reason": wm_reason}
    if require_unwatermarked and wm_status != "unwatermarked":
        return {**valid_link, "delivery_status": "watermark_unverified", "reason": wm_reason}
    return {**valid_link, "ok": True, "delivery_status": "delivered", "reason": ""}


def official_source(url: str) -> dict | None:
    """Only use a directly playable URL returned by the official Doubao download action."""
    res = inspect_official_source(url, require_unwatermarked=False)
    if not res.get("ok"):
        return None
    return {
        "video_url": res["video_url"],
        "video_size": res["video_size"],
        "link_expires_at": res["link_expires_at"],
        "watermark_status": res["watermark_status"],
        "watermark_reason": res["watermark_reason"],
        "source_origin": res["source_origin"],
    }


def probe_direct(url: str, *, allow_redirects: bool = True) -> dict | None:
    """Fetch 2 bytes without any proxy: the client will not use the account's proxy either."""
    import requests
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(url, headers={"Range": "bytes=0-1"}, timeout=(8, 12), stream=True,
                                   allow_redirects=allow_redirects)
            with response:
                if response.status_code not in (200, 206):
                    return None
                content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
                if not content_type.startswith("video/"):
                    return None
                total = re.search(r"/(\d+)$", response.headers.get("Content-Range", ""))
                if response.status_code == 206 and not total:
                    return None
                size = int(total.group(1)) if total else int(response.headers.get("Content-Length") or 0)
                return {
                    "size": size or None,
                    "expires_at": link_expiry(url),
                    "content_type": content_type,
                    "accept_ranges": str(response.headers.get("Accept-Ranges", "")).strip().lower(),
                }
    except Exception:
        return None


def meta_from_model(video_model: str, size: int | None, duration: int | None, ratio: str | None) -> dict:
    """Task metadata from the upstream video_model, matching server._video_metadata's keys."""
    meta = {"video_size": size, "video_width": None, "video_height": None,
            "video_duration": None, "video_bitrate": None}
    try:
        vm = json.loads(video_model or "{}")
        best = max((v for v in (vm.get("video_list") or {}).values() if isinstance(v, dict)),
                   key=lambda v: int(v.get("vwidth") or 0), default={})
        meta["video_width"] = int(best.get("vwidth") or 0) or None
        meta["video_height"] = int(best.get("vheight") or 0) or None
        seconds = float(vm.get("video_duration") or best.get("duration") or 0)
        meta["video_duration"] = round(seconds, 2) if seconds else None
    except (ValueError, TypeError):
        pass
    if not meta["video_duration"] and duration:
        meta["video_duration"] = float(duration)
    if size and meta["video_duration"]:
        meta["video_bitrate"] = int(size * 8 / meta["video_duration"])
    return meta


def _strict_watermark_allowed(source: dict, require_unwatermarked: bool) -> bool:
    """解析阶段与短链取回共用同一水印口径，未知例外仅限已显式开启的原生通道。"""
    wm = str(source.get("watermark_status") or "unknown")
    if wm == "watermarked":
        return False
    if not require_unwatermarked or wm == "unwatermarked":
        return True
    if wm != "unknown":
        return False
    return (
        str(source.get("source_origin") or "").strip().lower() == NATIVE_SOURCE_ORIGIN
        and str(source.get("source_strategy") or "").strip().lower() in NATIVE_SOURCE_STRATEGIES
        and bool(getattr(config, "DOUBAO_NATIVE_LINK_ENABLED", False))
        and bool(getattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False))
    )


def _source_acceptable(source: dict | None, *, strict: bool, require_unwatermarked: bool) -> bool:
    if not source or not source.get("video_url"):
        return False
    if strict:
        if source.get("ok") is False:
            return False
        if not _strict_watermark_allowed(source, require_unwatermarked):
            return False
        exp = float(source.get("link_expires_at") or 0)
        if not exp or exp <= time.time():
            return False
    return True


def _old_link_usable(row: dict, link: str, expires: float, *, strict: bool, require_unwatermarked: bool) -> bool:
    if not link:
        return False
    if strict:
        if not expires or expires <= time.time():
            return False
        if not _strict_watermark_allowed(row, require_unwatermarked):
            return False
        return True
    return expires > time.time()


def _decode_plain_authorized_url(token: str) -> str:
    """仅解码明文 HTTPS 或普通 base64 URL；严禁解密 qAAB 等受保护地址。"""
    raw = str(token or "").strip()
    if not raw or raw.startswith("qAAB"):
        return ""
    if raw.startswith("https://"):
        return raw
    try:
        pad = "=" * (-len(raw) % 4)
        decoded = base64.b64decode(raw + pad).decode("utf-8", "ignore").strip()
    except Exception:
        return ""
    return decoded if decoded.startswith("https://") else ""


def extract_authorized_high_bitrate_candidates(video_model: str | None, *, info: dict | None = None,
                                               expected_vid: str | None = None) -> list[dict]:
    """从 video_model.video_list 提取未经加密、获准直连的高码率候选（绝不解密 qAAB 或改写 fallback_api）。"""
    raw_vm = video_model or (info.get("video_model") if isinstance(info, dict) else "") or ""
    if not raw_vm:
        return []
    try:
        parsed = json.loads(raw_vm) if isinstance(raw_vm, str) else raw_vm
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, dict):
        return []
    if info_vid_mismatch(parsed, expected_vid):
        return []
    vlist = parsed.get("video_list")
    if not isinstance(vlist, dict):
        return []
    vm_dur = _float_pos(parsed.get("video_duration"))
    wm_passthrough = {}
    for src in (info if isinstance(info, dict) else {}, parsed):
        for key in ("watermark_status", "logo_type", "has_watermark", "is_watermark",
                    "with_watermark", "watermark_free", "watermark"):
            if key in src and src.get(key) is not None and key not in wm_passthrough:
                wm_passthrough[key] = src.get(key)

    candidates: list[dict] = []
    seen_urls: set[str] = set()
    for entry in vlist.values():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("encryption_method") or "").strip():
            continue
        url = ""
        for field in ("main_url", "backup_url_1", "backup_url"):
            url = _decode_plain_authorized_url(entry.get(field) or "")
            if url:
                break
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        entry_info = {
            **wm_passthrough,
            "vid": str(entry.get("vid") or parsed.get("video_id") or parsed.get("vid") or "").strip(),
            "size": entry.get("size"),
            "duration": entry.get("duration") or vm_dur,
            "width": entry.get("vwidth") or entry.get("width"),
            "height": entry.get("vheight") or entry.get("height"),
            "codec": entry.get("codec_type") or entry.get("codec") or "",
            "bitrate": entry.get("real_bitrate") or entry.get("bitrate") or entry.get("bit_rate"),
        }
        codec = str(entry_info["codec"] or "").strip().lower()
        br = _int_pos(entry_info["bitrate"]) or 0
        sz = _int_pos(entry_info["size"]) or 0
        candidates.append({
            "url": url,
            "info": entry_info,
            "duration": _float_pos(entry_info["duration"]),
            "video_model": raw_vm if isinstance(raw_vm, str) else json.dumps(parsed, ensure_ascii=False),
            "source_origin": "doubao_high_bitrate",
            "_rank": (1 if codec in ("h264", "avc", "avc1", "") else 0, br, sz),
        })
    candidates.sort(key=lambda item: item["_rank"], reverse=True)
    for item in candidates:
        item.pop("_rank", None)
    return candidates


def _short_fail_reason(checked: dict) -> str:
    status = checked.get("delivery_status") or ""
    if status == "watermark_unverified":
        return "无法确认无水印"
    if status == "watermark_rejected":
        return "官方标明含水印或证据冲突"
    return str(checked.get("reason") or "官方直链不可用")[:120]


def _kind_label(kind: str) -> str:
    return "高码率源" if kind == "high_bitrate" else "官方下载源"


def select_official_candidate(*, official_download: dict | None = None,
                              high_bitrate_candidates: list[dict] | None = None,
                              source_strategy: str | None = None,
                              allow_source_fallback: bool | None = None,
                              require_unwatermarked: bool = True,
                              account_setting: bool | None = None,
                              video_model: str = "",
                              expected_vid: str | None = None,
                              work_mode: bool = False,
                              expected_source_kind: str | None = None) -> dict:
    """按豆包来源策略筛选授权合格候选：先验证授权/身份/直连/期限/水印，再按优先级选源。"""
    strat, allow_fb = normalize_source_options(source_strategy, allow_source_fallback)
    official_origin = "doubao_work_official" if work_mode else "doubao_official_download"
    meta = _SOURCE_STRATEGY_MAP[strat]
    primary_kind = meta["preferred_kind"]
    secondary_kind = "official_download" if primary_kind == "high_bitrate" else "high_bitrate"

    if expected_source_kind in ("high_bitrate", "official_download") and not allow_fb:
        slots = [expected_source_kind]
    elif expected_source_kind in ("high_bitrate", "official_download") and allow_fb:
        other = "official_download" if expected_source_kind == "high_bitrate" else "high_bitrate"
        slots = [expected_source_kind, other]
    elif allow_fb and not meta["is_only"]:
        slots = [primary_kind, secondary_kind]
    else:
        slots = [primary_kind]

    hb_list = (
        list(high_bitrate_candidates)
        if high_bitrate_candidates is not None
        else extract_authorized_high_bitrate_candidates(
            video_model,
            info=(official_download or {}).get("info") if isinstance(official_download, dict) else None,
            expected_vid=expected_vid,
        )
    )
    off_list = [official_download] if isinstance(official_download, dict) and official_download.get("url") else []
    off_urls = {str(item.get("url") or "") for item in off_list if item.get("url")}
    hb_distinct = [item for item in hb_list if str(item.get("url") or "") not in off_urls]
    slot_candidates = {
        "official_download": off_list,
        "high_bitrate": hb_distinct if off_urls else hb_list,
    }

    slot_failures: dict[str, dict] = {}
    best_failed: dict | None = None
    checked_urls: dict[str, dict] = {}

    for idx, kind in enumerate(slots):
        origin = "doubao_high_bitrate" if kind == "high_bitrate" else official_origin
        candidates = slot_candidates.get(kind) or []
        if not candidates:
            slot_failures.setdefault(kind, {
                "ok": False, "source_origin": origin,
                "watermark_status": "unknown",
                "watermark_reason": f"未取得可用的{_kind_label(kind)}",
                "delivery_status": "link_unavailable",
                "reason": "没有符合要求的高码率直链" if kind == "high_bitrate" else "没有符合要求的官方下载直链",
            })
            if best_failed is None:
                best_failed = slot_failures[kind]
            continue

        for cand in candidates:
            url = str(cand.get("url") or "")
            if url in checked_urls:
                checked = {**checked_urls[url], "source_origin": origin}
            else:
                checked = inspect_official_source(
                    url,
                    info=cand.get("info"),
                    account_setting=account_setting,
                    require_unwatermarked=require_unwatermarked,
                    duration=cand.get("duration"),
                    video_model=cand.get("video_model") or video_model,
                    source_origin=origin,
                    expected_vid=expected_vid,
                )
                if url:
                    checked_urls[url] = checked
            if checked.get("ok"):
                fallback_used = 1 if idx > 0 else 0
                fb_reason = ""
                if fallback_used:
                    prev_kind = slots[0]
                    prev_fail = slot_failures.get(prev_kind) or {}
                    fb_reason = f"{_kind_label(prev_kind)}{_short_fail_reason(prev_fail)}，已回退{_kind_label(kind)}"
                return {
                    **checked,
                    "source_origin": origin,
                    "source_strategy": strat,
                    "allow_source_fallback": int(allow_fb),
                    "source_fallback_used": fallback_used,
                    "source_fallback_reason": fb_reason,
                }
            slot_failures[kind] = checked
            if best_failed is None or (
                best_failed.get("delivery_status") == "link_unavailable"
                and checked.get("delivery_status") in ("watermark_unverified", "watermark_rejected")
            ):
                best_failed = checked

    base_fail = dict(best_failed or {
        "ok": False,
        "watermark_status": "unknown",
        "watermark_reason": "缺少可用的合格官方直链",
        "delivery_status": "link_unavailable",
        "source_origin": "doubao_high_bitrate" if primary_kind == "high_bitrate" else official_origin,
    })
    if strat == "high_bitrate_only":
        detail = _short_fail_reason(slot_failures.get("high_bitrate") or base_fail)
        reason = "没有符合要求的高码率直链" if detail == "没有符合要求的高码率直链" else f"没有符合要求的高码率直链（{detail}）"
    elif strat == "official_download_only":
        detail = _short_fail_reason(slot_failures.get("official_download") or base_fail)
        reason = "没有符合要求的官方下载直链" if detail == "没有符合要求的官方下载直链" else f"没有符合要求的官方下载直链（{detail}）"
    else:
        parts = [f"{_kind_label(k)}：{_short_fail_reason(slot_failures[k])}" for k in slots if k in slot_failures]
        reason = "；".join(parts) or str(base_fail.get("reason") or "官方直链不可用")
    return {
        **base_fail,
        "ok": False,
        "reason": reason,
        "source_strategy": strat,
        "allow_source_fallback": int(allow_fb),
        "source_fallback_used": 0,
        "source_fallback_reason": "",
    }


def _refresh_consistent_with_row(fresh: dict, source: dict, *, vid: str,
                                 allow_source_fallback: bool | None = None) -> bool:
    """续签结果必须与原任务成片的身份、时长、尺寸比例、编码及来源回退限制一致。"""
    src_vid = str(source.get("doubao_download_vid") or "").strip()
    if vid and src_vid and src_vid != str(vid):
        return False
    old_origin = str(fresh.get("source_origin") or "").lower()
    new_origin = str(source.get("source_origin") or "").lower()
    if "native" in old_origin or "native" in new_origin:
        # 原生源续签只接受同源、同 vid、同实际字节数及一致的时长/尺寸/码率。
        # 实测上游不返回可信 codec 字段（只有请求回显 codec_type），因此双方均为空允许；
        # 任一方给出 codec 时必须非空相等，不拿旧描述补齐。
        if not ("native" in old_origin and "native" in new_origin):
            return False
        old_vid = str(fresh.get("doubao_download_vid") or "").strip()
        if not vid or old_vid != str(vid) or src_vid != str(vid):
            return False
        old_size, new_size = _int_pos(fresh.get("video_size")), _int_pos(source.get("video_size"))
        if not old_size or not new_size or old_size != new_size:
            return False
        old_dur, new_dur = _float_pos(fresh.get("video_duration")), _float_pos(source.get("video_duration"))
        old_dims = (_int_pos(fresh.get("video_width")), _int_pos(fresh.get("video_height")))
        new_dims = (_int_pos(source.get("video_width")), _int_pos(source.get("video_height")))
        old_codec = str(fresh.get("video_codec") or "").strip().lower()
        new_codec = str(source.get("video_codec") or "").strip().lower()
        old_rate, new_rate = _int_pos(fresh.get("video_bitrate")), _int_pos(source.get("video_bitrate"))
        if (not old_dur or not new_dur or old_dur != new_dur
                or not all(old_dims) or not all(new_dims) or old_dims != new_dims
                or old_codec != new_codec
                or not old_rate or not new_rate or old_rate != new_rate
                or bool(fresh.get("video_bitrate_estimated")) != bool(source.get("video_bitrate_estimated"))):
            return False
    strat = str(fresh.get("source_strategy") or "").strip()
    can_switch = (
        bool(allow_source_fallback)
        if allow_source_fallback is not None
        else (bool(fresh.get("allow_source_fallback")) and not is_only_source_strategy(strat))
    )
    old_kind = source_origin_kind(fresh.get("source_origin"))
    new_kind = source_origin_kind(source.get("source_origin"))
    if old_kind and new_kind and old_kind != new_kind and not can_switch:
        return False
    old_dur = _float_pos(fresh.get("video_duration"))
    new_dur = _float_pos(source.get("video_duration"))
    if old_dur and new_dur and abs(new_dur - old_dur) > max(0.5, old_dur * 0.05):
        return False
    old_w, old_h = _int_pos(fresh.get("video_width")), _int_pos(fresh.get("video_height"))
    new_w, new_h = _int_pos(source.get("video_width")), _int_pos(source.get("video_height"))
    if old_w and old_h and new_w and new_h and (old_w, old_h) != (new_w, new_h):
        return False
    old_codec = str(fresh.get("video_codec") or "").strip().lower()
    new_codec = str(source.get("video_codec") or "").strip().lower()
    if old_codec and new_codec and old_codec != new_codec:
        return False
    return True


def _refresh_updates(fresh: dict, source: dict) -> dict:
    """避免新旧质量元数据混用：完整官方响应原子替换整组质量字段。"""
    updates = {
        "video_link": source["video_url"],
        "video_link_expires_at": source["link_expires_at"],
    }
    full_quality = any(key in source for key in ("video_bitrate_estimated", "video_width", "video_height",
                                                 "video_duration", "video_codec", "video_bitrate"))
    if full_quality:
        for key in ("video_size", "video_width", "video_height", "video_duration",
                    "video_codec", "video_bitrate"):
            if key in source:
                updates[key] = source[key]
        if "video_bitrate" in source:
            updates["video_bitrate_estimated"] = (
                int(bool(source.get("video_bitrate_estimated"))) if source.get("video_bitrate") is not None else 0
            )
    else:
        new_size = source.get("video_size")
        if new_size is not None:
            old_size = fresh.get("video_size")
            updates["video_size"] = new_size
            if old_size is not None and new_size != old_size:
                updates["video_bitrate"] = None
                updates["video_bitrate_estimated"] = 0
    for key in ("watermark_status", "watermark_reason", "source_origin", "delivery_status",
                "source_fallback_reason"):
        if source.get(key) not in (None, ""):
            updates[key] = source[key]
    if "source_fallback_used" in source and source.get("source_fallback_used") is not None:
        updates["source_fallback_used"] = int(bool(source["source_fallback_used"]))
    return updates


async def current_link(row: dict, store, *, refresh_official=None) -> str | None:
    """The upstream URL for a link-delivered task, re-signed shortly before it expires."""
    strict = is_link_only(row.get("delivery_policy"))
    require_unwm = bool(row.get("require_unwatermarked"))
    link = row.get("video_link") or ""
    expires = float(row.get("video_link_expires_at") or 0)
    now = time.time()
    if link and ((not strict and not expires) or expires - now > REFRESH_MARGIN):
        if not strict or _strict_watermark_allowed(row, require_unwm):
            return link
    lock = _refresh_locks.setdefault(row["id"], asyncio.Lock())
    async with lock:
        fresh = store.get(row["id"]) or row
        fresh_link = fresh.get("video_link") or ""
        fresh_expires = float(fresh.get("video_link_expires_at") or 0)
        if fresh_link and fresh_link != link:
            if ((not strict and not fresh_expires) or fresh_expires - time.time() > REFRESH_MARGIN):
                if not strict or _strict_watermark_allowed(fresh, require_unwm):
                    return fresh_link   # another request already re-signed it
        link = fresh_link or link
        expires = fresh_expires if fresh_link else expires
        vid = fresh.get("doubao_download_vid") or row.get("doubao_download_vid")
        account = fresh.get("account") or row.get("account")
        if vid:
            try:
                source = (await asyncio.to_thread(refresh_official, account, vid)
                          if refresh_official else None)
            except Exception:
                source = None
            if (not _source_acceptable(source, strict=strict, require_unwatermarked=require_unwm)
                    or not _refresh_consistent_with_row(fresh, source, vid=vid)):
                return link if _old_link_usable(fresh, link, expires, strict=strict, require_unwatermarked=require_unwm) else None
            store.update(row["id"], **_refresh_updates(fresh, source))
            return source["video_url"]
        if strict:
            # 严格仅直链任务禁止回退到第三方解密/高码率逆向刷新路径。
            return None
        from dola_pool.automation.video_worker_ui import fetch_higher_bitrate_url
        try:
            new = await fetch_higher_bitrate_url(fresh.get("video_model") or "", account)
        except Exception:
            new = None
        if not new:
            return link or None                 # keep serving the old one rather than nothing
        store.update(row["id"], video_link=new, video_link_expires_at=link_expiry(new))
        return new
