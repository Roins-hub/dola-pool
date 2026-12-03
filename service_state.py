"""服务停止标记。

systemd 停服务时默认把 SIGTERM 同时发给整个进程组：浏览器子进程和 Python 一起被关。
正在进行的页面操作会先报 `net::ERR_ABORTED`、`Target closed` 这类普通异常，早于
asyncio 的任务取消，于是被当成出片失败：任务记失败、换号重提、给账号记错。

收到停止信号后置位。之后浏览器操作抛出的普通异常一律改成 `ServiceStopping`，
它是 `asyncio.CancelledError` 的子类，各层按「任务被中断」处理：已提交的任务
保留原会话、回到队列，重启后接着等；不换号、不记失败、不动账号状态。
"""
from __future__ import annotations

import asyncio
import signal
import threading
from typing import Awaitable, TypeVar

T = TypeVar("T")

_STOPPING = threading.Event()


class ServiceStopping(asyncio.CancelledError):
    """服务停止导致的中断：按任务取消处理。"""


def stopping() -> bool:
    return _STOPPING.is_set()


def mark_stopping() -> None:
    _STOPPING.set()


def reset() -> None:
    """测试用：清除标记。"""
    _STOPPING.clear()


def interruption(exc: BaseException) -> ServiceStopping | None:
    """服务停止期间的普通异常 → 对应的中断；其余情况返回 None。"""
    if not stopping() or not isinstance(exc, Exception):
        return None
    return ServiceStopping(f"服务正在停止，任务中断（{type(exc).__name__}）")


async def guard(awaitable: Awaitable[T]) -> T:
    """等待浏览器/上游操作；服务停止期间它抛的普通异常改成 ServiceStopping。"""
    try:
        return await awaitable
    except Exception as exc:
        stop = interruption(exc)
        if stop is not None:
            raise stop from exc
        raise


def install_signal_marker() -> bool:
    """在现有的 SIGTERM/SIGINT 处理函数（uvicorn 的）前面先置位标记。

    只能在主线程安装；其他线程（如测试客户端）里调用直接跳过。
    """
    if threading.current_thread() is not threading.main_thread():
        return False
    installed = False
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(sig)
        if getattr(previous, "_dola_marks_stopping", False) or not callable(previous):
            continue

        def handler(signum, frame, _previous=previous):
            mark_stopping()
            return _previous(signum, frame)

        handler._dola_marks_stopping = True
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            continue
        installed = True
    return installed
