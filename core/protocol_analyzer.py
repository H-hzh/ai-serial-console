"""Heuristic protocol analysis for captured frames (read-only, no auto-apply)."""
from __future__ import annotations

from collections import Counter
from functools import reduce
from typing import Iterable


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


_OTA_CMDS = {0x01, 0x05, 0x11, 0x12, 0x13}


def _checksum_matches(frames: list[bytes]) -> list[dict]:
    algorithms = {
        "sum8": (1, lambda b: sum(b) & 0xFF),
        "xor8": (1, lambda b: reduce(int.__xor__, b, 0)),
        "lrc": (1, lambda b: (-sum(b)) & 0xFF),
        "crc8": (1, lambda b: _crc8(b)),
        "crc16_modbus": (2, lambda b: _crc16(b, 0xA001, 0xFFFF, 0x0000)),
        "crc16_ccitt": (2, lambda b: _crc16(b, 0x1021, 0xFFFF, 0x0000)),
    }
    found = []
    for name, (width, fn) in algorithms.items():
        for endian in (("be", "le") if width == 2 else ("be",)):
            valid = 0
            checked = 0
            payloads: set[bytes] = set()       # 去重后的有效帧体，衡量样本多样性
            for frame in frames:
                if len(frame) <= width:
                    continue
                checked += 1
                payloads.add(bytes(frame[:-width]))
                calc = fn(frame[:-width])
                expected = calc.to_bytes(width, "big" if endian == "be" else "little")
                valid += frame[-width:] == expected
            # 分母只算真正参与校验的帧；短帧跳过不应拉低匹配率
            ratio = valid / checked if checked else 0
            kinds = len(payloads)
            # 与长度字段统一的证据模型：两条完全相同（或只有单一负载）的帧
            # 即便 100% 匹配也不能算高置信——没有第二个独立数据点验证算法。
            if kinds >= 2:
                if checked >= 5 and kinds >= 3 and ratio >= 0.95:
                    confidence = "high"
                elif checked >= 3 and ratio >= 0.8:
                    confidence = "medium"
                else:
                    confidence = "low"
            else:
                confidence = "low"
            if ratio >= 0.8:
                found.append({"algorithm": name, "field": "trailing", "width": width,
                              "byte_order": endian, "matches": valid,
                              "samples": checked, "ratio": round(ratio, 3),
                              "value_kinds": kinds, "confidence": confidence})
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
    max_width = max(len(f) for f in frames)
    out = []
    # 不按最短帧截断搜索窗口：变长样本里短帧可能只有 14 字节，长帧却有 46 字节
    for offset in range(prefix_len, min(prefix_len + 16, max_width)):
        for width in (1, 2):
            # 单字节不存在字节序差异，避免同一候选报两遍
            endians = ("big",) if width == 1 else ("big", "little")
            for endian in endians:
                votes: Counter[int] = Counter()
                usable = 0
                for frame in frames:
                    if len(frame) < offset + width:
                        continue
                    usable += 1
                    value = int.from_bytes(frame[offset:offset + width], endian)
                    votes[len(frame) - value] += 1
                if usable < 2:
                    continue
                bias, matches = votes.most_common(1)[0]
                ratio = matches / usable
                values = {
                    int.from_bytes(f[offset:offset + width], endian)
                    for f in frames if len(f) >= offset + width
                }
                # 多数样本一致即可；少量截断/异类帧不应让整个候选消失。
                # 但置信度必须考虑样本量与长度值的多样性：2 帧恰好算出同一 bias
                # 会得到 100% 匹配，纯属巧合，不能标成 high。
                kinds = len(values)
                if ratio >= 0.8 and kinds > 1:
                    if usable >= 5 and kinds >= 3 and ratio >= 0.95:
                        confidence = "high"
                    elif usable >= 3 and kinds >= 2:
                        confidence = "medium"
                    else:
                        confidence = "low"   # 样本太少或长度值种类不足
                    out.append({"offset": offset, "width": width, "byte_order": endian,
                                "length_bias": bias, "matches": matches,
                                "samples": usable, "ratio": round(ratio, 3),
                                "value_kinds": kinds, "outliers": usable - matches,
                                "confidence": confidence})
    return sorted(out, key=lambda x: (-x["ratio"], x["offset"], x["width"]))


def _frame_format(prefix_hex: str, tail_hex: str,
                  lengths: list[dict], checksums: list[dict]) -> dict:
    """把分散的候选拼成一条可读的帧格式推测。"""
    length = None
    checksum = None
    if lengths:
        best = lengths[0]
        length = {"offset": best["offset"], "width": best["width"],
                  "bias": best["length_bias"], "matches": best["matches"],
                  "samples": best["samples"], "ratio": best["ratio"],
                  "value_kinds": best.get("value_kinds"),
                  "confidence": best.get("confidence")}
    if checksums:
        best = checksums[0]
        checksum = {"algorithm": best["algorithm"], "width": best["width"],
                    "matches": best["matches"], "samples": best["samples"],
                    "ratio": best["ratio"], "value_kinds": best.get("value_kinds"),
                    "confidence": best.get("confidence")}
    parts = []
    if prefix_hex:
        parts.append(prefix_hex)
    if length:
        bias = length["bias"]
        bias_text = f"帧长=值+{bias}" if bias >= 0 else f"帧长=值{bias}"
        parts.append(f"[长度@{length['offset']}:{length['width']}B, {bias_text}, "
                     f"{length['matches']}/{length['samples']}]")
    parts.append("...")
    if checksum:
        parts.append(f"[{checksum['algorithm']}@尾{checksum['width']}B, "
                     f"{checksum['matches']}/{checksum['samples']}]")
    if tail_hex:
        parts.append(tail_hex)
    ratios = [x["ratio"] for x in (length, checksum) if x]
    return {
        "description": " ".join(parts),
        "length": length,
        "checksum": checksum,
        "matched_ratio": round(min(ratios), 3) if ratios else None,
    }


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
    # 按最长帧展开：变长样本中，只在长帧出现的字段对写解析脚本同样重要
    for offset in range(max_len):
        values = [f[offset] for f in frames if len(f) > offset]
        counts = Counter(values)
        positions.append({"offset": offset, "unique": len(counts),
                          "constant": len(counts) == 1, "samples": len(values),
                          "most_common": [{"value": f"{b:02X}", "count": n}
                                          for b, n in counts.most_common(3)]})
    signatures = []
    if all(len(f) >= 2 and f[:2] == b"\xFE\xFE" for f in frames):
        ota_hits = sum(1 for f in frames if len(f) >= 5 and f[4] in _OTA_CMDS)
        if ota_hits / len(frames) >= 0.8:
            signatures.append({"protocol": "FEFE-OTA-like", "confidence": "high",
                               "reason": f"均以 FE FE 开头，且 {ota_hits}/{len(frames)} 帧命令字属于 OTA 命令集"})
        else:
            signatures.append({"protocol": "FEFE-prefixed (generic)", "confidence": "medium",
                               "reason": "均以 FE FE 开头，但命令字段不符合已知 OTA 特征"})
    if all(len(f) >= 4 and 1 <= f[0] <= 247 and f[1] in (1,2,3,4,5,6,15,16,17,22,23)
           for f in frames):
        signatures.append({"protocol": "Modbus-RTU-like", "confidence": "medium",
                           "reason": "地址与功能码符合常见 Modbus RTU 范围"})
    checksum = _checksum_matches(frames)
    if checksum:
        best = checksum[0]
        conf = best.get("confidence", "low")
        signatures.append({"protocol": best["algorithm"], "confidence": conf,
                           "reason": (f"尾部校验匹配 {best['matches']}/{best['samples']} 帧，"
                                      f"{best.get('value_kinds', 1)} 种不同负载；"
                                      f"置信度 {conf}")})
    lengths = _length_candidates(frames, prefix)
    prefix_hex = _hex(frames[0][:prefix])
    tail_hex = _hex(frames[0][-suffix:]) if suffix else ""
    examples = [{"length": len(f), "hex": _hex(f)} for f in frames[-5:]]
    return {
        "count": len(frames), "min_len": min_len, "max_len": max_len,
        "common_header": prefix_hex,
        "common_tail": tail_hex,
        "variable_length": min_len != max_len,
        "format": _frame_format(prefix_hex, tail_hex, lengths, checksum),
        "length_fields": lengths[:8],
        "checksum_candidates": checksum,
        "signatures": signatures,
        "byte_positions": positions,
        "examples": examples,
        "notes": [
            "分析结果是启发式建议，不代表已确认协议。",
            "长度字段按多数样本推断，matches/samples 为匹配比例；异常帧不否决整个候选。",
            "长度字段与校验算法共用证据模型：样本数、去重负载数(value_kinds)、匹配数与匹配率共同决定置信度；"
            "仅 1~2 种负载或不足 3 帧不得标高置信。",
            "长度字段和校验算法需要结合更多样本及设备协议文档复核。",
            "本命令只读，不会自动修改断帧规则或向设备发送数据。"
        ]
    }
