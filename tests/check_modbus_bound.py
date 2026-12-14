"""回归：Modbus 半包缓冲有界（P1 / 噪声无限增长）。

历史 bug：Modbus 无帧头，_find_header() 恒返回 0，通用 _bound() 的
no_header 清理分支永远进不去；持续输入无法识别的噪声时 _acc 无限增长。
修复后为 Modbus 增加长度上限裁剪 + 半包超时，两者均计入丢弃统计。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.frames import FramingPolicy
from core.framing import make_rule

RULE = make_rule({"name": "modbus", "mode": "modbus", "checksum": "crc16_modbus",
                  "cksum_from_end": 0})


def crc16(data: bytes) -> bytes:
    c = RULE._crc16_modbus(data)
    return bytes([c & 0xFF, c >> 8])


def read_req(addr: int = 1, qty: int = 2) -> bytes:
    body = bytes([addr, 3]) + (0).to_bytes(2, "big") + qty.to_bytes(2, "big")
    return body + crc16(body)


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 1. 持续噪声：无论站地址合法与否，缓冲都不突破上限 ----
    for label, noise in (("非法站地址0xFF", bytes([0xFF]) * 64),
                         ("合法站地址0x01", bytes([0x01]) * 64)):
        p = FramingPolicy(rules=[RULE], max_frame_bytes=256)
        for _ in range(500):
            p.feed(noise)
        st = p.stats()
        ck(f"{label} 缓冲有界", p.pending() <= 256, f"pending={p.pending()}")
        ck(f"{label} 统计有裁剪", st["modbus_bound_drops"] > 0
           and st["dropped_bytes"] > 0, str(st))

    # ---- 2. 噪声中夹合法帧：仍能正确切出 ----
    p = FramingPolicy(rules=[RULE], max_frame_bytes=512)
    frame = read_req()
    got = []
    for i in range(30):
        p.feed(bytes([0xFF]) * 9)
        p.feed(frame)
        while p.ready():
            got.append(p.pop())
    ck("噪声中合法帧被切出", frame in got, f"got={[g.hex() for g in got[:3]]}")

    # ---- 3. 半包超时：跨 stale 窗口不再拼接 ----
    p2 = FramingPolicy(rules=[RULE], max_frame_bytes=512, modbus_stale_s=0.05)
    half = frame[:4]
    p2.feed(half)
    ck("半包先暂存", p2.pending() == 4 and not p2.ready(), f"pending={p2.pending()}")
    time.sleep(0.09)
    p2.feed(frame[4:])
    ck("超时后半包被丢弃", p2.stats()["modbus_stale_drops"] == 1,
       str(p2.stats()))
    ck("超时后不会拼出完整帧", not any(p2.pop() == frame for _ in range(3)))

    # ---- 4. 默认窗口内半包仍可正常拼接（不误伤） ----
    p3 = FramingPolicy(rules=[RULE], modbus_stale_s=5.0)
    p3.feed(frame[:5])
    p3.feed(frame[5:])
    ck("正常半包仍能拼帧", p3.ready() and p3.pop() == frame)

    # ---- 5. stats 新字段完整 ----
    need = ("modbus_stale_drops", "modbus_bound_drops")
    ck("stats 含 Modbus 丢弃字段", all(k in p2.stats() for k in need), str(p2.stats()))

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
