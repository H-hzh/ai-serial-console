"""回归：Modbus RTU 请求/响应双向分帧（P1）。

历史 bug：读功能码用 buf[2] 当字节数（只对响应成立），写多个用 buf[6]（只对请求成立），
导致主站请求帧或从站响应帧被切错。修复后用 CRC 消歧，两个方向都能正确切分。
覆盖：读请求/响应、写单、写多个请求/响应、异常帧、粘包、半包、噪声。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.framing import FramingRule, make_rule
from core.frames import FramingPolicy

RULE = make_rule({
    "name": "modbus_rtu", "mode": "modbus",
    "checksum": "crc16_modbus", "cksum_from_end": 0,
})


def frame(body: bytes) -> bytes:
    """给 body 追加 Modbus CRC（低字节在前）。"""
    crc = FramingRule._crc16_modbus(body)
    return body + bytes([crc & 0xFF, crc >> 8])


def cut(chunk: bytes) -> list[bytes]:
    p = FramingPolicy(rules=[RULE])
    p.feed(chunk)
    out = []
    while p.ready():
        out.append(p.pop())
    return out


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # 各类帧（body 用真实 Modbus 结构）
    read_req = frame(bytes([0x01, 0x03, 0x00, 0x00, 0x00, 0x02]))       # 读保持 8B
    read_rsp = frame(bytes([0x01, 0x03, 0x04, 0x00, 0x01, 0x00, 0x02]))  # 读响应 9B
    write_one = frame(bytes([0x01, 0x06, 0x00, 0x01, 0x00, 0x02]))       # 写单 8B
    write_multi_req = frame(bytes([0x01, 0x10, 0x00, 0x00, 0x00, 0x02, 0x04, 0x00, 0x01, 0x00, 0x02]))  # 13B
    write_multi_rsp = frame(bytes([0x01, 0x10, 0x00, 0x00, 0x00, 0x02]))  # 写多个响应 8B
    exception = frame(bytes([0x01, 0x83, 0x02]))                          # 异常 5B

    cases = [
        ("读请求整帧", read_req, 8),
        ("读响应整帧", read_rsp, 9),
        ("写单整帧", write_one, 8),
        ("写多个请求整帧", write_multi_req, 13),
        ("写多个响应整帧（buf[6] 是 CRC 不是字节数）", write_multi_rsp, 8),
        ("异常响应整帧", exception, 5),
    ]
    for name, raw, want in cases:
        ck(name, RULE.frame_length(raw) == want,
           f"got {RULE.frame_length(raw)}, want {want}")
        got = cut(raw)
        ck(name + " → feed 切出单帧", got == [raw],
           f"got {[g.hex() for g in got]}")

    # 粘包：读写混在一起
    glued = read_req + read_rsp + write_multi_req + exception
    got = cut(glued)
    ck("粘包拆成 4 帧", got == [read_req, read_rsp, write_multi_req, exception],
       f"got {len(got)} frames: {[len(g) for g in got]}")

    # 半包：分两片喂，第一片不足不吐帧，第二片补齐后吐出
    p = FramingPolicy(rules=[RULE])
    p.feed(write_multi_req[:5])
    ck("半包第一片不提前吐帧", not p.ready() and p.pending() == 5,
       f"ready={p.ready()} pending={p.pending()}")
    p.feed(write_multi_req[5:])
    ck("半包补齐后吐出完整帧", p.ready() and p.pop() == write_multi_req)

    # 半包：读响应分两次
    p2 = FramingPolicy(rules=[RULE])
    p2.feed(read_rsp[:6])  # 不足 9 字节
    ck("读响应半包不提前切（不误用 8 字节切分）", not p2.ready(),
       f"ready={p2.ready()}")
    p2.feed(read_rsp[6:])
    ck("读响应补齐后吐出", p2.ready() and p2.pop() == read_rsp)

    # 噪声字节前缀：自动跳过
    noisy = bytes([0x00, 0xFF]) + read_req
    got = cut(noisy)
    ck("噪声前缀后仍能切出帧", got == [read_req],
       f"got {[g.hex() for g in got]}")

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
