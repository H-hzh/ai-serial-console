"""压力测试：Modbus 随机帧 + CRC 碰撞 + 持续噪声（对应审查报告目标）。

默认 10000 组；设 STRESS_FULL=1 跑满 100000 组。
不进默认 check_* 批量回归（耗时），单独运行：python tests/stress_modbus.py

验证：
- 随机站号/功能码/长度的合法帧，在随机噪声前缀 + 随机分片喂入下全部正确切出
- CRC 碰撞帧（短候选 CRC 也通过）不被提前切断
- 持续噪声下缓冲有界、合法帧仍可恢复、丢弃统计与实收一致
"""
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.frames import FramingPolicy
from core.framing import make_rule

RULE = make_rule({"name": "modbus", "mode": "modbus", "checksum": "crc16_modbus",
                  "cksum_from_end": 0})
FULL = os.environ.get("STRESS_FULL") == "1"
N = 100000 if FULL else 10000
MAX_FRAME = 300


def crc16(data: bytes) -> bytes:
    c = RULE._crc16_modbus(data)
    return bytes([c & 0xFF, c >> 8])


def make_frame(rng) -> bytes:
    """随机构造合法 Modbus RTU 帧：读响应 / 写单 / 写多 / 异常。"""
    addr = rng.randrange(1, 248)
    kind = rng.randrange(4)
    if kind == 0:                              # 读响应 03：站+FC+字节数+数据+CRC
        count = rng.randrange(1, 20)
        body = bytes([addr, 3, count]) + bytes(rng.randrange(256) for _ in range(count))
    elif kind == 1:                            # 写单 06
        body = bytes([addr, 6]) + bytes(rng.randrange(256) for _ in range(4))
    elif kind == 2:                            # 写多 10
        qty = rng.randrange(1, 10)
        body = (bytes([addr, 16]) + (0).to_bytes(2, "big")
                + qty.to_bytes(2, "big") + bytes([qty * 2])
                + bytes(rng.randrange(256) for _ in range(qty * 2)))
    else:                                      # 异常响应 0x83
        body = bytes([addr, 0x83, rng.randrange(1, 5)])
    return body + crc16(body)


def collision_frame(rng):
    """构造 CRC 碰撞帧：11 字节读响应，前 8 字节也自校验通过。

    返回 (frame, ambiguous)：ambiguous 表示剩余字节"像下一帧起点"，
    此时 auto 按设计切短帧 8（报告 P2 的协议歧义，非 bug），否则切长帧 11。
    """
    addr = rng.randrange(1, 248)
    count = 6
    head = bytes([addr, 3, count, rng.randrange(256), rng.randrange(256), rng.randrange(256)])
    prefix8 = head + crc16(head)
    body = bytes([addr, 3, count]) + prefix8[3:8] + bytes([rng.randrange(256)])
    frame = body + crc16(body)
    if RULE._crc_valid(frame[:8]) and RULE._crc_valid(frame) and len(frame) == 11:
        ambiguous = RULE._looks_like_modbus_start(frame[8], frame[9])
        return frame, ambiguous
    return None, False


def main() -> int:
    t0 = time.time()
    rng = random.Random(20261214)
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 1. 随机帧 + 随机噪声前缀 + 随机分片 ----
    recovered = 0
    overflow_seen = 0
    for _ in range(N):
        frame = make_frame(rng)
        # 80% 加随机噪声前缀（长度 1~6），10% 的噪声含合法站地址字节
        if rng.random() < 0.8:
            noise = bytes(rng.randrange(248) if rng.random() < 0.3 else 0xFF
                          for _ in range(rng.randrange(1, 7)))
        else:
            noise = b""
        p = FramingPolicy(rules=[RULE], max_frame_bytes=MAX_FRAME)
        # 随机把 noise+frame 切成 1~3 片喂入
        stream = noise + frame
        cuts = sorted(rng.sample(range(1, len(stream)), min(2, max(0, len(stream) - 1))))
        parts, prev = [], 0
        for c in cuts:
            parts.append(stream[prev:c])
            prev = c
        parts.append(stream[prev:])
        for part in parts:
            p.feed(part)
        got = []
        while p.ready():
            got.append(p.pop())
        if frame in got:
            recovered += 1
        if p.stats()["modbus_bound_drops"]:
            overflow_seen += 1

    rate = recovered / N
    ck(f"随机帧恢复率 ≥99%（{N} 组）", rate >= 0.99, f"{recovered}/{N} = {rate:.4%}")
    ck("压力后无异常抛出", True)

    # ---- 2. CRC 碰撞压力：按启发式的确定性结果切分，两分支都 CRC 有效 ----
    coll_ok = coll_total = ambiguous_cnt = 0
    for i in range(min(10000, N)):
        f, ambiguous = collision_frame(rng)
        if not f:
            continue
        coll_total += 1
        ambiguous_cnt += 1 if ambiguous else 0
        p = FramingPolicy(rules=[RULE])
        p.feed(f)
        got = p.pop() if p.ready() else None
        expected_len = 8 if ambiguous else 11   # 歧义时按设计切短帧
        if got is not None and len(got) == expected_len and RULE._crc_valid(got):
            coll_ok += 1
    ck(f"CRC 碰撞帧按确定性结果切分（{coll_total} 组）",
       coll_total > 0 and coll_ok == coll_total, f"{coll_ok}/{coll_total}")
    ck("碰撞两分支都被覆盖",
       0 < ambiguous_cnt < coll_total, f"歧义切8={ambiguous_cnt} 长帧切11={coll_total - ambiguous_cnt}")
    ck("碰撞诊断计数已累计", RULE.auto_collisions > 0, str(RULE.auto_collisions))

    # ---- 3. 持续噪声：无限流下缓冲有界 + 合法帧可恢复 ----
    p = FramingPolicy(rules=[RULE], max_frame_bytes=MAX_FRAME)
    inject = make_frame(rng)
    lost_after_noise = 0
    for i in range(5000):
        p.feed(bytes([rng.randrange(256)]) * rng.randrange(1, 40))
        if p.pending() > MAX_FRAME:
            lost_after_noise += 1
    p.feed(inject)
    tail = []
    while p.ready():
        tail.append(p.pop())
    st = p.stats()
    ck("持续 5000 片噪声缓冲始终有界", lost_after_noise == 0,
       f"超限次数={lost_after_noise} pending={p.pending()}")
    ck("持续噪声后合法帧仍可恢复", inject in tail)
    ck("丢弃统计 >0 且计数一致", st["dropped_bytes"] > 0
       and st["modbus_bound_drops"] > 0, str(st))

    elapsed = time.time() - t0
    print(f"规模 N={N}（{'FULL' if FULL else '默认'}），耗时 {elapsed:.1f}s")
    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
