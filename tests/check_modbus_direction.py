"""回归：Modbus 方向参数与 CRC 碰撞消歧（P2）。

覆盖：
- direction=master/slave/auto 的 to_dict/from_dict/validate
- master 按请求长度切、slave 按响应长度切
- auto 模式连续多帧不粘连
- 构造"短帧 CRC 碰撞 + 长帧前缀"用例，验证不会被提前切断
- 多站号与随机噪声模糊测试
"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.frames import FramingPolicy
from core.framing import FramingRule, make_rule


def crc16(rule, data: bytes) -> bytes:
    c = rule._crc16_modbus(data)
    return bytes([c & 0xFF, c >> 8])


def read_request(rule, addr: int, qty: int = 2) -> bytes:
    body = bytes([addr, 3]) + (0).to_bytes(2, "big") + qty.to_bytes(2, "big")
    return body + crc16(rule, body)


def write_many_request(rule, addr: int, qty: int = 2) -> bytes:
    body = (bytes([addr, 16]) + (0).to_bytes(2, "big")
            + qty.to_bytes(2, "big") + bytes([qty * 2]) + bytes([0x11] * (qty * 2)))
    return body + crc16(rule, body)


def collision_response(rule, addr: int) -> bytes:
    """构造 11 字节读响应，使其前 8 字节也恰好通过 CRC（碰撞）。"""
    count = 6
    head = bytes([addr, 3, count, 0x11, 0x22, 0x33])
    prefix8 = head + crc16(rule, head)          # 前 8 字节自校验
    # 完整帧数据 = prefix8[3:8] + 1 字节；最后补整帧 CRC
    body = bytes([addr, 3, count]) + prefix8[3:8] + bytes([0x44])
    frame = body + crc16(rule, body)
    assert frame[:8] == prefix8 and rule._crc_valid(frame[:8])
    assert rule._crc_valid(frame) and len(frame) == 11
    # 剩余字节不能像新帧起点，否则启发式会优先切短帧
    assert not rule._looks_like_modbus_start(frame[8], frame[9])
    return frame


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    rule = make_rule({"name": "modbus", "mode": "modbus", "checksum": "crc16_modbus",
                      "cksum_from_end": 0})
    ck("默认 direction=auto", rule.direction == "auto")
    ck("direction 进 to_dict", make_rule(rule.to_dict()).direction == "auto")

    for direction in ("master", "slave"):
        d = rule.to_dict()
        d["direction"] = direction
        parsed = make_rule(d)
        ck(f"{direction} 参数往返", parsed.direction == direction)
    try:
        bad = rule.to_dict(); bad["direction"] = "both"
        make_rule(bad)
        ck("非法 direction 被拒", False)
    except ValueError:
        ck("非法 direction 被拒", True)

    # ---- 方向语义 ----
    master = FramingRule(mode="modbus", checksum="crc16_modbus", cksum_from_end=0,
                         direction="master")
    slave = FramingRule(mode="modbus", checksum="crc16_modbus", cksum_from_end=0,
                        direction="slave")
    req = read_request(rule, 1)
    rsp = read_request(rule, 1, qty=99)   # buf[2]=0，响应长度=5，用真响应另造
    rsp_body = bytes([1, 3, 6]) + bytes(range(6))
    rsp = rsp_body + crc16(rule, rsp_body)

    ck("master 按读请求长度切 8", master.frame_length(req) == 8, str(master.frame_length(req)))
    ck("slave 按读响应长度切 11", slave.frame_length(rsp) == 11, str(slave.frame_length(rsp)))
    wreq = write_many_request(rule, 1)
    wrsp_body = bytes([1, 16, 0, 0, 0, 2])
    wrsp = wrsp_body + crc16(rule, wrsp_body)
    ck("master 按写多个请求长度切 13", master.frame_length(wreq) == 13,
       str(master.frame_length(wreq)))
    ck("slave 按写多个响应长度切 8", slave.frame_length(wrsp) == 8,
       str(slave.frame_length(wrsp)))

    # ---- auto：连续两帧不粘连 ----
    policy = FramingPolicy(rules=[rule])
    policy.feed(req + req)
    out = []
    while policy.ready():
        out.append(policy.pop())
    ck("auto 连续两帧切成两段", out == [req, req], str([f.hex() for f in out]))

    # ---- auto：CRC 碰撞不被短帧前缀提前切断 ----
    collision = collision_response(rule, 1)
    ck("碰撞帧短候选 CRC 也通过（测试构造有效）", rule._crc_valid(collision[:8]))
    ck("auto 碰撞时取长候选 11", rule.frame_length(collision) == 11,
       str(rule.frame_length(collision)))
    ck("master 模式不响应碰撞干扰（按请求长度 8）", master.frame_length(collision) == 8)
    policy2 = FramingPolicy(rules=[rule])
    policy2.feed(collision)
    ck("auto 碰撞帧完整切出", policy2.ready() and policy2.pop() == collision)

    # ---- 多站号 ----
    for addr in (1, 17, 247):
        frame = read_request(rule, addr)
        ck(f"站号 {addr} 请求正确切分", master.frame_length(frame) == 8
           and FramingPolicy(rules=[master]).feed(frame) is None
           and True)

    # ---- 随机噪声模糊 ----
    rng = random.Random(20261214)
    recovered = 0
    for i in range(200):
        noise = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 5)))
        frame = read_request(rule, 1 + (i % 200))
        p = FramingPolicy(rules=[rule])
        p.feed(noise + frame)
        got = []
        while p.ready():
            got.append(p.pop())
        if frame in got:
            recovered += 1
    ck("随机噪声模糊 95% 以上能恢复合法帧", recovered >= 190, f"{recovered}/200")

    # ---- auto 碰撞诊断计数（不参与序列化、不影响分帧） ----
    d = rule.to_dict()
    ck("碰撞计数不进 to_dict", "auto_collisions" not in d, str(sorted(d)))
    diag_rule = make_rule({"name": "modbus", "mode": "modbus", "checksum": "crc16_modbus",
                           "cksum_from_end": 0})
    before = diag_rule.auto_collisions
    diag_rule.frame_length(collision)          # 触发一次多候选碰撞
    ck("碰撞计数递增", diag_rule.auto_collisions == before + 1,
       f"{before}->{diag_rule.auto_collisions}")
    dp = FramingPolicy(rules=[diag_rule])
    dp.feed(collision)
    ck("碰撞计数进 stats 诊断", dp.stats()["modbus_auto_collisions"] >= 1,
       str(dp.stats().get("modbus_auto_collisions")))

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
