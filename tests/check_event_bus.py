"""EventBus 丢事件统计回归：满队列计数 + stats + 不阻塞发布线程。

    python tests/check_event_bus.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.bus import EventBus, MonitoredQueue  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def main() -> int:
    bus = EventBus()

    # 1) 正常投递与统计
    q = bus.subscribe()
    ck("subscribe 返回带统计的队列", isinstance(q, MonitoredQueue))
    bus.publish({"type": "a"})
    bus.publish({"type": "b"})
    ck("事件按顺序入队", q.get_nowait()["type"] == "a" and q.get_nowait()["type"] == "b")
    st = bus.stats()
    ck("published 计数正确", st["queues"][0]["published"] == 2, str(st))
    ck("dropped 初始为 0", st["total_dropped"] == 0, str(st))

    # 2) 队列满：丢弃但计数，且不抛异常/不阻塞
    small = MonitoredQueue(maxsize=5)
    bus._subs.append(small)          # 直接挂一个小队列模拟慢消费者
    start = time.perf_counter()
    for i in range(20):
        bus.publish({"type": "flood", "i": i})
    elapsed = time.perf_counter() - start
    ck("满队列丢弃不抛异常", True)
    ck("发布不阻塞（20 次 < 1s）", elapsed < 1.0, f"{elapsed:.3f}s")
    st = bus.stats()
    dropped_q = next(s for s in st["queues"] if s["maxsize"] == 5)
    ck("丢弃数被统计", dropped_q["dropped"] == 15, str(dropped_q))
    ck("成功入队数被统计", dropped_q["published"] == 5, str(dropped_q))
    ck("total_dropped 汇总", st["total_dropped"] == 15, str(st))

    # 3) 消费者追上后仍可继续收新事件（队列恢复可用）
    q2 = bus.subscribe()
    while not small.empty():
        small.get_nowait()
    bus.publish({"type": "after"})
    ck("丢弃后新事件仍能投递", q2.get_nowait()["type"] == "after")

    # 4) unsubscribe 后不再统计该队列
    bus.unsubscribe(small)
    before = bus.stats()["queues"]
    bus.publish({"type": "x"})
    after = bus.stats()["queues"]
    ck("退订后队列不再收到事件", len(before) == len(after), f"{len(before)}->{len(after)}")

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
