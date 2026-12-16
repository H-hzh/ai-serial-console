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
    print("check_protocol_analyzer: PASS")


if __name__ == "__main__":
    main()
