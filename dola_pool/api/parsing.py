"""将 JSON、嵌套字段和 multipart 请求转换为统一的生成参数。"""
import base64
import json
import re
from pathlib import Path
from typing import Any

from fastapi import Request

from dola_pool.media import upscale

SIZE_TO_RATIO = {
    "1280x720": "16:9", "1920x1080": "16:9",
    "720x1280": "9:16", "1080x1920": "9:16",
    "1024x1024": "1:1", "1440x1080": "4:3", "1080x1440": "3:4",
    "1680x720": "21:9", "2520x1080": "21:9",
}


def _resolve_ratio(size, ratio):
    if size and size in SIZE_TO_RATIO:
        return SIZE_TO_RATIO[size]
    return ratio


def _normalize_image_refs(*fields) -> list[str]:
    """兼容各画布工具常见的图片字段形态（字符串/列表/{"url": ...}）。"""
    out: list[str] = []
    for value in fields:
        if value is None:
            continue
        if isinstance(value, str):
            if value.strip():
                out.append(value.strip())
        elif isinstance(value, dict):
            url = value.get("url")
            if isinstance(url, str) and url.strip():
                out.append(url.strip())
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
                elif isinstance(item, dict):
                    url = item.get("url")
                    if isinstance(url, str) and url.strip():
                        out.append(url.strip())
    seen = set()
    return [u for u in out if not (u in seen or seen.add(u))]


def _deep_image_urls(value, out: list[str] | None = None, depth: int = 0) -> list[str]:
    """递归抓取请求里任意层级的图片 URL（兼容画布工具的各种嵌套格式）。"""
    if out is None:
        out = []
    if depth > 8 or len(out) >= 20 or value is None:
        return out
    if isinstance(value, str):
        s = value.strip()
        if s.startswith(("http://", "https://", "data:image/")) and s not in out:
            out.append(s)
        return out
    if isinstance(value, dict):
        keys = [str(k).lower() for k in value]
        has_image_ctx = (
            any("image" in k or "ref" in k or "参考" in k for k in keys)
            or "image" in str(value.get("type", "")).lower()
        )
        for k, v in value.items():
            kk = str(k).lower()
            if isinstance(v, str):
                s = v.strip()
                if ((has_image_ctx or kk in ("url", "uri", "image", "image_url", "file_url", "src"))
                        and s.startswith(("http://", "https://", "data:image/")) and s not in out):
                    out.append(s)
            elif isinstance(v, (dict, list)):
                _deep_image_urls(v, out, depth + 1)
        return out
    if isinstance(value, list):
        for x in value:
            _deep_image_urls(x, out, depth + 1)
    return out


RESOLUTION_KEYS = ("resolution", "quality", "video_resolution", "output_resolution",
                   "video_quality", "definition")
RESOLUTION_NESTS = ("metadata", "extra_body", "parameters", "params", "options", "config",
                    "generation_config", "extra", "input", "settings")
_RESOLUTION_FLAG = re.compile(r"(?:^|\s)--(?:resolution|rs)\s+(\S+)")


def _request_resolution(raw, prompt: str = "") -> tuple[str | None, str, str]:
    """请求里要的分辨率 → (原始写法, 去掉 --resolution 后的提示词, 来源字段)。

    客户端放的位置五花八门：顶层 resolution / quality，new-api 之类塞在 metadata / extra_body，
    也有写在提示词里的 --resolution 1080p / --rs 1080p（这段从提示词去掉，不发给 dola）。
    只认 upscale.normalize_resolution 认得出的值；认不出的（如 quality=high）当没写。
    """
    raw = raw if isinstance(raw, dict) else {}
    places = [("", raw)] + [(f"{nest}.", raw[nest]) for nest in RESOLUTION_NESTS
                            if isinstance(raw.get(nest), dict)]
    for prefix, place in places:
        for key in RESOLUTION_KEYS:
            value = place.get(key)
            if isinstance(value, (str, int)) and upscale.normalize_resolution(value):
                return str(value), _strip_resolution_flag(prompt), prefix + key
    flag = _RESOLUTION_FLAG.search(prompt or "")
    if flag and upscale.normalize_resolution(flag.group(1)):
        return flag.group(1), _strip_resolution_flag(prompt), "prompt --resolution"
    return None, prompt, ""


def _nested_value(raw, keys) -> str | None:
    """顶层优先，再找 metadata / extra_body 等常见嵌套位置里的同名字段（比例、尺寸）。"""
    raw = raw if isinstance(raw, dict) else {}
    places = [raw] + [raw[nest] for nest in RESOLUTION_NESTS if isinstance(raw.get(nest), dict)]
    for place in places:
        for key in keys:
            value = place.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _strip_resolution_flag(prompt: str) -> str:
    flag = _RESOLUTION_FLAG.search(prompt or "")
    return (prompt[:flag.start()] + prompt[flag.end():]).strip() if flag else prompt


def _log_request_fields(raw, endpoint: str, resolution: str | None, source: str) -> None:
    """每次创建任务记一行：收到了哪些字段（只记字段名）、认出的分辨率——排查「要了 1080p 却是 720p」。"""
    if not isinstance(raw, dict):
        return
    keys = sorted(str(k) for k in raw.keys())
    nested = {k: sorted(str(x) for x in raw[k].keys()) for k in RESOLUTION_NESTS if isinstance(raw.get(k), dict)}
    print(f"[api] {endpoint} 字段 {keys}" + (f" 嵌套 {nested}" if nested else "")
          + f" · 分辨率 {resolution + '（' + source + '）' if resolution else '未指定'}", flush=True)


def _log_image_fields(raw, endpoint: str) -> None:
    """把疑似带图的请求原始结构打日志，便于定位画布工具实际传图字段。"""
    if not isinstance(raw, dict):
        return
    try:
        sample = json.dumps(raw, ensure_ascii=False)
    except Exception:
        return
    markers = ('"image', "image_url", '"url"', '"content"', '"input', 'data:image', 'reference')
    if not any(m in sample for m in markers):
        return
    keys = sorted(str(k) for k in raw.keys())
    print(
        f"[imgreq] {endpoint} top_keys={json.dumps(keys, ensure_ascii=False)} "
        f"sample={sample[:700]}",
        flush=True,
    )


def _map_ark_ratio(ratio) -> str | None:
    """Ark 的 ratio 直接透传；adaptive/未知值回落 dola 默认。"""
    if not ratio:
        return None
    value = str(ratio).strip().lower()
    if value in ("adaptive", "auto", "default"):
        return None
    return value if value in {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9"} else None


def _data_url_from_upload(filename: str, data: bytes) -> str:
    """画布上传的参考图折成 data: URL —— 下游 validate_reference_urls 本来就支持这种格式。"""
    suffix = Path(filename or "").suffix.lower().lstrip(".")
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp"}.get(suffix, "png")
    return "data:image/%s;base64,%s" % (mime, base64.b64encode(data).decode())


async def _raw_from_multipart(request: Request) -> dict[str, Any]:
    """把 Sora/画布风格的 multipart 表单折成和 JSON 路径同构的 dict。

    - model / prompt 直取；
    - seconds（画布的时长字段，字符串）→ duration；
    - size → 交给 _resolve_ratio 归一；
    - image[] / image / input_image / first_frame / last_frame 文件 → data: URL 进 reference_images；
    - video[] / audio[] 本项目暂不支持，记日志忽略。
    """
    form = await request.form()
    raw: dict[str, Any] = {}
    for key in ("model", "prompt", "execution_mode", "delivery_policy", "source_strategy"):
        value = form.get(key)
        if isinstance(value, str) and value.strip():
            raw[key] = value.strip()
    for bool_key in ("require_unwatermarked", "allow_source_fallback"):
        raw_bool = form.get(bool_key)
        if isinstance(raw_bool, str) and raw_bool.strip():
            token = raw_bool.strip().lower()
            if token in ("1", "true", "yes", "on"):
                raw[bool_key] = True
            elif token in ("0", "false", "no", "off"):
                raw[bool_key] = False
            else:
                raw[bool_key] = raw_bool.strip()
    for key in ("duration", "seconds", "duration_seconds"):
        value = form.get(key)
        if isinstance(value, str) and value.strip():
            try:
                raw["duration"] = int(float(value))
                break
            except ValueError:
                continue
    vc = form.get("video_count")
    if isinstance(vc, str) and vc.strip():
        try:
            raw["video_count"] = int(vc.strip())
        except ValueError:
            raw["video_count"] = vc.strip()
    for key in ("size", "ratio", "aspect_ratio", "response_format", "reference_source") + RESOLUTION_KEYS:
        value = form.get(key)
        if isinstance(value, str) and value.strip():
            raw[key] = value.strip()
    n = form.get("n")       # 生图 edits 的张数
    if isinstance(n, str) and n.strip().isdigit():
        raw["n"] = int(n.strip())
    refs: list[str] = []
    for key in ("image[]", "image", "input_image", "first_frame", "last_frame"):
        for item in form.getlist(key):
            if hasattr(item, "read"):
                data = await item.read()
                if data:
                    refs.append(_data_url_from_upload(
                        getattr(item, "filename", "") or "", data))
            elif isinstance(item, str) and item.strip():
                refs.append(item.strip())
    ignored = [key for key in ("video[]", "audio[]") if form.getlist(key)]
    if ignored:
        print(f"[api] 画布 multipart 带了 {ignored}，本项目暂不支持参考视频/音频，已忽略", flush=True)
    if refs:
        raw["reference_images"] = refs
    return raw
