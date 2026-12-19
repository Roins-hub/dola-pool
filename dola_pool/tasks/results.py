"""将单个或多个视频结果转换为任务存储字段。"""
import asyncio
import json
from pathlib import Path

import config
from dola_pool.media import metadata, video_link


def _task_videos(row: dict) -> list[dict]:
    try:
        videos = json.loads(row.get("work_video_results") or "[]")
    except (TypeError, ValueError):
        return []
    return [item for item in videos if isinstance(item, dict) and item.get("video_url")] if isinstance(videos, list) else []


async def _completion_fields(task_id: str, result: dict, duration, ratio) -> dict:
    """Completed-task fields: a downloaded file under /videos/, or a /v/ link to the upstream CDN."""
    if result.get("videos"):
        videos = [await _completion_fields(task_id, item, duration, ratio) for item in result['videos']]
        return {**videos[0], "work_video_results": json.dumps(videos, ensure_ascii=False)}
    if result.get("delivery") == "link":
        official_only = (
            result.get("delivery_policy") == "link_only"
            or result.get("source_origin") in ("doubao_official_download", "doubao_work_official")
        )
        if official_only:
            meta = {
                "video_size": result.get("video_size"),
                "video_width": result.get("video_width"),
                "video_height": result.get("video_height"),
                "video_duration": result.get("video_duration"),
                "video_bitrate": result.get("video_bitrate"),
            }
            if meta["video_bitrate"] is None and meta["video_size"] and meta["video_duration"]:
                meta["video_bitrate"] = int(meta["video_size"] * 8 / meta["video_duration"])
                bitrate_estimated = 1
            else:
                bitrate_estimated = int(bool(result.get("video_bitrate_estimated"))) if meta["video_bitrate"] is not None else 0
            extra = {"video_bitrate_estimated": bitrate_estimated} if meta["video_bitrate"] is not None else {}
        else:
            meta = video_link.meta_from_model(result.get("video_model") or "", result.get("video_size"),
                                              duration, ratio)
            # 优先采用上游明确给出的分辨率、时长、编码与码率；只有通过 size*8/duration 推算时才标记估算值。
            for key in ("video_size", "video_width", "video_height", "video_duration", "video_bitrate"):
                if result.get(key) is not None:
                    meta[key] = result[key]
            extra = {}
            if result.get("video_bitrate") is not None:
                extra["video_bitrate_estimated"] = int(bool(result.get("video_bitrate_estimated")))
            elif meta.get("video_bitrate") is not None:
                extra["video_bitrate_estimated"] = 1
        for key in ("delivery_status", "source_origin", "watermark_status", "watermark_reason",
                    "video_codec", "source_strategy", "source_fallback_reason"):
            if result.get(key):
                extra[key] = result[key]
        if result.get("source_strategy"):
            if "allow_source_fallback" in result and result.get("allow_source_fallback") is not None:
                extra["allow_source_fallback"] = int(bool(result["allow_source_fallback"]))
            if "source_fallback_used" in result and result.get("source_fallback_used") is not None:
                extra["source_fallback_used"] = int(bool(result["source_fallback_used"]))
        return {"video_url": f"{config.PUBLIC_BASE}/v/{task_id}.mp4", "video_link": result["video_url"],
                "video_link_expires_at": result.get("link_expires_at"),
                "video_model": result.get("video_model") or "",
                "doubao_download_vid": result.get("doubao_download_vid"),
                **{k: v for k, v in meta.items() if v is not None},
                **extra}
    meta = await asyncio.to_thread(metadata.video_metadata, result["local_path"], duration, ratio)
    return {"video_url": f"{config.PUBLIC_BASE}/videos/{Path(result['local_path']).name}",
            "delivery_status": result.get("delivery_status") or "downloaded", **meta}
