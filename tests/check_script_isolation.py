"""Phase 2：验证「主进程永不执行用户脚本」的架构边界。

覆盖审查报告验收项：
- activate/create/validate/parse/render/render_html 主进程零 exec；
- render / render_html 死循环不阻塞 GUI 线程；
- validate 用临时 Worker，不污染已激活脚本；
- Worker 崩溃只影响本会话，另一会话继续工作；
- 崩溃后重建一次并恢复，或安全停用；
- 进程退出不留孤儿；
- 热重载重启 Worker 并清掉模块级脏状态；
- 跨进程解析性能 P50/P95/P99（2000 帧）。
"""

from __future__ import annotations

import builtins
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.scripts import ScriptEngine                    # noqa: E402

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


def code_with(src: str) -> str:
    """Python 源码文本，避免 here-doc / JSON 转义干扰。"""
    return src


PARSE_ONLY = code_with(
    "def parse(raw):\n"
    "    return {'len': len(raw), 'head': hexs(raw[:2], True)}\n"
)
RENDER_HANG = code_with(
    "def parse(raw):\n"
    "    return {'len': len(raw)}\n"
    "def render(fields):\n"
    "    while True:\n"
    "        pass\n"
)
HTML_HANG = code_with(
    "def parse(raw):\n"
    "    return {'len': len(raw)}\n"
    "def render_html(fields):\n"
    "    while True:\n"
    "        pass\n"
)
COUNTER = code_with(
    "counter = 0\n"
    "def parse(raw):\n"
    "    global counter\n"
    "    counter += 1\n"
    "    return {'counter': counter}\n"
)
SOURCE_A = code_with(
    "def parse(raw):\n"
    "    return {'src': 'A'}\n"
)
SOURCE_B = code_with(
    "def parse(raw):\n"
    "    return {'src': 'B'}\n"
)


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    base = Path(tmp.name)
    try:
        # ---- 1. 主进程零 exec（结构性 + 运行时双验证） ----
        src = (ROOT / "core" / "scripts.py").read_text(encoding="utf-8")
        ck("activate/validate 路径无宿主 exec 调用",
           "_compile_namespace(code)" in src and "exec(compile(code" in src
           and src.count("exec(compile(code") == 1,
           "宿主 exec 仅存在于 _compile_namespace（thread 回退）")

        eng = ScriptEngine(base / "isol", isolation="process")
        calls: list[object] = []
        original_exec = builtins.exec

        def spy_exec(code, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            calls.append(code)
            return original_exec(code, *args, **kwargs)

        builtins.exec = spy_exec
        try:
            eng.create("a", SOURCE_A)
            eng.activate("a")
            eng.parse_frame(b"\x01\x02")
            eng.render({"src": "A"}, b"\x01\x02")
            eng.render_html({"src": "A"})
            eng.validate("a", [b"\x01\x02"], 1)
        finally:
            builtins.exec = original_exec
        ck("activate/parse/render/validate 期间主进程零 exec", not calls,
           f"捕获 {len(calls)} 次宿主 exec")

        meta = eng.status()
        ck("默认隔离模式为 process", meta["isolation"] == "process", meta["isolation"])
        ck("Worker 进程已按需启动", bool(meta["worker"] and meta["worker"].get("pid")),
           str(meta["worker"]))
        ck("主进程只保存能力布尔，不持有脚本函数",
           all(isinstance(v, bool) for v in eng._caps.values())
           and not any(k in eng.__dict__ for k in ("_parse", "_render", "_render_html")),
           str(eng._caps))
        eng.deactivate()

        # ---- 2. validate 用临时 Worker，不污染激活脚本 ----
        eng = ScriptEngine(base / "valid", isolation="process")
        eng.create("a", SOURCE_A)
        eng.create("b", SOURCE_B)
        eng.activate("a")
        before = eng.status()["worker"]["pid"]
        report = eng.validate("b", [b"\x01\x02"], 1)
        after = eng.status()["worker"]["pid"]
        ck("validate 回放另一脚本成功", report["ok"] and
           report["samples"][0]["fields"] == {"src": "B"}, str(report)[:140])
        ck("validate 未污染已激活脚本", after == before and
           eng.parse_frame(b"\x01\x02") == {"src": "A"},
           f"before={before} after={after}")
        eng.deactivate()

        # ---- 3. render / render_html 死循环不阻塞 GUI 线程 ----
        for label, script, method, args in [
            ("render", RENDER_HANG, "render", ({"len": 2}, b"\x01\x02")),
            ("render_html", HTML_HANG, "render_html", ({"len": 2},)),
        ]:
            eng = ScriptEngine(base / label, isolation="process")
            eng.configure_timeout(150, 3)
            eng.create("hang", script)
            eng.activate("hang")
            box: list[object] = []

            def run() -> None:
                try:
                    box.append(getattr(eng, method)(*args))
                except BaseException as exc:  # noqa: BLE001
                    box.append(exc)

            th = threading.Thread(target=run, daemon=True)
            t0 = time.monotonic()
            th.start()
            th.join(timeout=3.0)
            dt = time.monotonic() - t0
            ck(f"{label} 死循环不阻塞调用线程", not th.is_alive() and dt < 2.0,
               f"{dt:.3f}s result={box[:1]}")
            ck(f"{label} 死循环只返回降级值/异常", bool(box), str(box[:1])[:90])
            eng.deactivate()

        # ---- 4. Worker 崩溃只影响本会话；重建一次后恢复或安全停用 ----
        eng_a = ScriptEngine(base / "sessA", isolation="process")
        eng_b = ScriptEngine(base / "sessB", isolation="process")
        for e in (eng_a, eng_b):
            e.create("p", PARSE_ONLY)
            e.activate("p")
        pid_a = eng_a.status()["worker"]["pid"]
        pid_b = eng_b.status()["worker"]["pid"]
        ck("两会话各有独立 Worker 进程", pid_a and pid_b and pid_a != pid_b,
           f"A={pid_a} B={pid_b}")

        eng_a._executor._w._proc.kill()          # 外部杀掉 A 的 Worker
        time.sleep(0.15)
        ck("A 会话 Worker 崩溃后宿主存活", True)
        got_b = eng_b.parse_frame(b"\x01\x02\x03")
        ck("B 会话不受 A 崩溃影响", got_b == {"len": 3, "head": "01 02"}, str(got_b))
        got_a = eng_a.parse_frame(b"\x01\x02\x03\x04")
        ck("A 会话崩溃后重建一次并恢复", got_a == {"len": 4, "head": "01 02"}
           and eng_a.status()["worker"]["rebuilds"] == 1,
           f"got={got_a} health={eng_a.status()['worker']}")

        # 第二次崩溃：重建上限用尽，必须安全停用而不是无限重启
        eng_a._executor._w._proc.kill()
        time.sleep(0.15)
        eng_a.parse_frame(b"\x01\x02")
        ck("二次崩溃后安全停用脚本", eng_a.active is None,
           f"active={eng_a.active} last_error={eng_a.status()['last_error']}")
        eng_a.deactivate()
        eng_b.deactivate()

        # ---- 5. 进程退出不留孤儿 ----
        eng = ScriptEngine(base / "clean", isolation="process")
        eng.create("p", PARSE_ONLY)
        eng.activate("p")
        child = eng.status()["worker"]["pid"]
        ck("激活后子进程存在", child is not None and alive(int(child)), str(child))
        eng.deactivate()
        time.sleep(0.2)
        ck("停用后子进程已退出", child is not None and not alive(int(child)), str(child))

        # ---- 6. 热重载重启 Worker 并清模块级状态 ----
        eng = ScriptEngine(base / "reload", isolation="process")
        eng.create("c", COUNTER)
        eng.activate("c")
        pid1 = eng.status()["worker"]["pid"]
        c1, c2, c3 = (eng.parse_frame(b"A"), eng.parse_frame(b"B"), eng.parse_frame(b"C"))
        ck("模块级计数器随连续帧累积",
           c1 == {"counter": 1} and c2 == {"counter": 2} and c3 == {"counter": 3},
           f"{c1} {c2} {c3}")
        path = eng._path("c")
        path.write_text(COUNTER + "# reload marker\n", encoding="utf-8")
        os.utime(path, None)
        ck("检测到脚本变更并热重载", eng.reload_if_changed(), "reload 返回 False")
        pid2 = eng.status()["worker"]["pid"]
        ck("热重载重启了 Worker 进程", pid1 != pid2, f"{pid1} -> {pid2}")
        reloaded = eng.parse_frame(b"A")
        ck("热重载清掉模块级脏状态", reloaded == {"counter": 1}, str(reloaded))
        eng.deactivate()

        # ---- 7. 跨进程解析性能 P50/P95/P99 ----
        eng = ScriptEngine(base / "perf", isolation="process")
        eng.create("p", PARSE_ONLY)
        eng.activate("p")
        raw = bytes.fromhex("EFEF010203040506")
        durations: list[float] = []
        for _ in range(2000):
            t0 = time.perf_counter()
            eng.parse_frame(raw)
            durations.append((time.perf_counter() - t0) * 1000)
        p50 = statistics.median(durations)
        p95 = sorted(durations)[int(len(durations) * 0.95)]
        p99 = sorted(durations)[int(len(durations) * 0.99)]
        ck("2000 帧跨进程解析 P50 < 1ms", p50 < 1.0, f"P50={p50:.4f}ms")
        ck("2000 帧跨进程解析 P99 < 5ms", p99 < 5.0,
           f"P50={p50:.4f} P95={p95:.4f} P99={p99:.4f} ms")
        eng.deactivate()

    finally:
        tmp.cleanup()

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
