"""ProcessWorker：宿主侧的脚本子进程代理。

生命周期绑定在 ScriptEngine 上（不在 App 里另建进程管理器）：

- 按需启动：没有激活脚本时不创建子进程。
- 单请求单 request_id；响应 id / cmd 不匹配即判定 Worker 故障。
- 读 stdout 用独立 daemon 线程 + queue，跨平台可靠（Windows 的 select 不能用于管道）。
- 超时 kill 整个进程，避免 C 扩展死循环卡住 GUI；kill 后进入 broken 态，
  必须由上层显式 restart()（重建次数上限由上层控制）。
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
    def __init__(self, root_dir: Path, timeout_ms: int = 500) -> None:
        self.root = Path(root_dir).resolve()
        self.timeout_s = max(0.05, timeout_ms / 1000.0)
        self.rebuilds = 0
        self._proc: subprocess.Popen[str] | None = None
        self._queue: queue.Queue[dict] = queue.Queue()
        self._next_id = 1
        self._broken: str | None = None
        self._lock = threading.RLock()
        atexit.register(self.shutdown)

    # ---------- 状态 ----------
    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def broken(self) -> str | None:
        return self._broken

    def health(self) -> dict:
        return {"pid": self.pid, "broken": self._broken, "rebuilds": self.rebuilds,
                "running": self._proc is not None and self._proc.poll() is None}

    # ---------- 生命周期 ----------
    def start(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and not self._broken:
                return
            self._stop_proc()
            cmd = [sys.executable, "-m", "core.script_worker"]
            self._proc = subprocess.Popen(
                cmd, cwd=str(self.root),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                text=True, encoding="utf-8", bufsize=1,
            )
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
        with self._lock:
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
            for line in stream:
                try:
                    out.put(proto.loads(line))
                except proto.ProtocolError as exc:
                    out.put({"id": -1, "cmd": "INVALID", "ok": False,
                             "error": f"Worker 返回非法协议帧: {exc}"})
                    return
        except (OSError, ValueError) as exc:
            out.put({"id": -1, "cmd": "EOF", "ok": False,
                     "error": f"读取 Worker 失败: {exc}"})
        finally:
            out.put({"id": -1, "cmd": "EOF", "ok": False, "error": "Worker EOF"})

    def _kill(self, reason: str) -> None:
        self._broken = reason
        self._stop_proc()

    def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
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
