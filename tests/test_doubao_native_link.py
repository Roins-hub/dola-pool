"""离线验收：A 方案原生直链来源。全程不访问网络，不写入或读取视频正文。"""
import base64
import hashlib
import json
import time

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient

import config
from dola_pool.generation import doubao_gen
from dola_pool.media import doubao_native_link as native
from dola_pool.media import video_link


def _cdn_url(*, expires=None, host="v9.douyinvod.com", suffix="?lr=unwatermarked"):
    expires = int(time.time() + 3600 if expires is None else expires)
    return f"https://{host}/{expires:08x}/video/sample.mp4{suffix}"


def _qaab(url, seed=b"fixed-test-seed-material-0123456789"):
    first = hashlib.sha512(seed[:32]).digest()
    second = hashlib.sha512(first + native._QAAB_SALT).digest()
    key, iv = second[:16], second[16:32]
    raw = url.encode("ascii")
    pad = 16 - len(raw) % 16
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    cipher = encryptor.update(raw + bytes([pad]) * pad) + encryptor.finalize()
    token = base64.b64encode(b"\xa8\x00\x01\x00" + cipher).decode("ascii")
    seed_token = base64.b64encode(seed).decode("ascii")
    return token, seed_token


def _entry(url_token, **changes):
    entry = {
        "main_url": url_token, "vid": "vid-1", "bitrate": 3_776_000,
        "size": 7_100_000, "duration": 15.0, "vwidth": 1920, "vheight": 1080,
        "vcodec": "h264", "has_watermark": False,
    }
    entry.update(changes)
    return entry


def _payload(*entries, vid="vid-1"):
    if not entries:
        entries = [_entry(base64.b64encode(_cdn_url().encode()).decode())]
    return {"video_info": {"data": {"vid": vid, "video_list": {f"v{i}": entry for i, entry in enumerate(entries)}}}}


def _inspect(payload, seed="", **kwargs):
    options = {
        "expected_vid": "vid-1", "account_setting": True, "require_unwatermarked": True,
        "duration": 12, "probe_fn": lambda _url: {"size": 7_100_000},
    }
    options.update(kwargs)
    return native.inspect_native_payload(payload, seed, **options)


def test_disabled_by_default_and_only_high_bitrate_slots(monkeypatch):
    assert config.DOUBAO_NATIVE_LINK_ENABLED is False
    assert native.enabled() is False
    assert native.applicable("high_bitrate_preferred") is False
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    assert native.applicable("high_bitrate_preferred") is True
    assert native.applicable("high_bitrate_only") is True
    assert native.applicable("official_download_preferred") is False
    assert native.applicable("official_download_only") is False
    monkeypatch.delenv("DOLA_DOUBAO_NATIVE_LINK_ENABLED", raising=False)
    assert native.enabled() is True  # 运行时读取配置对象，默认值由 config 导入时确定


def test_request_url_replaces_only_quality_and_watermark_params():
    original = "https://vod.doubao.com/aweme/v1/play/?video_id=abc&codec_type=0&logo_type=watermarked&codec_type=5&keep=1#frag"
    value = native.build_request_url(original)
    parts = native.urlsplit(value)
    pairs = native.parse_qsl(parts.query)
    assert pairs == [("video_id", "abc"), ("keep", "1"), ("codec_type", "8"), ("logo_type", "unwatermarked")]
    assert parts.fragment == ""
    assert "frag" not in value and parts.hostname == "vod.doubao.com"


@pytest.mark.parametrize("bad", [
    "http://vod.doubao.com/play?video_id=1",
    "https://user:pass@vod.doubao.com/play?video_id=1",
    "https://vod.doubao.com:444/play?video_id=1",
    "https://evil-doubao.com/play?video_id=1",
    "https://vod.doubao.com.evil.test/play?video_id=1",
    "https://127.0.0.1/play?video_id=1",
])
def test_request_url_rejects_unsafe_fallback_api(bad):
    with pytest.raises(ValueError):
        native.build_request_url(bad)


def test_request_url_hosts_configurable(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_API_HOSTS", ("vod.example.test",))
    assert native.build_request_url("https://play.vod.example.test/v?video_id=1").startswith("https://play.vod.example.test/v?")
    with pytest.raises(ValueError):
        native.build_request_url("https://vod.doubao.com/v?video_id=1")
    with pytest.raises(ValueError):
        native.build_request_url("https://evilvod.example.test/v?video_id=1")


def test_decode_plain_base64_and_qaab_only_in_memory():
    url = _cdn_url()
    token, seed = _qaab(url)
    assert native.decode_main_url(url, "") == url
    assert native.decode_main_url(base64.b64encode(url.encode()).decode(), "") == url
    assert native.decode_main_url(token, seed) == url
    assert native.decode_main_url(token, "") is None
    wrong_seed = base64.b64encode(b"x" * 32).decode()
    assert native.decode_main_url(token, wrong_seed) is None
    assert native.decode_main_url("not-a-url", seed) is None


def test_encrypted_candidate_returns_verified_quality_and_structured_watermark():
    url = _cdn_url()
    token, seed = _qaab(url)
    result = _inspect(_payload(_entry(token)), seed, now=time.time())
    assert result["ok"] is True and result["delivery_status"] == "delivered"
    assert result["video_url"] == url and result["source_origin"] == native.SOURCE_ORIGIN
    assert result["video_size"] == 7_100_000
    assert (result["video_width"], result["video_height"], result["video_duration"]) == (1920, 1080, 15.0)
    assert result["video_codec"] == "h264"
    assert result["video_bitrate"] == 3_776_000 and result["video_bitrate_estimated"] == 0
    assert result["watermark_status"] == "unwatermarked"
    assert "has_watermark=false" in result["watermark_reason"]
    assert result["doubao_download_vid"] == "vid-1"


@pytest.mark.parametrize("wm_update", [
    {"has_watermark": None, "watermark": None},
    {"has_watermark": None, "logo_type": "unwatermarked"},
])
def test_request_logo_param_or_url_never_proves_unwatermarked(wm_update):
    payload = _payload(_entry(base64.b64encode(_cdn_url().encode()).decode(), **wm_update))
    result = _inspect(payload)
    assert result["ok"] is False and result["delivery_status"] == "watermark_unverified"
    assert result["watermark_status"] == "unknown"


def test_structured_contradiction_and_account_switch_reject():
    conflicting = _payload(_entry(base64.b64encode(_cdn_url().encode()).decode(),
                                  has_watermark=True, watermark_free=True))
    result = _inspect(conflicting)
    assert result["delivery_status"] == "watermark_rejected" and result["watermark_status"] == "watermarked"
    clean_payload = _payload()
    off = _inspect(clean_payload, account_setting=False)
    assert off["delivery_status"] == "watermark_unverified" and off["watermark_status"] == "unknown"
    allowed = _inspect(clean_payload, account_setting=False, require_unwatermarked=False)
    assert allowed["ok"] is True and allowed["watermark_status"] == "unknown"
    assert "未开启无水印设置" in allowed["watermark_reason"]


def test_unknown_allowed_only_when_requirement_off_and_watermarked_always_rejected():
    raw = _payload(_entry(base64.b64encode(_cdn_url(suffix="").encode()).decode(), has_watermark=None))
    assert _inspect(raw)["ok"] is False
    relaxed = _inspect(raw, require_unwatermarked=False)
    assert relaxed["ok"] is True and relaxed["watermark_status"] == "unknown"
    wm_url = _payload(_entry(base64.b64encode(_cdn_url(suffix="?lr=video_gen_watermark").encode()).decode()))
    rejected = _inspect(wm_url, require_unwatermarked=False)
    assert rejected["ok"] is False and rejected["delivery_status"] == "watermark_rejected"


def test_candidate_ranking_falls_through_bad_high_to_valid_lower():
    good = _entry(base64.b64encode(_cdn_url().encode()).decode(), bitrate=2_000_000, size=5_000_000)
    bad_identity = _entry(base64.b64encode(_cdn_url().encode()).decode(), vid="other", bitrate=9_000_000)
    bad_url = _entry(base64.b64encode(b"https://evil.test/a.mp4").decode(), bitrate=8_000_000)
    result = _inspect(_payload(bad_identity, bad_url, good), probe_fn=lambda _: {"size": 5_000_000})
    assert result["ok"] is True and result["video_bitrate"] == 2_000_000 and result["video_size"] == 5_000_000


def test_bad_probe_or_declared_size_mismatch_never_reuses_high_metadata():
    token = base64.b64encode(_cdn_url().encode()).decode()
    high = _entry(token, bitrate=9_000_000, size=7_100_001)
    low = _entry(token, bitrate=2_000_000, size=7_100_000)
    result = _inspect(_payload(high, low))
    assert result["ok"] is True and result["video_bitrate"] == 2_000_000
    only = _inspect(_payload(_entry(token, size=7_100_001)))
    assert only["ok"] is False and "声明大小" in only["reason"]
    no_probe = _inspect(_payload(_entry(token)), probe_fn=lambda _: None)
    assert no_probe["ok"] is False and "Range" in no_probe["reason"]
    declared_missing = _entry(token, size=None)
    value = _inspect(_payload(declared_missing), probe_fn=lambda _: {"size": 6_999_999})
    assert value["ok"] is True and value["video_size"] == 6_999_999


def test_missing_response_sizing_uses_actual_probe_and_marks_estimate():
    raw = _payload(_entry(base64.b64encode(_cdn_url().encode()).decode(),
                          size=None, duration=None, bitrate=None, codec_type="h264",
                          vcodec=None, vwidth=None, vheight=None))
    result = _inspect(raw, duration=12.5)
    assert result["ok"] is True and result["video_size"] == 7_100_000
    assert result["video_duration"] == 12.5
    assert result["video_width"] is None and result["video_height"] is None and result["video_codec"] == ""
    assert result["video_bitrate"] == int(7_100_000 * 8 / 12.5) and result["video_bitrate_estimated"] == 1
    no_duration = _inspect(raw, duration=None)
    assert no_duration["video_bitrate"] is None and no_duration["video_bitrate_estimated"] == 0


def test_identity_required_and_conflicts_rejected_even_when_wrappers_match():
    token = base64.b64encode(_cdn_url().encode()).decode()
    missing_entry = _entry(token, vid=None)
    wrappers_only = _inspect(_payload(missing_entry))
    assert wrappers_only["ok"] is True  # entry 无 vid 时由同一条响应的 data.vid 绑定
    conflict = _inspect(_payload(missing_entry, vid="other"))
    assert conflict["ok"] is False
    conflicting_wrapper = _payload(_entry(token), vid="other")
    assert _inspect(conflicting_wrapper)["ok"] is False
    assert _inspect(_payload(_entry(token)), expected_vid="")["ok"] is False
    assert _inspect(_payload(_entry(token)), expected_vid="other")["ok"] is False
    assert _inspect({"video_list": []})["ok"] is False


@pytest.mark.parametrize("bad_url", [
    lambda: _cdn_url().replace("https://", "http://", 1),
    lambda: _cdn_url(host="v9.douyinvod.com.evil.test"),
    lambda: _cdn_url(host="evil-douyinvod.com"),
    lambda: _cdn_url().replace("https://", "https://user@", 1),
    lambda: _cdn_url().replace("https://", "https://v9.douyinvod.com:444/", 1),
    lambda: "https://v9.douyinvod.com/video/no-expiry.mp4",
    lambda: _cdn_url(expires=time.time() + 60),
    lambda: _cdn_url(expires=time.time() + video_link.MAX_LINK_EXPIRY_SECONDS + 1000),
])
def test_decoded_url_requires_official_https_443_and_safe_expiry(bad_url):
    url = bad_url()
    result = _inspect(_payload(_entry(base64.b64encode(url.encode()).decode())))
    assert result["ok"] is False and result["delivery_status"] == "link_unavailable"


class _Response:
    def __init__(self, status=206, headers=None, chunks=()):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks
        self.read_chunks = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def iter_content(self, chunk_size=1):
        for chunk in self._chunks:
            self.read_chunks += 1
            yield chunk


class _Session:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.closed = False
        self.trust_env = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    def close(self):
        self.closed = True


def test_probe_reads_at_most_two_bytes_via_range_without_proxy_or_redirect(monkeypatch):
    import requests

    response = _Response(206, {"Content-Type": "video/mp4; charset=binary",
                               "Content-Range": "bytes 0-1/7100000"}, [b"\x00\x01", b"should-not-read"])
    session = _Session(response)
    monkeypatch.setattr(requests, "Session", lambda: session)
    assert native.probe_direct_native("https://v9.douyinvod.com/x.mp4")["size"] == 7_100_000
    assert session.closed is True and session.trust_env is False and response.closed is True
    assert response.read_chunks == 1
    _url, options = session.calls[0]
    assert options["headers"]["Range"] == "bytes=0-1" and options["stream"] is True and options["allow_redirects"] is False
    assert "proxies" not in options


def test_probe_never_keeps_bytes_beyond_two_even_if_transport_oversends(monkeypatch):
    import requests

    response = _Response(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-1/12"},
                         [b"\x00\x01EXTRA"])
    monkeypatch.setattr(requests, "Session", lambda: _Session(response))
    assert native.probe_direct_native("https://v9.douyinvod.com/x.mp4")["size"] == 12
    assert response.read_chunks == 1


@pytest.mark.parametrize("response", [
    _Response(200, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-1/100"}, [b"\x00\x01"]),
    _Response(302, {"Location": "https://v9.douyinvod.com/other"}),
    _Response(206, {"Content-Type": "text/html", "Content-Range": "bytes 0-1/100"}, [b"<h"]),
    _Response(206, {"Content-Type": "video/mp4"}, [b"\x00\x01"]),
    _Response(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-1/0"}, [b"\x00\x01"]),
    _Response(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-1/100"}, [b"\x00"]),
])
def test_probe_rejects_non_partial_non_video_redirect_and_short_body(monkeypatch, response):
    import requests
    monkeypatch.setattr(requests, "Session", lambda: _Session(response))
    assert native.probe_direct_native("https://v9.douyinvod.com/x.mp4") is None


def test_fetch_api_payload_is_json_only_bounded_and_no_redirect(monkeypatch):
    payload = _payload()
    body = json.dumps(payload).encode()
    response = _Response(200, {"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(body))},
                         [body[:10], body[10:]])
    session = _Session(response)
    got = native.fetch_api_payload("https://vod.doubao.com/play?video_id=abc", http_session=session)
    assert got == payload and response.closed is True
    _url, options = session.calls[0]
    assert "codec_type=8" in _url and "logo_type=unwatermarked" in _url and "video_id=abc" in _url
    assert options["stream"] is True and options["allow_redirects"] is False
    assert session.closed is False


@pytest.mark.parametrize("status,ctype,body", [
    (302, "application/json", b"{}"),
    (500, "application/json", b"{}"),
    (200, "text/html", b"{}"),
    (200, "application/json", b"[]"),
    (200, "application/json", b"not-json"),
    (200, "application/json", b"x" * (native.MAX_API_RESPONSE_BYTES + 1)),
])
def test_fetch_api_payload_rejects_bad_responses(status, ctype, body):
    response = _Response(status, {"Content-Type": ctype}, [body])
    with pytest.raises(ValueError):
        native.fetch_api_payload("https://vod.doubao.com/play?video_id=abc", http_session=_Session(response))


def test_resolve_requires_fallback_and_seed_and_never_exposes_fetch_secret():
    assert native.resolve_native_source("{}", expected_vid="vid-1")["ok"] is False
    assert native.resolve_native_source("not-json", expected_vid="vid-1")["ok"] is False
    model = json.dumps({"fallback_api": "https://vod.doubao.com/play?video_id=abc", "key_seed": "c2VlZA=="})

    def leaky(_url, **_kwargs):
        raise OSError("https://cdn.example/signed-secret-token")

    result = native.resolve_native_source(model, expected_vid="vid-1", fetcher=leaky)
    assert result["ok"] is False and "secret" not in json.dumps(result, ensure_ascii=False)
    bad_value = native.resolve_native_source(
        model, expected_vid="vid-1",
        fetcher=lambda *_a, **_k: (_ for _ in ()).throw(ValueError("https://cdn.example/signed-secret-token")),
    )
    assert bad_value["ok"] is False and "secret" not in json.dumps(bad_value, ensure_ascii=False)


def _checked_native(**changes):
    value = {
        "ok": True, "delivery_status": "delivered", "reason": "", "source_origin": native.SOURCE_ORIGIN,
        "video_url": "https://v9.douyinvod.com/00000000/video/x.mp4", "link_expires_at": time.time() + 3600,
        "video_size": 7_100_000, "video_width": 1080, "video_height": 1920, "video_duration": 12.0,
        "video_codec": "h264", "video_bitrate": 3_776_000, "video_bitrate_estimated": 0,
        "watermark_status": "unwatermarked", "watermark_reason": "has_watermark=false",
        "doubao_download_vid": "vid-1",
    }
    value.update(changes)
    return value


def test_strict_delivery_uses_native_only_when_enabled_and_skips_official(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    calls = []

    def resolve(video_model, **kwargs):
        calls.append((video_model, kwargs))
        return _checked_native()

    monkeypatch.setattr(native, "resolve_native_source", resolve)
    monkeypatch.setattr(doubao_gen, "_official_resource", lambda *_a: pytest.fail("native 成功时不应再调官方下载接口"))
    session = _Session(_Response())
    out = doubao_gen._deliver_link_only(None, session, {}, "conv", "vid-1", 12, '{"fallback_api":"x"}', "",
                                        account="a", require_unwatermarked=True, no_watermark_setting=True,
                                        source_strategy="high_bitrate_preferred")
    assert out["video_url"].endswith("/x.mp4") and out["local_path"] == ""
    assert out["delivery_policy"] == "link_only" and out["source_origin"] == native.SOURCE_ORIGIN
    assert out["source_strategy"] == "high_bitrate_preferred" and out["source_fallback_used"] == 0
    assert out["unwatermarked"] is True and out["video_width"] == 1080
    assert calls[0][1]["account_setting"] is True
    assert calls[0][1]["http_session"] is session and calls[0][1]["expected_vid"] == "vid-1"


@pytest.mark.parametrize("strategy", ["official_download_only", "official_download_preferred"])
def test_enabled_native_never_runs_for_official_download_strategies(monkeypatch, strategy):
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(native, "resolve_native_source", lambda *_a, **_k: pytest.fail("不应调用原生源"))
    seen = {}

    def official(*_a, **_kwargs):
        return {"url": "https://v9.douyinvod.com/x.mp4", "info": {}, "duration": 12}

    def select(**kwargs):
        seen.update(kwargs)
        return {
        "ok": True, "video_url": kwargs["official_download"]["url"], "source_origin": "doubao_official_download",
        "watermark_status": "unwatermarked", "watermark_reason": "ok", "link_expires_at": time.time() + 3600,
        "video_duration": 12.0, "source_strategy": strategy, "source_fallback_used": 0,
        }

    monkeypatch.setattr(doubao_gen, "_official_resource", official)
    monkeypatch.setattr(video_link, "select_official_candidate", select)
    session = _Session(_Response())
    out = doubao_gen._deliver_link_only(None, session, {}, "conv", "vid-1", 12, "{}", "",
                                        require_unwatermarked=True, no_watermark_setting=True,
                                        source_strategy=strategy, allow_source_fallback=False)
    assert out["source_origin"] == "doubao_official_download"
    assert seen["source_strategy"] == strategy and seen["allow_source_fallback"] is False


def test_enabled_default_preserves_official_path_if_native_not_applicable(monkeypatch):
    payload = _payload()
    monkeypatch.setattr(native, "resolve_native_source", lambda *_a, **_k: pytest.fail("默认关闭不应调用"))
    monkeypatch.setattr(doubao_gen, "_official_resource", lambda *_a: {
        "url": "https://v9.douyinvod.com/x.mp4", "info": {}, "duration": 12})
    monkeypatch.setattr(video_link, "select_official_candidate", lambda **_k: {
        "ok": True, "video_url": "https://v9.douyinvod.com/x.mp4", "source_origin": "doubao_official_download",
        "watermark_status": "unwatermarked", "watermark_reason": "ok", "link_expires_at": time.time() + 3600,
        "video_duration": 12.0, "source_strategy": "official_download_only", "source_fallback_used": 0,
    })
    assert native.enabled() is False
    out = doubao_gen._deliver_link_only(None, _Session(_Response()), {}, "conv", "vid-1", 12,
                                        payload and "{}", "", require_unwatermarked=True, no_watermark_setting=True,
                                        source_strategy="official_download_only", allow_source_fallback=False)
    assert out["source_origin"] == "doubao_official_download"


def test_refresh_native_uses_same_source_without_official_call(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    calls = {}

    class RefreshSession(_Session):
        def __init__(self):
            super().__init__(_Response())

    session = RefreshSession()
    monkeypatch.setattr(doubao_gen, "_site", lambda: None)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _path: None)
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a: (session, {}, {}))
    monkeypatch.setattr(doubao_gen, "_official_resource", lambda *_a: pytest.fail("原生续签不应调用官方资源"))

    def resolve(model, **kwargs):
        calls.update(kwargs, model=model)
        return _checked_native()

    monkeypatch.setattr(native, "resolve_native_source", resolve)
    out = doubao_gen.refresh_download_source(
        "unused-state", "", "vid-1", strict=True, require_unwatermarked=True, account_setting=True,
        source_strategy="high_bitrate_only", video_model='{"fallback_api":"x"}', expected_source_kind="high_bitrate")
    assert out["ok"] is True and out["source_origin"] == native.SOURCE_ORIGIN
    assert out["source_strategy"] == "high_bitrate_only" and out["allow_source_fallback"] == 0
    assert calls["http_session"] is session and session.closed is True


def test_native_refresh_consistency_requires_same_source_vid_and_exact_size():
    fresh = {"source_origin": native.SOURCE_ORIGIN, "doubao_download_vid": "vid-1", "video_size": 7_100_000,
             "video_duration": 12.0, "video_width": 1080, "video_height": 1920, "video_codec": "h264",
             "video_bitrate": 3_776_000, "video_bitrate_estimated": 0, "source_strategy": "high_bitrate_only"}
    renewed = _checked_native()
    assert video_link._refresh_consistent_with_row(fresh, renewed, vid="vid-1") is True
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_size=7_100_001), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_size=None), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(doubao_download_vid="other"), vid="vid-1") is False
    official = {**renewed, "source_origin": "doubao_official_download", "doubao_download_vid": "vid-1"}
    assert video_link._refresh_consistent_with_row(fresh, official, vid="vid-1") is False
    for key, value in (("video_duration", None), ("video_width", None), ("video_codec", ""), ("video_bitrate", None)):
        assert video_link._refresh_consistent_with_row(fresh, _checked_native(**{key: value}), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_duration=12.01), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_width=1921), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_codec="hevc"), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_bitrate=3_776_001), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, _checked_native(video_bitrate_estimated=1), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(fresh, {"source_origin": native.SOURCE_ORIGIN}, vid="vid-1") is False
    updates = video_link._refresh_updates(fresh, _checked_native(video_codec="", video_width=None, video_duration=None))
    assert updates["video_width"] is None and updates["video_duration"] is None and updates["video_codec"] == ""
    assert updates["source_origin"] == native.SOURCE_ORIGIN


def test_unknown_exception_defaults_off_and_api_host_is_narrowly_allowed():
    assert config.DOUBAO_NATIVE_ALLOW_UNKNOWN is False
    assert "vas-lf-x.snssdk.com" in config.DOUBAO_NATIVE_LINK_API_HOSTS
    request = native.build_request_url("https://vas-lf-x.snssdk.com/aweme/v1/play/?video_id=abc")
    assert native.urlsplit(request).hostname == "vas-lf-x.snssdk.com"
    for bad in (
        "https://vas-lf-x.snssdk.com.evil.test/aweme/v1/play/?video_id=abc",
        "https://evil-vas-lf-x.snssdk.com/aweme/v1/play/?video_id=abc",
        "https://other.snssdk.com/aweme/v1/play/?video_id=abc",
        "https://vas-lf-x.snssdk.com:444/aweme/v1/play/?video_id=abc",
        "http://vas-lf-x.snssdk.com/aweme/v1/play/?video_id=abc",
    ):
        with pytest.raises(ValueError, match="主机|HTTPS|端口|地址|host|https"):
            native.build_request_url(bad)
    assert "vas-lf-x.snssdk.com" not in video_link.OFFICIAL_HOSTS


@pytest.mark.parametrize("suffix,reason_fragment", [
    ("", "未返回可验证的无水印状态字段"),
    ("?lr=unwatermarked", "仅在 URL 查询参数含辅助无水印提示"),
])
def test_missing_evidence_unknown_needs_explicit_opt_in_and_stays_unknown(suffix, reason_fragment):
    token = base64.b64encode(_cdn_url(suffix=suffix).encode()).decode()
    payload = _payload(_entry(token, has_watermark=None))
    denied = _inspect(payload)
    assert denied["ok"] is False and denied["delivery_status"] == "watermark_unverified"
    opted_in = _inspect(payload, allow_unknown=True)
    assert opted_in["ok"] is True and opted_in["delivery_status"] == "delivered"
    assert opted_in["watermark_status"] == "unknown"
    assert opted_in["watermark_reason"] == denied["watermark_reason"]
    assert reason_fragment in opted_in["watermark_reason"]
    assert opted_in["source_origin"] == native.SOURCE_ORIGIN
    assert opted_in["video_size"] == 7_100_000 and opted_in["video_url"] == _cdn_url(suffix=suffix)
    # Missing account-setting metadata is not evidence that the setting is off.
    assert _inspect(payload, account_setting=None, allow_unknown=True)["ok"] is True


def test_unknown_exception_never_relaxes_negative_ambiguous_or_explicit_watermark():
    url = _cdn_url(suffix="")
    base_token = base64.b64encode(url.encode()).decode()
    account_off = _payload(_entry(base_token, has_watermark=None))
    off = _inspect(account_off, account_setting=False, allow_unknown=True)
    assert off["ok"] is False and off["delivery_status"] == "watermark_unverified"
    assert "未开启无水印设置" in off["watermark_reason"]

    ambiguous = _payload(_entry(base_token, has_watermark="maybe"))
    unknown = _inspect(ambiguous, allow_unknown=True)
    assert unknown["ok"] is False and unknown["watermark_status"] == "unknown"
    assert "未识别或冲突值" in unknown["watermark_reason"]

    contradictory = _payload(_entry(base_token, has_watermark=True, watermark_free=True))
    conflict = _inspect(contradictory, allow_unknown=True)
    assert conflict["ok"] is False and conflict["delivery_status"] == "watermark_rejected"
    assert conflict["watermark_status"] == "watermarked"

    explicit_payload = _payload(_entry(base_token, has_watermark=True))
    explicit = _inspect(explicit_payload, allow_unknown=True)
    assert explicit["ok"] is False and explicit["delivery_status"] == "watermark_rejected"

    weak_wm_url = _cdn_url(suffix="?lr=video_gen_watermark")
    payload = _payload(_entry(base64.b64encode(weak_wm_url.encode()).decode(), has_watermark=None))
    url_wm = _inspect(payload, allow_unknown=True)
    assert url_wm["ok"] is False and url_wm["delivery_status"] == "watermark_rejected"


def test_unknown_exception_opt_in_is_forwarded_by_delivery_and_refresh(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", True)
    unknown = _checked_native(watermark_status="unknown", watermark_reason="官方接口未返回可验证的无水印状态字段")
    calls = []

    def resolve(video_model, **kwargs):
        calls.append(kwargs)
        return dict(unknown)

    monkeypatch.setattr(native, "resolve_native_source", resolve)
    monkeypatch.setattr(doubao_gen, "_official_resource", lambda *_a: pytest.fail("原生未知候选已放行时不应继续取源"))
    out = doubao_gen._deliver_link_only(
        None, _Session(_Response()), {}, "conv", "vid-1", 12, '{"fallback_api":"x"}', "",
        account="a", require_unwatermarked=True, no_watermark_setting=True,
        source_strategy="high_bitrate_only",
    )
    assert calls[0]["allow_unknown"] is True and calls[0]["require_unwatermarked"] is True
    assert out["watermark_status"] == "unknown" and out["unwatermarked"] is False
    assert out["source_origin"] == native.SOURCE_ORIGIN and out["local_path"] == ""

    monkeypatch.setattr(doubao_gen, "_site", lambda: None)
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _path: None)
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a: (_Session(_Response()), {}, {}))
    refreshed = doubao_gen.refresh_download_source(
        "unused-state", "", "vid-1", strict=True, require_unwatermarked=True, account_setting=True,
        source_strategy="high_bitrate_only", video_model='{"fallback_api":"x"}', expected_source_kind="high_bitrate",
    )
    assert calls[-1]["allow_unknown"] is True and calls[-1]["require_unwatermarked"] is True
    assert refreshed["ok"] is True and refreshed["watermark_status"] == "unknown"


def test_admin_unknown_exception_default_persistence_restart_and_effective_gating(tmp_path, monkeypatch):
    import server
    from dola_pool.tasks.store import TaskStore
    from test_doubao import _pool

    store = TaskStore(str(tmp_path / "tasks.db"))
    _browser_pool, bp = _pool(tmp_path, monkeypatch, dola=("d1",), doubao=("db1",))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "_admin_auth", lambda _k: None)
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "link")
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "link_only")
    monkeypatch.setattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred")
    monkeypatch.setattr(config, "DOUBAO_ALLOW_SOURCE_FALLBACK", True)
    monkeypatch.setattr(config, "DOUBAO_REQUIRE_UNWATERMARKED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False)
    server._apply_delivery_settings({})
    client = TestClient(server.app)

    initial = client.get("/api/admin/settings/delivery").json()
    assert initial["doubao_native_link_enabled"] is True
    assert initial["doubao_native_allow_unknown"] is False
    assert initial["effective_doubao_native_allow_unknown"] is False
    assert initial["doubao_require_unwatermarked"] is True and initial["effective_doubao_require_unwatermarked"] is True

    saved = client.patch("/api/admin/settings/delivery", json={"doubao_native_allow_unknown": True})
    assert saved.status_code == 200
    assert config.DOUBAO_NATIVE_ALLOW_UNKNOWN is True
    assert saved.json()["doubao_native_allow_unknown"] is True
    assert saved.json()["effective_doubao_native_allow_unknown"] is True
    assert saved.json()["effective_doubao_require_unwatermarked"] is True

    # Only the two high-bitrate link-only slots make the raw opt-in effective.
    official = client.patch("/api/admin/settings/delivery", json={"doubao_source_strategy": "official_download_only"}).json()
    assert official["doubao_native_allow_unknown"] is True
    assert official["effective_doubao_native_allow_unknown"] is False
    # Restart from persisted JSON restores the raw opt-in; preference gating still applies.
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False)
    restored = server._apply_delivery_settings(store.get_setting(server.DELIVERY_SETTINGS_KEY))
    assert config.DOUBAO_NATIVE_ALLOW_UNKNOWN is True
    assert restored["doubao_source_strategy"] == "official_download_only"
    assert restored["effective_doubao_native_allow_unknown"] is False
    back = client.patch("/api/admin/settings/delivery", json={"doubao_source_strategy": "high_bitrate_preferred"}).json()
    assert back["effective_doubao_native_allow_unknown"] is True
    # Turning Doubao to server download disables both link-only exceptions, without deleting the raw value.
    monkeypatch.setattr(config, "VIDEO_DELIVERY", "download")
    downloaded = client.patch("/api/admin/settings/delivery", json={"doubao_video_delivery": "download"}).json()
    assert downloaded["doubao_native_allow_unknown"] is True
    assert downloaded["effective_doubao_native_allow_unknown"] is False
    assert downloaded["effective_doubao_require_unwatermarked"] is False
    # Native experimental source being disabled also hides the exception even if raw persisted true.
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", False)
    assert video_link.delivery_settings_view()["doubao_native_link_enabled"] is False
    assert video_link.delivery_settings_view()["effective_doubao_native_allow_unknown"] is False


def test_native_refresh_consistency_accepts_codec_absent_on_both_sides():
    """真实原生响应只有请求回显 codec_type，没有可信 codec；双方缺失仍可核验同一成片。"""
    old = {"source_origin": native.SOURCE_ORIGIN, "doubao_download_vid": "vid-1", "video_size": 7_100_000,
           "video_duration": 12.0, "video_width": 1080, "video_height": 1920, "video_codec": "",
           "video_bitrate": 3_776_000, "video_bitrate_estimated": 0, "source_strategy": "high_bitrate_only"}
    fresh = _checked_native(video_codec="")
    assert video_link._refresh_consistent_with_row(old, fresh, vid="vid-1") is True
    assert video_link._refresh_consistent_with_row(old, _checked_native(video_codec="h264"), vid="vid-1") is False
    assert video_link._refresh_consistent_with_row({**old, "video_codec": "h264"}, fresh, vid="vid-1") is False
    assert video_link._refresh_consistent_with_row(old, _checked_native(video_codec="", video_size=7_100_001), vid="vid-1") is False


def _native_unknown_row(**changes):
    row = {
        "id": "native-unknown-task", "account": "acc-native", "doubao_download_vid": "vid-1",
        "delivery_policy": "link_only", "require_unwatermarked": True,
        "status": "completed", "delivery_status": "delivered", "watermark_status": "unknown",
        "source_origin": native.SOURCE_ORIGIN, "source_strategy": "high_bitrate_only",
        "source_fallback_used": 0, "allow_source_fallback": 0,
        "video_link": "https://v9.douyinvod.com/old-signed-link.mp4", "video_link_expires_at": time.time() + 3600,
        "video_size": 7_100_000, "video_width": 1080, "video_height": 1920, "video_duration": 12.0,
        "video_codec": "", "video_bitrate": 3_776_000, "video_bitrate_estimated": 0,
    }
    row.update(changes)
    return row


def test_unknown_exception_gate_is_only_for_enabled_native_high_bitrate_links(monkeypatch):
    row = _native_unknown_row()
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", True)
    assert video_link._strict_watermark_allowed(row, True) is True
    assert video_link._strict_watermark_allowed(row, False) is True
    assert video_link._strict_watermark_allowed(_native_unknown_row(watermark_status="unwatermarked"), True) is True
    # 明确水印/失败状态、任何旧来源或其他策略都不能借管理员开关放行。
    assert video_link._strict_watermark_allowed(_native_unknown_row(watermark_status="watermarked"), False) is False
    assert video_link._strict_watermark_allowed(_native_unknown_row(watermark_status="unrecognized"), True) is False
    for changes in (
        {"source_origin": "doubao_high_bitrate"},
        {"source_origin": "doubao_official_download"},
        {"source_strategy": "official_download_only"},
        {"source_strategy": "official_download_preferred"},
        {"source_strategy": ""},
    ):
        assert video_link._strict_watermark_allowed(_native_unknown_row(**changes), True) is False
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", False)
    assert video_link._strict_watermark_allowed(row, True) is False
    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False)
    assert video_link._strict_watermark_allowed(row, True) is False


def test_unknown_native_link_retrieval_reuses_delivered_link_only_when_opted_in(monkeypatch):
    import asyncio

    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", True)
    row = _native_unknown_row()
    called = []

    def refresh(*args, **kwargs):
        called.append((args, kwargs))
        return _checked_native(video_codec="", source_strategy="high_bitrate_only")

    assert asyncio.run(video_link.current_link(row, None, refresh_official=refresh)) == row["video_link"]
    assert called == []
    assert video_link._old_link_usable(row, row["video_link"], row["video_link_expires_at"],
                                       strict=True, require_unwatermarked=True) is True
    assert video_link._source_acceptable({**refresh(), "source_strategy": "high_bitrate_only"},
                                         strict=True, require_unwatermarked=True) is True
    # 一旦管理员撤销例外，已存的未知链不再直接复用，尝试续签但失败时不回退该旧链。
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False)

    class StaticStore:
        def get(self, _task_id):
            return dict(row)

    assert asyncio.run(video_link.current_link(row, StaticStore(), refresh_official=lambda *_a: None)) is None


def test_native_unknown_link_refresh_preserves_provenance_and_is_atomic(monkeypatch):
    import asyncio

    monkeypatch.setattr(config, "DOUBAO_NATIVE_LINK_ENABLED", True)
    monkeypatch.setattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", True)
    row = _native_unknown_row(video_link_expires_at=time.time() + 10)
    store = {"id": row["id"], "row": dict(row), "updates": []}

    class Store:
        def get(self, task_id):
            assert task_id == store["id"]
            return dict(store["row"])

        def update(self, task_id, **updates):
            assert task_id == store["id"]
            store["updates"].append(dict(updates))
            store["row"].update(updates)

    renewed = _checked_native(video_url="https://v9.douyinvod.com/renewed.mp4", video_codec="",
                              source_strategy="high_bitrate_only", watermark_status="unknown",
                              watermark_reason="官方接口未返回可验证的无水印状态字段")
    result = asyncio.run(video_link.current_link(row, Store(), refresh_official=lambda *_a: renewed))
    assert result == renewed["video_url"]
    assert len(store["updates"]) == 1
    assert store["row"]["source_origin"] == native.SOURCE_ORIGIN
    assert store["row"]["watermark_status"] == "unknown" and store["row"].get("unwatermarked") is not True
    assert store["row"]["video_size"] == renewed["video_size"]
