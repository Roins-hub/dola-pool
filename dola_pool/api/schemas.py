"""客户视频和图片接口的数据模型。"""
from typing import Any, Literal

from pydantic import BaseModel, Field


class VideoGenRequest(BaseModel):
    model: str = "seedance-2.0-fast"
    prompt: str = Field(..., min_length=1)
    size: str | None = None
    ratio: str | None = None
    execution_mode: Literal["auto", "chat", "work"] = "auto"
    video_count: Literal[1, 2] = 1
    duration: int | None = Field(None, ge=4, le=30)
    # 时长别名：new-api 的 sora/vinted 任务插件会把画布传来的 duration 统一改写成
    # `seconds` 再转发到本服务，所以这里必须一起认；否则 30 秒请求会被当成「没带时长」
    # 而落到默认 10 秒（画布「选 30 秒却生成 10 秒」就是这个原因）。
    seconds: int | None = Field(None, ge=4, le=30)
    duration_seconds: int | None = Field(None, ge=4, le=30)
    # 想要的分辨率：720p（或不传）交 Dola 原片；1080p / 2k / 4k 在后台开启自动超分时出片后自动超分
    resolution: str | None = None
    # 参考图：兼容各画布工具的常见字段形态（字符串/数组/{"url": ...}）
    reference_images: list[str] = Field(default_factory=list)
    # 不传（或 null）= 按 DOLA_DEFAULT_REFERENCE_SOURCE：带参考图默认附加 AI 素材说明，纯文字不附加
    reference_source: Literal["unspecified", "ai_generated"] | None = None
    # 可选交付策略：download（本地下载）/ link（直链优先，失败回退下载）/ link_only（严格仅直链，仅支持豆包官方直链）
    delivery_policy: Literal["download", "link", "link_only"] | None = Field(
        default=None,
        description="可选交付策略：download（本地下载）/ link（直链优先，失败回退下载）/ link_only（严格仅直链，仅支持豆包官方直链，不落盘、不中继、不转存）。",
    )
    # 仅直链模式下是否强制要求官方返回可验证的无水印凭证（默认继承后台/环境变量设置）
    require_unwatermarked: bool | None = Field(
        default=None,
        description="仅直链模式下是否强制要求官方返回可验证的无水印凭证；不传时继承服务设置（豆包默认开启）。",
    )
    source_strategy: Literal[
        "high_bitrate_preferred", "official_download_preferred", "high_bitrate_only", "official_download_only"
    ] | None = Field(
        default=None,
        description="豆包仅直链模式的视频来源策略：high_bitrate_preferred / official_download_preferred / high_bitrate_only / official_download_only。",
    )
    allow_source_fallback: bool | None = Field(
        default=None,
        description="豆包仅直链优先策略下，首选来源不可用时是否允许回退到同一成片的其他合格官方直链（与仅使用某来源互斥）。",
    )
    image_url: Any = None
    image: Any = None
    input_image: Any = None
    input_images: Any = None


class TaskResponse(BaseModel):
    id: str
    status: str
    model: str | None = None
    prompt: str | None = None
    video_url: str | None = None
    videos: list[dict] | None = None
    error: str | None = None
    failure_code: str | None = None
    upstream_error: dict | None = None
    # 实际执行方式 chat / work；还没派到号、要看账号类型才能定的豆包 auto 任务显示 auto
    execution_mode: str | None = None
    # 排队/进度说明：客户端可以拿它显示「排队中，预计 N 分钟」。
    # 字段是附加的（老客户端忽略即可，不影响原有 status/video_url 语义）。
    progress: dict | None = None
    # 管理员对这条视频做过超分（upscale.py）后的高清地址；没有超分时为 null。
    video_url_hd: str | None = None
    # 服务端认出的请求分辨率（720p / 1080p / 2k / 4k；没写或认不出为 null），以及自动超分的说明
    resolution: str | None = None
    upscale_note: str | None = None
    delivery_policy: str | None = None
    delivery: str | None = None
    delivery_status: str | None = None
    watermark_status: str | None = None
    watermark_reason: str | None = None
    source_origin: str | None = None
    source_strategy: str | None = None
    allow_source_fallback: bool | None = None
    source_fallback_used: bool | None = None
    source_fallback_reason: str | None = None
    video_bitrate_estimated: bool | None = None


class ImageGenRequest(BaseModel):
    model: str = "doubao-seedream-5.0-flash"
    prompt: str = Field(..., min_length=1)
    n: int | None = Field(None, ge=1, le=4)
    size: str | None = None
    ratio: str | None = None
    response_format: str = "url"           # url / b64_json
    # 参考图（图生图 / 改图）：URL、data URL 都行；edits 的 multipart 文件也会转成这里
    reference_images: list[str] = Field(default_factory=list)
    image: Any = None
    image_url: Any = None
    images: Any = None
