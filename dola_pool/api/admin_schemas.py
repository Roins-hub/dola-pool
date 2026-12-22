"""管理面板请求模型。"""
from typing import Literal

import config
from pydantic import BaseModel, Field

from dola_pool.api.validation import SUPPORTED_DURATIONS
from dola_pool.dialogue import work_reply
from dola_pool.identity.login.models import LoginRequest
from dola_pool.network.proxy_kdl import KdlPreset


class TestGenRequest(BaseModel):
    """账号级「测试生成」：用指定账号跑一条真实出片，看该号能否成功。"""
    prompt: str = Field(..., min_length=1)
    model: str = "seedance-2.0-fast"
    duration: int = Field(10, ge=4, le=30)
    ratio: str | None = None
    execution_mode: Literal["auto", "chat", "work"] = "auto"
    video_count: Literal[1, 2] = 1
    # 参考图 URL 或 data: URL，与客户任务的 reference_images 同样校验、下载；测试结束即删除
    reference_images: list[str] = Field(default_factory=list)
    delivery_policy: Literal["download", "link", "link_only"] | None = None
    require_unwatermarked: bool | None = None
    source_strategy: Literal[
        "high_bitrate_preferred", "official_download_preferred", "high_bitrate_only", "official_download_only"
    ] | None = None
    allow_source_fallback: bool | None = None
    # 号处于风控/限流暂停/没绑代理等状态时，先返回提醒；确认后带 force=true 再发
    force: bool = False
    # cloak 仅用于管理员显式发起的一次性隔离诊断（Dola 登录号、chat、无参考图）；
    # 不是自动重试开关，也不会在失败后回退/重提。默认路径保持 Patchright。
    browser_runtime: Literal["default", "cloak"] = "default"


class UpdateRequest(BaseModel):
    version: str


class UpscaleSettingsPatch(BaseModel):
    provider: str | None = None
    target: str | None = None
    fal_key: str | None = None
    fal_preset: str | None = None
    open_endpoint: str | None = None
    open_token: str | None = None
    delivery: str | None = None
    auto: str | None = None
    custom_name: str | None = None
    custom_submit_url: str | None = None
    custom_headers: str | None = None
    custom_body: str | None = None
    custom_target_map: str | None = None
    custom_id_path: str | None = None
    custom_poll_url: str | None = None
    custom_status_path: str | None = None
    custom_success: str | None = None
    custom_failed: str | None = None
    custom_result_path: str | None = None
    custom_error_path: str | None = None
    custom_code_path: str | None = None
    custom_code_ok: str | None = None


class UpscaleRequest(BaseModel):
    provider: str | None = None   # 不传 = 用设置里的默认服务商
    force: bool = False           # 已超分过时重做（会再次计费）


class StoragePatch(BaseModel):
    enabled: bool | None = None
    provider: str | None = None
    endpoint: str | None = Field(None, max_length=300)
    region: str | None = Field(None, max_length=60)
    bucket: str | None = Field(None, max_length=120)
    access_key_id: str | None = Field(None, max_length=200)
    secret_access_key: str | None = Field(None, max_length=300)
    public_base: str | None = Field(None, max_length=300)
    prefix: str | None = Field(None, max_length=120)
    path_style: bool | None = None
    delete_remote: bool | None = None
    delete_local: bool | None = None


class Work15Patch(BaseModel):
    enabled: bool
    concurrency: int | None = Field(None, ge=1, le=work_reply.MAX_CONCURRENCY)


class ReferenceThumbPatch(BaseModel):
    """参考图缩略图留存张数：0 = 不存缩略图，最多 30 张且不超过上传上限。"""
    thumb_count: int = Field(..., strict=True, ge=0, le=config.REFERENCE_THUMB_MAX)


class DeliverySettingsPatch(BaseModel):
    """视频交付策略设置：全局策略、豆包专属覆盖、来源策略、无水印校验与来源回退开关。"""
    video_delivery: Literal["download", "link", "link_only"] | None = None
    doubao_video_delivery: Literal["", "download", "link", "link_only"] | None = None
    doubao_require_unwatermarked: bool | None = None
    doubao_source_strategy: Literal[
        "high_bitrate_preferred", "official_download_preferred", "high_bitrate_only", "official_download_only"
    ] | None = None
    doubao_allow_source_fallback: bool | None = None
    doubao_native_allow_unknown: bool | None = None


class ResponderPatch(BaseModel):
    enabled: bool | None = None
    base_url: str | None = None
    api_key: str | None = None        # None / 不传 = 保持；空字符串 = 清除
    model: str | None = None
    priority: Literal["rules", "ai"] | None = None
    plain_switch: bool | None = None


class AdminLogin(BaseModel):
    username: str
    password: str


class AdminUserCreate(BaseModel):
    username: str
    password: str
    role: str = "admin"


class AdminUserUpdate(BaseModel):
    username: str | None = None
    password: str | None = None
    enabled: bool | None = None


class ProxyCreate(BaseModel):
    kdl: KdlPreset | None = None
    name: str
    protocol: str = "http"
    # 动态IP（mode="extract"）不填网关地址也行：出口由节点池里的节点决定
    host: str = ""
    port: int = Field(0, ge=0, le=65535)
    username: str = ""
    password: str = ""
    remark: str = ""
    # static = 一条记录一个固定出口；dynamic = 隧道/旋转网关，按 username 里的
    # sticky session 决定出口 IP，每个号自动分配一个独立 session。
    mode: str = "static"
    session_template: str = ""
    sticky_ttl: int = Field(0, ge=0)
    rotate_on_risk: bool = True
    rotate_min_interval: int = Field(0, ge=0)
    # mode="extract" 时用：调这个链接拿一批可直接使用的 host:port:user:pass
    extract_url: str = ""
    extract_interval: int = Field(0, ge=0)
    # mode="extract" 时也可以直接把节点粘进来（一行一个 host:port:user:pass），
    # 与提取链接二选一即可，都填就先建代理再把粘进来的节点入池。
    nodes_text: str = ""


class ProxyUpdate(BaseModel):
    kdl: KdlPreset | None = None
    name: str | None = None
    protocol: str | None = None
    host: str | None = None
    port: int | None = Field(None, ge=0, le=65535)
    username: str | None = None
    password: str | None = None
    remark: str | None = None
    enabled: bool | None = None
    mode: str | None = None
    session_template: str | None = None
    sticky_ttl: int | None = Field(None, ge=0)
    rotate_on_risk: bool | None = None
    rotate_min_interval: int | None = Field(None, ge=0)
    extract_url: str | None = None
    extract_interval: int | None = Field(None, ge=0)


class ProxyNodesIn(BaseModel):
    # 手工粘贴的节点：一行一个 host:port:user:pass（兼容 user:pass@host:port 等）
    text: str = ""
    # 有效期（秒）：None = 带 sessiontime-N 的按它算，其余默认不过期；0 = 全部不过期
    ttl: int | None = None


class AccountProxyBind(BaseModel):
    proxy_id: str | None = None


class StressRequest(BaseModel):
    max_concurrency: int = Field(8, ge=1, le=12)
    hold_seconds: float = Field(5.0, ge=3.0, le=15.0)


class AccountPatch(BaseModel):
    scheduling: bool | None = None
    note: str | None = None
    email: str | None = None


class RecoverBody(BaseModel):
    """人工恢复：kind=risk（风控组）| abnormal（异常组）；批量恢复时带 names。"""

    kind: str = "risk"
    names: list[str] = []


class PreferBody(BaseModel):
    preferred: bool = True


class WeightBody(BaseModel):
    weight: int = Field(1, ge=1, le=100)


class BindProxiesBody(BaseModel):
    proxies: list[str]
    force: bool = False
    mode: str = "sticky"


class BatchAccountsBody(BaseModel):
    """批量操作（勾选账号后一键处理）。"""
    names: list[str] = Field(default_factory=list)


class CookieExportBody(BaseModel):
    names: list[str] = Field(min_length=1, max_length=500)


class BatchProxyBody(BaseModel):
    names: list[str] = Field(default_factory=list)
    proxy_id: str | None = None


class ImportTextBody(BaseModel):
    text: str = ""
    skip_verify: bool = False
    # Cookie 头格式不带域名：dola（默认）/ doubao。JSON 格式自带域名，自动识别。
    site: str = "dola"
    proxy_ids: list[str] = Field(default_factory=list, max_length=500)


class AccountAdd(LoginRequest):
    """可用的登录方式由平台注册表校验。"""


class LoginAnswer(BaseModel):
    challenge_id: str = Field(..., min_length=1, max_length=64)
    code: str = Field("", max_length=16)
    age_confirmed: bool = Field(False, strict=True)


AppleLoginAnswer = LoginAnswer


class KeyCreate(BaseModel):
    name: str = ""
    daily_limit: int = Field(0, ge=0, le=1_000_000)
    concurrency_limit: int = Field(0, ge=0, le=1_000)
    allowed_durations: list[int] = Field(default_factory=lambda: list(SUPPORTED_DURATIONS))
    expires_at: float | None = Field(None, ge=0)


class KeyPatch(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    daily_limit: int | None = Field(None, ge=0, le=1_000_000)
    concurrency_limit: int | None = Field(None, ge=0, le=1_000)
    allowed_durations: list[int] | None = None
    expires_at: float | None = Field(None, ge=0)


class RenameAccount(BaseModel):
    new_name: str


class BatchIds(BaseModel):
    ids: list[str] = []


class BatchUsers(BaseModel):
    usernames: list[str] = []


class ConcurrencySettings(BaseModel):
    max_concurrency: int = Field(..., ge=0, le=1000, strict=True)


class RuntimeSettingsPatch(BaseModel):
    values: dict[str, bool | int | float | None]
