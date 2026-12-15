"""App.close 线程退出检查回归：join 未退出时不再静默视为成功。

    python tests/check_close_threads.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.app import App  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


class StuckThread:
    """假线程：join 不让它退出，is_alive 恒 True，模拟阻塞中的后台线程。"""

    def __init__(self, name: str) -> None:
        self.name = name

    def is_alive(self) -> bool:
        return True

    def join(self, timeout: float | None = None) -> None:
        return None


def main() -> int:
    # 1) 正常关闭：定时器/宏循环用 Event.wait，能及时退出
    app = App()
    q = app.events.subscribe()
    app.close()
    ck("正常关闭无未退出线程警告", app.close_warnings == [], str(app.close_warnings))
    closed = [e for e in drain(q) if e.get("event") == "closed"]
    ck("发布 closed 事件", len(closed) == 1, str(closed))
    ck("closed 事件 threads_left 为空", closed[0].get("threads_left") == [], str(closed))
    ck("关闭幂等（再 close 不重复发事件）", (app.close(), drain(q))[1] == [])

    # 2) 假线程卡住：join 超时后应记录警告并发布 close_incomplete
    app2 = App()
    q2 = app2.events.subscribe()
    app2._timer_thread = StuckThread("tx-timer-stuck")  # type: ignore[assignment]
    app2.close()
    ck("卡住的线程被记录到 close_warnings",
       app2.close_warnings == ["tx-timer-stuck"], str(app2.close_warnings))
    events2 = drain(q2)
    incomplete = [e for e in events2 if e.get("event") == "close_incomplete"]
    ck("发布 close_incomplete 事件", len(incomplete) == 1, str(incomplete))
    ck("close_incomplete 含线程名", incomplete[0].get("threads") == ["tx-timer-stuck"],
       str(incomplete))
    closed2 = [e for e in events2 if e.get("event") == "closed"]
    ck("closed 事件也带 threads_left", closed2[0].get("threads_left") == ["tx-timer-stuck"],
       str(closed2))

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


def drain(q) -> list[dict]:
    out: list[dict] = []
    while True:
        try:
            out.append(q.get_nowait())
        except Exception:
            return out


if __name__ == "__main__":
    raise SystemExit(main())
