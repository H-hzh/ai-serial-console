"""PT1000 分度表：温度 ↔ 电阻 ↔ ADC 计数 互算。

分度表来源：`PT1000分度表.xlsx`（4 组温度/阻值并排，-50 ~ 220 ℃）。
计数与电阻按线性比例换算，基准点默认 4930386.347 计数 ↔ 1000.000 Ω
（25 ℃ 标准电阻标定点），可用参数覆盖。

命令行：
    python tools/pt1000.py --counts 4863150
    python tools/pt1000.py --temp 25 100
    python tools/pt1000.py --ohm 1097.35
"""

from __future__ import annotations

import argparse
import bisect
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 固件工程目录从环境变量读取；可用 --table 参数或 load_table(path) 显式指定。
MD32_DIR = Path(os.environ.get("MD32_PROJECT_DIR", ROOT / "md32_project"))
DEFAULT_TABLE = MD32_DIR / "PT1000分度表.xlsx"

REF_COUNTS = 4930386.347      # 基准计数
REF_OHM = 1000.000            # 基准电阻（Ω）

_T: list[float] = []
_R: list[float] = []


def load_table(path: Path | str = DEFAULT_TABLE) -> tuple[list[float], list[float]]:
    """读取分度表，返回按温度升序的 (温度列表, 电阻列表)。"""
    global _T, _R
    path = Path(path)
    pairs: list[tuple[float, float]] = []

    if path.suffix.lower() in (".csv", ".txt"):
        import csv
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh))
        for row in rows[1:]:
            for i in range(0, len(row) - 1, 2):
                t, r = row[i].strip(), row[i + 1].strip()
                if t and r:
                    pairs.append((float(t), float(r)))
    else:
        from openpyxl import load_workbook
        wb = load_workbook(path, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        for row in rows[1:]:
            for i in range(0, len(row) - 1, 2):
                t, r = row[i], row[i + 1]
                if isinstance(t, (int, float)) and isinstance(r, (int, float)):
                    pairs.append((float(t), float(r)))

    pairs.sort(key=lambda x: x[0])
    _T = [p[0] for p in pairs]
    _R = [p[1] for p in pairs]
    return _T, _R


def _ensure() -> None:
    if not _T:
        load_table()


def temp_to_ohm(temp: float) -> float:
    """温度 ℃ → 电阻 Ω（线性插值，超范围按端点线性外推）。"""
    _ensure()
    i = bisect.bisect_left(_T, temp)
    if i <= 0:
        i = 1
    elif i >= len(_T):
        i = len(_T) - 1
    t0, t1 = _T[i - 1], _T[i]
    r0, r1 = _R[i - 1], _R[i]
    if t1 == t0:
        return r0
    return r0 + (r1 - r0) * (temp - t0) / (t1 - t0)


def ohm_to_temp(ohm: float) -> float:
    """电阻 Ω → 温度 ℃（线性插值，超范围按端点线性外推）。"""
    _ensure()
    i = bisect.bisect_left(_R, ohm)
    if i <= 0:
        i = 1
    elif i >= len(_R):
        i = len(_R) - 1
    r0, r1 = _R[i - 1], _R[i]
    t0, t1 = _T[i - 1], _T[i]
    if r1 == r0:
        return t0
    return t0 + (t1 - t0) * (ohm - r0) / (r1 - r0)


def counts_to_ohm(counts: float, ref_counts: float = REF_COUNTS,
                  ref_ohm: float = REF_OHM) -> float:
    return ref_ohm * counts / ref_counts


def counts_to_temp(counts: float, ref_counts: float = REF_COUNTS,
                   ref_ohm: float = REF_OHM) -> float:
    """计数直接换温度；保留为兼容入口（内部 CLI 用 counts_to_ohm + ohm_to_temp）。"""
    return ohm_to_temp(counts_to_ohm(counts, ref_counts, ref_ohm))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--table", default=str(DEFAULT_TABLE))
    ap.add_argument("--counts", type=float, help="ADC 计数 → 电阻/温度")
    ap.add_argument("--temp", type=float, nargs="+", help="温度 → 期望电阻")
    ap.add_argument("--ohm", type=float, help="电阻 → 温度")
    ap.add_argument("--ref-counts", type=float, default=REF_COUNTS)
    ap.add_argument("--ref-ohm", type=float, default=REF_OHM)
    args = ap.parse_args(argv)

    T, R = load_table(args.table)
    print(f"分度表：{len(T)} 点，{T[0]:g}~{T[-1]:g} ℃，{R[0]:.3f}~{R[-1]:.3f} Ω")

    if args.counts is not None:
        ohm = counts_to_ohm(args.counts, args.ref_counts, args.ref_ohm)
        print(f"计数 {args.counts:.0f} → {ohm:.3f} Ω → {ohm_to_temp(ohm):.2f} ℃")
    if args.ohm is not None:
        print(f"电阻 {args.ohm:.3f} Ω → {ohm_to_temp(args.ohm):.2f} ℃")
    for t in args.temp or []:
        print(f"温度 {t:g} ℃ → {temp_to_ohm(t):.3f} Ω")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
