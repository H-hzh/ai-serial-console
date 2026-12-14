"""回归：断帧缓冲超限可观测性（P1 / 静默丢弃改造）。

历史 bug：gap 模式缓冲超限直接 pop() 丢弃返回值，无声无息；规则模式噪声裁剪
也无统计。修复后：所有丢弃点计数 + on_drop 事件回调 + stats()；emit 策略可
选择不丢数据（超限数据作为一帧吐出）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.frames import FramingPolicy
from core.framing import make_rule


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- gap 超限：drop 策略（默认，兼容）----
    drops = []
    p = FramingPolicy(gap_ms=15, max_frame_bytes=16,
                      on_drop=lambda r, n: drops.append((r, n)))
    p.feed(b"\x01" * 40)                      # 连续 40 字节无 gap，超过 16
    st = p.stats()
    ck("gap 超限计数 overflows>=1", st["overflows"] >= 1, str(st))
    ck("drop 策略累计丢弃字节", st["dropped_bytes"] > 0, str(st))
    ck("on_drop 回调收到 gap_overflow 事件",
       any(r == "gap_overflow" for r, _ in drops), str(drops))
    ck("drop 策略不吐帧（历史行为）", not p.ready())
    ck("超限后缓冲被清空", p.pending() == 0 and len(p._acc) == 0)

    # ---- gap 超限：emit 策略不丢数据 ----
    p2 = FramingPolicy(gap_ms=15, max_frame_bytes=16, overflow_policy="emit")
    chunk = bytes(range(40))
    p2.feed(chunk)
    out = []
    while p2.ready():
        out.append(p2.pop())
    ck("emit 策略把超限数据吐成一帧（不丢）", out == [chunk],
       f"got {[len(x) for x in out]}")
    ck("emit 策略 overflows 仍计数", p2.stats()["overflows"] >= 1)
    ck("emit 策略不计入 dropped_bytes", p2.stats()["dropped_bytes"] == 0)

    # ---- stats 字段完整 ----
    for key in ("mode", "pending", "dropped_bytes", "dropped_chunks",
                "overflows", "overflow_policy"):
        ck(f"stats 含 {key}", key in st)

    # ---- 规则模式：噪声前缀与假帧头计数 ----
    rule = make_rule({"name": "ef", "mode": "header", "header": "EF EF",
                      "len_offset": 2, "len_size": 1})  # 总长=3+body
    drops3 = []
    p3 = FramingPolicy(rules=[rule], on_drop=lambda r, n: drops3.append((r, n)))
    p3.feed(b"\x00\x11\x22" + bytes([0xEF, 0xEF, 0x01, 0xAA]))
    ck("规则模式噪声前缀被计数",
       any(r == "noise_prefix" for r, _ in drops3), str(drops3))
    ck("规则模式仍能切出真帧", p3.ready() and p3.pop() == bytes([0xEF, 0xEF, 0x01, 0xAA]))

    # ---- reset 不清累计统计 ----
    before = p.dropped_bytes
    p.reset()
    ck("reset 保留累计丢弃统计", p.dropped_bytes == before,
       f"{before} -> {p.dropped_bytes}")

    # ---- framing.test 暴露 health 与 drop_events ----
    from core.app import App
    app = App()
    res = app.cmd_framing_test(hex=" ".join(f"{b:02X}" for b in b"\x01" * 40))
    ck("framing.test 返回 health", "health" in res, str(res.keys()))
    ck("framing.test 返回 drop_events", "drop_events" in res)

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
