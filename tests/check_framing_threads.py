"""回归：帧缓冲线程安全（P1 / feed / ready / pop / stats 并发）。

采集线程持续 feed，命令线程读 stats，消费线程 ready+pop；加 RLock 前这些操作
会争抢 _acc / _ready / 统计计数，可能出现帧丢失或计数错乱。本测试用确定性帧流
（4 字节定长规则帧）验证并发下不丢帧、不错切、计数一致。
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.frames import FramingPolicy
from core.framing import make_rule

FRAME = bytes.fromhex("EF EF 01 AA")
PRODUCERS = 4
PER_PRODUCER = 400


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 规则模式：4 生产 + 2 消费 + 1 统计，连续压力 ----
    rule = make_rule({"name": "ef", "mode": "header", "header": "EF EF",
                      "len_offset": 2, "len_size": 1})
    policy = FramingPolicy(rules=[rule])
    done = threading.Event()
    popped: list[bytes] = []
    pop_lock = threading.Lock()
    errors: list[str] = []

    def produce():
        try:
            for _ in range(PER_PRODUCER):
                policy.feed(FRAME)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"produce: {exc!r}")

    def consume():
        try:
            while not done.is_set() or policy.ready():
                if policy.ready():
                    frame = policy.pop()
                    if frame is not None:
                        with pop_lock:
                            popped.append(frame)
                else:
                    time.sleep(0.0002)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"consume: {exc!r}")

    def observe():
        try:
            for _ in range(2000):
                st = policy.stats()
                assert isinstance(st["dropped_bytes"], int)
                assert policy.pending() >= 0
        except Exception as exc:  # noqa: BLE001
            errors.append(f"observe: {exc!r}")

    threads = [threading.Thread(target=produce) for _ in range(PRODUCERS)]
    threads += [threading.Thread(target=consume) for _ in range(2)]
    threads += [threading.Thread(target=observe)]
    for t in threads:
        t.start()
    for t in threads[:PRODUCERS]:
        t.join(timeout=10)
    done.set()
    for t in threads[PRODUCERS:]:
        t.join(timeout=10)

    ck("并发线程无异常", not errors, str(errors[:3]))
    ck("并发下帧数不丢失", len(popped) == PRODUCERS * PER_PRODUCER,
       f"{len(popped)} / {PRODUCERS * PER_PRODUCER}")
    ck("并发下切帧内容全部正确", all(f == FRAME for f in popped),
       str([f.hex() for f in popped if f != FRAME][:3]))
    st = policy.stats()
    ck("并发后统计一致", st["dropped_bytes"] == 0 and st["pending"] == 0
       and st["mode"] == "rules", str(st))

    # ---- gap 模式：feed / ready / pop / reset 并发，不崩不串 ----
    gap_policy = FramingPolicy(gap_ms=1, max_frame_bytes=64)
    stop = threading.Event()
    errors2: list[str] = []

    def gap_feed():
        try:
            for i in range(300):
                gap_policy.feed(bytes([i % 256]) * 8)
        except Exception as exc:  # noqa: BLE001
            errors2.append(f"feed: {exc!r}")

    def gap_drain():
        try:
            while not stop.is_set():
                if gap_policy.ready(now=time.time() + 1):
                    gap_policy.pop()
                else:
                    time.sleep(0.0002)
        except Exception as exc:  # noqa: BLE001
            errors2.append(f"drain: {exc!r}")

    def gap_reset():
        try:
            for _ in range(50):
                gap_policy.reset()
                gap_policy.stats()
                time.sleep(0.0005)
        except Exception as exc:  # noqa: BLE001
            errors2.append(f"reset: {exc!r}")

    gap_threads = [threading.Thread(target=gap_feed),
                   threading.Thread(target=gap_drain),
                   threading.Thread(target=gap_reset)]
    for t in gap_threads:
        t.start()
    gap_threads[0].join(timeout=10)
    stop.set()
    for t in gap_threads[1:]:
        t.join(timeout=10)
    ck("gap 模式并发 reset/feed/pop 无异常", not errors2, str(errors2[:3]))
    ck("gap 模式并发后统计字段可用",
       isinstance(gap_policy.stats()["dropped_bytes"], int), str(gap_policy.stats()))

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
