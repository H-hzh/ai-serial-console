"""App.close() 多会话退出清理验证（审查报告 P2 测试补强）。

覆盖：
- 多个 Session 各自激活独立脚本 Worker；
- 部分会话处于连接状态（UDP）、部分未连接；
- 后台定时任务与宏循环线程运行中；
- App.close() 后所有 Worker / Job 句柄 / 后台线程退出，且幂等。
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.app import App                    # noqa: E402
from core.session import Session            # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def alive(pid: int) -> bool:
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k.OpenProcess(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def new_script(engine: Session, name: str, idx: int) -> None:
    """在会话的脚本引擎里创建并激活一个脚本。"""
    engine.scripts.create(name, f"def parse(raw):\n    return {{'i': {idx}}}\n")
    engine.scripts.activate(name)


def main() -> int:
    if sys.platform != "win32":
        print("SKIP: 进程存活检测依赖 Windows API")
        return 0

    app = App()
    created_scripts: list[tuple[Session, str]] = []
    try:
        # 创建 3 个额外会话（App 自身已有 1 个默认会话）。
        names = ["close_s1", "close_s2", "close_s3"]
        for n in names:
            app.bus.call("session.create", {"name": n}, source="audit")

        sessions = [app.sessions[n] for n in names]
        ck("多会话创建成功", all(n in app.sessions for n in names), str(list(app.sessions)))

        # 每个会话激活一个独立脚本 Worker（含默认会话）。
        all_sessions = [app.session] + sessions
        for i, sess in enumerate(all_sessions):
            sname = f"close_probe_{i}"
            new_script(sess, sname, i)
            created_scripts.append((sess, sname))

        pids: list[int] = []
        for sess in all_sessions:
            st = sess.scripts.status()
            pid = (st.get("worker") or {}).get("pid")
            pids.append(int(pid) if pid else -1)
        ck("每个会话各有存活 Worker",
           len([p for p in pids if p > 0 and alive(p)]) == len(all_sessions),
           f"pids={pids}")
        ck("Worker PID 互不相同", len(set(p for p in pids if p > 0)) == len(all_sessions),
           f"pids={pids}")

        # 部分会话处于连接状态（UDP 服务端，本地回环，无需外设）。
        opened: list[Session] = []
        for sess in (sessions[0], sessions[2]):
            try:
                sess.net.open("udp", local_port=0)
                opened.append(sess)
            except Exception as exc:  # noqa: BLE001 - 端口不可用则跳过该会话
                ck(f"会话 {sess.name} UDP 连接", False, str(exc))
        ck("部分会话连接、部分未连接", len(opened) >= 1,
           f"connected={[s.name for s in opened]}")

        # 注入运行中的定时器与宏循环线程（与真实命令同样的 Event + daemon 线程）。
        timer_thread = threading.Thread(target=lambda: app._timer_stop.wait(30),
                                        name="tx-timer", daemon=True)
        loop_thread = threading.Thread(target=lambda: app._loop_stop.wait(30),
                                       name="macro-loop", daemon=True)
        timer_thread.start()
        loop_thread.start()
        app._timer_thread = timer_thread
        app._loop_thread = loop_thread
        ck("关闭前后台线程均存活", timer_thread.is_alive() and loop_thread.is_alive())

        # 一次性关闭。
        app.close()
        app.close()  # 幂等
        time.sleep(0.3)

        ck("所有会话 Worker 退出",
           all(not alive(p) for p in pids if p > 0), f"pids={pids}")
        ck("所有脚本引擎已停用",
           all(s.scripts.active is None for s in all_sessions))
        ck("后台线程被停止并回收",
           not timer_thread.is_alive() and not loop_thread.is_alive())
        ck("所有会话连接已关闭",
           all(not s.serial.is_open for s in all_sessions))
    finally:
        # 清理测试脚本文件，避免污染共享脚本目录。
        for sess, sname in created_scripts:
            if (sess.scripts.dir / f"{sname}.py").exists():
                try:
                    sess.scripts.delete(sname)
                except Exception:  # noqa: BLE001 - 清理失败不影响断言
                    pass

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
