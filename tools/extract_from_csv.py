"""从 frames.export 导出的 CSV 里重新提取 8 路 ADC 读数。

为什么不能逐行解析：导出时一条帧可能被断帧切成多行（比如只剩 "FF FF"），
所以这里先把所有行的 HEX 按顺序首尾相接，再按帧头 FF FF FF F1 + 40 字节定长重新切帧。

    python tools/extract_from_csv.py exports/default-20261030-181950.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path

HEADER = b"\xff\xff\xff\xf1"
FRAME_LEN = 40
BASELINE = 8388607
BAND_LOW = 3_500_000
BAND_HIGH = 6_000_000


def load_stream(path: Path) -> tuple[bytes, list[tuple[int, str]]]:
    """把所有行的 HEX 拼成一条字节流，并记下每个偏移对应的时间。"""
    stream = bytearray()
    marks: list[tuple[int, str]] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            cell = (row.get("hex") or "").strip()
            if not cell:
                continue
            try:
                chunk = bytes(int(t, 16) for t in cell.split())
            except ValueError:
                continue
            marks.append((len(stream), row.get("time", "")))
            stream.extend(chunk)
    return bytes(stream), marks


def time_at(marks: list[tuple[int, str]], offset: int) -> str:
    stamp = ""
    for start, ts in marks:
        if start <= offset:
            stamp = ts
        else:
            break
    return stamp


def split_frames(stream: bytes) -> list[tuple[int, bytes]]:
    frames = []
    pos = 0
    total = len(stream)
    while pos + FRAME_LEN <= total:
        idx = stream.find(HEADER, pos)
        if idx < 0 or idx + FRAME_LEN > total:
            break
        frames.append((idx, stream[idx:idx + FRAME_LEN]))
        pos = idx + FRAME_LEN
    return frames


def decode(chunk: bytes) -> list[int]:
    return [int.from_bytes(chunk[4 + i * 4:8 + i * 4], "big") for i in range(8)]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--with-temp", action="store_true",
                    help="用 PT1000 分度表把计数换算成电阻、温度")
    ap.add_argument("--ref-counts", type=float, default=4930386.347,
                    help="换算基准：参考计数")
    ap.add_argument("--ref-ohm", type=float, default=1000.0,
                    help="换算基准：参考电阻(Ω)")
    ap.add_argument("--dev", type=float, default=0.5,
                    help="离群判定：偏离中位数超过该百分比(默认0.5%%)的样本剔除")
    args = ap.parse_args(argv)

    path = Path(args.csv_path)
    stream, marks = load_stream(path)
    frames = split_frames(stream)
    print(f"字节流 {len(stream)} B，切出 {len(frames)} 个完整帧")

    per_channel: dict[int, list[tuple[str, int]]] = {ch: [] for ch in range(1, 9)}
    timeline = []
    for offset, chunk in frames:
        values = decode(chunk)
        low_index = min(range(8), key=lambda i: values[i])
        low_val = values[low_index]
        if not (BAND_LOW <= low_val <= BAND_HIGH):
            timeline.append((time_at(marks, offset), None, low_val))
            continue
        ch = low_index + 1
        per_channel[ch].append((time_at(marks, offset), low_val))
        timeline.append((time_at(marks, offset), ch, low_val))

    if args.with_temp:
        import pt1000
        pt1000.load_table()

    channels = []
    for ch in range(1, 9):
        samples = per_channel[ch]
        if not samples:
            channels.append({"ch": ch, "name": "dout%d" % ch, "frames": 0, "clean": 0})
            continue
        vals = [v for _, v in samples]
        # 迭代剔除离群值：接入/断开瞬间的帧偏离很大，取干净样本的中位数
        clean = vals
        for _ in range(3):
            med = statistics.median(clean)
            kept = [v for v in clean if abs(v - med) / max(med, 1) * 100 <= args.dev]
            if len(kept) == len(clean) or not kept:
                break
            clean = kept
        median = int(round(statistics.median(clean)))
        deviation = max(abs(v - median) / max(median, 1) * 100 for v in clean)
        channels.append({
            "ch": ch, "name": "dout%d" % ch,
            "frames": len(vals), "clean": len(clean),
            "value": median,
            "min": min(clean), "max": max(clean),
            "dev_pct": round(deviation, 3),
            "first_ts": samples[0][0], "last_ts": samples[-1][0],
        })
        if args.with_temp:
            ohm = pt1000.counts_to_ohm(median, args.ref_counts, args.ref_ohm)
            channels[-1]["ohm"] = round(ohm, 3)
            channels[-1]["temp"] = round(pt1000.ohm_to_temp(ohm), 2)

    if args.json:
        print(json.dumps({"frames": len(frames), "channels": channels}, ensure_ascii=False, indent=1))
        return 0

    if args.with_temp:
        print("\n基准：%.3f 计数 = %.3f Ω" % (args.ref_counts, args.ref_ohm))
        print("\n通道   有效/总帧   计数        电阻(Ω)    温度(℃)   干净范围            最大偏差")
        for c in channels:
            if not c["frames"]:
                print("  %-6s 0" % c["name"])
                continue
            print("  %-6s %-11s %-11d %-10.3f %-9.2f %-9d~%-9d %.3f%%"
                  % (c["name"], "%d/%d" % (c["clean"], c["frames"]), c["value"],
                     c["ohm"], c["temp"], c["min"], c["max"], c["dev_pct"]))
    else:
        print("\n通道   有效/总帧   写入值      干净样本范围         最大偏差")
        for c in channels:
            if not c["frames"]:
                print("  %-6s 0" % c["name"])
                continue
            print("  %-6s %-11s %-11d %-9d~%-9d %.3f%%"
                  % (c["name"], "%d/%d" % (c["clean"], c["frames"]), c["value"],
                     c["min"], c["max"], c["dev_pct"]))

    print("\n通道切换时间线（只显示切换点）：")
    last_ch = None
    for ts, ch, val in timeline:
        if ch != last_ch:
            print("  %s  -> %s" % (ts[-8:], ("dout%d (%d)" % (ch, val)) if ch else "空闲"))
            last_ch = ch
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
