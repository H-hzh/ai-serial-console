"""Phase 1：脚本 Worker 进程基础设施验证。

只测新增的 script_protocol / script_worker / script_process 三层，
**不接入 ScriptEngine**，因此本脚本的通过不代表业务路径已迁移。

覆盖：协议往返、类型边界、超时 kill、崩溃 EOF、协议错、重建、无孤儿。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import script_protocol as proto                    # noqa: E402
from core.script_process import (                            # noqa: E402
    ProcessWorker, ProtocolFault, RemoteScriptError, WorkerFault, WorkerTimeout,
)

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


SIMPLE = (
    "def parse(raw):\n"
    "    return {'len': len(raw), 'hex': hexs(raw[:2], True), 'b': b'\\x01\\x02'}\n"
    "def render(fields, raw):\n"
    "    return 'len=%d' % fields['len']\n"
    "def render_html(fields):\n"
    "    return '<b>%d</b>' % fields['len']\n"
)


def main() -> int:
    # ---- 1. 协议边界（单元） ----
    try:
        proto.loads("{")
        ck("非法 JSON 被拒绝", False, "没有抛错")
    except proto.ProtocolError:
        ck("非法 JSON 被拒绝", True)
    for label, msg in [
        ("缺 request_id", '{"cmd":"PING"}'),
        ("非对象消息", '[{"id":1,"cmd":"PING"}]'),
        ("request_id 为负数", '{"id":-1,"cmd":"PING"}'),
    ]:
        try:
            proto.loads(msg)
            ck(label, False, "没有抛错")
        except proto.ProtocolError:
            ck(label, True)
    try:
        proto.dumps({"id": 1, "cmd": "PING", "x": object()})
        ck("不支持类型明确拒绝，不 str 降级", False, "没有抛错")
    except proto.SerializationError as exc:
        ck("不支持类型明确拒绝，不 str 降级", "不支持的 IPC 类型" in str(exc), str(exc))
    try:
        proto.dumps({"id": 1, "cmd": "PING", "x": "a" * proto.MAX_MESSAGE_BYTES})
        ck("递归大小预算拒绝超大消息", False, "没有抛错")
    except proto.SerializationError:
        ck("递归大小预算拒绝超大消息", True)
    tagged = proto.loads(proto.dumps({"id": 1, "cmd": "P", "v": b"\x00\xff"}))
    ck("bytes 标记往返还原", tagged["v"] == b"\x00\xff", repr(tagged["v"]))

    # ---- 2. 基本命令往返 ----
    w = ProcessWorker(ROOT, timeout_ms=1000)
    try:
        ping = w.call("PING")
        ck("PING 在子进程执行", ping.get("pong") is True and isinstance(ping.get("pid"), int),
           str(ping))
        ck("未 LOAD 时按需启动，启动后有 pid", w.pid is not None and w.health()["running"])
        loaded = w.call("LOAD", code=SIMPLE)
        ck("LOAD 返回能力与告警", loaded["caps"] == {
            "parse": True, "render": True, "render_html": True}
           and isinstance(loaded["warnings"], list), str(loaded))
        got = w.call("PARSE", raw="EFEF01020304")
        ck("PARSE 返回结构化字段", got["len"] == 6 and got["hex"] == "EF EF", str(got))
        ck("bytes 字段跨进程还原", got["b"] == b"\x01\x02", repr(got["b"]))
        ck("RENDER 在子进程执行", w.call("RENDER", fields=got, raw="EFEF") == "len=6")
        ck("RENDER_HTML 在子进程执行",
           w.call("RENDER_HTML", fields=got) == "<b>6</b>")
        no_html = w.call("LOAD", code="def parse(raw):\n    return None\n")
        ck("缺 render_html 时能力为 False", no_html["caps"]["render_html"] is False)
        ck("RENDER_HTML 未实现返回 None", w.call("RENDER_HTML", fields={}) is None)
    finally:
        w.shutdown()

    # ---- 3. 脚本错误与序列化错误 ----
    w = ProcessWorker(ROOT, timeout_ms=1000)
    try:
        try:
            w.call("LOAD", code="x = 1\n")
            ck("缺 parse 的脚本被拒绝", False, "没有抛错")
        except RemoteScriptError as exc:
            ck("缺 parse 的脚本被拒绝", "parse" in str(exc), str(exc))
        w.call("LOAD", code="def parse(raw):\n    return {'s': {1, 2}}\n")
        try:
            w.call("PARSE", raw="AA")
            ck("返回 set 不静默降级为字符串", False, "没有抛错")
        except RemoteScriptError as exc:
            ck("返回 set 不静默降级为字符串", "不支持的 IPC 类型" in str(exc), str(exc))
        w.call("LOAD", code="def parse(raw):\n    return 'a' * 300000\n")
        try:
            w.call("PARSE", raw="AA")
            ck("超大返回值被拒绝", False, "没有抛错")
        except RemoteScriptError as exc:
            ck("超大返回值被拒绝", "超过" in str(exc), str(exc)[:80])
        ck("脚本报错后 Worker 仍可用", w.call("PING")["pong"] is True)
    finally:
        w.shutdown()

    # ---- 4. 主进程不执行用户代码（顶层死循环） ----
    w = ProcessWorker(ROOT, timeout_ms=300)
    try:
        t0 = time.time()
        try:
            w.call("LOAD", code="def parse(raw):\n    return None\nwhile True:\n    pass\n")
            ck("顶层死循环在超时内被 kill", False, "没有抛错")
        except WorkerTimeout:
            ck("顶层死循环在超时内被 kill", time.time() - t0 < 1.5,
               f"{time.time() - t0:.3f}s")
        ck("死循环后宿主仍存活且 Worker 进入故障态", w.broken is not None, str(w.broken))
    finally:
        w.shutdown()

    # ---- 5. 崩溃 / 协议错 / 重建 ----
    w = ProcessWorker(ROOT, timeout_ms=800)
    crash_pid = 0
    try:
        w.call("LOAD", code=SIMPLE)
        ping = w.call("PING")
        crash_pid = ping["pid"]
        w._proc.kill()                          # 模拟 os._exit / C 扩展崩溃
        w._proc.wait(timeout=3)
        try:
            w.call("PING")
            ck("Worker 崩溃被识别为 EOF 故障", False, "没有抛错")
        except WorkerFault as exc:
            ck("Worker 崩溃被识别为 EOF 故障", "EOF" in str(exc), str(exc))
        ck("崩溃后宿主存活", True)
        w.restart()
        w.call("LOAD", code=SIMPLE)
        ck("重建一次后恢复解析", w.call("PARSE", raw="ABCD")["len"] == 2)
        ck("重建次数被记录", w.rebuilds == 1, str(w.rebuilds))
    finally:
        w.shutdown()
    if crash_pid:
        ck("崩溃的 Worker 不留活进程", not alive(crash_pid), str(crash_pid))

    w = ProcessWorker(ROOT, timeout_ms=800)
    try:
        w.start()
        w._queue.put({"id": 9999, "cmd": "PING", "ok": True, "value": {}})
        try:
            w.call("PING")
            ck("request_id 不匹配判定为协议故障", False, "没有抛错")
        except ProtocolFault as exc:
            ck("request_id 不匹配判定为协议故障", "不匹配" in str(exc), str(exc))
    finally:
        w.shutdown()

    # ---- 6. SHUTDOWN 无孤儿 ----
    w = ProcessWorker(ROOT, timeout_ms=800)
    w.start()
    child = w.call("PING")["pid"]
    w.shutdown()
    ck("SHUTDOWN 后进程已退出", w.health()["running"] is False)
    ck("SHUTDOWN 不留孤儿进程", not alive(child), str(child))

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
