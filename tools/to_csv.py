"""把 xls / xlsx 的每张工作表导成独立 CSV（UTF-8 BOM，Excel 直接打开不乱码）。

    python tools/to_csv.py "路径\\文件.xls"
    python tools/to_csv.py "a.xls" "b.xlsx"

命名规则：单表 → `<名称>.csv`；多表 → `<名称>_<表名>.csv`，都写在源文件同目录。
用 Excel COM 只读打开，不改动源文件；公式取计算结果。
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path


def _cell(value):
    """数字规整：整数浮点写成整数，其余原样（保留完整精度）。"""
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if value is None:
        return ""
    return str(value)


def convert(path: Path) -> list[Path]:
    # Excel COM 仅 Windows 可用，且需 pywin32；延迟导入避免其它平台 import 失败
    try:
        import win32com.client as win32
    except ImportError:
        raise RuntimeError(
            "to_csv 需要 Windows + pywin32 + 已安装 Excel：pip install pywin32"
        ) from None
    app = win32.DispatchEx("Excel.Application")
    app.Visible = False
    app.DisplayAlerts = False
    wb = None
    outputs: list[Path] = []
    try:
        wb = app.Workbooks.Open(str(path), ReadOnly=True)
        sheets = [s.Name for s in wb.Sheets]
        multi = len(sheets) > 1
        for name in sheets:
            ws = wb.Worksheets(name)
            used = ws.UsedRange
            rows = used.Rows.Count
            cols = used.Columns.Count
            data = used.Value            # 一次性取整块，比逐格快得多
            if rows == 1 and cols == 1:
                data = ((data,),)
            elif rows == 1:
                data = (data,)
            elif cols == 1:
                data = tuple((v,) for v in data)

            suffix = ("_" + name) if multi else ""
            out = path.with_name(f"{path.stem}{suffix}.csv")
            with out.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                for row in data:
                    writer.writerow([_cell(v) for v in row])
            outputs.append(out)
    finally:
        if wb is not None:
            wb.Close(SaveChanges=False)
        app.Quit()
    return outputs


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    for arg in argv:
        path = Path(arg)
        if not path.exists():
            print(f"[跳过] 找不到 {path}")
            continue
        for out in convert(path):
            size = out.stat().st_size
            print(f"[OK] {out.name}  ({size} B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
