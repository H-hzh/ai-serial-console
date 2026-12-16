"""Heuristic protocol analysis for captured frames (read-only, no auto-apply)."""
from __future__ import annotations

from collections import Counter
from typing import Iterable


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _checksum_matches(frames: list[bytes]) -> list[dict]:
    algorithms = {
        "sum8": (1, lambda b: sum(b) & 0xFF),
        "xor8": (1, lambda b: __import__("functools").reduce(int.__xor__, b, 0)),
        "lrc": (1, lambda b: (-sum(b)) & 0xFF),
        "crc8": (1, lambda b: _crc8(b)),
        "crc16_modbus": (2, lambda b: _crc16(b, 0xA001, 0xFFFF, 0x0000)),
        "crc16_ccitt": (2, lambda b: _crc16(b, 0x1021, 0xFFFF, 0x0000)),
    }
    found = []
    for name, (width, fn) in algorithms.items():
        for endian in (("be", "le") if width == 2 else ("be",)):
            valid = 0
            for frame in frames:
                if len(frame) <= width:
                    continue
                calc = fn(frame[:-width])
                expected = calc.to_bytes(width, "big" if endian == "be" else "little")
                valid += frame[-width:] == expected
            ratio = valid / len(frames) if frames else 0
            if ratio >= 0.8:
                found.append({"algorithm": name, "field": "trailing", "width": width,
                              "byte_order": endian, "matches": valid,
                              "samples": len(frames), "ratio": round(ratio, 3)})
    return sorted(found, key=lambda x: (-x["ratio"], x["algorithm"], x["byte_order"]))


def _crc8(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def _crc16(data: bytes, polynomial: int, initial: int, xorout: int) -> int:
    crc = initial
    for byte in data:
        if polynomial == 0xA001:
            crc ^= byte
            for _ in range(8):
                crc = (crc >> 1) ^ polynomial if crc & 1 else crc >> 1
        else:
            crc ^= byte << 8
            for _ in range(8):
                crc = ((crc << 1) ^ polynomial) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc ^ xorout


def _length_candidates(frames: list[bytes], prefix_len: int) -> list[dict]:
    if len(frames) < 2:
        return []
    max_width = min(len(f) for f in frames)
    out = []
    for offset in range(prefix_len, min(prefix_len + 12, max_width)):
        for width in (1, 2):
            if offset + width > max_width:
                continue
            for endian in ("big", "little"):
                biases = {len(frame) - int.from_bytes(frame[offset:offset + width], endian)
                          for frame in frames}
                if len(biases) == 1:
                    bias = biases.pop()
                    values = [int.from_bytes(f[offset:offset + width], endian) for f in frames]
                    if len(set(values)) > 1:
                        out.append({"offset": offset, "width": width, "byte_order": endian,
                                    "length_bias": bias, "matches": len(frames),
                                    "confidence": "high"})
    return out


def analyze_frames(raw_frames: Iterable[bytes], limit: int = 100) -> dict:
    frames = [bytes(f) for f in list(raw_frames)[-max(2, min(int(limit), 200)):] if f]
    if not frames:
        return {"count": 0, "error": "没有可分析的帧"}
    if len(frames) < 2:
        return {"count": len(frames), "error": "至少需要 2 帧才能进行结构推断"}
    min_len, max_len = min(map(len, frames)), max(map(len, frames))
    prefix = 0
    while prefix < min_len and all(f[prefix] == frames[0][prefix] for f in frames):
        prefix += 1
    suffix = 0
    while suffix < min_len - prefix and all(f[-1-suffix] == frames[0][-1-suffix] for f in frames):
        suffix += 1
    positions = []
    for offset in range(min_len):
        counts = Counter(f[offset] for f in frames)
        positions.append({"offset": offset, "unique": len(counts),
                          "constant": len(counts) == 1,
                          "most_common": [{"value": f"{b:02X}", "count": n}
                                          for b, n in counts.most_common(3)]})
    signatures = []
    if all(len(f) >= 5 and f[:2] == b"\xFE\xFE" for f in frames):
        signatures.append({"protocol": "FEFE-OTA-like", "confidence": "high",
                           "reason": "所有样本均以 FE FE 开头"})
    if all(len(f) >= 4 and 1 <= f[0] <= 247 and f[1] in (1,2,3,4,5,6,15,16,17,22,23)
           for f in frames):
        signatures.append({"protocol": "Modbus-RTU-like", "confidence": "medium",
                           "reason": "地址与功能码符合常见 Modbus RTU 范围"})
    checksum = _checksum_matches(frames)
    if checksum:
        signatures.append({"protocol": checksum[0]["algorithm"], "confidence": "high",
                           "reason": "尾部校验在多数样本中匹配"})
    lengths = _length_candidates(frames, prefix)
    examples = [{"length": len(f), "hex": _hex(f)} for f in frames[-5:]]
    return {
        "count": len(frames), "min_len": min_len, "max_len": max_len,
        "common_header": _hex(frames[0][:prefix]),
        "common_tail": _hex(frames[0][-suffix:]) if suffix else "",
        "variable_length": min_len != max_len,
        "length_fields": lengths[:8],
        "checksum_candidates": checksum,
        "signatures": signatures,
        "byte_positions": positions,
        "examples": examples,
        "notes": [
            "分析结果是启发式建议，不代表已确认协议。",
            "长度字段和校验算法需要结合更多样本及设备协议文档复核。",
            "本命令只读，不会自动修改断帧规则或向设备发送数据。"
        ]
    }
