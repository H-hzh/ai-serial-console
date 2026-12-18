"""P1 回归：session.close(delete=True) 真正回收会话资源。

覆盖：
- delete=False（默认）只断连接、保留会话项（语义不变）；
- delete=True 释放脚本 Worker、从字典移除、同名可重建；
- 关闭当前会话后自动切换 active（default 优先，其次第一个，最后重建 default）；
- 会话数达到上限时 create 报错。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.app import App, MAX_SESSIONS  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def call(app: App, name: str, args: dict, danger: bool = False) -> dict:
    return app.bus.call(name, args, allow_dangerous=danger)


def main() -> int:
    app = App()
    created: list[str] = []
    probe = app.session.scripts.dir / "del_probe.py"
    try:
        # 脚本目录是全局共享的，先清掉上次残留，保证测试可重复运行。
        if probe.exists():
            probe.unlink()
        # delete=False：只断连接，会话项保留
        call(app, "session.create", {"name": "keep_me"})
        created.append("keep_me")
        out = call(app, "session.close", {"name": "keep_me"}, danger=True)
        ck("默认 close 成功", out.get("ok", False), out.get("error", ""))
        ck("默认 close 不删会话", out["result"]["deleted"] is False and "keep_me" in app.sessions)

        # delete=True：释放脚本 Worker + 移除会话 + 同名可重建
        call(app, "session.create", {"name": "drop_me"})
        created.append("drop_me")
        sess = app.sessions["drop_me"]
        sess.scripts.create("del_probe", "def parse(raw):\n    return {'x': 1}\n")
        sess.scripts.activate("del_probe")
        pid = (sess.scripts.status().get("worker") or {}).get("pid")
        out = call(app, "session.close", {"name": "drop_me", "delete": True}, danger=True)
        ck("delete close 成功并标记", out.get("ok", False) and out["result"]["deleted"],
           out.get("error", ""))
        ck("delete 移除会话项", "drop_me" not in app.sessions)
        ck("delete 停用脚本", sess.scripts.active is None)
        if pid:
            ck("delete 终止 Worker 进程", (sess.scripts.status().get("worker") or {}) is None
               or not (sess.scripts.status().get("worker") or {}).get("pid"))
        out2 = call(app, "session.create", {"name": "drop_me"})
        ck("同名会话可重建", out2.get("ok", False), out2.get("error", ""))
        if out2.get("ok"):
            created.append("drop_me")

        # 关闭当前激活会话 → 自动切到 default
        call(app, "session.use", {"name": "drop_me"})
        call(app, "session.close", {"name": "drop_me", "delete": True}, danger=True)
        created = [n for n in created if n != "drop_me"]
        ck("关闭当前会话自动切 active", app._active_session == "default",
           f"active={app._active_session}")

        # 会话数上限
        for i in range(MAX_SESSIONS):
            n = f"cap_{i}"
            out3 = call(app, "session.create", {"name": n})
            if out3.get("ok"):
                created.append(n)
        last = call(app, "session.create", {"name": "cap_overflow"})
        ck("会话数达上限时拒绝 create",
           (not last.get("ok")) and "上限" in last.get("error", ""), last.get("error", ""))

        # 全部删除后重建 default 自我保护
        for n in list(app.sessions):
            call(app, "session.close", {"name": n, "delete": True}, danger=True)
        created.clear()
        ck("全删后仍有 default 会话",
           "default" in app.sessions and app._active_session == "default",
           f"sessions={list(app.sessions)}")
    finally:
        app.close()
        if probe.exists():
            try:
                probe.unlink()
            except OSError:  # noqa: BLE001
                pass
        for n in created:
            if n in app.sessions:
                try:
                    call(app, "session.close", {"name": n, "delete": True}, danger=True)
                except Exception:  # noqa: BLE001
                    pass

    passed = sum(1 for _, good, _ in checks if good)
    for label, good, detail in checks:
        print(f"{'PASS' if good else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
