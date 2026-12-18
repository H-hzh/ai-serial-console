"""P1 回归：后台发送任务必须绑定启动时的会话，不随 session.use 漂移。

覆盖：
- 定时器在会话 A 启动，切到会话 B 后仍写 A 的连接（loop:// 自环回到 A 缓冲）；
- 宏循环在会话 A 启动，切到会话 B 后仍写 A 的连接并以 A 的缓冲判应答；
- 反向：B 的缓冲不得出现后台任务的数据。

修复前 self.active / self.buffer 是动态属性，切换后指向新会话，数据写错设备。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.app import App  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def ok_call(app: App, name: str, args: dict) -> dict:
    out = app.bus.call(name, args)
    if not out.get("ok"):
        raise RuntimeError(f"{name} 失败: {out.get('error')}")
    return out["result"]


def main() -> int:
    app = App()
    try:
        for name in ("bind_a", "bind_b"):
            ok_call(app, "session.create", {"name": name})
            ok_call(app, "session.use", {"name": name})
            ok_call(app, "port.open", {"port": "loop://", "baud": 115200, "gap_ms": 10})

        a, b = app.sessions["bind_a"], app.sessions["bind_b"]

        # ---- 定时器 ----
        ok_call(app, "session.use", {"name": "bind_a"})
        a0, b0 = a.buffer.total_frames, b.buffer.total_frames
        ok_call(app, "timer.start", {"data": "AA 01", "interval_ms": 30})
        ok_call(app, "session.use", {"name": "bind_b"})
        time.sleep(0.30)
        ok_call(app, "timer.stop", {})
        time.sleep(0.05)
        a1, b1 = a.buffer.total_frames, b.buffer.total_frames
        ck("定时器写入启动会话A", a1 > a0, f"A {a0}->{a1}")
        ck("定时器不写切换后会话B", b1 == b0, f"B {b0}->{b1}")

        # ---- 宏循环 ----
        ok_call(app, "macro.put", {"set": "bind_set", "items": [
            {"label": "x", "data": "BB 02", "encoding": "hex", "enabled": True},
        ]})
        ok_call(app, "session.use", {"name": "bind_a"})
        time.sleep(0.05)
        a0, b0 = a.buffer.total_frames, b.buffer.total_frames
        ok_call(app, "macro.loop_start", {
            "set": "bind_set", "interval_ms": 40, "reply_ms": 0, "rounds": 3,
        })
        ok_call(app, "session.use", {"name": "bind_b"})
        time.sleep(0.45)
        a1, b1 = a.buffer.total_frames, b.buffer.total_frames
        ck("宏循环写入启动会话A", a1 > a0, f"A {a0}->{a1}")
        ck("宏循环不写切换后会话B", b1 == b0, f"B {b0}->{b1}")
    finally:
        # 先停后台线程再关闭，避免定时器/宏循环在关闭过程中继续写。
        try:
            app.bus.call("timer.stop", {})
            app.bus.call("macro.loop_stop", {})
        except Exception:  # noqa: BLE001
            pass
        app.close()
        # 直接删测试宏集文件，不依赖 close 后的 bus 命令（可能已停止服务）。
        macro_file = ROOT / "profiles" / "commands" / "bind_set.json"
        if macro_file.exists():
            try:
                macro_file.unlink()
            except OSError:  # noqa: BLE001
                pass

    passed = sum(1 for _, good, _ in checks if good)
    for label, good, detail in checks:
        print(f"{'PASS' if good else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
