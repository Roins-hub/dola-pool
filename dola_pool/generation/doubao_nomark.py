"""豆包「AI 生成」动态漂移水印绕行。

背景（2026-12-18 实测）：官方 `/creativity/resource/get_without_watermark` 返回的
`download_url` 查询串里带 `lr=video_gen_watermark_dyn`，下载下来的片子**带半透明
「豆包 AI生成」动态水印**（位置会漂：0s 右下 → 12s 左上）。同一条 vid 换成播放接口
`/video/fplay/...` 并把 `logo_type` 改为 `unwatermarked`、`codec_type` 改为 `8`，
拿到的才是真干净的原流，且码率更高（1758 → 3776 kbps）。

思路参考开源项目 ihmily/doubao-nomark（MIT），但改成不依赖分享链接：
vid 的信息在 `get_without_watermark` 响应的 `download_video[vid].video_model` 里，
其中已有 `fallback_api`。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import urllib.parse
import urllib.request
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

log = logging.getLogger("dola.doubao.nomark")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/148.0.0.0 Safari/537.36")
FPLAY_PARAMS = (("codec_type", "8"), ("logo_type", "unwatermarked"))
HOST_SUFFIXES = (".snssdk.com", ".douyinvod.com", ".dola.com", ".byteintlapi.com")
TIMEOUT = 30
_QAAB_SALT = bytes.fromhex(
    "4dd4c2e6b83162090e52b3c7a6733ba4"
    "1cb2462b829ab58a196b39db57177524"
    "f49baf7f08e8d68d26a72e37c1a95a2f"
    "1f05a51892aef2949732b62a38aadd58"
)


# ---------------------------------------------------------------- URL 解密
def _is_http_url(value: str) -> bool:
    parsed = urllib.parse.urlsplit(value)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _b64_loose(value: str) -> bytes | None:
    text = str(value or "").strip()
    variants = (
        text,
        text.translate(str.maketrans({"$": "_", "@": "/", "#": "."})),
        text.translate(str.maketrans({"$": "+", "@": "/", "#": "="})),
    )
    seen: set[str] = set()
    for candidate in variants:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        normalized = candidate.replace("-", "+").replace("_", "/")
        normalized += "=" * (-len(normalized) % 4)
        try:
            return base64.b64decode(normalized, validate=True)
        except (binascii.Error, ValueError):
            continue
    return None


def _url_from_bytes(value: bytes) -> str:
    if not value or any(b not in (9, 10, 13) and not 32 <= b <= 126 for b in value):
        return ""
    try:
        url = value.decode("ascii").strip()
    except UnicodeDecodeError:
        return ""
    return url if _is_http_url(url) else ""


def _strip_pkcs7(value: bytes) -> bytes:
    if not value:
        return b""
    pad = value[-1]
    if pad < 1 or pad > 16 or pad > len(value):
        return value
    if value[-pad:] != bytes([pad]) * pad:
        return value
    return value[:-pad]


def _aes_cbc_url(payload: bytes, key: bytes, iv: bytes) -> str:
    if not payload or len(payload) % 16:
        return ""
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(payload) + decryptor.finalize()
    except ValueError:
        return ""
    return _url_from_bytes(plain) or _url_from_bytes(_strip_pkcs7(plain))


def _decode_qaab(token: str, key_seed: str) -> str:
    data, seed = _b64_loose(token), _b64_loose(key_seed)
    if not data or not seed:
        return ""
    material = hashlib.sha512(hashlib.sha512(seed[:32]).digest() + _QAAB_SALT).digest()
    key, iv = material[:16], material[16:32]
    attempts = []
    if data.startswith(b"\xa8\x00\x01\x00"):
        attempts.extend(((data[4:], key, iv), (data[4:], iv, key)))
        if len(data) > 36:
            attempts.extend(((data[36:], key, data[20:36]), (data[36:], key, iv)))
    else:
        attempts.append((data, key, iv))
    for payload, k, i in attempts:
        url = _aes_cbc_url(payload, k, i)
        if url:
            return url
    return ""


def decode_main_url(token: str, key_seed: str = "") -> str:
    """main_url 可能是明文、Base64 或 qAAB 加密串。"""
    token = str(token or "").strip()
    if _is_http_url(token):
        return token
    plain = _url_from_bytes(_b64_loose(token) or b"")
    if plain:
        return plain
    if token.startswith("qAAB") and key_seed:
        return _decode_qaab(token, key_seed)
    return ""


# ---------------------------------------------------------------- 播放接口
def _trusted(api: str) -> bool:
    parsed = urllib.parse.urlsplit(api)
    host = (parsed.hostname or "").lower()
    return (parsed.scheme == "https"
            and any(host == suffix[1:] or host.endswith(suffix) for suffix in HOST_SUFFIXES)
            and parsed.path.startswith("/video/fplay/"))


def _rewrite(api: str, codec_type: str, logo_type: str) -> str:
    parsed = urllib.parse.urlsplit(api)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
             if k not in ("codec_type", "logo_type")]
    query.extend((("codec_type", codec_type), ("logo_type", logo_type)))
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                                    urllib.parse.urlencode(query), ""))


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"user-agent": UA, "accept": "*/*"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8", "replace"))


def _pick(payload: dict, fallback_seed: str) -> tuple[str, dict]:
    info = payload.get("video_info") or payload
    data = (info.get("data") if isinstance(info, dict) else None) or info or {}
    if not isinstance(data, dict):
        return "", {}
    videos = data.get("video_list")
    if isinstance(videos, dict):
        entries = list(videos.values())
    elif isinstance(videos, list):
        entries = videos
    else:
        entries = [data]
    entries = [e for e in entries if isinstance(e, dict) and (e.get("main_url") or e.get("play_url"))]
    if not entries:
        return "", {}

    def area(entry: dict) -> float:
        try:
            return float(entry.get("vwidth") or entry.get("width") or 0) * float(
                entry.get("vheight") or entry.get("height") or 0)
        except (TypeError, ValueError):
            return 0.0

    entry = max(entries, key=lambda e: (area(e), float(e.get("bitrate") or 0)))
    seed = data.get("key_seed")
    if not seed and isinstance(info, dict):
        seed = info.get("key_seed")
    seed = seed or fallback_seed or ""
    url = decode_main_url(entry.get("main_url") or entry.get("play_url") or "", str(seed))
    meta = {
        "definition": entry.get("definition") or "",
        "width": int(float(entry.get("vwidth") or entry.get("width") or 0)),
        "height": int(float(entry.get("vheight") or entry.get("height") or 0)),
        "bitrate": entry.get("bitrate") or 0,
        "levels": len(entries),
    }
    return url, meta


def clean_stream_url(video_model: Any) -> tuple[str, dict]:
    """从 `download_video[vid].video_model` 拿真·无水印原流地址。

    返回 (url, meta)；拿不到就返回 ("", {})，调用方退回官方 download_url。
    """
    if isinstance(video_model, str):
        try:
            model = json.loads(video_model)
        except json.JSONDecodeError:
            return "", {}
    elif isinstance(video_model, dict):
        model = video_model
    else:
        return "", {}
    api = str(model.get("fallback_api") or "")
    if not api or not _trusted(api):
        return "", {}
    original = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(api).query))
    seed = original.get("key_seed", "")
    for codec_type in ("8", original.get("codec_type", "3")):
        try:
            payload = _get_json(_rewrite(api, codec_type, "unwatermarked"))
        except Exception as exc:  # noqa: BLE001
            log.warning("nomark fplay 请求失败 codec_type=%s: %s", codec_type, exc)
            continue
        url, meta = _pick(payload, seed)
        if url:
            meta["codec_type"] = codec_type
            return url, meta
    return "", {}