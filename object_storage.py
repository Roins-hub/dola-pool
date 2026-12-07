"""云存储桶（S3 兼容）：把出片转存到使用者自己的存储桶，交付桶里的长期地址。

Cloudflare R2、火山引擎 TOS、阿里云 OSS、腾讯云 COS、AWS S3、MinIO 都兼容 S3 协议，
这里只实现用到的三个请求（PUT / GET / DELETE 对象），签名为 AWS Signature V4，不引入 boto3。
整个文件一次 PUT（不分块）：OSS 的 V4 签名不接受 chunked 上传，视频也只有几到几十 MB。

设置存在任务库 settings 表（面板「设置 → 云存储」填写）；默认关闭，不填不影响原有交付。
"""
import datetime
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.parse
from pathlib import Path

import requests

SETTINGS_KEY = "object_storage"

# 面板里的服务商模板：只用来预填 Endpoint / 区域 / 寻址方式，保存的是填好的值
PROVIDERS = {
    "r2": {"label": "Cloudflare R2", "endpoint": "https://<账户 ID>.r2.cloudflarestorage.com",
           "region": "auto", "path_style": True},
    "tos": {"label": "火山引擎 TOS", "endpoint": "https://tos-s3-cn-beijing.volces.com",
            "region": "cn-beijing", "path_style": False},
    "oss": {"label": "阿里云 OSS", "endpoint": "https://oss-cn-hangzhou.aliyuncs.com",
            "region": "cn-hangzhou", "path_style": False},
    "cos": {"label": "腾讯云 COS", "endpoint": "https://cos.ap-guangzhou.myqcloud.com",
            "region": "ap-guangzhou", "path_style": False},
    "s3": {"label": "AWS S3", "endpoint": "https://s3.us-east-1.amazonaws.com",
           "region": "us-east-1", "path_style": False},
    "custom": {"label": "其他 S3 兼容（MinIO 等）", "endpoint": "", "region": "us-east-1", "path_style": True},
}

DEFAULTS = {
    "enabled": False,          # 开启 = 新出片自动转存
    "enabled_at": 0.0,         # 开启时间：自动转存只管这之后完成的任务，老视频在视频管理里手动转存
    "provider": "r2",
    "endpoint": "",
    "region": "",
    "bucket": "",
    "access_key_id": "",
    "secret_access_key": "",
    "public_base": "",         # 公开访问地址（自定义域名 / r2.dev / 桶域名），交付地址 = 它 + / + 对象路径
    "prefix": "dola-pool/",
    "path_style": True,
    "delete_remote": True,     # 面板删除或过期清理时，同时删桶里的文件
    "delete_local": False,     # 下载交付模式：转存成功后删掉服务器上的文件（旧 /videos/ 地址自动跳到桶）
}
SECRET_FIELDS = ("secret_access_key",)
BOOL_FIELDS = ("enabled", "path_style", "delete_remote", "delete_local")

# S3 错误码 → 给人看的原因
_ERROR_HINTS = {
    "SignatureDoesNotMatch": "签名不对：检查 Secret Access Key 和区域",
    "InvalidAccessKeyId": "Access Key ID 不存在",
    "AccessDenied": "没有权限：这个密钥不能写这个桶",
    "NoSuchBucket": "桶不存在：检查桶名，以及 Endpoint 是不是桶所在的区域",
    "AuthorizationHeaderMalformed": "区域填写不对",
    "PermanentRedirect": "Endpoint 不是桶所在的区域",
    "InvalidBucketName": "桶名不合法",
    "RequestTimeTooSkewed": "服务器时间和存储服务相差太多",
}


class StorageError(Exception):
    pass


def load_settings(store) -> dict:
    raw = store.get_setting(SETTINGS_KEY) if store else None
    saved = {}
    if raw:
        try:
            saved = json.loads(raw)
        except ValueError:
            saved = {}
    return {**DEFAULTS, **{k: v for k, v in (saved if isinstance(saved, dict) else {}).items() if k in DEFAULTS}}


def _clean_prefix(value: str) -> str:
    value = str(value or "").strip().strip("/")
    if value and not re.fullmatch(r"[A-Za-z0-9._\-/]+", value):
        raise StorageError("路径前缀只能用字母、数字和 . _ - /")
    return value + "/" if value else ""


def save_settings(store, patch: dict) -> dict:
    """合并保存。密钥：None / 不传 = 保持；空字符串 = 清除。开启时必须配置完整。"""
    current = load_settings(store)
    for key, value in patch.items():
        if key not in DEFAULTS or key == "enabled_at" or value is None:
            continue
        if key in BOOL_FIELDS:
            current[key] = bool(value)
        elif key == "prefix":
            current[key] = _clean_prefix(value)
        elif key == "provider":
            if value not in PROVIDERS:
                raise StorageError("不认识的服务商")
            current[key] = value
        else:
            current[key] = str(value).strip()
    for key in ("endpoint", "public_base"):
        if current[key]:
            current[key] = current[key].rstrip("/")
            if not re.match(r"https?://[^/\s<>]+", current[key]) or "<" in current[key]:
                raise StorageError(("Endpoint" if key == "endpoint" else "公开访问地址")
                                   + " 要填完整的 http(s):// 地址")
    if current["enabled"]:
        problem = missing_config(current)
        if problem:
            raise StorageError(f"{problem}，不能开启")
        if not load_settings(store)["enabled"]:
            current["enabled_at"] = time.time()
    store.set_setting(SETTINGS_KEY, json.dumps(current, ensure_ascii=False))
    return current


def missing_config(settings: dict) -> str:
    for key, label in (("endpoint", "Endpoint"), ("bucket", "桶名"), ("access_key_id", "Access Key ID"),
                       ("secret_access_key", "Secret Access Key"), ("public_base", "公开访问地址")):
        if not settings.get(key):
            return f"没有填写{label}"
    return ""


def ready(settings: dict) -> bool:
    return not missing_config(settings)


def _mask(value: str) -> str:
    return ("••••" + value[-4:]) if len(value) > 4 else ("••••" if value else "")


def public_settings(settings: dict) -> dict:
    out = {k: v for k, v in settings.items() if k not in SECRET_FIELDS}
    for key in SECRET_FIELDS:
        out[f"{key}_set"] = bool(settings.get(key))
        out[f"{key}_hint"] = _mask(settings.get(key) or "")
    out["providers"] = PROVIDERS
    out["ready"] = ready(settings)
    return out


# ---------------------------------------------------------------- S3 请求


def object_key(settings: dict, name: str, created_at: float | None = None) -> str:
    day = datetime.datetime.fromtimestamp(created_at or time.time(), datetime.timezone.utc)
    return f"{settings.get('prefix') or ''}{day:%Y/%m}/{Path(name).name}"


def public_url(settings: dict, key: str) -> str:
    return settings["public_base"].rstrip("/") + "/" + urllib.parse.quote(key, safe="/-_.~")


def _target(settings: dict, key: str) -> tuple[str, str, str]:
    """(完整地址, Host, 规范路径)。路径式：endpoint/bucket/key；虚拟主机式：bucket.endpoint/key。"""
    endpoint = urllib.parse.urlsplit(settings["endpoint"].rstrip("/"))
    quoted = urllib.parse.quote(key, safe="/-_.~")
    if settings.get("path_style"):
        host, path = endpoint.netloc, f"/{settings['bucket']}/{quoted}"
    else:
        host, path = f"{settings['bucket']}.{endpoint.netloc}", f"/{quoted}"
    return f"{endpoint.scheme}://{host}{path}", host, path


def sign(settings: dict, method: str, host: str, path: str, payload_hash: str,
         headers: dict | None = None, now: datetime.datetime | None = None) -> dict:
    """AWS Signature V4（无查询参数）。返回要带上的请求头（含 Authorization，不含 Host）。"""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    region = settings.get("region") or "us-east-1"
    signed = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    signed.update({k.lower(): str(v).strip() for k, v in (headers or {}).items()})
    names = sorted(signed)
    canonical = "\n".join([method, path, "", "".join(f"{n}:{signed[n]}\n" for n in names),
                           ";".join(names), payload_hash])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + settings["secret_access_key"]).encode()
    for part in (day, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out = {k: v for k, v in signed.items() if k != "host"}
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={settings['access_key_id']}/{scope}, "
                            f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return out


def _explain(resp: requests.Response, action: str) -> StorageError:
    code = re.search(r"<Code>([^<]+)</Code>", resp.text or "")
    code = code.group(1) if code else ""
    hint = _ERROR_HINTS.get(code, "")
    detail = f"{code}：{hint}" if hint else (code or (resp.text or "").strip()[:160])
    return StorageError(f"{action}失败（HTTP {resp.status_code}{'，' + detail if detail else ''}）")


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = True      # 服务器需要代理才能连存储服务时，按 HTTPS_PROXY 环境变量走
    return session


def put_file(settings: dict, key: str, path: str, content_type: str = "video/mp4") -> int:
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    url, host, canon = _target(settings, key)
    headers = sign(settings, "PUT", host, canon, digest.hexdigest(), {"content-type": content_type})
    headers["Content-Length"] = str(size)
    with open(path, "rb") as fh, _session() as session:
        try:
            resp = session.put(url, data=fh, headers=headers, timeout=(15, 900))
        except requests.RequestException as exc:
            raise StorageError(f"连接存储服务失败：{str(exc)[:200]}") from exc
    if resp.status_code not in (200, 201):
        raise _explain(resp, "上传")
    return size


def put_bytes(settings: dict, key: str, data: bytes, content_type: str = "text/plain") -> None:
    url, host, canon = _target(settings, key)
    headers = sign(settings, "PUT", host, canon, hashlib.sha256(data).hexdigest(), {"content-type": content_type})
    with _session() as session:
        try:
            resp = session.put(url, data=data, headers=headers, timeout=(15, 60))
        except requests.RequestException as exc:
            raise StorageError(f"连接存储服务失败：{str(exc)[:200]}") from exc
    if resp.status_code not in (200, 201):
        raise _explain(resp, "上传")


def delete_object(settings: dict, key: str) -> None:
    url, host, canon = _target(settings, key)
    headers = sign(settings, "DELETE", host, canon, hashlib.sha256(b"").hexdigest())
    with _session() as session:
        try:
            resp = session.delete(url, headers=headers, timeout=(15, 60))
        except requests.RequestException as exc:
            raise StorageError(f"连接存储服务失败：{str(exc)[:200]}") from exc
    if resp.status_code not in (200, 204, 404):
        raise _explain(resp, "删除")


def check(settings: dict) -> dict:
    """面板「测试」：上传一个小文件 → 用公开地址读回来 → 删除。返回每一步的结果。"""
    problem = missing_config(settings)
    if problem:
        raise StorageError(problem)
    token = secrets.token_hex(6)
    key = f"{settings.get('prefix') or ''}.dola-pool-check-{token}.txt"
    body = f"dola-pool storage check {token}".encode()
    put_bytes(settings, key, body)
    steps = {"upload": True, "public_read": False, "delete": False, "public_url": public_url(settings, key)}
    try:
        try:
            resp = requests.get(steps["public_url"], timeout=(10, 20))
            steps["public_read"] = resp.status_code == 200 and resp.content == body
            if not steps["public_read"]:
                steps["public_error"] = f"公开地址返回 HTTP {resp.status_code}"
        except requests.RequestException as exc:
            steps["public_error"] = f"公开地址打不开：{str(exc)[:160]}"
    finally:
        try:
            delete_object(settings, key)
            steps["delete"] = True
        except StorageError as exc:
            steps["delete_error"] = str(exc)
    return steps
