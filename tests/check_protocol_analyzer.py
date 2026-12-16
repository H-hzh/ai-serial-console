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
    print("check_protocol_analyzer: PASS")


if __name__ == "__main__":
    main()
