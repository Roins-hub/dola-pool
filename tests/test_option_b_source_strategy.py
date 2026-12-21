"""Option-B regression tests: 10-year official expiry compatibility, four Doubao
source strategies, mutex/fallback rules, no-decrypt boundary, same-source refresh,
settings persistence, API/worker forwarding, and desktop/mobile settings UI harness.
"""
import asyncio
import base64
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import config
from dola_pool.media import video_link
from dola_pool.tasks.store import TaskStore


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _official_url(expires_in: int = 7200, query: str = "", host: str = "v26-vdl.doubao.com",
                  path: str = "/obj/video.mp4") -> str:
    exp = int(time.time()) + expires_in
    suffix = f"?{query}" if query else ""
    return f"https://{host}/{exp:08x}{path}{suffix}"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class _MemStore:
    def __init__(self, row: dict):
        self.row = dict(row)

    def get(self, _task_id):
        return dict(self.row)

    def update(self, _task_id, **fields):
        self.row.update(fields)


def test_ten_year_official_expiry_allowed_without_relaxing_watermark(monkeypatch):
    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 751175, "type": "video/mp4"})
    ten_year = 315_360_004
    url = _official_url(expires_in=ten_year, query="lr=unwatermarked")

    # Without structured watermark proof, 10y expiry passes URL check yet STILL fails watermark_unverified!
    strict = video_link.inspect_official_source(
        url, info={"vid": "v1", "size": 751175, "duration": 5.06},
        account_setting=True, require_unwatermarked=True, expected_vid="v1",
    )
    assert strict["ok"] is False
    assert strict["delivery_status"] == "watermark_unverified"
    assert strict["watermark_status"] == "unknown"

    # With require_unwatermarked=False, 10y expiry succeeds while honestly staying unknown.
    opt = video_link.inspect_official_source(
        url, info={"vid": "v1", "size": 751175, "duration": 5.06},
        account_setting=True, require_unwatermarked=False, expected_vid="v1",
    )
    assert opt["ok"] is True
    assert opt["watermark_status"] == "unknown"

    # Expired, near-expiry, missing, and absurdly huge expiry (> 11y) remain rejected.
    for bad_url in (
        _official_url(expires_in=-10),
        _official_url(expires_in=video_link.REFRESH_MARGIN - 1),
        "https://v26-vdl.doubao.com/noexpiry/video.mp4",
        _official_url(expires_in=12 * 366 * 86400),
    ):
        bad = video_link.inspect_official_source(bad_url, info={"watermark_status": "none"}, require_unwatermarked=True)
        assert bad["ok"] is False and bad["delivery_status"] == "link_unavailable"


def test_four_source_strategies_fallback_and_qaab_exclusion(monkeypatch):
    hb_url = _official_url(host="v3-vdl.doubao.com", path="/obj/hb.mp4")
    off_url = _official_url(host="v26-vdl.doubao.com", path="/obj/off.mp4")
    qaab_url_tok = "qAAB_encrypted_payload_must_never_be_decrypted"

    sizes = {hb_url: 2_557_641, off_url: 751_175}
    monkeypatch.setattr(video_link, "probe_direct", lambda u, allow_redirects=False: {"size": sizes[u]} if u in sizes else None)

    vm_both = json.dumps({
        "video_id": "v100",
        "video_duration": 5.06,
        "video_list": {
            "video_enc": {"main_url": qaab_url_tok, "encryption_method": "aes", "bitrate": 9_000_000, "size": 9_000_000, "codec_type": "h264"},
            "video_hb": {"main_url": _b64(hb_url), "encryption_method": "", "bitrate": 4_043_701, "size": 2_557_641, "vwidth": 1280, "vheight": 720, "codec_type": "h264"},
        },
    })
    off_ok = {"url": off_url, "duration": 5.06, "info": {"vid": "v100", "size": 751_175, "duration": 5.06, "watermark_status": "none"}}
    off_unv = {"url": off_url, "duration": 5.06, "info": {"vid": "v100", "size": 751_175, "duration": 5.06}}
    vm_hb_unv = json.dumps({
        "video_id": "v100",
        "video_duration": 5.06,
        "video_list": {
            "video_hb": {"main_url": _b64(hb_url), "encryption_method": "", "bitrate": 4_043_701, "size": 2_557_641, "vwidth": 1280, "vheight": 720, "codec_type": "h264"},
        },
    })
    vm_hb_ok = json.dumps({
        "video_id": "v100",
        "video_duration": 5.06,
        "watermark_status": "none",
        "video_list": {
            "video_hb": {"main_url": _b64(hb_url), "encryption_method": "", "bitrate": 4_043_701, "size": 2_557_641, "vwidth": 1280, "vheight": 720, "codec_type": "h264"},
        },
    })

    # 1) high_bitrate_preferred + both verified -> picks high_bitrate, no fallback, ignores qAAB!
    r1 = video_link.select_official_candidate(
        official_download=off_ok, video_model=json.dumps({**json.loads(vm_both), "watermark_status": "none"}),
        source_strategy="high_bitrate_preferred", allow_source_fallback=True,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r1["ok"] is True and r1["video_url"] == hb_url
    assert r1["source_origin"] == "doubao_high_bitrate" and r1["source_fallback_used"] == 0

    # 2) high_bitrate_preferred + fallback ON + hb lacks watermark proof -> falls back to verified official_download.
    r2 = video_link.select_official_candidate(
        official_download=off_ok,
        high_bitrate_candidates=video_link.extract_authorized_high_bitrate_candidates(vm_hb_unv, expected_vid="v100"),
        source_strategy="high_bitrate_preferred", allow_source_fallback=True,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r2["ok"] is True and r2["video_url"] == off_url
    assert r2["source_origin"] == "doubao_official_download"
    assert r2["source_fallback_used"] == 1 and "无法确认无水印" in r2["source_fallback_reason"]

    # 3) high_bitrate_preferred + fallback OFF -> MUST NOT fall back to official_download!
    r3 = video_link.select_official_candidate(
        official_download=off_ok,
        high_bitrate_candidates=video_link.extract_authorized_high_bitrate_candidates(vm_hb_unv, expected_vid="v100"),
        source_strategy="high_bitrate_preferred", allow_source_fallback=False,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r3["ok"] is False and r3["delivery_status"] == "watermark_unverified"

    # 4) official_download_preferred + fallback ON -> picks official first, falls back to hb when official unverified.
    r4 = video_link.select_official_candidate(
        official_download=off_ok,
        high_bitrate_candidates=video_link.extract_authorized_high_bitrate_candidates(vm_hb_ok, expected_vid="v100"),
        source_strategy="official_download_preferred", allow_source_fallback=True,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r4["ok"] is True and r4["video_url"] == off_url and r4["source_fallback_used"] == 0

    r4b = video_link.select_official_candidate(
        official_download=off_unv,
        high_bitrate_candidates=video_link.extract_authorized_high_bitrate_candidates(vm_hb_ok, expected_vid="v100"),
        source_strategy="official_download_preferred", allow_source_fallback=True,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r4b["ok"] is True and r4b["video_url"] == hb_url and r4b["source_fallback_used"] == 1

    # 5) high_bitrate_only -> exact message, never falls back.
    r5 = video_link.select_official_candidate(
        official_download=off_ok,
        high_bitrate_candidates=[],
        source_strategy="high_bitrate_only", allow_source_fallback=False,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r5["ok"] is False and "没有符合要求的高码率直链" in r5["reason"]

    # 6) official_download_only -> exact message, never falls back.
    r6 = video_link.select_official_candidate(
        official_download=None,
        high_bitrate_candidates=video_link.extract_authorized_high_bitrate_candidates(vm_hb_ok, expected_vid="v100"),
        source_strategy="official_download_only", allow_source_fallback=False,
        require_unwatermarked=True, expected_vid="v100",
    )
    assert r6["ok"] is False and "没有符合要求的官方下载直链" in r6["reason"]

    # 7) qAAB-only video_model extracts zero candidates (no decryption).
    vm_only_qaab = json.dumps({"video_id": "v100", "video_list": {"v1": {"main_url": qaab_url_tok, "encryption_method": ""}}})
    assert video_link.extract_authorized_high_bitrate_candidates(vm_only_qaab, expected_vid="v100") == []

    # 8) Same URL as official_download is not duplicated as a fake high-bitrate fallback source.
    vm_dup = json.dumps({
        "video_id": "v100",
        "video_list": {"v1": {"main_url": _b64(off_url), "encryption_method": "", "size": 751_175}},
    })
    r8 = video_link.select_official_candidate(
        official_download=off_unv,
        high_bitrate_candidates=video_link.extract_authorized_high_bitrate_candidates(vm_dup, expected_vid="v100"),
        source_strategy="high_bitrate_only", allow_source_fallback=False,
        require_unwatermarked=False, expected_vid="v100",
    )
    assert r8["ok"] is False and "没有符合要求的高码率直链" in r8["reason"]


def test_refresh_enforces_same_source_when_fallback_disabled():
    old_exp = time.time() + 100
    new_exp = time.time() + 7200
    old_url = _official_url(expires_in=100, host="v3-vdl.doubao.com")
    new_off_url = _official_url(expires_in=7200, host="v26-vdl.doubao.com")

    base_row = {
        "id": "video_ref_src", "account": "db1", "delivery_policy": "link_only",
        "require_unwatermarked": 1, "watermark_status": "unwatermarked",
        "doubao_download_vid": "v_src", "source_origin": "doubao_high_bitrate",
        "source_strategy": "high_bitrate_only", "allow_source_fallback": 0,
        "video_link": old_url, "video_link_expires_at": old_exp,
        "video_duration": 5.06, "video_width": 1280, "video_height": 720, "video_codec": "h264",
    }
    store_strict = _MemStore(base_row)

    def cross_source(_a, _v):
        return {
            "ok": True, "video_url": new_off_url, "link_expires_at": new_exp,
            "source_origin": "doubao_official_download", "watermark_status": "unwatermarked",
            "watermark_reason": "ok", "delivery_status": "delivered",
            "video_size": 751_175, "video_duration": 5.06, "video_width": 1280, "video_height": 720,
            "video_codec": "h264", "video_bitrate": 1_188_333, "video_bitrate_estimated": 0,
            "source_fallback_used": 1, "source_fallback_reason": "高码率源不可用，已回退官方下载源",
        }

    # Disallowed cross-source switch keeps old valid link and does NOT overwrite source_origin.
    got_strict = _run(video_link.current_link(store_strict.row, store_strict, refresh_official=cross_source))
    assert got_strict == old_url
    assert store_strict.row["source_origin"] == "doubao_high_bitrate"

    # Allowed fallback on *_preferred updates link and records fallback metadata.
    store_fb = _MemStore({**base_row, "source_strategy": "high_bitrate_preferred", "allow_source_fallback": 1})
    got_fb = _run(video_link.current_link(store_fb.row, store_fb, refresh_official=cross_source))
    assert got_fb == new_off_url
    assert store_fb.row["source_origin"] == "doubao_official_download"
    assert store_fb.row["source_fallback_used"] == 1


def test_settings_mutex_persistence_restart_readback_and_retry(tmp_path, monkeypatch):
    import server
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

    client = TestClient(server.app)

    # Mutex: *_only + allow_source_fallback=True MUST return 422.
    bad = client.patch("/api/admin/settings/delivery", json={
        "doubao_source_strategy": "high_bitrate_only",
        "doubao_allow_source_fallback": True,
    })
    assert bad.status_code == 422

    # Saving *_only without forcing True persists effective fallback=False.
    saved = client.patch("/api/admin/settings/delivery", json={"doubao_source_strategy": "official_download_only"})
    assert saved.status_code == 200
    body = saved.json()
    assert body["doubao_source_strategy"] == "official_download_only"
    assert body["doubao_allow_source_fallback"] is False
    assert body["effective_doubao_source_strategy"] == "official_download_only"
    assert body["source_controls_enabled"] is True

    # Switching Doubao back to download disables controls WITHOUT erasing saved source preference!
    switched = client.patch("/api/admin/settings/delivery", json={"doubao_video_delivery": "download"})
    assert switched.status_code == 200
    sw = switched.json()
    assert sw["source_controls_enabled"] is False
    assert sw["effective_doubao_source_strategy"] == ""
    assert sw["doubao_source_strategy"] == "official_download_only"

    # Simulate service restart: reload from DB gives identical result.
    monkeypatch.setattr(config, "DOUBAO_VIDEO_DELIVERY", "")
    monkeypatch.setattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred")
    monkeypatch.setattr(config, "DOUBAO_ALLOW_SOURCE_FALLBACK", True)
    server._apply_delivery_settings(store.get_setting(server.DELIVERY_SETTINGS_KEY))
    after = client.get("/api/admin/settings/delivery").json()
    assert after["doubao_video_delivery"] == "download"
    assert after["doubao_source_strategy"] == "official_download_only"
    assert after["doubao_allow_source_fallback"] is False
    assert after["effective_dola_delivery"] == "link"

    # Mixed pool guard still blocks global link_only.
    assert client.patch("/api/admin/settings/delivery", json={"video_delivery": "link_only"}).status_code == 422

    # Retry inherits frozen source_strategy & allow_source_fallback.
    captured = {}

    async def fake_submit(*_a, **kw):
        captured.update(kw)
        return SimpleNamespace(id="video_retried")

    monkeypatch.setattr(server, "_submit_task", fake_submit)
    store.create("video_orig_src", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1,
                 source_strategy="official_download_preferred", allow_source_fallback=1)
    store.update("video_orig_src", status="failed", delivery_status="delivered")
    r_retry = client.post("/api/admin/tasks/video_orig_src/retry")
    assert r_retry.status_code == 200
    assert captured["source_strategy"] == "official_download_preferred"
    assert captured["allow_source_fallback"] is True


def test_doubao_multipart_preserves_source_strategy_and_rejects_mutex(tmp_path, monkeypatch):
    import server
    from test_doubao import _pool

    store = TaskStore(str(tmp_path / "tasks.db"))
    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "_auth", lambda _a: {
        "api_key_hash": "kh", "api_key_name": "k", "daily_limit": 0, "concurrency_limit": 0,
        "allowed_durations": [5, 10, 15],
    })
    monkeypatch.setattr(server, "_run_task", lambda *_a, **_k: _async_noop())

    client = TestClient(server.app)
    ok = client.post("/v1/videos/generations", data={
        "model": "doubao-seedance-2.0-mini",
        "prompt": "test",
        "duration": "5",
        "delivery_policy": "link_only",
        "require_unwatermarked": "true",
        "source_strategy": "official_download_preferred",
        "allow_source_fallback": "true",
    })
    assert ok.status_code == 200
    row = store.get(ok.json()["id"])
    assert row["source_strategy"] == "official_download_preferred"
    assert row["allow_source_fallback"] == 1

    bad = client.post("/v1/videos/generations", data={
        "model": "doubao-seedance-2.0-mini",
        "prompt": "test",
        "duration": "5",
        "delivery_policy": "link_only",
        "source_strategy": "high_bitrate_only",
        "allow_source_fallback": "true",
    })
    assert bad.status_code == 422


def test_work_mode_official_download_only_and_normal_mode_zero_download(tmp_path, monkeypatch):
    from dola_pool.dialogue.generation_errors import OfficialDeliveryError
    from dola_pool.generation import doubao_gen
    from test_work_session import load_agent

    # 1) Normal mode: high_bitrate_preferred + fallback ON, official fails watermark -> OfficialDeliveryError, zero downloads.
    off_url = _official_url(expires_in=315_360_004, query="lr=unwatermarked")
    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 751_175, "type": "video/mp4"})
    dl_calls = []

    class FakeSite:
        BASE = "https://www.doubao.com"

        def dola_api_post_json(self, *_a, **_k):
            return {"data": {"download_video": {"v1": {
                "vid": "v1", "download_url": off_url, "size": 751_175, "duration": 5.06,
            }}}}

        def download_video(self, *a, **k):
            dl_calls.append((a, k))
            raise AssertionError("must never download under link_only")

    with pytest.raises(OfficialDeliveryError) as exc_info:
        doubao_gen._deliver_link_only(
            FakeSite(), SimpleNamespace(), {}, "conv_1", "v1", 5, "", "",
            account="db1", require_unwatermarked=True, no_watermark_setting=True,
            source_strategy="high_bitrate_preferred", allow_source_fallback=True,
        )
    assert "视频已生成，交付未完成" in str(exc_info.value)
    assert exc_info.value.source_strategy == "high_bitrate_preferred"
    assert dl_calls == []

    # 2) Work mode: official_download_only with missing URL -> exact message.
    agent = load_agent(monkeypatch)

    class FakePage:
        async def evaluate(self, *_a, **_k):
            return None

    session = agent._WorkSession(
        "db1", FakePage(), None, duration=5, model="doubao-seedance-2.0-mini",
        video_count=1, delivery_policy="link_only", require_unwatermarked=True,
        source_strategy="official_download_only", allow_source_fallback=False,
    )

    async def _q():
        return "q"

    session.chain_query = _q
    vm = json.dumps({"vid": "v_work", "video_duration": 5.06, "video_list": {}})
    with pytest.raises(OfficialDeliveryError) as w_exc:
        _run(session.deliver(vm, "conv_w"))
    assert "没有符合要求的官方下载直链" in str(w_exc.value)
    assert w_exc.value.source_strategy == "official_download_only"
    assert w_exc.value.allow_source_fallback == 0


async def _async_noop():
    return None


def test_option_b_settings_ui_desktop_and_mobile_interactions():
    html = Path("web/index.html").read_text(encoding="utf-8")
    for text in (
        "高码率优先（推荐）",
        "官方下载源优先",
        "仅使用高码率源",
        "仅使用官方下载源",
        "查看全部来源说明",
        "实际生效策略",
        "豆包使用严格仅直链时生效",
        "没有符合要求的高码率直链",
        "没有符合要求的官方下载直链",
        "交付方式",
        "来源优先级",
        "强制验证无水印",
        "允许回退",
    ):
        assert text in html, f"missing UI text: {text}"

    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync('web/index.html', 'utf8');

function extractFn(name) {
  const start = html.indexOf('async function ' + name + '(');
  const start2 = start >= 0 ? start : html.indexOf('function ' + name + '(');
  if (start2 < 0) throw new Error('missing function ' + name);
  const parenClose = html.indexOf(')', start2);
  let i = html.indexOf('{', parenClose), depth = 0;
  for (; i < html.length; i++) {
    if (html[i] === '{') depth++;
    else if (html[i] === '}') { depth--; if (depth === 0) return html.slice(start2, i + 1); }
  }
  throw new Error('unterminated ' + name);
}

const elMap = {};
function makeEl(id, extra = {}) {
  return {
    id, value: '', checked: false, disabled: false, hidden: false,
    textContent: '', innerHTML: '', dataset: {}, style: {},
    querySelector(sel) { return elMap[sel] || null; },
    ...extra,
  };
}
const inheritOpt = makeEl('opt_inherit');
const host = makeEl('host');
['#dlvGlobal','#dlvDoubao','#dlvSource','#dlvUnwm','#dlvFallback','#dlvNativeUnknown','#dlvSourceDesc',
 '#dlvSourceGate','#dlvFallbackText','#dlvPending','#dlvEffective','#dlvWarnings',
 '#dlvFeedback','#saveDlv'].forEach(k => elMap[k] = makeEl(k));
elMap['#dlvDoubao'].querySelector = sel => sel === 'option[value=""]' ? inheritOpt : null;

let serverData = {
  video_delivery: 'link',
  doubao_video_delivery: 'link_only',
  doubao_source_strategy: 'high_bitrate_preferred',
  doubao_require_unwatermarked: true,
  doubao_native_link_enabled: true,
  doubao_native_allow_unknown: false,
  doubao_allow_source_fallback: true,
  effective_dola_delivery: 'link',
  effective_doubao_delivery: 'link_only',
  effective_doubao_source_strategy: 'high_bitrate_preferred',
  effective_doubao_require_unwatermarked: true,
  effective_doubao_native_allow_unknown: false,
  effective_doubao_allow_source_fallback: true,
  source_controls_enabled: true,
  mixed_pool: true,
  warnings: [],
};
let failSave = false;
let apiCalls = [];

const sandbox = {
  console, setTimeout, clearTimeout,
  esc: s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  noTr: s => String(s ?? ''),
  q: sel => elMap[sel] || null,
  viewEpoch: () => 1,
  showIn: (_h, markup) => { host.innerHTML = markup; },
  api: async (url, opts = {}) => {
    apiCalls.push({ url, method: opts.method || 'GET', body: opts.body || null });
    if (opts.method === 'PATCH') {
      if (failSave) throw new Error('模拟保存失败 422');
      const b = opts.body;
      const isOnly = b.doubao_source_strategy === 'high_bitrate_only' || b.doubao_source_strategy === 'official_download_only';
      serverData = {
        ...serverData,
        ...b,
        doubao_allow_source_fallback: isOnly ? false : !!b.doubao_allow_source_fallback,
        effective_dola_delivery: b.video_delivery,
        effective_doubao_delivery: b.doubao_video_delivery || b.video_delivery,
        source_controls_enabled: (b.doubao_video_delivery || b.video_delivery) === 'link_only',
        effective_doubao_source_strategy: (b.doubao_video_delivery || b.video_delivery) === 'link_only' ? b.doubao_source_strategy : '',
        effective_doubao_require_unwatermarked: (b.doubao_video_delivery || b.video_delivery) === 'link_only' ? !!b.doubao_require_unwatermarked : false,
        effective_doubao_native_allow_unknown: (b.doubao_video_delivery || b.video_delivery) === 'link_only'
          && !!serverData.doubao_native_link_enabled && !!b.doubao_native_allow_unknown
          && (b.doubao_source_strategy === 'high_bitrate_preferred' || b.doubao_source_strategy === 'high_bitrate_only'),
        effective_doubao_allow_source_fallback: (b.doubao_video_delivery || b.video_delivery) === 'link_only' && !isOnly ? !!b.doubao_allow_source_fallback : false,
      };
      return { ...serverData };
    }
    return { ...serverData };
  },
};
vm.createContext(sandbox);
const constStart = html.indexOf('const DLV_POLICY_LABELS=');
const constEnd = html.indexOf('function dlvSourceMeta(');
vm.runInContext(html.slice(constStart, constEnd), sandbox);
['dlvSourceMeta','dlvFormatEffectiveDoubao','renderDlvEffectiveBox','syncDeliveryForm',
 'onDlvFallbackToggle','openDeliverySettings','saveDeliverySettings',
 'sourceOriginLabel','bitrateLabel','sourceDetailLine'].forEach(fn => vm.runInContext(extractFn(fn), sandbox));

(async () => {
  await sandbox.openDeliverySettings(host);
  assert(host.innerHTML.includes('<details id="dlvSourceAll"'), 'must use clickable details disclosure');
  assert(host.innerHTML.includes('查看全部来源说明'), 'must show expandable help title');
  assert(elMap['#dlvEffective'].innerHTML.includes('Dola') && elMap['#dlvEffective'].innerHTML.includes('豆包'));
  assert(elMap['#dlvEffective'].innerHTML.includes('严格仅直链 / 高码率优先 / 强制验证无水印 / 允许换源'));

  // Populate initial form values matching loaded serverData
  elMap['#dlvGlobal'].value = serverData.video_delivery;
  elMap['#dlvDoubao'].value = serverData.doubao_video_delivery;
  elMap['#dlvSource'].value = serverData.doubao_source_strategy;
  elMap['#dlvUnwm'].checked = serverData.doubao_require_unwatermarked;
  elMap['#dlvNativeUnknown'].checked = serverData.doubao_native_allow_unknown;
  elMap['#dlvFallback'].checked = serverData.doubao_allow_source_fallback;
  sandbox.syncDeliveryForm();
  assert.strictEqual(elMap['#dlvNativeUnknown'].disabled, false);
  assert(!elMap['#dlvEffective'].innerHTML.includes('缺凭证的未知水印状态'));
  elMap['#dlvNativeUnknown'].checked = true;
  sandbox.syncDeliveryForm();
  assert(elMap['#dlvPending'].textContent.includes('缺凭证的未知水印状态'));
  elMap['#dlvNativeUnknown'].checked = false;
  sandbox.syncDeliveryForm();
  assert(elMap['#dlvSourceDesc'].textContent.includes('高码率成片'));
  assert.strictEqual(elMap['#dlvFallbackText'].textContent, '高码率源不可用时允许回退其他合格官方直链');

  // Switch to official_download_preferred -> label updates immediately.
  elMap['#dlvSource'].value = 'official_download_preferred';
  sandbox.syncDeliveryForm();
  assert.strictEqual(elMap['#dlvNativeUnknown'].disabled, true);
  assert.strictEqual(elMap['#dlvFallbackText'].textContent, '官方下载源不可用时允许回退其他合格官方直链');
  assert.strictEqual(elMap['#dlvPending'].hidden, false);

  // Switch to high_bitrate_only -> unchecks and disables fallback.
  elMap['#dlvSource'].value = 'high_bitrate_only';
  sandbox.syncDeliveryForm();
  assert.strictEqual(elMap['#dlvNativeUnknown'].disabled, false);
  assert.strictEqual(elMap['#dlvFallback'].checked, false);
  assert.strictEqual(elMap['#dlvFallback'].disabled, true);
  assert.strictEqual(elMap['#dlvFallbackText'].textContent, '仅使用指定来源，不会切换');

  // Switch back to preferred -> restores previous true choice!
  elMap['#dlvSource'].value = 'official_download_preferred';
  sandbox.syncDeliveryForm();
  assert.strictEqual(elMap['#dlvFallback'].disabled, false);
  assert.strictEqual(elMap['#dlvFallback'].checked, true);

  // Switch Doubao to download -> disables source controls without clearing value.
  elMap['#dlvDoubao'].value = 'download';
  sandbox.syncDeliveryForm();
  assert.strictEqual(elMap['#dlvSource'].disabled, true);
  assert.strictEqual(elMap['#dlvUnwm'].disabled, true);
  assert.strictEqual(elMap['#dlvNativeUnknown'].disabled, true);
  assert.strictEqual(elMap['#dlvFallback'].disabled, true);
  assert.strictEqual(elMap['#dlvSourceGate'].hidden, false);
  assert.strictEqual(elMap['#dlvSource'].value, 'official_download_preferred');

  // Save failure preserves edited values and previous server effective state.
  elMap['#dlvDoubao'].value = 'link_only';
  elMap['#dlvSource'].value = 'official_download_only';
  elMap['#dlvNativeUnknown'].checked = true;
  sandbox.syncDeliveryForm();
  const prevEffective = elMap['#dlvEffective'].innerHTML;
  failSave = true;
  await sandbox.saveDeliverySettings();
  assert(elMap['#dlvFeedback'].textContent.includes('保存失败'));
  assert.strictEqual(elMap['#dlvEffective'].innerHTML, prevEffective);
  assert.strictEqual(elMap['#dlvSource'].value, 'official_download_only');

  // Save success PATCHes and re-reads GET from server.
  failSave = false;
  apiCalls = [];
  await sandbox.saveDeliverySettings();
  assert.deepStrictEqual(apiCalls.map(c => c.method), ['PATCH', 'GET']);
  assert.strictEqual(apiCalls[0].body.doubao_allow_source_fallback, false);
  assert.strictEqual(apiCalls[0].body.doubao_native_allow_unknown, true);
  assert.strictEqual(elMap['#dlvNativeUnknown'].checked, true);
  assert.strictEqual(elMap['#dlvNativeUnknown'].disabled, true);
  assert(!elMap['#dlvEffective'].innerHTML.includes('缺凭证的未知水印状态'));
  assert(elMap['#dlvEffective'].innerHTML.includes('仅官方下载源'));
  assert(elMap['#dlvEffective'].innerHTML.includes('仅用指定来源'));
  // Raw opt-in is retained, but only a native high-bitrate slot makes it effective.
  elMap['#dlvSource'].value = 'high_bitrate_preferred';
  sandbox.syncDeliveryForm();
  assert.strictEqual(elMap['#dlvNativeUnknown'].disabled, false);
  assert(elMap['#dlvPending'].textContent.includes('缺凭证的未知水印状态'));
  assert.strictEqual(sandbox.sourceOriginLabel('doubao_native_high_bitrate'), '原生高码率源');

  // Task detail line distinguishes preference vs actual origin, fallback reason, and estimated bitrate.
  const line = sandbox.sourceDetailLine({
    source_strategy: 'high_bitrate_preferred',
    source_origin: 'doubao_official_download',
    source_fallback_used: 1,
    source_fallback_reason: '高码率源无法确认无水印，已回退官方下载源',
    video_width: 1280, video_height: 720, video_duration: 5.06, video_codec: 'h264',
    video_bitrate: 1188333, video_bitrate_estimated: 1,
  });
  assert(line.includes('偏好 高码率优先'));
  assert(line.includes('实际 官方下载源'));
  assert(line.includes('已回退'));
  assert(line.includes('高码率源无法确认无水印'));
  assert(line.includes('估算平均总码率 1.19 Mbps'));
})();
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
