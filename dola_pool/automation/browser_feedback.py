"""Forward browser-originated assistant replies and progress to task callbacks."""
import asyncio
import inspect
import time
from urllib.parse import urlsplit


def emit(on_poll, *, note=None, progress=None, wait_seconds=None):
    if not on_poll:
        return
    if note and wait_seconds is None:
        from dola_pool.dialogue.upstream_reply import wait_seconds_from_reply
        wait_seconds = wait_seconds_from_reply(note) or None   # Dola 原话里的「N 分後 / 约 N 分钟」
    fields = {k: v for k, v in {"note": note, "progress": progress,
                                "wait_seconds": wait_seconds}.items() if v}
    params = inspect.signature(on_poll).parameters
    if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
        fields = {k: v for k, v in fields.items() if k in params}
    on_poll(time.time(), **fields)


def is_completion(url):
    parts = urlsplit(url)
    return parts.hostname in ("dola.com", "www.dola.com") and parts.path == "/chat/completion"


def stream_outcome(text):
    """读一次 /chat/completion 返回体：("acked", "") / ("failed", 原因) / ("unknown", "")。"""
    import json
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            code = data.get("code", data.get("error_code"))
            if code not in (None, 0, "0"):
                msg = data.get("msg") or data.get("message") or data.get("error_msg") or ""
                return "failed", f"dola 返回错误 {code}{('：' + str(msg)[:120]) if msg else ''}"
    error = ""
    for chunk in text.replace("\r\n", "\n").split("\n\n"):
        kind, lines = "message", []
        for line in chunk.splitlines():
            if line.startswith("event:"):
                kind = line[6:].strip()
            elif line.startswith("data:"):
                lines.append(line[5:].lstrip())
        try:
            payload = json.loads("\n".join(lines)) if lines else None
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            continue
        if kind == "SSE_ACK":
            meta = payload.get("ack_client_meta")
            if isinstance(meta, dict) and meta.get("conversation_id"):
                return "acked", ""
        if kind == "STREAM_ERROR" or payload.get("error_code") or payload.get("error_msg"):
            code = payload.get("error_code") or payload.get("code") or ""
            msg = payload.get("error_msg") or payload.get("message") or ""
            error = error or f"dola 返回错误 {code}{('：' + str(msg)[:120]) if msg else ''}".strip()
    return ("failed", error) if error else ("unknown", "")


class BrowserReplies:
    def __init__(self, page, on_poll):
        self.page, self.on_poll = page, on_poll
        self.tasks = set()
        self.last_note = ""
        self.last_explicit_error = ""
        self.last_explicit_error_kind = ""
        self.callback = self.on_response
        # 每条生成请求（/chat/completion）的结局：pending / streaming / acked / failed。
        # 只有「全部明确失败」才能断定消息没发出去，可以安全换号。
        self.sends: dict[int, dict] = {}
        self.listeners = (("request", self.on_request), ("requestfailed", self.on_request_failed),
                          ("response", self.callback))

    def start(self):
        for event, handler in self.listeners:
            self.page.on(event, handler)

    def _record(self, request):
        return self.sends.setdefault(id(request), {"state": "pending", "why": ""})

    def on_request(self, request):
        if is_completion(request.url) and getattr(request, "method", "POST") == "POST":
            self._record(request)

    def on_request_failed(self, request):
        if not is_completion(request.url):
            return
        failure = getattr(request, "failure", None)
        if callable(failure):
            failure = failure()
        record = self._record(request)
        if record["state"] != "acked":
            record.update(state="failed", why=f"请求未送达（{failure or '网络错误'}）")

    def on_response(self, response):
        if not is_completion(response.url):
            return
        request = getattr(response, "request", None)
        if request is not None and getattr(request, "method", "POST") == "POST":
            record = self._record(request)
            status = getattr(response, "status", 200)
            if status != 200:
                record.update(state="failed", why=f"HTTP {status}")
                if status in (401, 403, 429):
                    self.last_explicit_error = f"HTTP {status}"
                    self.last_explicit_error_kind = "rejected"
                elif status >= 500:
                    record["state"] = "unknown"
            elif record["state"] == "pending":
                record["state"] = "streaming"
        task = asyncio.create_task(self.read(response))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def read(self, response):
        try:
            from dola_pool.automation.browser_hello_probe import reply_from_sse
            async with asyncio.timeout(120):
                body = await response.body()
            if len(body) > 2 * 1024 * 1024:
                return
            text = body.decode("utf-8", errors="replace")
            request = getattr(response, "request", None)
            if request is not None and id(request) in self.sends:
                record = self.sends[id(request)]
                outcome, why = stream_outcome(text)
                if outcome == "acked":
                    record.update(state="acked", why="")
                elif outcome == "failed" and record["state"] != "acked":
                    record.update(state="failed", why=why)
                    if why.startswith("dola 返回错误 "):
                        self.last_explicit_error = why
                        self.last_explicit_error_kind = "rejected"
                    elif why.startswith("dola 返回错误 HTTP ") and any(
                            code in why for code in ("401", "403", "429")):
                        self.last_explicit_error = why.split("：", 1)[0]
                        self.last_explicit_error_kind = "rejected"
                    elif "HTTP 500" in why or "HTTP 502" in why or "HTTP 503" in why:
                        record["state"] = "unknown"
            note = reply_from_sse(text)[:4000]
            if note and note != self.last_note:
                self.last_note = note
                emit(self.on_poll, note=note)
        except Exception:
            # Polling still supplies notes if a stream could not be read.
            pass

    async def unsent_reason(self, settle_seconds=3.0):
        """消息确定没发出去时返回原因，否则 None（结果不确定时不许换号，防止重复出片）。

        确定没发出去 = 浏览器根本没发生成请求，或每一条生成请求都明确失败
        （网络失败 / 非 200 / 流里只有报错、没有带会话 ID 的回执）。
        """
        pending = [t for t in self.tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=settle_seconds)
        if not self.sends:
            return "浏览器没有发出生成请求"
        records = list(self.sends.values())
        if all(r["state"] == "failed" for r in records):
            reasons = list(dict.fromkeys(r["why"] for r in records if r["why"]))
            return "；".join(reasons) or "生成请求失败"
        return None

    async def settle(self, seconds=2.0):
        """Wait briefly for in-flight completion responses before classifying a logout."""
        pending = [task for task in self.tasks if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=seconds)

    def acknowledged(self):
        return any(record["state"] == "acked" for record in self.sends.values())

    async def close(self):
        for event, handler in self.listeners:
            self.page.remove_listener(event, handler)
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
