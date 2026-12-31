"""日线和资金流采集进程共用的退出流程。"""

from multiprocessing import Process
from multiprocessing.connection import Connection
from typing import Any, Protocol


class Worker(Protocol):
    process: Process
    connection: Connection


def stop_worker(worker: Worker, *, graceful: bool = False) -> None:
    try:
        if graceful and worker.process.is_alive():
            try:
                worker.connection.send(None)
                worker.process.join(timeout=2)
            except (BrokenPipeError, EOFError, OSError, ValueError):
                pass
        if worker.process.is_alive():
            worker.process.terminate()
            worker.process.join(timeout=1)
        if worker.process.is_alive():
            worker.process.kill()
            worker.process.join(timeout=1)
    finally:
        worker.connection.close()


def poll_result(worker: Worker, label: str) -> tuple[str, Any, str | None, bool] | None:
    """返回结果及是否需更换进程。仅在任务尚未结束时返回 None。"""
    try:
        if not worker.connection.poll():
            if worker.process.is_alive():
                return None
            # 进程可能在第一次 poll 后写入结果并退出。
            if not worker.connection.poll(0.05):
                raise EOFError
        outcome, payload, error = worker.connection.recv()
        return outcome, payload, error, not worker.process.is_alive()
    except (EOFError, OSError, ValueError) as exc:
        # Windows 的 poll 可能先于退出码可见时抛出 BrokenPipeError。
        worker.process.join(timeout=0.2)
        code = worker.process.exitcode
        error = f"{type(exc).__name__}: {exc}"
        if code is not None:
            error = f"RuntimeError: {label}进程异常退出（exitcode={code}）"
        return "error", None, error, True
