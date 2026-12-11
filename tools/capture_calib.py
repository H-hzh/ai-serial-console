"""CS1237 温度校准采集：等某一路 ADC 值稳定后输出结果。

用法：
    python runsd.py --serve                                   # 另开一个终端
    python tools/capture_calib.py --port COM10 --target 4934348

判据：
    1. 帧必须是 ff8_u32_parser 解析出来的（module=ff8）
    2. 8 路里挑出落在 target ±tol 的那一路（其余通道通常是 8388607 饱和值）
    3. 连续 stable 次都命中同一路、且值都在容差内 → 认为稳定
输出 JSON：{ok, channel, value, mean, samples, baseline}
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import rpc  # noqa: E402

BASE = "http://127.0.0.1:8766"
BASELINE = 8388607          # 未接通道的饱和值（2^23-1）


def call(command: str, args: dict | None = None, danger: bool = False) -> dict:
    return rpc.call(BASE, command, args, danger)


def pick_channel(values: list[dict], target: float, tol: float) -> tuple[int, int] | None:
    """在 8 路里选落在 target±tol 的那一路；多路命中取最接近 target 的。"""
    low, high = target * (1 - tol), target * (1 + tol)
    hits = [(v["ch"], v["u32"]) for v in values if low <= v["u32"] <= high]
    if not hits:
        return None
    hits.sort(key=lambda x: abs(x[1] - target))
    return hits[0]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM10")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--target", type=float, default=4934348)
    ap.add_argument("--tol", type=float, default=0.10)
    ap.add_argument("--stable", type=int, default=5, help="连续命中多少次算稳定")
    ap.add_argument("--timeout", type=float, default=40.0)
    ap.add_argument("--script", default="ff8_u32_parser")
    args = ap.parse_args(argv)

    out = call("port.open", {"port": args.port, "baud": args.baud, "gap_ms": 30})
    if not out["ok"]:
        print(json.dumps({"ok": False, "stage": "port.open", "error": out["error"]}, ensure_ascii=False))
        return 1
    out = call("script.activate", {"name": args.script})
    if not out["ok"]:
        print(json.dumps({"ok": False, "stage": "script.activate", "error": out["error"]}, ensure_ascii=False))
        call("port.close", {}, danger=True)
        return 1

    call("frames.clear", {}, danger=True)
    deadline = time.time() + args.timeout
    window: list[tuple[int, int]] = []
    seen = 0
    last_raw = None

    while time.time() < deadline:
        frames = call("frames.capture", {"ms": 250, "limit": 20})["result"]
        for frame in frames:
            fields = frame.get("fields") or {}
            if fields.get("module") != "ff8":
                continue
            seen += 1
            last_raw = [v["u32"] for v in fields["values"]]
            hit = pick_channel(fields["values"], args.target, args.tol)
            if hit is None:
                window.clear()
                continue
            # 换了通道就重新计数
            if window and window[-1][0] != hit[0]:
                window.clear()
            window.append(hit)

    mean = statistics.mean(v for _, v in window) if window else 0
    ok = len(window) >= args.stable
    result = {
        "ok": ok,
        "port": args.port,
        "baud": args.baud,
        "target": args.target,
        "tol": args.tol,
        "stable_frames": len(window),
        "channel": window[-1][0] if window else None,
        "value": int(round(mean)) if window else None,
        "mean": round(mean, 1) if window else None,
        "min": min((v for _, v in window), default=None),
        "max": max((v for _, v in window), default=None),
        "frames_seen": seen,
        "last_raw": last_raw,
        "baseline": BASELINE,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
