"""可选的豆包原生高码率直链来源（默认关闭）。

只做三件事：向豆包播放信息接口请求候选、在内存中还原 URL、对 URL 做两字节
Range 探活。不下载完整视频、不解密视频正文、不转存。这里不是官方下载接口，而是对
上游 ``video_model.fallback_api`` 的显式实验性扩展；默认配置下完全不调用。
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import config

from dola_pool.media import video_link

SOURCE_ORIGIN = "doubao_native_high_bitrate"
APPLICABLE_STRATEGIES = ("high_bitrate_preferred", "high_bitrate_only")
DEFAULT_API_HOSTS = (
    ".doubao.com", ".douyinvod.com", ".doubaocdn.com",
    "vas-lf-x.snssdk.com",  # 实测播放信息主机；精确允许，不放宽 .snssdk.com
)
MAX_API_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_CANDIDATES = 64

# 与 Doubao VOD qAAB 容器一致的盐；仅用于还原播放 URL，不涉及媒体加密。
_QAAB_SALT = bytes.fromhex(
    "4dd4c2e6b83162090e52b3c7a6733ba4"
    "1cb2462b829ab58a196b39db57177524"
    "f49baf7f08e8d68d26a72e37c1a95a2f"
    "1f05a51892aef2949732b62a38aadd58"
)
_IDENTITY_KEYS = ("vid", "video_id", "VideoID", "videoId")
_WM_KEYS = ("has_watermark", "is_watermark", "with_watermark",
            "watermark_free", "watermark", "watermark_status")
_MISSING_WM_EVIDENCE_PREFIXES = (
    "官方直链仅在 URL 查询参数含辅助无水印提示",
    "官方接口未返回可验证的无水印状态字段",
)


class _NativeFetchError(ValueError):
    """本模块主动生成的短失败原因；外部异常文本不得直接进入交付结果。"""


def enabled() -> bool:
    return bool(getattr(config, "DOUBAO_NATIVE_LINK_ENABLED", False))


def applicable(strategy: str | None) -> bool:
    """仅接入高码率槽；官方下载专用策略永不触发原生接口。"""
    effective = strategy or getattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred")
    return enabled() and str(effective).strip().lower() in APPLICABLE_STRATEGIES


def _host_allowed(host: str, suffixes: tuple[str, ...]) -> bool:
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    for suffix in suffixes:
        base = str(suffix or "").strip().lower().strip(".")
        if base and (host == base or host.endswith("." + base)):
            return True
    return False


def _api_hosts() -> tuple[str, ...]:
    configured = getattr(config, "DOUBAO_NATIVE_LINK_API_HOSTS", DEFAULT_API_HOSTS)
    if isinstance(configured, str):
        configured = tuple(part.strip().lower() for part in configured.split(",") if part.strip())
    return tuple(configured) or DEFAULT_API_HOSTS


def build_request_url(fallback_api: str, *, allowed_hosts: tuple[str, ...] | None = None) -> str:
    """保留上游播放接口的其余参数，仅替换画质/水印请求参数。

    请求参数是「希望向上游请求什么」，不是返回视频的无水印/画质证据。
    """
    raw = str(fallback_api or "").strip()
    if not raw or any(ord(ch) < 0x20 for ch in raw):
        raise ValueError("播放接口地址无效")
    parts = urlsplit(raw)
    if (parts.scheme.lower() != "https" or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443)
            or not _host_allowed(parts.hostname, allowed_hosts or _api_hosts())):
        raise ValueError("播放接口必须是允许域名下的 HTTPS 443 地址")
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in ("codec_type", "logo_type")
    ]
    query.extend((("codec_type", "8"), ("logo_type", "unwatermarked")))
    return urlunsplit(("https", parts.netloc, parts.path, urlencode(query), ""))


def _b64_decode_loose(text: str) -> bytes | None:
    token = str(text or "").strip()
    if not token or len(token) > 256 * 1024:
        return None
    variants = (
        token,
        token.replace("-", "+").replace("_", "/"),
        token.replace("$", "_").replace("@", "/").replace("#", "."),
        token.replace("$", "+").replace("@", "/").replace("#", "="),
    )
    for candidate in variants:
        try:
            padded = candidate + "=" * (-len(candidate) % 4)
            return base64.b64decode(padded, altchars=b"-_", validate=True)
        except (ValueError, TypeError):
            continue
    return None


def _aes_cbc_url(payload: bytes, key: bytes, iv: bytes) -> str | None:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if not payload or len(payload) % 16 or len(key) not in (16, 24, 32) or len(iv) != 16:
        return None
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(payload) + decryptor.finalize()
    except (ValueError, TypeError):
        return None
    pad = plain[-1] if plain else 0
    if not (1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad)):
        return None
    try:
        url = plain[:-pad].decode("ascii")
    except UnicodeDecodeError:
        return None
    return url if url.startswith(("https://", "http://")) else None


def decode_main_url(token: str, key_seed: str) -> str | None:
    """只在内存中还原 main_url；兼容明文、普通 Base64 与 qAAB 容器。"""
    raw = str(token or "").strip()
    if len(raw) > 256 * 1024:
        return None
    if raw.startswith(("https://", "http://")):
        return raw
    if not raw.startswith("qAAB"):
        decoded = _b64_decode_loose(raw)
        if not decoded:
            return None
        try:
            url = decoded.decode("ascii")
        except UnicodeDecodeError:
            return None
        return url if url.startswith(("https://", "http://")) else None

    data = _b64_decode_loose(raw)
    seed = _b64_decode_loose(key_seed)
    if not data or not seed:
        return None
    digest1 = hashlib.sha512(seed[:32]).digest()
    digest2 = hashlib.sha512(digest1 + _QAAB_SALT).digest()
    key, iv = digest2[:16], digest2[16:32]
    attempts: list[tuple[bytes, bytes, bytes]] = []
    if data[:4] == b"\xa8\x00\x01\x00":
        payload = data[4:]
        attempts.extend(((payload, key, iv), (payload, iv, key)))
        if len(data) > 36:
            attempts.extend(((data[36:], key, data[20:36]), (data[36:], key, iv)))
    else:
        attempts.append((data, key, iv))
    for payload, use_key, use_iv in attempts:
        url = _aes_cbc_url(payload, use_key, use_iv)
        if url:
            return url
    return None


def _find_video_list(obj, depth: int = 0):
    """在有限层 data/video_info 包装内定位 video_list，不遍历任意响应字段。"""
    if not isinstance(obj, dict) or depth > 4:
        return None
    value = obj.get("video_list")
    if isinstance(value, (dict, list)):
        return value
    for key in ("video_info", "data"):
        found = _find_video_list(obj.get(key), depth + 1)
        if found is not None:
            return found
    return None


def _wrap_layers(obj, depth: int = 0) -> list[dict]:
    """返回通往 video_list 的包装层，仅用于核验响应级 vid。"""
    if not isinstance(obj, dict) or depth > 4:
        return []
    if isinstance(obj.get("video_list"), (dict, list)):
        return [obj]
    for key in ("video_info", "data"):
        layers = _wrap_layers(obj.get(key), depth + 1)
        if layers:
            return [obj, *layers]
    return []


def _pos_int(value, *, upper: int = 10 ** 12) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 < number <= upper else None


def _pos_seconds(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = round(float(value), 2)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 < number < 86400 else None


def _first_pos_int(mapping: dict, keys: tuple[str, ...], upper: int = 10 ** 12) -> int | None:
    for key in keys:
        value = _pos_int(mapping.get(key), upper=upper)
        if value is not None:
            return value
    return None


def _declared_size(entry: dict) -> int | None:
    return _first_pos_int(entry, ("video_size", "size"), upper=100 * 1024 ** 3)


def _declared_bitrate(entry: dict) -> int | None:
    return _first_pos_int(entry, ("bitrate", "real_bitrate", "bit_rate"), upper=10 ** 9)


def _entry_vid(entry: dict, wrappers: list[dict], expected_vid: str) -> tuple[bool, str]:
    seen: set[str] = set()
    for layer in (entry, *wrappers):
        for key in _IDENTITY_KEYS:
            value = layer.get(key)
            if value is None or isinstance(value, (dict, list)):
                continue
            token = str(value).strip()
            if token:
                seen.add(token)
    if not seen:
        return False, "原生响应缺少视频标识"
    if expected_vid not in seen:
        return False, "原生响应的视频标识与原任务不一致"
    if len(seen) != 1:
        return False, "原生响应的视频标识存在冲突"
    return True, ""


def _validate_delivery_url(url: str, now: float) -> tuple[bool, float | None, str]:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme.lower() != "https":
            return False, None, "原生视频地址不是 HTTPS"
        if parts.username is not None or parts.password is not None or parts.port not in (None, 443):
            return False, None, "原生视频地址含非法认证信息或端口"
        if not _host_allowed(host, video_link.OFFICIAL_HOSTS):
            return False, None, "原生视频地址域名不在允许列表"
        expiry = video_link._url_expiry(url)
        if not expiry:
            return False, None, "原生视频地址缺少明确过期时间"
        if expiry <= now + video_link.REFRESH_MARGIN:
            return False, None, "原生视频地址已过期或即将过期"
        if expiry >= now + video_link.MAX_LINK_EXPIRY_SECONDS:
            return False, None, "原生视频地址过期时间超出安全范围"
        return True, float(expiry), ""
    except (ValueError, TypeError, OverflowError):
        return False, None, "原生视频地址格式无效"


def probe_direct_native(url: str, *, timeout: tuple[float, float] = (8, 12)) -> dict | None:
    """无代理、无重定向，只请求并读取 Range 的前两个字节；绝不写文件。"""
    import requests

    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(
                url, headers={"Range": "bytes=0-1", "Accept-Encoding": "identity"},
                timeout=timeout, stream=True, allow_redirects=False,
            ) as response:
                if response.status_code != 206:
                    return None
                content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
                if not content_type.startswith("video/"):
                    return None
                match = re.fullmatch(r"bytes\s+0-1/(\d+)", str(response.headers.get("Content-Range", "")).strip())
                if not match:
                    return None
                total = int(match.group(1))
                if total <= 0:
                    return None
                prefix = b""
                for chunk in response.iter_content(chunk_size=2):
                    if not chunk:
                        continue
                    prefix += chunk[:2 - len(prefix)]
                    if len(prefix) >= 2:
                        break
                if len(prefix) != 2:
                    return None
                return {"size": total, "content_type": content_type, "status": 206}
    except Exception:  # noqa: BLE001 - 不把可能含签名的异常文本外泄
        return None


def fetch_api_payload(fallback_api: str, *, http_session=None) -> dict:
    """GET 播放信息 JSON（不是视频）；拒绝重定向、非 200、非 JSON 与超限响应。"""
    import requests

    url = build_request_url(fallback_api)
    own = http_session is None
    session = requests.Session() if own else http_session
    if own:
        session.trust_env = False
    try:
        with session.get(
            url, headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            timeout=(5, 15), stream=True, allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise _NativeFetchError("原生播放接口未返回 HTTP 200")
            ctype = str(response.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
            if ctype not in ("application/json", "text/javascript"):
                if not ctype.endswith("+json"):
                    raise _NativeFetchError("原生播放接口返回的不是 JSON")
            declared = _pos_int(response.headers.get("Content-Length"), upper=MAX_API_RESPONSE_BYTES)
            if response.headers.get("Content-Length") not in (None, "") and not declared:
                raise _NativeFetchError("原生播放接口响应大小异常")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=32 * 1024):
                if not chunk:
                    continue
                body.extend(chunk)
                if len(body) > MAX_API_RESPONSE_BYTES:
                    raise _NativeFetchError("原生播放接口响应过大")
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise _NativeFetchError("原生播放接口 JSON 不是对象")
            return payload
    finally:
        if own:
            session.close()


def _failure(status: str, reason: str, *, wm_status: str = "unknown", wm_reason: str = "") -> dict:
    return {
        "ok": False, "source_origin": SOURCE_ORIGIN, "delivery_status": status, "reason": reason,
        "watermark_status": wm_status, "watermark_reason": wm_reason or reason,
    }


def inspect_native_payload(payload: dict, key_seed: str, *, expected_vid: str,
                           account_setting: bool | None = None,
                           require_unwatermarked: bool = True,
                           allow_unknown: bool = False,
                           duration: float | None = None,
                           probe_fn=probe_direct_native,
                           now: float | None = None) -> dict:
    """从接口响应选出可交付的原生直链，证据仅取自该候选和实际短探活。

    ``allow_unknown`` 仅放宽“缺少结构化无水印凭证”的拦截：仍拒绝 watermarked、
    账号无水印设置明确关闭、未识别或冲突字段产生的 unknown；成功结果中的水印
    状态和理由保持原值，绝不把 unknown 改写成 unwatermarked。
    """
    now = time.time() if now is None else float(now)
    want_vid = str(expected_vid or "").strip()
    if not want_vid:
        return _failure("link_unavailable", "原生直链缺少原任务视频标识，拒绝交付")
    video_list = _find_video_list(payload)
    if video_list is None:
        return _failure("link_unavailable", "原生播放接口未返回 video_list")
    entries = list(video_list.values()) if isinstance(video_list, dict) else list(video_list)
    entries = [entry for entry in entries if isinstance(entry, dict) and entry.get("main_url")][:MAX_CANDIDATES]
    if not entries:
        return _failure("link_unavailable", "原生播放接口没有携带 main_url 的候选")

    wrappers = _wrap_layers(payload)
    ranked: list[tuple[int, int, int, dict]] = []
    for index, entry in enumerate(entries):
        rate = _declared_bitrate(entry) or 0
        size = _declared_size(entry) or 0
        ranked.append((-rate, -size, index, entry))
    ranked.sort(key=lambda item: item[:3])

    best_fail: dict | None = None
    failures: list[str] = []
    for _, _, _, entry in ranked:
        identity_ok, identity_reason = _entry_vid(entry, wrappers, want_vid)
        if not identity_ok:
            failures.append(identity_reason)
            best_fail = best_fail or _failure("link_unavailable", identity_reason)
            continue
        url = decode_main_url(str(entry.get("main_url") or ""), str(key_seed or ""))
        if not url:
            failures.append("原生候选地址无法还原")
            best_fail = best_fail or _failure("link_unavailable", failures[-1])
            continue
        valid, expiry, invalid_reason = _validate_delivery_url(url, now)
        if not valid or expiry is None:
            failures.append(invalid_reason)
            best_fail = best_fail or _failure("link_unavailable", invalid_reason)
            continue

        # 只传响应中明确的结构化水印字段；logo_type 是本次请求参数，不能自证无水印。
        wm_info = {key: entry[key] for key in _WM_KEYS if key in entry and entry[key] is not None}
        wm_status, wm_reason = video_link.assess_official_watermark(
            url, info=wm_info, account_setting=account_setting,
        )
        if wm_status == "watermarked":
            failures.append(wm_reason)
            if best_fail is None or best_fail.get("delivery_status") == "link_unavailable":
                best_fail = _failure("watermark_rejected", wm_reason, wm_status=wm_status, wm_reason=wm_reason)
            continue
        missing_evidence = (
            wm_status == "unknown" and account_setting is not False
            and wm_reason.startswith(_MISSING_WM_EVIDENCE_PREFIXES)
        )
        unknown_allowed = allow_unknown and missing_evidence
        if require_unwatermarked and wm_status != "unwatermarked" and not unknown_allowed:
            failures.append(wm_reason)
            if best_fail is None or best_fail.get("delivery_status") == "link_unavailable":
                best_fail = _failure("watermark_unverified", wm_reason, wm_status=wm_status, wm_reason=wm_reason)
            continue

        try:
            probe = probe_fn(url)
        except Exception:  # noqa: BLE001
            probe = None
        size = _pos_int((probe or {}).get("size"), upper=100 * 1024 ** 3)
        if not probe or not size:
            failures.append("原生直链未通过无代理 Range 短探活")
            best_fail = best_fail or _failure("link_unavailable", failures[-1])
            continue
        declared_size = _declared_size(entry)
        if declared_size is not None and declared_size != size:
            reason = "原生响应声明大小与 Range 探活不一致，已丢弃该候选"
            failures.append(reason)
            best_fail = _failure("link_unavailable", reason)
            continue

        declared_duration = _pos_seconds(entry.get("duration") if entry.get("duration") is not None
                                         else entry.get("video_duration"))
        seconds = declared_duration or _pos_seconds(duration)
        width = _first_pos_int(entry, ("vwidth", "width"), upper=100000)
        height = _first_pos_int(entry, ("vheight", "height"), upper=100000)
        # 不读取 codec_type：它是请求参数，响应可能原样回显，不能作为实际编码证据。
        codec = str(entry.get("vcodec") or entry.get("codec") or "").strip()[:64]
        upstream_bitrate = _declared_bitrate(entry)
        if upstream_bitrate:
            bitrate, estimated = upstream_bitrate, 0
        elif seconds:
            bitrate, estimated = int(size * 8 / seconds), 1
        else:
            bitrate, estimated = None, 0
        return {
            "ok": True,
            "delivery_status": "delivered",
            "reason": "",
            "source_origin": SOURCE_ORIGIN,
            "video_url": url,
            "doubao_download_vid": want_vid,
            "link_expires_at": expiry,
            "video_size": size,
            "video_width": width,
            "video_height": height,
            "video_duration": seconds,
            "video_codec": codec,
            "video_bitrate": bitrate,
            "video_bitrate_estimated": estimated,
            "watermark_status": wm_status,
            "watermark_reason": wm_reason,
        }

    if best_fail is not None:
        if len(failures) > 1:
            detail = "；".join(dict.fromkeys(failures[:4]))
            best_fail = {**best_fail, "reason": f"{best_fail['reason']}（其他候选：{detail}）"}
        return best_fail
    return _failure("link_unavailable", "没有符合要求的原生高码率直链")


def resolve_native_source(video_model: str, *, expected_vid: str, account_setting: bool | None = None,
                          require_unwatermarked: bool = True, allow_unknown: bool = False,
                          duration: float | None = None,
                          http_session=None, fetcher=fetch_api_payload,
                          probe_fn=probe_direct_native, now: float | None = None) -> dict:
    """从已获准使用的 video_model.fallback_api 获取并验证原生直链。失败返回结构化原因。"""
    try:
        parsed = json.loads(video_model or "{}")
    except (TypeError, ValueError):
        return _failure("link_unavailable", "video_model 不是有效 JSON")
    if not isinstance(parsed, dict):
        return _failure("link_unavailable", "video_model 不是对象")
    fallback_api = str(parsed.get("fallback_api") or "").strip()
    key_seed = str(parsed.get("key_seed") or "")
    if not fallback_api or not key_seed:
        return _failure("link_unavailable", "video_model 缺少获准的原生播放信息")
    try:
        payload = fetcher(fallback_api, http_session=http_session)
    except (ValueError, OSError) as exc:
        # 仅使用本模块或 requests 的受控短原因，不拼接 URL、查询串或响应正文。
        reason = str(exc) if type(exc) is _NativeFetchError else "原生播放接口请求失败"
        return _failure("link_unavailable", reason)
    except Exception:  # noqa: BLE001
        return _failure("link_unavailable", "原生播放接口请求失败")
    if not isinstance(payload, dict):
        return _failure("link_unavailable", "原生播放接口返回格式无效")
    return inspect_native_payload(
        payload, key_seed, expected_vid=expected_vid, account_setting=account_setting,
        require_unwatermarked=require_unwatermarked, allow_unknown=allow_unknown,
        duration=duration, probe_fn=probe_fn, now=now,
    )
