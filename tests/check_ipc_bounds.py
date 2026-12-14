"""IPC 有界行读取验证（P3 加固）。

- 正常多行读取不受影响；
- 超长行在读取阶段被阻断，只消费 limit+1 字符，不整行入内存；
- Worker 收到超长请求回 INVALID 并退出；
- 宿主读线程把超长响应标记为协议故障。
"""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import script_protocol as proto              # noqa: E402
from core.script_process import ProcessWorker           # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


class CountingStream:
    def __init__(self, text: str) -> None:
        self.buf = io.StringIO(text)
        self.read_chars = 0

    def readline(self, size: int = -1) -> str:
        line = self.buf.readline(size)
        self.read_chars += len(line)
        return line


def main() -> int:
    normal = '{"id":1,"cmd":"PING"}\n{"id":2,"cmd":"SHUTDOWN"}\n'
    got = list(proto.iter_lines(io.StringIO(normal)))
    ck("正常多行读取不受影响", len(got) == 2 and '"cmd":"PING"' in got[0],
       str(got)[:120])

    huge = "A" * (proto.MAX_MESSAGE_BYTES + 100) + "\n"
    stream = CountingStream(huge)
    try:
        list(proto.iter_lines(stream, limit=100))
        ck("超长行在读取阶段被拒", False, "未抛 ProtocolError")
    except proto.ProtocolError as exc:
        ck("超长行在读取阶段被拒", "超过长度上限" in str(exc), str(exc))
    ck("超长行只消费 limit+1 字符", stream.read_chars <= 101,
       f"read_chars={stream.read_chars}")

    proc = subprocess.Popen([sys.executable, "-m", "core.script_worker"],
                            cwd=str(ROOT), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, bufsize=1)
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write("A" * (proto.MAX_MESSAGE_BYTES + 50) + "\n")
        proc.stdin.flush()
        reply = json.loads(proc.stdout.readline())
        ck("Worker 对超长请求回 INVALID",
           reply.get("cmd") == "INVALID" and "超过长度上限" in str(reply.get("error")),
           str(reply)[:120])
        ck("Worker 拒绝超长请求后退出", proc.wait(timeout=5) == 2,
           f"exit={proc.poll()}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)

    out: queue.Queue[dict] = queue.Queue()
    ProcessWorker._reader(CountingStream(huge), out)
    frames: list[dict] = []
    while not out.empty():
        frames.append(out.get())
    ck("宿主读线程报告超长协议帧",
       any(f.get("id") == -1 and "超长" in str(f.get("error")) for f in frames),
       str(frames)[:160])

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
