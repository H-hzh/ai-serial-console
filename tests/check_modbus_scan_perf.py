"""P2 回归：Modbus 噪声扫描必须零行为变化，且不能退化回 O(n²)。

- 正确性：8KB 全合法站地址噪声前缀 + 尾部有效帧，仍能切出该帧；
- 性能：单次扫描耗时应远低于旧实现的 ~60ms（阈值放宽到 45ms 抗 CI 抖动）；
- CRC 查表与旧逐位实现等价（随机 2000 组）。
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.framing import FramingRule, make_rule  # noqa: E402
from core.frames import FramingPolicy            # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def crc_old(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


def main() -> int:
    rule = make_rule({"name": "m", "mode": "modbus",
                      "checksum": "crc16_modbus", "cksum_from_end": 0})
    body = bytes([1, 3, 0, 0, 0, 2])
    c = FramingRule._crc16_modbus(body)
    good = body + bytes([c & 0xFF, c >> 8])

    p = FramingPolicy(rules=[rule], max_frame_bytes=8192)
    noise = bytes([1] * 8192)          # 全是合法站地址，逼出最坏扫描
    t0 = time.perf_counter()
    p.feed(noise + good)
    dt_ms = (time.perf_counter() - t0) * 1000
    out = []
    while p.ready():
        out.append(p.pop())

    ck("大噪声前缀仍能切出尾部有效帧", out == [good],
       f"got={[x.hex() for x in out]}")
    ck("扫描耗时未退化回 O(n²)", dt_ms < 45.0, f"{dt_ms:.1f}ms")

    random.seed(7)
    bad = 0
    for _ in range(2000):
        data = bytes(random.randrange(256) for _ in range(random.randrange(0, 48)))
        bad += crc_old(data) != FramingRule._crc16_modbus(data)
    ck("CRC 查表与逐位实现等价", bad == 0, f"不一致 {bad} 组")

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
