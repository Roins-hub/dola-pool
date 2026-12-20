"""Failure stages shared by browser workers and the account scheduler."""


class SubmissionUnconfirmedError(TimeoutError):
    """请求可能已发送且未确认结果，禁止浏览器或账号自动重试。"""


class CreditError(Exception):
    """Account has too little quota for this request: switch accounts, do not retry on it."""


class WorkQuotaError(Exception):
    """Dola 工作模式的免费额度用完了（每号 7 天 1 条，按首次使用起算）。

    和每日聊天额度无关：只锁这个号的工作模式，until 是 Dola 给的恢复时间（取不到时为 None）。
    """
    def __init__(self, message, until=None):
        self.until = until
        super().__init__(message)


class PreSubmissionUploadError(TimeoutError):
    """Reference upload failed before a video generation request was submitted.

    The scheduler may try another account; generic TimeoutError remains ambiguous
    and must not cause resubmission.
    """


class PreSubmissionParametersError(TimeoutError):
    """Requested video settings could not be confirmed before sending the prompt."""


class PreSubmissionParameterTimeout(PreSubmissionParametersError):
    """Browser parameter controls timed out before prompt submission."""


class RegionRestrictedError(Exception):
    """Dola redirected to /security/region-restricted: the proxy exit's region, not a logout.

    2026-10-29: the "日本动态" proxy sessions exited in Chile/Brazil/South Africa.
    Raised before anything is submitted.
    """


class UpstreamReplyError(RuntimeError):
    """Explicit assistant refusal or missing input; do not resubmit with another account.

    generation_started: the conversation had a creation card / video-gen flag when this
    was raised (None = unknown). Only a refusal with nothing started may be resubmitted.
    allow_account_retry=False: an explicit stop decision must also stop fallback retries.
    """
    def __init__(self, category, reply, *, generation_started=None, allow_account_retry=True):
        self.category = category
        self.reply = reply
        self.generation_started = generation_started
        self.allow_account_retry = allow_account_retry
        super().__init__(f"【{category}】{reply}")


class AIAccountUnavailableError(UpstreamReplyError):
    """AI 从未接单的最新回复判断账号暂不可用；有界换号，不推算或扣减额度。"""
    def __init__(self, category, reply):
        super().__init__(category, reply, generation_started=False)


class VideoSkillUnavailableError(UpstreamReplyError):
    """A finished plain-chat reply explicitly confirms video creation never started."""
    def __init__(self, reply):
        super().__init__("视频技能未生效", reply, generation_started=False)


class WorkVideoMismatchError(UpstreamReplyError):
    """工作模式已经产出视频，但实际时长或条数不符；保留成片，停止补做与换号。"""
    def __init__(self, reply, result):
        self.result = result
        super().__init__("成片参数不符", reply, generation_started=True, allow_account_retry=False)


class OfficialDeliveryError(UpstreamReplyError):
    """视频已生成，但官方直链未满足仅直链或无水印要求。

    保留原任务、视频标识与会话信息；调用方不得下载完整视频、换号或重新提交生成，
    且对已出片任务只记账一次。
    """
    def __init__(self, reply, *, delivery_status="link_unavailable", watermark_status="unknown",
                 watermark_reason="", source_origin="doubao_official_download",
                 account="", conversation_id="", doubao_download_vid="",
                 video_duration=None, video_size=None, video_width=None, video_height=None,
                 video_codec="", video_bitrate=None, video_bitrate_estimated=0,
                 video_link="", link_expires_at=None, video_model="",
                 no_watermark_setting=None, doubao_paid=False, validation_error="",
                 source_strategy="", allow_source_fallback=0,
                 source_fallback_used=0, source_fallback_reason=""):
        self.delivery_status = delivery_status
        self.watermark_status = watermark_status
        self.watermark_reason = watermark_reason
        self.source_origin = source_origin
        self.account = account
        self.conversation_id = conversation_id
        self.doubao_download_vid = doubao_download_vid
        self.video_duration = video_duration
        self.video_size = video_size
        self.video_width = video_width
        self.video_height = video_height
        self.video_codec = video_codec
        self.video_bitrate = video_bitrate
        self.video_bitrate_estimated = int(bool(video_bitrate_estimated))
        self.video_link = video_link
        self.link_expires_at = link_expires_at
        self.video_model = video_model
        self.no_watermark_setting = no_watermark_setting
        self.doubao_paid = bool(doubao_paid)
        self.validation_error = validation_error
        self.source_strategy = str(source_strategy or "")
        self.allow_source_fallback = int(bool(allow_source_fallback))
        self.source_fallback_used = int(bool(source_fallback_used))
        self.source_fallback_reason = str(source_fallback_reason or "")
        self.quota_claimed = False
        super().__init__("直链交付未满足", reply, generation_started=True, allow_account_retry=False)

    def internal_fields(self) -> dict:
        """写入任务库（SQLite）保留的元数据，用于人工取回；对外响应必须剔除敏感字段。"""
        fields = {
            "delivery_status": self.delivery_status,
            "watermark_status": self.watermark_status,
            "watermark_reason": self.watermark_reason,
            "source_origin": self.source_origin,
        }
        for key, value in (
            ("account", self.account),
            ("conversation_id", self.conversation_id),
            ("doubao_download_vid", self.doubao_download_vid),
            ("video_duration", self.video_duration),
            ("video_size", self.video_size),
            ("video_width", self.video_width),
            ("video_height", self.video_height),
            ("video_codec", self.video_codec),
            ("video_bitrate", self.video_bitrate),
            ("video_link", self.video_link),
            ("video_link_expires_at", self.link_expires_at),
            ("video_model", self.video_model),
            ("source_strategy", self.source_strategy),
            ("source_fallback_reason", self.source_fallback_reason),
        ):
            if value not in (None, ""):
                fields[key] = value
        if self.source_strategy:
            fields["allow_source_fallback"] = self.allow_source_fallback
            fields["source_fallback_used"] = self.source_fallback_used
        if self.video_bitrate is not None:
            fields["video_bitrate_estimated"] = self.video_bitrate_estimated
        if self.validation_error:
            fields["validation_status"] = "failed"
            fields["validation_error"] = self.validation_error
        if self.quota_claimed:
            fields["quota_claimed"] = 1
            fields["quota_claim_state"] = "completed"
        return fields

    def public_result(self) -> dict:
        """供内存/测试任务返回的结构化结果（含内部字段供 server 落库，API 层会再次脱敏）。"""
        return {
            "ok": False,
            "delivery_policy": "link_only",
            "delivery": "none",
            "local_path": "",
            "error": str(self),
            **self.internal_fields(),
            "has_official_vid": bool(self.doubao_download_vid),
            "quota_claimed": bool(self.quota_claimed),
        }


def portrait_refusal(error) -> bool:
    """dola 以「肖像保护」拒绝、且确认还没开始生成：可以换号重提（不会重复出片）。"""
    if not isinstance(error, UpstreamReplyError):
        return False
    if not error.allow_account_retry:
        return False
    from dola_pool.dialogue import failure_text
    if failure_text.label_for(getattr(error, "reply", "") or str(error)) != "肖像保护":
        return False
    if isinstance(error, UpstreamGenerationFailed):
        return True                       # 会话的最终卡片已判失败，原会话不会再出片
    return error.generation_started is False


class UpstreamGenerationFailed(UpstreamReplyError):
    """The conversation's final creation card reports a failed task without a video.

    Only this confirmed state may be retried on another account; the original
    conversation is final, so a new submission cannot duplicate a pending video.
    """
    def __init__(self, category, reply, *, code, conversation_id, retryable, not_charged):
        self.code, self.conversation_id = code, conversation_id
        self.failure_code = code              # 任务查询里的 failure_code；上游诊断另由 upstream_error 附带
        self.retryable, self.not_charged = retryable, not_charged
        charge = "上游声明未扣积分" if not_charged else "上游未说明扣费"
        super().__init__(category, f"{reply}（fail_code={code}，{charge}；会话 {conversation_id} 已确认结束）")


class UploadRouteError(PreSubmissionUploadError):
    """Transport failure to an upload host, safe to pause the shared route."""
    def __init__(self, host, code, stage="ApplyImageUpload", detail=""):
        self.host, self.code, self.stage, self.detail = host, code, stage, detail
        suffix = f"（{detail}）" if detail else ""
        super().__init__(f"参考图片上传连接失败（尚未提交生成）：{stage} {host} {code}{suffix}")
