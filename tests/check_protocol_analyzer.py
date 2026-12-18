"""Protocol analyzer regression checks."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.protocol_analyzer import analyze_frames


def main():
    fixed = [bytes.fromhex("FE FE 05 01 11 12 34 56") for _ in range(3)]
    result = analyze_frames(fixed)
    assert result["count"] == 3
    assert result["common_header"] == "FE FE 05 01 11 12 34 56"
    assert any(x["protocol"] == "FEFE-OTA-like" for x in result["signatures"])
    variable = [
        bytes.fromhex("AA 03 01 02 03 00"),
        bytes.fromhex("AA 04 01 02 03 04 00"),
    ]
    result = analyze_frames(variable)
    assert result["count"] == 2
    assert result["variable_length"]
    modbus = bytes.fromhex("01 03 00 00 00 02 C4 0B")
    checked = analyze_frames([modbus, modbus])
    assert any(x["algorithm"] == "crc16_modbus" for x in checked["checksum_candidates"])
    assert any(x["protocol"] == "Modbus-RTU-like" for x in checked["signatures"])
    single = analyze_frames([modbus])
    assert single["count"] == 1 and "error" in single
    empty = analyze_frames([])
    assert empty["count"] == 0

    # 变长帧 + 少量异常帧：长度字段仍应按多数样本给出（旧算法会因 1 个离群值全盘否决）
    def make(seq, tail):
        body = bytes([0xFE, 0xFE, 0x00, len(tail) + 6 - 4, seq]) + tail
        return body + bytes([sum(body) & 0xFF])

    mixed = [make(i, bytes([3] * 8 + [2] + [0] * 36)) for i in range(1, 34)]
    mixed += [make(i, bytes([0, 2] + [0] * 6)) for i in range(1, 61)]
    mixed += [bytes.fromhex("FE FE 00 0A 01 00 02 09"),
              bytes.fromhex("FE FE 00 0A 02 00 02 08")]
    result = analyze_frames(mixed)
    assert any(x["offset"] == 3 and x["width"] == 1 and x["length_bias"] == 4
               and x["matches"] >= 90 and x["ratio"] >= 0.9
               for x in result["length_fields"]), result["length_fields"]
    assert result["format"]["length"]["offset"] == 3
    assert "长度@3" in result["format"]["description"]
    assert "sum8" in result["format"]["description"]
    assert result["format"]["matched_ratio"] >= 0.9
    # FE FE 开头但命令字不是 OTA：不应再标成 FEFE-OTA-like (high)
    assert not any(x["protocol"] == "FEFE-OTA-like" for x in result["signatures"])
    assert any(x["protocol"] == "FEFE-prefixed (generic)" for x in result["signatures"])
    # 字节分布按最长帧展开，且每行带样本数
    assert len(result["byte_positions"]) == max(len(f) for f in mixed)
    assert all(p["samples"] >= 2 for p in result["byte_positions"])

    # 校验匹配率分母只算够长的帧，短帧不应被算作不匹配
    long_frame = bytes.fromhex("01 03 00 00 00 02 C4 0B")
    checked = analyze_frames([long_frame, long_frame, b"\x01\x03"])
    c = next(x for x in checked["checksum_candidates"] if x["algorithm"] == "crc16_modbus")
    assert c["matches"] == 2 and c["samples"] == 2 and c["ratio"] == 1.0

    # 两帧恰好算出同一 bias 会 100% 匹配，但纯属巧合：置信度必须降级
    two = [bytes.fromhex("AA 01 10 20 30 40"), bytes.fromhex("AA 03 11 21 31 41 42 43")]
    two_res = analyze_frames(two)
    two_lens = two_res["length_fields"]
    assert two_lens, "两帧样本仍可给出候选，但不应高置信"
    assert all(x["confidence"] == "low" for x in two_lens), two_lens
    assert all(x["samples"] == 2 and x["value_kinds"] == 2 for x in two_lens), two_lens
    assert two_res["format"]["length"]["confidence"] == "low"

    # 样本充足（≥5 帧、长度值 ≥3 种、≥95% 一致）才给 high
    rich = []
    for i, ln in enumerate((6, 7, 8, 6, 7, 8, 7)):
        rich.append(bytes([0xAA, ln - 4]) + bytes([i] * (ln - 2)))
    rich_res = analyze_frames(rich)
    rich_len = next(x for x in rich_res["length_fields"]
                    if x["offset"] == 1 and x["width"] == 1)
    assert rich_len["confidence"] == "high", rich_len
    assert rich_len["value_kinds"] >= 3 and rich_len["samples"] >= 5, rich_len

    # CRC 置信度与长度字段共用证据模型：两条完全相同帧不得标高置信
    dup = analyze_frames([modbus, modbus])
    dup_c = next(x for x in dup["checksum_candidates"]
                 if x["algorithm"] == "crc16_modbus")
    assert dup_c["ratio"] == 1.0 and dup_c["value_kinds"] == 1
    assert dup_c["confidence"] == "low", dup_c
    dup_sig = next(x for x in dup["signatures"]
                   if x["protocol"] == "crc16_modbus")
    assert dup_sig["confidence"] == "low", dup_sig
    assert dup["format"]["checksum"]["confidence"] == "low"

    # 多条不同 Modbus 帧（多种负载、足够样本）才给高置信
    def modbus_frame(seq):
        body = bytes([1, 3, 0, 0, 0, seq])
        crc = 0xFFFF
        for b in body:
            crc ^= b
            for _ in range(8):
                crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        return body + bytes([crc & 0xFF, crc >> 8])

    rich_m = analyze_frames([modbus_frame(i) for i in range(1, 9)])
    rich_c = next(x for x in rich_m["checksum_candidates"]
                  if x["algorithm"] == "crc16_modbus")
    assert rich_c["confidence"] == "high", rich_c
    assert rich_c["value_kinds"] >= 3 and rich_c["samples"] >= 5, rich_c
    rich_sig = next(x for x in rich_m["signatures"]
                    if x["protocol"] == "crc16_modbus")
    assert rich_sig["confidence"] == "high", rich_sig
    print("check_protocol_analyzer: PASS")


if __name__ == "__main__":
    main()
