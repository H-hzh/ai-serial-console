"""汇总 calib_recorder 记录的数据，给出每路的推荐写入值。

判定“当前测的是哪一路”：该周期里均值最低、且明显低于基线的那个通道
（接上电阻会把 ADC 拉低到几百万；未接通道在 830~860 万之间）。

    python tools/calib_summary.py [--file profiles/calib_session.jsonl] [--json]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = 8388607
MIN_DROP = 100_000        # 比基线低至少这么多才算“接了电阻”
TRANSIENT = 200_000       # 低于这个值当作换通道瞬间的抖动，不参与推荐值


def load(path: Path) -> list[dict]:
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def analyse(records: list[dict]) -> dict:
    per_channel: dict[int, list[dict]] = {ch: [] for ch in range(1, 9)}
    ticks = []

    for rec in records:
        chans = [c for c in rec["channels"] if c["mean"] is not None]
        if not chans:
            ticks.append({"tick": rec["tick"], "ts": rec["ts"], "channel": None,
                          "reason": "无帧"})
            continue
        lowest = min(chans, key=lambda c: c["mean"])
        if lowest["mean"] > BASELINE - MIN_DROP:
            ticks.append({"tick": rec["tick"], "ts": rec["ts"], "channel": None,
                          "reason": "全部接近基线"})
            continue
        if lowest["mean"] < TRANSIENT:
            ticks.append({"tick": rec["tick"], "ts": rec["ts"], "channel": lowest["ch"],
                          "reason": "换通道抖动", "value": lowest["mean"]})
            continue
        ticks.append({"tick": rec["tick"], "ts": rec["ts"], "channel": lowest["ch"],
                      "value": lowest["mean"]})
        per_channel[lowest["ch"]].append({"tick": rec["tick"], "ts": rec["ts"],
                                          "mean": lowest["mean"],
                                          "min": lowest["min"], "max": lowest["max"]})

    channels = []
    for ch in range(1, 9):
        samples = per_channel[ch]
        if not samples:
            channels.append({"ch": ch, "name": "dout%d" % ch, "ticks": 0,
                             "recommend": None})
            continue
        tail = samples[-3:] if len(samples) >= 3 else samples
        recommend = int(round(statistics.median(s["mean"] for s in tail)))
        channels.append({
            "ch": ch,
            "name": "dout%d" % ch,
            "ticks": len(samples),
            "first_ts": samples[0]["ts"],
            "last_ts": samples[-1]["ts"],
            "last": int(round(samples[-1]["mean"])),
            "min": min(s["min"] for s in samples),
            "max": max(s["max"] for s in samples),
            "recommend": recommend,
        })
    return {"ticks": ticks, "channels": channels}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=str(ROOT / "profiles" / "calib_session.jsonl"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    path = Path(args.file)
    if not path.exists():
        print(f"找不到记录文件 {path}")
        return 1
    records = load(path)
    result = analyse(records)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    print(f"共 {len(records)} 个周期，来自 {path.name}\n")
    print("周期明细：")
    for t in result["ticks"]:
        if t["channel"]:
            note = t.get("reason", "")
            value = t.get("value")
            print("  #%-3d %s  dout%d  %s%s"
                  % (t["tick"], t["ts"][-8:], t["channel"],
                     "%.0f" % value if value is not None else "-",
                     ("  (" + note + ")") if note else ""))
        else:
            print("  #%-3d %s  -        %s" % (t["tick"], t["ts"][-8:], t.get("reason", "")))

    print("\n每路结果：")
    print("  通道   周期数   推荐值        最后一次      范围")
    for c in result["channels"]:
        if not c["ticks"]:
            print("  %-6s 0        -" % c["name"])
            continue
        print("  %-6s %-8d %-13d %-13d %d ~ %d"
              % (c["name"], c["ticks"], c["recommend"], c["last"], c["min"], c["max"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
