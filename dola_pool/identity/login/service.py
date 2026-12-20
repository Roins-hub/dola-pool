"""共享登录任务编排。外部 API 保留 running/success/failed，phase 描述细分进度。"""
import asyncio
import os
import time
from pathlib import Path

from dola_pool.network.account_transport import redact_error

from .interaction import LoginCancelled, LoginControl, LoginTimeout
from .models import LoginActions, LoginRequest
from .registry import LoginRegistry, Provider


class LoginService:
    def __init__(self, registry: LoginRegistry, actions: LoginActions, *, pool, jobs, controls,
                 tasks, semaphore, holder):
        self.registry = registry
        self.actions = actions
        self.pool = pool
        self.jobs = jobs
        self.controls = controls
        self.tasks = tasks
        self.semaphore = semaphore
        self.holder = holder

    def prepare(self, body: LoginRequest) -> tuple[LoginRequest, Provider]:
        req = self.registry.normalize(body)
        provider = self.registry.resolve(req.site, req.login_method)
        provider.validate(req)
        if provider.requires_proxy and not req.proxy_id and not self.actions.get_proxy(req.name):
            raise ValueError(f"{provider.label}需要选择一个已启用的账号代理")
        return req, provider

    def start(self, req: LoginRequest, provider: Provider) -> asyncio.Task:
        if self.jobs.get(req.name, {}).get("status") == "running":
            raise ValueError("账号已经在添加中")
        self.jobs[req.name] = {
            "kind": "add", "site": req.site, "method": provider.key,
            "proxy_id": req.proxy_id,  # 失败时临时绑定可能已回滚，重试仍需原选择。
            "source": provider.source, "email": req.email, "label": provider.label,
            "status": "running", "phase": "pending", "stage": "排队中",
            "cancellable": provider.cancellable, "retryable": provider.save_credentials,
            "error": "", "started_at": time.time(),
        }

        task = asyncio.create_task(self.run(req, provider))
        self.tasks[req.name] = task
        return task

    async def execute(self, req: LoginRequest, provider: Provider, control: LoginControl):
        """调用者持有加号锁。批量登录也可在自己的队列中复用。"""
        name = req.name
        bind = req.proxy_id and provider.bind_before_login
        previous = self.actions.get_proxy(name) if bind else None
        try:
            if bind:
                await asyncio.to_thread(self.actions.bind_proxy, name, req.proxy_id)
            proxy_snapshot = None
            if self.actions.record_login_environment:
                from dola_pool.network import proxy_store
                # This is a short local SQLite read. Keeping it synchronous avoids inserting
                # an extra event-loop yield before an interactive login challenge is published.
                if provider.bind_before_login:
                    proxy_snapshot = proxy_store.proxy_snapshot_for(name)
                    control.update(login_proxy_name=proxy_snapshot["proxy_name"])
            result = await provider.run(req, control, self.actions)
            # Cookie 导入由 provider 在验证前自行绑定，不能使用导入前的默认网络快照。
            if result.verified and self.actions.record_login_environment and not provider.bind_before_login:
                proxy_snapshot = proxy_store.proxy_snapshot_for(name)
                control.update(login_proxy_name=proxy_snapshot["proxy_name"])
            if result.verified and self.actions.record_login_environment and proxy_snapshot is not None:
                proxy_snapshot.pop("proxy_endpoint", None)
                browser = "Patchright + Chromium"
                if provider.key == "qr" and req.site == "doubao" and os.getenv(
                        "DOLA_DOUBAO_CLOAK_LOGIN", "0") == "1":
                    browser = "CloakBrowser"
                record = {"account": name, "site": req.site or "", "method": provider.key,
                          "browser": browser, **proxy_snapshot, "logged_in_at": time.time()}
                try:
                    await asyncio.to_thread(self.actions.record_login_environment, **record)
                except Exception as exc:
                    # Diagnostics must never turn a successful upstream login into a failed job.
                    print(f"[{name}] 登录环境记录未保存（{type(exc).__name__}）", flush=True)
        except (Exception, asyncio.CancelledError):
            if bind and not (Path("accounts") / name).exists():
                await asyncio.to_thread(self.actions.set_proxy, name, previous["id"] if previous else None)
            raise
        control.stage("保存账号", "saving")
        self.pool.ensure_account(name)
        self.pool.set_email(name, req.email)
        self.pool.set_source(name, result.source)
        self.pool.set_login_status(name, result.verified)
        return result

    async def run(self, req: LoginRequest, provider: Provider):
        name = req.name
        job = self.jobs[name]
        control = LoginControl(job.update)
        self.controls[name] = control
        try:
            if self.semaphore.locked():
                control.stage("排队中：前面还有 " + (self.holder["what"] or "其他加号任务"), "pending")
            async with self.semaphore:
                self.holder["what"] = f"{name} 加号"
                try:
                    control.stage("准备登录环境", "initializing")
                    result = await self.execute(req, provider, control)
                finally:
                    self.holder["what"] = ""
            job.update(status="success", phase="success", verified=result.verified)
        except asyncio.CancelledError:
            job.update(status="cancelled", phase="cancelled")
            raise
        except LoginCancelled:
            job.update(status="cancelled", phase="cancelled")
        except LoginTimeout as exc:
            job.update(status="failed", phase="timeout", error=str(exc))
        except Exception as exc:
            message = redact_error(exc)
            for secret in (req.password, req.totp, req.cookies):
                if secret:
                    message = message.replace(secret, "[REDACTED]")
            job.update(status="failed", phase="failed", error=message[:300])
        finally:
            control.clear()
            job.update(cancellable=False, stage="", finished_at=time.time())
            if self.controls.get(name) is control:
                self.controls.pop(name)
            self._finish(name, job, asyncio.current_task())

    def _finish(self, name, job, task):
        if self.tasks.get(name) is task:
            self.tasks.pop(name, None)
        if job.get("phase") == "cancelled" and self.jobs.get(name) is job:
            self.jobs.pop(name)

    def answer(self, name: str, challenge_id: str, code: str, *, age_confirmed: bool = False):
        control = self.controls.get(name)
        if not control or self.jobs.get(name, {}).get("status") != "running":
            raise ValueError("登录已结束，请刷新账号列表")
        control.submit(challenge_id, code, age_confirmed=age_confirmed)

    def refresh_qr(self, name: str):
        control = self.controls.get(name)
        job = self.jobs.get(name, {})
        if not control or job.get("status") != "running" or job.get("method") != "qr":
            raise ValueError("扫码登录已结束，请刷新账号列表")
        control.request_refresh()

    async def cancel(self, name: str):
        task = self.tasks.get(name)
        job = self.jobs.get(name, {})
        if not task or task.done() or not job.get("cancellable") or job.get("phase") == "initializing":
            raise ValueError("当前阶段无法取消，请刷新登录进度")
        job["cancellable"] = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # 协程可能在尚未执行第一行时就被取消。
            if self.tasks.get(name) is task:
                job.update(status="cancelled", phase="cancelled", stage="", challenge=None,
                           cancellable=False, finished_at=time.time())
                self._finish(name, job, task)
