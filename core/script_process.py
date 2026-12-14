"""ProcessWorker：宿主侧的脚本子进程代理。

生命周期绑定在 ScriptEngine 上（不在 App 里另建进程管理器）：

- 按需启动：没有激活脚本时不创建子进程。
- 单请求单 request_id；响应 id / cmd 不匹配即判定 Worker 故障。
- 读 stdout 用独立 daemon 线程 + queue，跨平台可靠（Windows 的 select 不能用于管道）。
- 超时终止整个 Job（Windows Job Object）或进程，避免 C 扩展死循环卡住 GUI；
  kill 后进入 broken 态，必须由上层显式 restart()（重建次数上限由上层控制）。
- Job Object 附带内存上限、CPU 硬上限与 KILL_ON_JOB_CLOSE；用户脚本派生的
  孙进程一并清理。不可用时显式降级并在 health() 里写明原因。
- atexit 兜底关闭，进程退出不留孤儿。
"""

from __future__ import annotations

import atexit
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import script_protocol as proto
from .script_job import JobError, JobLimits, NullJobGuard, create_job_guard


class WorkerFault(RuntimeError):
    """Worker 进程级故障（EOF / 崩溃 / 写入失败 / 协议错）。"""


class WorkerTimeout(WorkerFault):
    """单请求超时，进程已被 kill。"""


class ProtocolFault(WorkerFault):
    """Worker 响应违反协议（非法 JSON / id 或 cmd 不匹配）。"""


class RemoteScriptError(RuntimeError):
    """用户脚本在 Worker 内抛出的异常。"""

    def __init__(self, message: str, trace: str = "") -> None:
        super().__init__(message)
        self.trace = trace


class ProcessWorker:
    def __init__(self, root_dir: Path, timeout_ms: int = 500,
                 limits: JobLimits | None = None) -> None:
        self.root = Path(root_dir).resolve()
        self.timeout_s = max(0.05, timeout_ms / 1000.0)
        self.limits = (limits or JobLimits.from_env()).normalized()
        self.rebuilds = 0
        self._proc: subprocess.Popen[str] | None = None
        self._job: Any = None
        self._limit_error: str | None = None
        self._queue: queue.Queue[dict] = queue.Queue()
        self._next_id = 1
        self._broken: str | None = None
        self._lock = threading.RLock()
        self._closed = False
        atexit.register(self.shutdown)

    # ---------- 状态 ----------
    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def broken(self) -> str | None:
        return self._broken

    def health(self) -> dict:
        job = self._job.describe() if self._job is not None else None
        if job is not None and self._limit_error:
            job = dict(job)
            job["reason"] = self._limit_error
            if job.get("status") != "inactive":     # inactive 是平台/配置级降级，不改语义
                job["status"] = "degraded"
        return {"pid": self.pid, "broken": self._broken, "rebuilds": self.rebuilds,
                "running": self._proc is not None and self._proc.poll() is None,
                "job": job}

    # ---------- 生命周期 ----------
    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise WorkerFault("Worker 已关闭，不能再启动")
            if self._proc is not None and self._proc.poll() is None and not self._broken:
                return
            self._stop_proc()
            cmd = [sys.executable, "-m", "core.script_worker"]
            proc = subprocess.Popen(
                cmd, cwd=str(self.root),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                text=True, encoding="utf-8", bufsize=1,
            )
            self._proc = proc
            guard: Any = None
            try:
                guard = create_job_guard(self.limits)
                guard.assign(proc)
            except JobError as exc:
                # strict 模式拒绝裸跑；兼容模式降级为无 OS 护栏，
                # 进程继续工作并在 health() 里显式写明原因。
                if guard is not None:
                    guard.close()
                if self.limits.required:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.4)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    self._proc = None
                    raise
                self._job = NullJobGuard(self.limits, f"Job 关联失败: {exc}")
                self._limit_error = f"Job 关联失败: {exc}"
            else:
                self._job = guard
                # 部分限制失败时 guard 已标 degraded；同步到 health 顶层，
                # 避免只看 status=running 误以为护栏完整。
                self._limit_error = getattr(guard, "degraded_reason", None)
            self._queue = queue.Queue()
            self._broken = None
            threading.Thread(target=self._reader,
                             args=(self._proc.stdout, self._queue),
                             name="script-worker-reader", daemon=True).start()

    def restart(self) -> None:
        """显式重建（上层限制次数），返回后调用方必须重新 LOAD。"""
        with self._lock:
            self.rebuilds += 1
            self._stop_proc()
            self._broken = None
            self.start()

    def shutdown(self) -> None:
        """幂等关闭；主动注销 atexit，避免 validate 等临时 Worker 累积回调。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                atexit.unregister(self.shutdown)
            except (AttributeError, ValueError):   # pragma: no cover - 老 Python 兜底
                pass
            proc = self._proc
            if proc is not None and proc.poll() is None and not self._broken:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(proto.dumps(
                        {"id": self._next_id, "cmd": "SHUTDOWN"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=0.4)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    pass
            self._stop_proc()

    # ---------- 调用 ----------
    def call(self, cmd: str, **kwargs: Any) -> Any:
        timeout = float(kwargs.pop("timeout_s", self.timeout_s))
        with self._lock:
            # 只做首次按需启动。进程死亡后绝不在这里自动重启——重建次数上限
            # 必须由上层 ScriptEngine 控制，否则崩溃会触发无限重启。
            if self._broken:
                raise WorkerFault(f"Worker 已故障: {self._broken}")
            if self._proc is None:
                self.start()
            elif self._proc.poll() is not None:
                self._broken = "Worker 进程已退出（EOF）"
                raise WorkerFault(self._broken)
            assert self._proc is not None and self._proc.stdin is not None
            rid = self._next_id
            self._next_id += 1
            try:
                text = proto.dumps({"id": rid, "cmd": cmd, **kwargs})
            except proto.SerializationError as exc:
                raise ProtocolFault(f"请求无法序列化: {exc}") from exc
            try:
                self._proc.stdin.write(text + "\n")
                self._proc.stdin.flush()
            except (OSError, ValueError) as exc:
                self._kill(f"写入 Worker 失败: {exc}")
                raise WorkerFault(f"写入 Worker 失败: {exc}") from exc

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._kill(f"请求 {cmd} 超时（{timeout:.3f}s）")
                    raise WorkerTimeout(f"请求 {cmd} 超时（{timeout:.3f}s）")
                try:
                    resp = self._queue.get(timeout=remaining)
                except queue.Empty:
                    self._kill(f"请求 {cmd} 超时（{timeout:.3f}s）")
                    raise WorkerTimeout(f"请求 {cmd} 超时（{timeout:.3f}s）")
                if resp.get("id") == -1:
                    self._broken = str(resp.get("error") or "Worker EOF")
                    raise WorkerFault(self._broken)
                if resp.get("id") != rid:
                    self._broken = (f"request_id 不匹配: 期望 {rid}，"
                                    f"收到 {resp.get('id')}")
                    raise ProtocolFault(self._broken)
                if resp.get("cmd") != cmd:
                    self._broken = (f"响应 cmd 不匹配: 期望 {cmd}，"
                                    f"收到 {resp.get('cmd')}")
                    raise ProtocolFault(self._broken)
                if not resp.get("ok"):
                    raise RemoteScriptError(str(resp.get("error") or "Worker 执行失败"),
                                            str(resp.get("trace") or ""))
                return resp.get("value")

    # ---------- 内部 ----------
    @staticmethod
    def _reader(stream: Any, out: queue.Queue[dict]) -> None:
        try:
            for line in proto.iter_lines(stream):
                try:
                    out.put(proto.loads(line))
                except proto.ProtocolError as exc:
                    out.put({"id": -1, "cmd": "INVALID", "ok": False,
                             "error": f"Worker 返回非法协议帧: {exc}"})
                    return
        except proto.ProtocolError as exc:          # 超长行：读取阶段就阻断
            out.put({"id": -1, "cmd": "INVALID", "ok": False,
                     "error": f"Worker 返回超长协议帧: {exc}"})
        except (OSError, ValueError) as exc:
            out.put({"id": -1, "cmd": "EOF", "ok": False,
                     "error": f"读取 Worker 失败: {exc}"})
        finally:
            out.put({"id": -1, "cmd": "EOF", "ok": False, "error": "Worker EOF"})

    def _kill(self, reason: str) -> None:
        self._broken = reason
        self._stop_proc()

    def _stop_proc(self) -> None:
        proc, job = self._proc, self._job
        self._proc, self._job = None, None
        try:
            if job is not None:
                job.terminate()          # 连同孙进程一起终止
            if proc is None:
                return
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=0.4)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=0.4)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            if job is not None:
                # KILL_ON_JOB_CLOSE：关闭句柄兜底清理任何残留后代。
                job.close()
