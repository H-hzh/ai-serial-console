"""回归：并发 query 应答串扰（P1 / 事务锁）。

历史 bug：多个调用者同时 cmd_query()，各自取同一个 last_seq() 起点，再
frames_since(start) 会把对方的应答一起读走。修复后 _query_lock 串行化整个事务，
每个 query 的起点唯一、只拿到自己的应答。

测试用确定性方式抓住锁：让第一个 query 卡在 write() 里，同时启动第二个，
第二个必须被锁挡在临界区外（不会进入 write）。这样不依赖线程调度碰运气。
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App


class GatedLink:
    """第一个 write 会阻塞直到 release 事件；记录所有进入的 write 调用。"""

    def __init__(self, app):
        self.app = app
        self.calls = []
        self.first_entered = threading.Event()
        self.release = threading.Event()

    def write(self, payload: bytes) -> None:
        self.calls.append(payload[0] if payload else 0)
        if len(self.calls) == 1:
            self.first_entered.set()
            # 最多等 3 秒，避免测试自身死锁
            self.release.wait(timeout=3.0)
        tag = payload[0] if payload else 0
        self.app._on_frame_for("default", bytes([0xAA, tag, 0xBB]))


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    app = App()
    link = GatedLink(app)
    app._require_link = lambda: link

    out = {}
    # 事务1：进入临界区后卡在 write()
    t1 = threading.Thread(target=lambda: out.setdefault("q1", app.cmd_query(
        "A1", encoding="hex", timeout_ms=2000, idle_ms=5)))
    t1.start()
    entered = link.first_entered.wait(timeout=2.0)
    ck("事务1 已进入发送阶段", entered)

    # 事务2：此时启动；若锁生效，它必须停在锁外，不会进入 write()
    t2 = threading.Thread(target=lambda: out.setdefault("q2", app.cmd_query(
        "A2", encoding="hex", timeout_ms=2000, idle_ms=5)))
    t2.start()
    time.sleep(0.15)   # 给事务2 充分机会尝试进入临界区
    ck("并发事务被事务锁挡在临界区外（write 只进入 1 次）",
       len(link.calls) == 1, f"write calls={link.calls}")

    # 放行事务1，事务2 随后进入
    link.release.set()
    t1.join(timeout=4)
    t2.join(timeout=4)
    ck("两个事务都完成", "q1" in out and "q2" in out,
       f"keys={list(out)}")
    ck("放行后 write 共进入 2 次", len(link.calls) == 2, str(link.calls))

    # 起点唯一、区间不重叠
    if "q1" in out and "q2" in out:
        r1, r2 = out["q1"], out["q2"]
        ck("两事务起点不同", r1["seq_start"] != r2["seq_start"],
           f"{r1['seq_start']} vs {r2['seq_start']}")
        spans = sorted([(r1["seq_start"], r1["seq_end"]),
                        (r2["seq_start"], r2["seq_end"])])
        ck("事务帧区间首尾相接不重叠",
           spans[0][1] == spans[1][0], str(spans))
        # 每个只收到自己的应答
        h1 = [f["hex"].replace(" ", "") for f in r1["frames"]]
        h2 = [f["hex"].replace(" ", "") for f in r2["frames"]]
        ck("事务1 只收到自己的应答", any("AAA1BB" in x for x in h1)
           and not any("AAA2BB" in x for x in h1), str(h1))
        ck("事务2 只收到自己的应答", any("AAA2BB" in x for x in h2)
           and not any("AAA1BB" in x for x in h2), str(h2))

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
