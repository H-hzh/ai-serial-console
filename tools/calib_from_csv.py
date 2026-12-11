"""从导出的 CSV 里提取 8 路 ADC 校准值：等 A1 温度稳定后，把稳的那几帧 dout 打出来。

用法：
    python tools/calib_from_csv.py "<导出的csv>"

输出（制表符分隔，每行一组；默认打到屏幕，也可给第二个参数写文件）：
    python tools/calib_from_csv.py "<csv>" dout.txt
    python tools/calib_from_csv.py "<csv>" > dout.txt        # 等效

    4877881 4814301 4827643 4875954 4846469 4892990 4823563 4876002
    ...

- 只输出**稳定窗口内**的帧：判据是 A1 温度连续帧极差 ≤ --band（默认 0.10℃），且至少 --min-frames 帧。
- 8 路同时接电阻时，只输出"8 路全都有效"的整行；单路轮流接时，每行只有当前那一路有值，
  其余显示 8388607（饱和值）。
- 说明信息（时间范围、每路中位计数/电阻/温度）走 stderr，不污染数据。

选项：
    --ref 4930386.347   基准计数（对应 1000.000 Ω）
    --band 0.10         稳定判据：连续帧内 A1 温度极差上限（℃）
    --min-frames 5      稳定段最少帧数
    --nomin             不按反序映射（默认 A1 的 a..h 对应 dout8..dout1）
    --sheet uid5        同时写入 xlsx 的指定工作表（同名表会被覆盖）
    --xlsx <路径>       校准表路径
"""

from __future__ import annotations

import argparse
import csv
import os
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pt1000  # noqa: E402

REF_COUNTS = 4930386.347
MD32_DIR = Path(os.environ.get("MD32_PROJECT_DIR", Path(__file__).resolve().parent.parent / "md32_project"))
DEFAULT_XLSX = MD32_DIR / "副本cs1237温度校准.xlsx"
HDR_F1 = b"\xff\xff\xff\xf1"
HDR_A1 = b"\xaa\xaa\xaa\xa1"


def read_stream(path: Path):
    """把 CSV 的 hex 列拼成一条字节流，同时记录每段对应的原始时间。"""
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
            marks.append((len(stream), (row.get("time") or "").strip()))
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


def split_frames(stream: bytes):
    """切出 F1（40B，8×u32）与 A1（24B，8×i16）两种帧，按出现顺序返回。"""
    frames = []
    pos = 0
    total = len(stream)
    while pos < total:
        i1 = stream.find(HDR_F1, pos)
        i2 = stream.find(HDR_A1, pos)
        cands = [(i1, HDR_F1, 40, "adc"), (i2, HDR_A1, 24, "temp")]
        cands = [c for c in cands if c[0] >= 0]
        if not cands:
            break
        idx, hdr, size, kind = min(cands, key=lambda c: c[0])
        if idx + size > total:
            break
        chunk = stream[idx:idx + size]
        if chunk[-4:] != (b"\xff" * 4 if kind == "adc" else b"\xaa" * 4):
            pos = idx + 1
            continue
        if kind == "adc":
            values = [int.from_bytes(chunk[4 + k * 4:8 + k * 4], "big") for k in range(8)]
        else:
            values = [int.from_bytes(chunk[4 + k * 2:6 + k * 2], "big", signed=True) / 100
                      for k in range(8)]
        frames.append({"kind": kind, "offset": idx, "values": values})
        pos = idx + size
    return frames


def pair_packets(frames, marks):
    """把相邻的 F1 + A1 配成一条记录（设备每包先发 F1 再发 A1）。"""
    packets = []
    pending = None
    for fr in frames:
        if fr["kind"] == "adc":
            pending = fr
            continue
        if pending is not None:
            packets.append({"time": time_at(marks, pending["offset"]),
                            "adc": pending["values"], "temp": fr["values"]})
            pending = None
        else:
            packets.append({"time": time_at(marks, fr["offset"]),
                            "adc": None, "temp": fr["values"]})
    return packets


def stable_window(samples, band: float, min_n: int):
    """samples: [(time, value)]；返回最长稳定窗口的 (i, j) 下标。"""
    best = None
    n = len(samples)
    for i in range(n):
        lo = hi = samples[i][1]
        j = i
        while j + 1 < n:
            v = samples[j + 1][1]
            if max(hi, v) - min(lo, v) <= band:
                lo, hi = min(lo, v), max(hi, v)
                j += 1
            else:
                break
        if j - i + 1 >= min_n and (best is None or (j - i) > (best[1] - best[0])):
            best = (i, j)
    return best


def analyse(path: Path, ref: float, band: float, min_n: int, reverse: bool):
    stream, marks = read_stream(path)
    frames = split_frames(stream)
    packets = pair_packets(frames, marks)
    for k, pk in enumerate(packets):
        pk["idx"] = k
    n_adc = sum(1 for p in packets if p["adc"])
    n_tmp = sum(1 for p in packets if p["temp"])

    results = []
    for temp_idx in range(8):
        ch_name = "abcdefgh"[temp_idx]
        dout_no = (8 - temp_idx) if reverse else (temp_idx + 1)
        samples = []
        for p in packets:
            if not p["temp"] or not p["adc"]:
                continue
            t = p["temp"][temp_idx]
            if -99 < t < 200:                       # -100 是"未接"哨兵值
                samples.append((p["time"], t, p["adc"][dout_no - 1], p["idx"]))
        entry = {"dout": "dout%d" % dout_no, "a1": ch_name,
                 "valid": len(samples), "stable": None, "span": None}
        if samples:
            win = stable_window([(s[0], s[1]) for s in samples], band, min_n)
            if win:
                seg = samples[win[0]:win[1] + 1]
                entry["span"] = (seg[0][3], seg[-1][3])
                temps = [s[1] for s in seg]
                counts = [s[2] for s in seg]
                med_t = statistics.median(temps)
                med_c = statistics.median(counts)
                entry["stable"] = {
                    "from": seg[0][0][-12:], "to": seg[-1][0][-12:], "frames": len(seg),
                    "temp": round(med_t, 2),
                    "counts": int(round(med_c)),
                    "spread": round(max(temps) - min(temps), 2),
                    "ohm": round(med_c / ref * 1000, 3),
                    "k": round(ref / med_c, 9),
                    "ppm": int(round((med_c - ref) / ref * 1e6)),
                }
        results.append(entry)

    return {"file": str(path), "time_from": marks[0][1] if marks else "",
            "time_to": marks[-1][1] if marks else "",
            "frames_adc": n_adc, "frames_temp": n_tmp,
            "ref": ref, "band": band, "channels": results,
            "packets": packets}


def print_rows(data: dict, out: str = "") -> None:
    """打印稳定窗口内每一帧的 8 个 dout 值，制表符分隔，每行一组。

    数据行只走 stdout（可直接复制进 Excel），说明信息走 stderr。
    """
    spans = [c["span"] for c in data["channels"] if c["span"]]
    if not spans:
        print("没有通道找到稳定段（可放宽 --band 或减小 --min-frames）", file=sys.stderr)
        return
    start_i = max(s0 for s0, _ in spans)
    end_i = min(s1 for _, s1 in spans)
    if start_i > end_i:                      # 各路不同时稳定：取并集
        start_i = min(s0 for s0, _ in spans)
        end_i = max(s1 for _, s1 in spans)

    covered = set()
    for c in data["channels"]:
        if c["span"]:
            covered.update(range(c["span"][0], c["span"][1] + 1))
    window = [p for p in data["packets"]
              if start_i <= p["idx"] <= end_i and p["adc"] and p["idx"] in covered]
    # 优先输出"8 路都有效"的整行（8 路同时接电阻的场景）
    all_valid = [p for p in window
                 if all(1e5 < v < 8_000_000 for v in p["adc"])]
    rows = all_valid if all_valid else window
    if not all_valid:
        print("注意：没有 8 路同时有效的帧，改为输出稳定窗口内的全部帧（未接通道显示 8388607）",
              file=sys.stderr)

    lines = ["\t".join(str(v) for v in p["adc"]) for p in rows]
    if out:
        Path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"数据已写入 {out}（{len(lines)} 行）", file=sys.stderr)
    else:
        print("\n".join(lines))
        sys.stdout.flush()

    print(f"文件 {data['file']}", file=sys.stderr)
    print(f"时间 {data['time_from']} ~ {data['time_to']}  ADC帧 {data['frames_adc']}  "
          f"温度帧 {data['frames_temp']}", file=sys.stderr)
    print(f"稳定窗口 {rows[0]['time'][-12:] if rows else '-'} ~ "
          f"{rows[-1]['time'][-12:] if rows else '-'}，输出 {len(rows)} 行", file=sys.stderr)
    for c in data["channels"]:
        st = c["stable"]
        if not st:
            print(f"  {c['dout']}: 无稳定段（有效 {c['valid']} 帧）", file=sys.stderr)
            continue
        print(f"  {c['dout']}: 中位计数 {st['counts']}  {st['ohm']:.3f} Ω  A1 {st['temp']:+.2f}℃  "
              f"{st['frames']} 帧", file=sys.stderr)


def write_sheet(data: dict, xlsx: Path, sheet: str, uid_hex: str = "") -> None:
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill

    wb = load_workbook(xlsx)
    if sheet in wb.sheetnames:
        del wb[sheet]
    ws = wb.create_sheet(sheet)
    ws["A1"] = sheet
    ws["A1"].font = Font(bold=True)
    if uid_hex:
        ws["B1"] = "ID(Hex) : [%s]" % uid_hex
    ws["H1"] = ("换算基准：%.3f 计数 = 1000.000 Ω；dout 计数与 A1 温度取自同一包，"
                "等 A1 稳定后取中位" % data["ref"])
    ws["H1"].font = Font(size=9)
    heads = ["", "真实ADC", "芯片ADC", "校准系数", "电阻 (Ω)", "温度 (℃)", "稳态段"]
    for i, h in enumerate(heads):
        if h:
            c = ws.cell(2, i + 1, h)
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="DDEBF7")
    for idx, c in enumerate(data["channels"]):
        r = idx + 3
        st = c["stable"]
        ws.cell(r, 1, c["dout"])
        ws.cell(r, 2, data["ref"])
        if st:
            ws.cell(r, 3, st["counts"])
            ws.cell(r, 4, st["k"])
            ws.cell(r, 5, st["ohm"])
            ws.cell(r, 6, st["temp"])
            ws.cell(r, 7, "%s~%s n=%d 极差%.2f℃" % (st["from"], st["to"], st["frames"], st["spread"]))
            ws.cell(r, 4).number_format = "0.000000000"
            ws.cell(r, 5).number_format = "0.000"
            ws.cell(r, 6).number_format = "0.00"
    for col, w in zip("ABCDEFGH", [9, 13, 12, 14, 11, 10, 30, 50]):
        ws.column_dimensions[col].width = w
    wb.save(xlsx)
    print(f"\n已写入 {xlsx.name} 的 {sheet} 页")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("out", nargs="?", default="",
                    help="数据行写入该文件（省略则打印到屏幕；也可用 > 重定向）")
    ap.add_argument("--ref", type=float, default=REF_COUNTS)
    ap.add_argument("--band", type=float, default=0.10)
    ap.add_argument("--min-frames", type=int, default=5)
    ap.add_argument("--nomin", action="store_true", help="不按反序映射（A1 a..h → dout1..8）")
    ap.add_argument("--sheet", default="")
    ap.add_argument("--xlsx", default=str(DEFAULT_XLSX))
    ap.add_argument("--uid", default="", help="写入表格时填的 UID(Hex)，如 '32 12 3B ...'")
    args = ap.parse_args(argv)

    path = Path(args.csv)
    if not path.exists():
        print(f"找不到 {path}")
        return 1
    pt1000.load_table()
    data = analyse(path, args.ref, args.band, args.min_frames, not args.nomin)
    print_rows(data, args.out)
    if args.sheet:
        write_sheet(data, Path(args.xlsx), args.sheet, args.uid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
