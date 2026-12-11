import os
import re, zipfile, struct
import xml.etree.ElementTree as ET
from pathlib import Path

MD32_DIR = Path(os.environ.get("MD32_PROJECT_DIR", Path(__file__).resolve().parent.parent / "md32_project"))
HDR = MD32_DIR / "Aplication" / "adc_uid_calibration.h"
XLSX = MD32_DIR / "副本cs1237温度校准.xlsx"

src = HDR.read_text(encoding="utf-8", errors="replace")
count = int(re.search(r"ADC_UID_CALIBRATION_GROUP_COUNT (\d+)U", src).group(1))

# --- 固件：UID 表
uid_blk = src[src.index("static const uint8_t adc_uid_list"):]
uid_blk = uid_blk[:uid_blk.index("};")]
fw_uid = []
for m in re.finditer(r"\{([^{}]*)\}", uid_blk):
    vals = re.findall(r"0x([0-9A-Fa-f]{2})", m.group(1))
    if len(vals) == 12:
        fw_uid.append(" ".join(v.upper() for v in vals))

# --- 固件：系数表
k_blk = src[src.index("static const float adc_uid_calibration_table"):]
k_blk = k_blk[:k_blk.index("};")]
fw_k = []
for m in re.finditer(r"\{([^{}]*)\}", k_blk):
    vals = re.findall(r"([0-9]*\.[0-9]+)f", m.group(1))
    if len(vals) == 8:
        fw_k.append([float(v) for v in vals])

print(f"固件: COUNT={count}  UID 组={len(fw_uid)}  系数组={len(fw_k)}")

# --- 表格
z = zipfile.ZipFile(XLSX)
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
wb = ET.fromstring(z.read("xl/workbook.xml"))
ss = ET.fromstring(z.read("xl/sharedStrings.xml"))
strs = ["".join(t.text or "" for t in si.iter(NS + "t")) for si in ss]
rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
rmap = {r.get("Id"): r.get("Target") for r in rels}
sheets = {sh.get("name"): "xl/" + rmap[sh.get(R)].lstrip("/") for sh in wb.find(NS + "sheets")}

def cell(root, ref):
    for c in root.iter(NS + "c"):
        if c.get("r") == ref:
            v = c.find(NS + "v")
            if v is None: return None
            return strs[int(v.text)] if c.get("t") == "s" else v.text
    return None

pages = {}
for name, path in sheets.items():
    if not re.fullmatch(r"uid\d+", name):
        continue
    root = ET.fromstring(z.read(path))
    b1 = cell(root, "B1") or ""
    m = re.search(r"\[([0-9A-Fa-f ]+)\]", b1)
    uid = " ".join(x.upper() for x in m.group(1).split()) if m else "?"
    ks = []
    for r in range(3, 11):
        v = cell(root, f"D{r}")
        ks.append(float(v) if v else None)
    pages[name] = {"uid": uid, "k": ks}

print(f"表格: 校准页 {len(pages)} 个 -> {sorted(pages, key=lambda s:int(s[3:]))}")

# --- 重复检查
dup_fw = {u for u in fw_uid if fw_uid.count(u) > 1}
dup_pg = {}
for n, p in pages.items():
    dup_pg.setdefault(p["uid"], []).append(n)
dup_pg = {u: v for u, v in dup_pg.items() if len(v) > 1}
print(f"\n固件重复 UID: {dup_fw or '无'}")
print(f"表格重复 UID: {dup_pg or '无'}")

# --- 逐组比对
print(f"\n{'组':>3} {'UID':<38} {'表格页':<7} 最大系数偏差   结论")
bad = 0
for i in range(len(fw_uid)):
    uid = fw_uid[i]
    pg = next((n for n, p in pages.items() if p["uid"] == uid), None)
    if pg is None:
        print(f"{i:>3} {uid:<38} {'—':<7} {'—':>12}   ✗ 表格无此页")
        bad += 1
        continue
    diffs = [abs(a - b) for a, b in zip(fw_k[i], pages[pg]["k"]) if b is not None]
    mx = max(diffs) if diffs else 9
    ok = len(diffs) == 8 and mx < 5e-7
    print(f"{i:>3} {uid:<38} {pg:<7} {mx:>12.2e}   {'✓ 一致' if ok else '✗ 不一致'}")
    if not ok: bad += 1
print(f"\n结论：{len(fw_uid)} 组中 {len(fw_uid)-bad} 组一致，{bad} 组有问题")
