"""Round-3 regression tests for strict link-only identity, watermark proof,
credential-safe admin preview, UI preview action, and failed-task reconciliation.
"""
import asyncio
import contextlib
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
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


def _official_url(expires_in: int = 7200, query: str = "", path: str = "/obj/video.mp4") -> str:
    exp = int(time.time()) + expires_in
    suffix = f"?{query}" if query else ""
    return f"https://v3-default.douyinvod.com/{exp:08x}{path}{suffix}"


def _video_chain(vids: list[str]) -> dict:
    # Real Doubao bot message structure consumed by _WorkSession.find_videos().
    models = [
        json.dumps({"vid": v, "video_duration": 5.0, "video_list": {}})
        for v in vids
    ]
    return {
        "messages": [
            {
                "message_id": f"m_{i}",
                "user_type": "2",
                "content_type": 2001,
                "content": json.dumps({
                    "video_model": m,
                    "text": "",
                }),
                "ext": {"is_finish": "1"},
            }
            for i, m in enumerate(models)
        ]
    }


def _fake_work_browser(agent, *, chain: dict, resource_calls: list[str], resource_map: dict[str, dict]):
    @contextlib.asynccontextmanager
    async def _ctx(account, on_poll=None, *, ratio=None, attachments=0, prompt="",
                   duration=15, model="seedance-2.0", video_count=1,
                   delivery_policy=None, require_unwatermarked=None,
                   source_strategy=None, allow_source_fallback=None, expected_vid=None):
        class FakePage:
            async def evaluate(self, _script, arg=None):
                vid = (arg or {}).get("vid")
                resource_calls.append(str(vid))
                return resource_map.get(str(vid))

        session = agent._WorkSession(
            account, FakePage(), on_poll,
            ratio=ratio, attachments=attachments, prompt=prompt,
            duration=duration, model=model, video_count=video_count,
            delivery_policy=delivery_policy, require_unwatermarked=require_unwatermarked,
            source_strategy=source_strategy, allow_source_fallback=allow_source_fallback,
        )
        # Support expected_vid once implemented without crashing before the fix.
        if expected_vid is not None:
            session.expected_vid = expected_vid

        async def _chain_query():
            return "q"

        async def _read_chain(_q, _conv):
            return chain

        session.chain_query = _chain_query
        session.read_chain = _read_chain
        session.check_references = lambda _bots, has_video=False: None
        session.thread_messages = lambda: []
        yield session

    return _ctx


def test_work_mode_multi_video_recovery_selects_matching_expected_vid(tmp_path, monkeypatch):
    import sys
    from test_auto_recover import _server
    from test_doubao import _pool
    from test_work_session import load_agent

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    srv = _server(tmp_path, monkeypatch, bp)
    agent = load_agent(monkeypatch)
    monkeypatch.setitem(sys.modules, "dola_pool.automation.video_worker_agent", agent)
    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 200_000, "type": "video/mp4"})

    orig_url = _official_url(path="/obj/orig.mp4")
    other_url = _official_url(path="/obj/other.mp4")
    resource_calls: list[str] = []
    resource_map = {
        "other": {
            "vid": "other", "download_url": other_url, "size": 200_000,
            "duration": 5.0, "width": 1280, "height": 720, "watermark_status": "none",
        },
        "orig": {
            "vid": "orig", "download_url": orig_url, "size": 200_000,
            "duration": 5.0, "width": 1280, "height": 720, "watermark_status": "none",
        },
    }
    monkeypatch.setattr(
        agent, "_work_browser",
        _fake_work_browser(agent, chain=_video_chain(["other", "orig"]),
                           resource_calls=resource_calls, resource_map=resource_map),
    )

    monkeypatch.setattr(bp, "is_pure_account", lambda _n: False)
    monkeypatch.setattr(config, "RECOVER_INTERVAL_SECONDS", 0)
    srv.store.create("video_wm_multi", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="db1", execution_mode="work",
                     delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_wm_multi", status="failed", conversation_id="conv_wm",
                     doubao_download_vid="orig", delivery_status="link_unavailable",
                     recover_state="watching", recover_until=time.time() + 60, quota_claimed=0)

    _run(srv._recover_work_loop("video_wm_multi"))

    assert resource_calls == ["orig"]
    row = srv.store.get("video_wm_multi")
    assert row["status"] == "completed"
    assert row["doubao_download_vid"] == "orig"
    assert row["video_link"] == orig_url
    assert row["quota_claimed"] == 1


def test_work_mode_recovery_rejects_missing_or_ambiguous_vid(tmp_path, monkeypatch):
    import sys
    from test_auto_recover import _server
    from test_doubao import _pool
    from test_work_session import load_agent

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    srv = _server(tmp_path, monkeypatch, bp)
    agent = load_agent(monkeypatch)
    monkeypatch.setitem(sys.modules, "dola_pool.automation.video_worker_agent", agent)
    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 200_000, "type": "video/mp4"})
    resource_calls: list[str] = []
    resource_map = {
        "other": {
            "vid": "other", "download_url": _official_url(path="/obj/other.mp4"),
            "size": 200_000, "duration": 5.0, "watermark_status": "none",
        },
        "v1": {
            "vid": "v1", "download_url": _official_url(path="/obj/v1.mp4"),
            "size": 200_000, "duration": 5.0, "watermark_status": "none",
        },
        "v2": {
            "vid": "v2", "download_url": _official_url(path="/obj/v2.mp4"),
            "size": 200_000, "duration": 5.0, "watermark_status": "none",
        },
    }

    monkeypatch.setattr(bp, "is_pure_account", lambda _n: False)
    monkeypatch.setattr(config, "RECOVER_INTERVAL_SECONDS", 0)

    # Case A: expected_vid="orig" but conversation only has "other".
    monkeypatch.setattr(
        agent, "_work_browser",
        _fake_work_browser(agent, chain=_video_chain(["other"]),
                           resource_calls=resource_calls, resource_map=resource_map),
    )
    srv.store.create("video_wm_miss", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="db1", execution_mode="work",
                     delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_wm_miss", status="failed", conversation_id="conv_miss",
                     doubao_download_vid="orig", delivery_status="link_unavailable",
                     recover_state="watching", recover_until=time.time() + 60, quota_claimed=0)
    _run(srv._recover_work_loop("video_wm_miss"))
    row_a = srv.store.get("video_wm_miss")
    assert row_a["status"] == "failed"
    assert row_a["doubao_download_vid"] == "orig"
    assert row_a["quota_claimed"] == 0
    assert resource_calls == []

    # Case B: missing original vid and conversation has 2 candidate videos -> reject ambiguity.
    monkeypatch.setattr(
        agent, "_work_browser",
        _fake_work_browser(agent, chain=_video_chain(["v1", "v2"]),
                           resource_calls=resource_calls, resource_map=resource_map),
    )
    srv.store.create("video_wm_amb", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="db1", execution_mode="work",
                     delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_wm_amb", status="failed", conversation_id="conv_amb",
                     doubao_download_vid="", delivery_status="link_unavailable",
                     recover_state="watching", recover_until=time.time() + 60, quota_claimed=0)
    _run(srv._recover_work_loop("video_wm_amb"))
    row_b = srv.store.get("video_wm_amb")
    assert row_b["status"] == "failed"
    assert row_b["quota_claimed"] == 0
    assert resource_calls == []


def test_nowatermark_resource_rejects_inner_vid_mismatch(tmp_path, monkeypatch):
    from dola_pool.generation import doubao_gen
    from dola_pool.dialogue.generation_errors import OfficialDeliveryError

    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 200_000, "type": "video/mp4"})
    url = _official_url()

    class FakeSite:
        BASE = "https://www.doubao.com"

        def dola_api_post_json(self, *_a, **_k):
            return {
                "data": {
                    "download_video": {
                        "orig": {
                            "vid": "other",
                            "download_url": url,
                            "duration": 5.0,
                            "size": 200_000,
                            "watermark_status": "none",
                        }
                    }
                }
            }

    state_file = tmp_path / "cookie_state.json"
    state_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(doubao_gen, "_site", lambda: FakeSite())
    monkeypatch.setattr(doubao_gen, "_load_state", lambda _p: {})
    monkeypatch.setattr(doubao_gen, "_session", lambda *_a, **_k: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(doubao_gen, "watermark_off", lambda *_a, **_k: True)

    refreshed = doubao_gen.refresh_download_source(state_file, "", "orig", require_unwatermarked=True, strict=True)
    assert refreshed is None

    with pytest.raises(OfficialDeliveryError):
        doubao_gen._deliver_link_only(
            FakeSite(), SimpleNamespace(), {}, "conv_1", "orig", 5, "", "",
            account="db1", require_unwatermarked=True, no_watermark_setting=True,
        )


@pytest.mark.parametrize("query", [
    "logo_type=none",
    "watermark=0",
    "has_watermark=0",
    "watermark_free=1",
])
def test_url_only_watermark_params_cannot_prove_unwatermarked(monkeypatch, query):
    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 200_000, "type": "video/mp4"})
    url = _official_url(query=query)
    checked = video_link.inspect_official_source(
        url, info={"duration": 5.0, "size": 200_000}, account_setting=True, require_unwatermarked=True,
    )
    assert checked["watermark_status"] == "unknown"
    assert checked["ok"] is False
    assert checked["delivery_status"] == "watermark_unverified"


def test_info_size_mismatch_reevaluates_and_discards_untrusted_watermark_evidence(monkeypatch):
    monkeypatch.setattr(video_link, "probe_direct", lambda *_a, **_k: {"size": 200_000, "type": "video/mp4"})
    url = _official_url()
    checked = video_link.inspect_official_source(
        url,
        info={"size": 9_000_000, "duration": 10.0, "watermark_status": "none", "width": 1920, "height": 1080},
        account_setting=True,
        require_unwatermarked=True,
    )
    assert checked["ok"] is False
    assert checked["watermark_status"] == "unknown"
    assert checked["delivery_status"] == "watermark_unverified"
    assert checked["video_duration"] is None
    assert checked["video_width"] is None


def test_admin_preview_never_forwards_admin_key_to_external_cdn(tmp_path, monkeypatch):
    import server

    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    cdn_url = _official_url(path="/obj/retained.mp4")
    monkeypatch.setattr(server, "_current_video_link", lambda _row: _async_val(cdn_url))
    monkeypatch.setattr(server, "ADMIN_SESSIONS", {
        "tok-admin": {"username": "owner", "role": "owner", "expires_at": time.time() + 3600}
    })
    monkeypatch.setattr(server, "user_get", lambda u: {"username": u, "enabled": 1} if u == "owner" else None)
    monkeypatch.setattr(server.pool, "site_of", lambda _n: "doubao")
    if hasattr(server, "_PREVIEW_TOKENS"):
        monkeypatch.setattr(server, "_PREVIEW_TOKENS", {})

    store.create("video_retained", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_retained", status="failed", validation_status="failed",
                 validation_error="实际 5 秒，请求 15 秒", delivery_status="delivered",
                 watermark_status="unwatermarked", video_url=f"{config.PUBLIC_BASE}/v/video_retained.mp4",
                 video_link=cdn_url, video_link_expires_at=time.time() + 7200,
                 error="实际 5 秒，请求 15 秒")

    store.create("video_unverified_clip", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_unverified_clip", status="failed", validation_status="failed",
                 delivery_status="delivered", watermark_status="unknown",
                 video_url=f"{config.PUBLIC_BASE}/v/video_unverified_clip.mp4",
                 video_link=cdn_url, video_link_expires_at=time.time() + 7200)

    store.create("video_retained_2", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1)
    store.update("video_retained_2", status="failed", validation_status="failed",
                 delivery_status="delivered", watermark_status="unwatermarked",
                 video_url=f"{config.PUBLIC_BASE}/v/video_retained_2.mp4",
                 video_link=cdn_url, video_link_expires_at=time.time() + 7200)

    cdn_seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "v3-default.douyinvod.com":
            cdn_seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(200, content=b"mp4bytes", headers={"Content-Type": "video/mp4"})
        return httpx.Response(404)

    async def exercise():
        asgi = httpx.ASGITransport(app=server.app)
        cdn = httpx.MockTransport(handler)

        class SplitTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                if request.url.host == "testserver":
                    return await asgi.handle_async_request(request)
                return cdn.handle_request(request)

        async with httpx.AsyncClient(transport=SplitTransport(), base_url="http://testserver") as client:
            # 1) Anonymous access to failed retained clip is rejected.
            anon = await client.get("/v/video_retained.mp4", follow_redirects=False)
            assert anon.status_code == 403

            # 2) Even with follow_redirects=True and X-Admin-Key, external CDN MUST NOT receive X-Admin-Key!
            direct_api = await client.get(
                "/api/admin/tasks/video_retained/preview",
                headers={"X-Admin-Key": "tok-admin"},
                follow_redirects=True,
            )
            direct_short = await client.get(
                "/v/video_retained.mp4",
                headers={"X-Admin-Key": "tok-admin"},
                follow_redirects=True,
            )
            for hdrs in cdn_seen_headers:
                assert "x-admin-key" not in hdrs
                assert "authorization" not in hdrs
            assert direct_api.status_code == 200
            assert "tok-admin" not in direct_api.text
            assert direct_short.status_code == 403

            # 3) Unverified clip stays 404 even for admin.
            unv = await client.post(
                "/api/admin/tasks/video_unverified_clip/preview-token",
                headers={"X-Admin-Key": "tok-admin"},
            )
            assert unv.status_code == 404

            # 4) Safe token flow: issue short-lived single-task token, fetch without admin key -> 302 to CDN.
            tok_resp = await client.post(
                "/api/admin/tasks/video_retained/preview-token",
                headers={"X-Admin-Key": "tok-admin"},
            )
            assert tok_resp.status_code == 200
            data = tok_resp.json()
            preview_url = data["preview_url"]
            assert preview_url.startswith("/preview/")
            assert "tok-admin" not in preview_url

            cdn_seen_headers.clear()
            media = await client.get(preview_url, follow_redirects=True)
            assert media.status_code == 200
            assert len(cdn_seen_headers) == 1
            assert "x-admin-key" not in cdn_seen_headers[0]
            assert "authorization" not in cdn_seen_headers[0]

            # 5) Relay remains blocked on link_only, and sending X-Admin-Key to /preview is rejected.
            relay = await client.get(f"{preview_url}?relay=1", follow_redirects=False)
            assert relay.status_code == 409
            leaked_attempt = await client.get(preview_url, headers={"X-Admin-Key": "tok-admin"}, follow_redirects=False)
            assert leaked_attempt.status_code == 403

            # 6) Wrong-task token and expired token are rejected.
            raw_tok = preview_url.rsplit("/", 1)[-1].removesuffix(".mp4")
            wrong_verified = await client.get(f"/v/video_retained_2.mp4?preview_token={raw_tok}", follow_redirects=False)
            assert wrong_verified.status_code == 403
            wrong_task = await client.get(f"/v/video_unverified_clip.mp4?preview_token={raw_tok}", follow_redirects=False)
            assert wrong_task.status_code == 404
            import hashlib
            digest = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
            server._PREVIEW_TOKENS[digest]["expires_at"] = time.time() - 5
            exp_resp = await client.get(preview_url, follow_redirects=False)
            assert exp_resp.status_code == 403

    _run(exercise())


async def _async_val(val):
    return val


def test_admin_panel_preview_retained_button_and_interactions():
    html = Path("web/index.html").read_text(encoding="utf-8")
    assert ".dialog .box{" in html and "max-width:92vw" in html

    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync('web/index.html', 'utf8');
const m = html.match(/<script>([\s\S]*)<\/script>/);
if (!m) throw new Error('missing script tag');

const elements = {};
function makeEl(id) {
  return {
    id, textContent: '', innerHTML: '', src: '', currentSrc: '', disabled: false,
    hidden: false, style: { display: 'none' }, dataset: {},
    pause() { this.paused = true; }, load() { this.loaded = true; },
    setAttribute() {}, getAttribute() { return ''; },
    classList: { add() {}, remove() {}, contains() { return false; } },
  };
}
['#videoEl', '#videoErr', '#videoModal'].forEach(k => elements[k] = makeEl(k));

const calls = [];
let mockMode = 'ok';
let loginShown = false;
let alerted = [];
const sandbox = {
  console, URL, encodeURIComponent, localStorage: { getItem: () => 'tok-admin', setItem: () => {} },
  document: {
    getElementById: id => elements['#' + id] || makeEl('#' + id),
    querySelector: sel => elements[sel] || null,
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  window: { addEventListener: () => {} },
  location: { origin: 'http://testserver' },
  fetch: async (url, opts) => {
    calls.push({ url, opts });
    if (mockMode === '401') return { status: 401, ok: false, text: async () => '{"detail":"unauthorized"}' };
    if (mockMode === '502') return { status: 502, ok: false, text: async () => '{"detail":"upstream video link unavailable"}' };
    return { status: 200, ok: true, text: async () => JSON.stringify({ ok: true, preview_url: '/preview/abc123.mp4', expires_in: 120 }) };
  },
  alert: msg => alerted.push(String(msg)),
  confirm: async () => true,
  setTimeout, clearTimeout,
};
vm.createContext(sandbox);
vm.runInContext(`
  let adminKey = 'tok-admin';
  function q(s){ return document.querySelector(s); }
  function show(id){ document.getElementById(id).style.display='flex'; }
  function hide(id){ document.getElementById(id).style.display='none'; }
  function esc(s){ return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  function noTr(s){ return esc(s); }
  function dialogText(parts,...vals){ return parts.reduce((o,p,i)=>o+p+(i<vals.length?vals[i]:''),''); }
  function showLogin(){ globalThis.__loginShown = true; }
  function requestStatus(){}
  function deliveryBadge(){ return ''; }
  function watermarkBadge(){ return ''; }
  function quotaClaimBadge(){ return ''; }
  function sourceDetailLine(){ return ''; }
  function upscaleCell(){ return ''; }
  const pendingReads = new Map();
`, sandbox);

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
vm.runInContext(extractFn('api'), sandbox);
vm.runInContext(extractFn('taskVideoCell'), sandbox);
vm.runInContext(extractFn('previewRetainedTask'), sandbox);
vm.runInContext(extractFn('playVideo'), sandbox);
vm.runInContext(extractFn('closeVideo'), sandbox);

(async () => {
  const cell = sandbox.taskVideoCell({ id: 'video_ret', can_admin_preview: true, delivery_policy: 'link_only', video_url: '/v/video_ret.mp4' });
  assert(cell.includes('预览原片'), 'must render clickable 预览原片 button');
  assert(cell.includes('previewRetainedTask'), 'must bind previewRetainedTask');
  assert(!cell.includes('tok-admin'), 'must never leak admin key into HTML');

  const btn = makeEl('btn');
  btn.textContent = '预览原片';
  await sandbox.previewRetainedTask('video_ret', btn);
  assert.strictEqual(calls[0].url, '/api/admin/tasks/video_ret/preview-token');
  assert.strictEqual(calls[0].opts.method, 'POST');
  assert.strictEqual(calls[0].opts.headers['X-Admin-Key'], 'tok-admin');
  assert.strictEqual(elements['#videoEl'].src, '/preview/abc123.mp4');
  assert.strictEqual(elements['#videoModal'].style.display, 'flex');
  assert.strictEqual(btn.disabled, false);

  elements['#videoEl'].onerror();
  assert(elements['#videoErr'].textContent.length > 0, 'video onerror must show error hint');

  sandbox.closeVideo();
  assert.strictEqual(elements['#videoEl'].src, '');
  assert.strictEqual(elements['#videoModal'].style.display, 'none');

  mockMode = '502';
  await sandbox.previewRetainedTask('video_ret', btn);
  assert(alerted.some(x => x.includes('预览失败')), '502 must alert user');
  assert.strictEqual(btn.disabled, false);

  mockMode = '401';
  await sandbox.previewRetainedTask('video_ret', btn);
  assert.strictEqual(sandbox.__loginShown, true, '401 must trigger login');
})();
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_failed_parameter_mismatch_pending_reconcile_compensates_idempotently(tmp_path, monkeypatch):
    from test_auto_recover import _server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    state = {"fail": True}
    orig_claim = bp._claim

    def flaky_claim(account, cost):
        if state["fail"]:
            raise RuntimeError("database is locked")
        return orig_claim(account, cost)

    monkeypatch.setattr(bp, "_claim", flaky_claim)
    monkeypatch.setattr(bp, "refresh_doubao_download", lambda *_a, **_k: {
        "ok": True, "video_url": _official_url(), "link_expires_at": time.time() + 7200,
        "video_size": 200_000, "video_duration": 5.0,
        "watermark_status": "unwatermarked", "watermark_reason": "ok",
        "source_origin": "doubao_official_download", "delivery_status": "delivered",
    })

    srv = _server(tmp_path, monkeypatch, bp)
    monkeypatch.setattr(srv, "_admin_auth", lambda _k: None)
    srv.store.create("video_fail_reconcile", "doubao-seedance-2.0-fast", "p", "16:9", 15,
                     account="db1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_fail_reconcile", status="failed", conversation_id="c1",
                     doubao_download_vid="v_fr", delivery_status="link_unavailable", quota_claimed=0)

    # First recover delivers the short clip -> status=failed, delivery_status=delivered, pending_reconcile.
    with pytest.raises(Exception):
        _run(srv.admin_work_task_recover("video_fail_reconcile", None))
    r1 = srv.store.get("video_fail_reconcile")
    assert r1["status"] == "failed"
    assert r1["delivery_status"] == "delivered"
    assert r1["quota_claimed"] == 0
    assert r1["quota_claim_state"] == "pending_reconcile"

    # Database recovers + simulated restart: concurrent reconcile MUST succeed once and keep status=failed!
    state["fail"] = False
    srv._recover_locks.clear()

    async def burst():
        return await asyncio.gather(
            *[srv.admin_work_task_recover("video_fail_reconcile", None) for _ in range(10)]
        )

    results = _run(burst())
    assert all(item["ok"] is True and item["quota_claim_state"] == "completed" for item in results)
    r2 = srv.store.get("video_fail_reconcile")
    assert r2["status"] == "failed"
    assert r2["validation_status"] == "failed"
    assert r2["quota_claimed"] == 1
    assert r2["quota_claim_state"] == "completed"
    used = bp._conn.execute("SELECT used FROM usage WHERE account='db1'").fetchone()["used"]
    assert used == 1

    # Also verify a second task with status=completed + pending_reconcile still reconciles cleanly.
    srv.store.create("video_ok_reconcile", "doubao-seedance-2.0-fast", "p", "16:9", 5,
                     account="db1", delivery_policy="link_only", require_unwatermarked=1)
    srv.store.update("video_ok_reconcile", status="completed", delivery_status="delivered",
                     quota_claimed=0, quota_claim_state="pending_reconcile")
    ok_res = _run(srv.admin_work_task_recover("video_ok_reconcile", None))
    assert ok_res["ok"] is True and ok_res["quota_claim_state"] == "completed"
    assert bp._conn.execute("SELECT used FROM usage WHERE account='db1'").fetchone()["used"] == 2


def test_initial_test_gen_and_api_task_validate_dimension_ratio_uniformly(tmp_path, monkeypatch):
    from test_auto_recover import _server
    from test_doubao import _pool

    _browser_pool, bp = _pool(tmp_path, monkeypatch, doubao=("db1",))
    srv = _server(tmp_path, monkeypatch, bp)
    url = _official_url(path="/obj/portrait.mp4")

    mismatch_result = {
        "ok": True,
        "account": "db1",
        "conversation_id": "conv_init_1",
        "delivery": "link",
        "delivery_policy": "link_only",
        "delivery_status": "delivered",
        "source_origin": "doubao_official_download",
        "watermark_status": "unwatermarked",
        "watermark_reason": "ok",
        "doubao_download_vid": "vid_portrait",
        "video_url": url,
        "video_link": url,
        "link_expires_at": time.time() + 7200,
        "video_size": 200_000,
        "video_duration": 5.0,
        "video_width": 720,
        "video_height": 1280,
        "video_model": json.dumps({"vid": "vid_portrait", "video_duration": 5.0, "video_list": {}}),
        "local_path": "",
    }

    async def fake_test_gen(*_a, **_k):
        return dict(mismatch_result)

    async def fake_gen_video(*_a, **_k):
        return dict(mismatch_result)

    monkeypatch.setattr(bp, "test_generate", fake_test_gen)
    monkeypatch.setattr(bp, "generate_video", fake_gen_video)
    monkeypatch.setattr(srv, "_prune_downloads", lambda: None)

    # 1) Admin test-gen initial delivery: 16:9 requested vs 720x1280 returned -> failed + previewable.
    srv.TEST_JOBS["test_ratio_mismatch"] = {"status": "running", "started_at": time.time(), "result": None, "error": ""}
    _run(srv._run_test_generate(
        "test_ratio_mismatch", "db1", "p", "16:9", 5, "doubao-seedance-2.0-mini",
        "chat", 1, [], delivery_policy="link_only", require_unwatermarked=True,
    ))
    t_row = srv.store.get("test_ratio_mismatch")
    assert t_row["status"] == "failed"
    assert t_row["validation_status"] == "failed"
    assert "画幅" in (t_row["validation_error"] or "")
    assert t_row["delivery_status"] == "delivered"
    assert t_row["quota_claimed"] == 1
    assert srv._can_admin_preview(t_row) is True
    assert srv.TEST_JOBS["test_ratio_mismatch"]["result"]["ok"] is False

    # 2) API task initial delivery: same mismatch result -> failed + previewable, not completed!
    srv.store.create("video_api_ratio_mismatch", "doubao-seedance-2.0-mini", "p", "16:9", 5,
                     account="db1", delivery_policy="link_only", require_unwatermarked=1)
    _run(srv._run_task(
        "video_api_ratio_mismatch", "doubao-seedance-2.0-mini", "p", "16:9", 5, [],
        {"api_key_hash": None, "api_key_name": "k", "concurrency_limit": 0},
    ))
    a_row = srv.store.get("video_api_ratio_mismatch")
    assert a_row["status"] == "failed"
    assert a_row["validation_status"] == "failed"
    assert "画幅" in (a_row["validation_error"] or "")
    assert a_row["delivery_status"] == "delivered"
    assert a_row["quota_claimed"] == 1
    assert srv._can_admin_preview(a_row) is True


def test_completed_short_link_and_storage_redirects_block_admin_credentials(tmp_path, monkeypatch):
    import server

    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    cdn_url = _official_url(path="/obj/completed.mp4")
    storage_url = "https://cdn.example.org/bucket/completed.mp4"
    upscale_url = "https://cdn.example.org/bucket/completed-1080p.mp4"
    monkeypatch.setattr(server, "_current_video_link", lambda _row: _async_val(cdn_url))
    monkeypatch.setattr(server, "_auth", lambda auth: {"api_key_hash": "kh1", "api_key_name": "cli"}
                        if auth == "Bearer cli-tok" else (_ for _ in ()).throw(server.HTTPException(401, "bad")))
    monkeypatch.setattr(server.pool, "site_of", lambda _n: "doubao")

    # Completed link-delivered task.
    store.create("video_done_link", "doubao-seedance-2.0-fast", "p", "16:9", 5,
                 account="db1", delivery_policy="link_only", require_unwatermarked=1, api_key_hash="kh1")
    store.update("video_done_link", status="completed", delivery_status="delivered",
                 watermark_status="unwatermarked", video_url=f"{config.PUBLIC_BASE}/v/video_done_link.mp4",
                 video_link=cdn_url, video_link_expires_at=time.time() + 7200)

    # Completed storage-backed task with upscaled URL and deleted local file name.
    store.create("video_done_store", "seedance-2.0-fast", "p", "16:9", 5,
                 account="d1", delivery_policy="link", api_key_hash="kh1")
    store.update("video_done_store", status="completed", delivery_status="delivered",
                 video_url=f"{config.PUBLIC_BASE}/videos/removed_file.mp4",
                 storage_url=storage_url, storage_key="bucket/completed.mp4",
                 upscale_status="completed", upscale_target="1080p", upscale_url=upscale_url)

    cdn_seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cdn_seen.append((str(request.url), {k.lower(): v for k, v in request.headers.items()}))
        if request.headers.get("range") == "bytes=0-3":
            return httpx.Response(206, content=b"mp4!", headers={"Content-Type": "video/mp4", "Content-Range": "bytes 0-3/8"})
        return httpx.Response(200, content=b"mp4bytes", headers={"Content-Type": "video/mp4"})

    async def exercise():
        asgi = httpx.ASGITransport(app=server.app)
        cdn = httpx.MockTransport(handler)

        class SplitTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                if request.url.host == "testserver":
                    return await asgi.handle_async_request(request)
                return cdn.handle_request(request)

        async with httpx.AsyncClient(transport=SplitTransport(), base_url="http://testserver") as client:
            # Admin credential headers must NEVER cause 302 to CDN or object storage.
            for path in (
                "/v/video_done_link.mp4",
                "/v/video_done_store.mp4",
                "/v/video_done_store-1080p.mp4",
                "/videos/removed_file.mp4",
            ):
                blocked = await client.get(path, headers={"X-Admin-Key": "fake-admin"}, follow_redirects=True)
                assert blocked.status_code == 403, path
            assert cdn_seen == []

            # Customer API /v1/videos/{id}/content must reject X-Admin-Key too.
            api_blocked = await client.get(
                "/v1/videos/video_done_link/content",
                headers={"Authorization": "Bearer cli-tok", "X-Admin-Key": "fake-admin"},
                follow_redirects=True,
            )
            assert api_blocked.status_code == 403
            assert cdn_seen == []

            # Normal credential-free /v/ redirect and Range playback continue working.
            ok_range = await client.get("/v/video_done_link.mp4", headers={"Range": "bytes=0-3"}, follow_redirects=True)
            assert ok_range.status_code == 206 and ok_range.content == b"mp4!"
            ok_store = await client.get("/v/video_done_store.mp4", follow_redirects=True)
            assert ok_store.status_code == 200
            ok_up = await client.get("/v/video_done_store-1080p.mp4", follow_redirects=True)
            assert ok_up.status_code == 200
            ok_api = await client.get(
                "/v1/videos/video_done_link/content",
                headers={"Authorization": "Bearer cli-tok"},
                follow_redirects=True,
            )
            assert ok_api.status_code == 200
            for _url, hdrs in cdn_seen:
                assert "x-admin-key" not in hdrs
                assert "authorization" not in hdrs

    _run(exercise())


def test_work_mode_initial_deliver_all_rejects_multiple_candidates_without_expected_vid(monkeypatch):
    from dola_pool.dialogue.generation_errors import OfficialDeliveryError
    from test_work_session import load_agent

    agent = load_agent(monkeypatch)
    delivered: list[str] = []

    session = agent._WorkSession(
        "db1", SimpleNamespace(), None,
        duration=5, model="doubao-seedance-2.0-mini", video_count=1,
        delivery_policy="link_only", require_unwatermarked=True,
    )

    async def fake_deliver(vm_str, _conv):
        delivered.append(vm_str)
        return {"video_url": _official_url(), "delivery": "link"}

    session.deliver = fake_deliver
    v1 = json.dumps({"vid": "v1", "video_duration": 5.0})
    v2 = json.dumps({"vid": "v2", "video_duration": 5.0})

    with pytest.raises(OfficialDeliveryError):
        _run(session.deliver_all([v1, v2], "conv_init_amb"))
    assert delivered == []

    # Duplicate entries referring to the same single vid collapse cleanly and succeed.
    v1_dup = json.dumps({"vid": "v1", "video_duration": 5.0, "extra": 1})
    res = _run(session.deliver_all([v1, v1_dup], "conv_init_dup"))
    assert res["delivery"] == "link" and len(delivered) == 1
