"""按固定间隔采集 8 路 ADC，一直跑到被停止为止。

用途：一个一个接电阻测 ADC —— 每 10 秒取一次当前读数，全部先记到 JSONL，
等人工确认后再统一写表。

每个周期：
    1. 清空帧缓冲
    2. 采集 burst 秒
    3. 逐通道统计 mean / min / max / 帧数
    4. 追加一行 JSONL（同时打印一行摘要）

    python tools/calib_recorder.py --port COM10 --interval 10 --burst 1.5 \\
        --out profiles/calib_session.jsonl
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import rpc  # noqa: E402

BASE = "http://127.0.0.1:8766"
BASELINE = 8388607          # 未接通道的饱和值 2^23-1

_stop = False


def _on_signal(signum, _frame) -> None:
    global _stop
    _stop = True
    print(f"\n收到信号 {signum}，准备退出…", flush=True)


def call(command: str, args: dict | None = None, danger: bool = False) -> dict:
    return rpc.call(BASE, command, args, danger)


def ensure_link(port: str, baud: int) -> bool:
    status = call("port.status")
    if status["ok"] and status["result"]["open"]:
        return True
    out = call("port.open", {"port": port, "baud": baud, "gap_ms": 30})
    if not out["ok"]:
        print(f"[错误] 打开 {port} 失败：{out['error']}", flush=True)
        return False
    print(f"[信息] 已连接 {port} @ {baud}", flush=True)
    return True


def sample(burst: float) -> dict:
    """采一段时间，返回逐通道统计。"""
    call("frames.clear", {}, danger=True)
    deadline = time.time() + burst
    acc: dict[int, list[int]] = {}
    while time.time() < deadline:
        frames = call("frames.capture", {"ms": 200, "limit": 30})["result"]
        for frame in frames:
            fields = frame.get("fields") or {}
            if fields.get("module") != "ff8":
                continue
            for v in fields["values"]:
                acc.setdefault(v["ch"], []).append(v["u32"])

    channels = []
    for ch in range(1, 9):
        vals = acc.get(ch) or []
        if not vals:
            channels.append({"ch": ch, "n": 0, "mean": None, "min": None, "max": None})
            continue
        channels.append({
            "ch": ch,
            "n": len(vals),
            "mean": round(sum(vals) / len(vals), 1),
            "min": min(vals),
            "max": max(vals),
        })
    return {"channels": channels}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM10")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--interval", type=float, default=10.0, help="采样间隔（秒）")
    ap.add_argument("--burst", type=float, default=1.5, help="每个周期取数时长（秒）")
    ap.add_argument("--out", default=str(ROOT / "profiles" / "calib_session.jsonl"))
    ap.add_argument("--baseline", type=int, default=BASELINE)
    ap.add_argument("--active-delta", type=int, default=4096,
                    help="与基线的偏差超过该值才算“接了电阻”")
    ap.add_argument("--below-only", dest="below_only", action="store_true", default=True,
                    help="只把低于基线（电阻拉低 ADC）的通道算作测量中，默认开启")
    ap.add_argument("--any-side", dest="below_only", action="store_false",
                    help="任意方向偏离基线都算测量中")
    args = ap.parse_args(argv)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("", encoding="utf-8")          # 重新开始：清空旧记录

    print(f"[开始] 每 {args.interval:g}s 采 {args.burst:g}s，记录写入 {out_path}", flush=True)
    print(f"[开始] 基线 {args.baseline}，偏差 >{args.active_delta} 视为已接电阻", flush=True)

    tick = 0
    while not _stop:
        cycle_start = time.time()
        tick += 1
        if not ensure_link(args.port, args.baud):
            time.sleep(min(args.interval, 5))
            continue

        stats = sample(args.burst)

        def is_active(c: dict) -> bool:
            mean = c["mean"]
            if mean is None:
                return False
            if args.below_only:
                return mean < args.baseline - args.active_delta
            return abs(mean - args.baseline) > args.active_delta

        active = [c for c in stats["channels"] if is_active(c)]
        record = {
            "tick": tick,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "port": args.port,
            "active": [c["ch"] for c in active],
            "channels": stats["channels"],
        }
        with out_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

        if active:
            desc = "  ".join("dout%d=%.0f" % (c["ch"], c["mean"]) for c in active)
            print(f"[{record['ts']}] #{tick} 测量中 {desc}", flush=True)
        else:
            print(f"[{record['ts']}] #{tick} 8 路都在基线（未接电阻）", flush=True)

        elapsed = time.time() - cycle_start
        wait = max(0.0, args.interval - elapsed)
        end = time.time() + wait
        while not _stop and time.time() < end:
            time.sleep(0.2)

    print(f"[结束] 共记录 {tick} 次，文件：{out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
