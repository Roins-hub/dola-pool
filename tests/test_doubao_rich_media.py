"""Issue #31: finished Doubao videos can arrive in a rich-media result block."""
import json
import types

import pytest

from dola_pool.generation import doubao_gen


COMPLETE_TEXT = "视频已生成完成（5 秒、16:9、720p，seedance2.0_mini）。"
PLAIN_BOT_EXT = {
    "agent_name": "豆包",
    "agent_intention": "seed_main",
    "is_finish": "1",
}


def _rich_block(vid="v-rich", status=3, *, media_type=6, include_status=True):
    video = {"vid": vid}
    if include_status:
        video["status"] = status
    return {
        "is_finish": True,
        "content": {
            "rich_media_layout_block": {
                "media": [{
                    "type": media_type,
                    "creation": {"type": 2, "video": video},
                }],
            },
        },
    }


def _chain(blocks, *, text=COMPLETE_TEXT, ext=None):
    message = {
        "message_id": "rich-message",
        "index_in_conv": 3,
        "user_type": 2,
        "content_block": [
            {"is_finish": True, "content": {"text_block": {"text": text}}},
            *blocks,
        ],
        "ext": dict(PLAIN_BOT_EXT if ext is None else ext),
    }
    return {"downlink_body": {"pull_singe_chain_downlink_body": {"messages": [message]}}}


@pytest.mark.parametrize("status", [3, "3"])
@pytest.mark.parametrize("media_type", [6, 7, None])
def test_completed_rich_media_video_is_extracted_as_a_creation(status, media_type):
    rows = doubao_gen._messages(_chain([
        _rich_block(status=status, media_type=media_type),
    ]))

    assert len(rows) == 1
    assert rows[0]["vids"] == ["v-rich"]
    assert rows[0]["generating"] is True
    assert not doubao_gen.plain_chat_reply(rows[0])


@pytest.mark.parametrize("status", [None, 0, 1, 2, 4, "", "failed"])
def test_pending_failed_or_unstatused_rich_media_video_is_not_deliverable(status):
    block = _rich_block(status=status, include_status=status is not None)

    rows = doubao_gen._messages(_chain([block], text="视频生成中"))

    assert rows[0]["vids"] == []
    assert rows[0]["generating"] is True
    assert not doubao_gen.plain_chat_reply(rows[0])


def test_rich_media_images_are_not_treated_as_video_creations():
    block = {
        "is_finish": True,
        "content": {
            "rich_media_layout_block": {
                "media": [{
                    "type": 6,
                    "creation": {"type": 1, "image": {"image_ori_raw": {"url": "https://example.invalid/a.png"}}},
                }],
            },
        },
    }

    rows = doubao_gen._messages(_chain([block], text="图片已生成完成"))

    assert rows[0]["vids"] == []
    assert rows[0]["generating"] is False


def test_legacy_and_rich_media_creations_share_the_same_vid_set():
    legacy = {
        "is_finish": True,
        "content": {"creation_block": {"creations": [{"video": {"vid": "v-old"}}]}},
    }

    rows = doubao_gen._messages(_chain([
        legacy,
        _rich_block(vid="v-old"),
        _rich_block(vid="v-new"),
    ]))

    assert rows[0]["vids"] == ["v-old", "v-new"]


def _direct_delivery(calls):
    async def direct(model, account, conversation_id):
        calls.append({"model": json.loads(model), "account": account, "conversation_id": conversation_id})
        return {
            "delivery": "link",
            "video_url": "https://cdn.invalid/high.mp4",
            "local_path": "",
            "video_model": model,
            "video_duration": 5.05,
            "video_size": 12345,
            "account": account,
            "conversation_id": conversation_id,
        }
    return direct


def _rich_dp(status=3, text=COMPLETE_TEXT):
    from test_doubao import _FakeDP

    dp = _FakeDP([(0, text, [], PLAIN_BOT_EXT)])
    original = dp.fetch_single_chain

    def fetch(*args, **kwargs):
        chain = original(*args, **kwargs)
        messages = chain["downlink_body"]["pull_singe_chain_downlink_body"]["messages"]
        messages[-1]["content_block"].append(_rich_block(status=status))
        chain["video_model"] = json.dumps({
            "vid": "v-rich", "status": 10, "video_duration": 5.05,
        })
        return chain
    dp.fetch_single_chain = fetch
    return dp


def test_generation_delivers_the_completed_rich_media_video(monkeypatch, tmp_path):
    from dola_pool.media import video_link
    from test_doubao import _gen
    import config

    calls = []
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    monkeypatch.setattr(video_link, "from_model", _direct_delivery(calls))
    dp = _rich_dp()

    result = _gen(monkeypatch, tmp_path, dp)

    assert result["delivery"] == "link"
    assert result["video_url"] == "https://cdn.invalid/high.mp4"
    assert result["conversation_id"] == "conv1"
    assert calls == [{
        "model": {"vid": "v-rich", "status": 10, "video_duration": 5.05},
        "account": "d1", "conversation_id": "conv1",
    }]
    assert dp.downloaded == []


def _recovery_site(monkeypatch, dp):
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _path: {})
    monkeypatch.setattr(
        doubao_gen, "_session",
        lambda *_a, **_k: (types.SimpleNamespace(close=lambda: None), {}, {}),
    )


def test_timeout_recovery_uses_the_same_completed_rich_media_video(monkeypatch, tmp_path):
    import config

    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    dp = _rich_dp()
    recovered = "https://cdn.invalid/recovered.mp4"
    dp.find_video_urls = lambda _chain: [recovered]
    monkeypatch.setattr(doubao_gen, "_media_duration", lambda _path: 5.05)
    _recovery_site(monkeypatch, dp)

    result = doubao_gen.fetch_conversation_video(
        tmp_path / "state.json", "conv1", output_dir=tmp_path,
        expected_vid="v-rich", duration=5, ratio="16:9",
    )

    assert result["status"] == "succeeded"
    assert result["conversation_id"] == "conv1"
    assert dp.downloaded == [recovered]
    assert doubao_gen.Path(result["local_path"]).read_bytes() == b"mp4"


def test_timeout_recovery_keeps_waiting_for_a_pending_rich_media_video(monkeypatch, tmp_path):
    dp = _rich_dp(status=2, text="视频生成中")
    _recovery_site(monkeypatch, dp)

    result = doubao_gen.fetch_conversation_video(
        tmp_path / "state.json", "conv1", output_dir=tmp_path,
        expected_vid="v-rich", duration=5, ratio="16:9",
    )

    assert result["status"] == "pending"
    assert result["final"] is False
