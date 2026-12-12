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
        meta = video_link.meta_from_model(result.get("video_model") or "", result.get("video_size"),
                                          duration, ratio)
        return {"video_url": f"{config.PUBLIC_BASE}/v/{task_id}.mp4", "video_link": result["video_url"],
                "video_link_expires_at": result.get("link_expires_at"),
                "video_model": result.get("video_model") or "",
                **{k: v for k, v in meta.items() if v is not None}}
    meta = await asyncio.to_thread(metadata.video_metadata, result["local_path"], duration, ratio)
    return {"video_url": f"{config.PUBLIC_BASE}/videos/{Path(result['local_path']).name}", **meta}
