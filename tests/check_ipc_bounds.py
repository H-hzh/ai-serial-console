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


def make_msg(target_bytes: int, fill: str = "A") -> str:
    """构造字节数恰为 target_bytes 的合法 JSON 消息（ASCII 填充）。"""
    head = '{"id":1,"cmd":"PING","v":"'
    tail = '"}'
    pad = fill * (target_bytes - len(head) - len(tail))
    msg = head + pad + tail
    assert len(msg.encode("utf-8")) == target_bytes
    return msg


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

    # ---- 精确边界（审查报告 P3） ----
    MAX = proto.MAX_MESSAGE_BYTES

    # 边界 1：正好达到最大字节数（消息体本身 = MAX，无换行）应被接受。
    exact = make_msg(MAX)
    try:
        parsed = proto.loads(exact)
        ck("正好 MAX 字节的消息被接受",
           parsed.get("cmd") == "PING" and len(exact.encode("utf-8")) == MAX)
    except proto.ProtocolError as exc:
        ck("正好 MAX 字节的消息被接受", False, str(exc))

    # 边界 2：MAX+1 字节且末尾带换行——换行是分隔符不计入消息，
    # 但消息体本身超 1 字节，必须被拒。
    over_with_nl = make_msg(MAX + 1) + "\n"
    try:
        proto.loads(over_with_nl)
        ck("MAX+1 字节（末尾换行）被拒", False, "未抛 ProtocolError")
    except proto.MessageTooLarge:
        ck("MAX+1 字节（末尾换行）被拒", True)
    except proto.ProtocolError as exc:
        ck("MAX+1 字节（末尾换行）被拒", True, f"子类: {type(exc).__name__}")

    # 边界 3：多字节 UTF-8——字符数未超限但字节数超限，必须按字节判拒。
    fill_cn = "中"                      # UTF-8 每字 3 字节
    head = '{"id":1,"cmd":"PING","v":"'
    tail = '"}'
    n_cn = (MAX - len(head) - len(tail)) // 3 + 2   # 字符数远小于 MAX，字节数超 MAX
    cn_msg = head + fill_cn * n_cn + tail
    ck("多字节消息字符数未超但字节数超",
       len(cn_msg) < MAX and len(cn_msg.encode("utf-8")) > MAX,
       f"chars={len(cn_msg)} bytes={len(cn_msg.encode('utf-8'))}")
    try:
        proto.loads(cn_msg)
        ck("多字节 UTF-8 按字节超限被拒", False, "未抛 ProtocolError")
    except proto.MessageTooLarge:
        ck("多字节 UTF-8 按字节超限被拒", True)
    except proto.ProtocolError as exc:
        ck("多字节 UTF-8 按字节超限被拒", True, f"子类: {type(exc).__name__}")

    # 边界 4：超长消息后继续发正常消息——Worker 必须在超长处退出，
    # 后续正常请求不应被处理。
    proc2 = subprocess.Popen([sys.executable, "-m", "core.script_worker"],
                             cwd=str(ROOT), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, bufsize=1)
    try:
        assert proc2.stdin is not None and proc2.stdout is not None
        proc2.stdin.write(cn_msg + "\n")     # 字节超限（末尾带换行）
        proc2.stdin.flush()
        reply2 = json.loads(proc2.stdout.readline())
        ck("字节超限（末尾换行）回 INVALID",
           reply2.get("cmd") == "INVALID" and "上限" in str(reply2.get("error")),
           str(reply2)[:120])
        ck("字节超限后 Worker 退出", proc2.wait(timeout=5) == 2,
           f"exit={proc2.poll()}")
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=3)

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
