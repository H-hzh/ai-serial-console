"""多帧类型解析：FF8（32 位 ADC）、PTC（16 位温度）、EF8（带长度+校验的温度应答）

三种帧用帧头区分，前两种定长，第三种带长度字段是变长：

    F1 帧（40 B，定长）
        [0..3]   FF FF FF F1
        [4..35]  dout1..dout8   8 × 32 位，大端
        [36..39] FF FF FF FF

    A1 帧（24 B，定长）
        [0..3]   AA AA AA A1
        [4..19]  ptc_temp_a..h  8 × 16 位，大端
        [20..23] AA AA AA AA

    EF 帧（变长，示例 24 B）
        [0..1]   EF EF        帧头
        [2..3]   00 13        长度 L（大端）= 长度字段之后的字节数
        [4]      01           地址
        [5]      01           指令
        [6..]    D8 F0 ...    (L-3)/2 个 16 位大端数据
        [..]     33           累加和 = 前面所有字节之和 & 0xFF
        [..]     00           帧尾
        总长 = 4 + L + 1

新增帧类型往 SPECS 加一项即可；切帧、粘包、噪声对齐、校验都是通用的。
"""

# ---- 帧规格表 ----
SPECS = (
    {"header": b"\xff\xff\xff\xf1", "length": 40, "tail": b"\xff\xff\xff\xff",
     "kind": "adc32", "name": "FF8"},
    {"header": b"\xaa\xaa\xaa\xa1", "length": 24, "tail": b"\xaa\xaa\xaa\xaa",
     "kind": "ptc16", "name": "PTC"},
    {"header": b"\xef\xef", "len_at": 2, "prefix": 4, "suffix": 1,
     "tail_byte": 0x00, "checksum": "sum8", "checksum_from_end": 2,
     "kind": "ef16", "name": "EF8"},
)

VERIFY_TAIL = True         # 帧尾/校验不符时丢弃
VALUES_PER_LINE = 4        # 每行显示几个通道

# 波形通道配色（脚本显式声明，覆盖 UI 默认色）：8 路各一色。
# 想换色直接改这里；顺序与通道出现顺序 dout1..dout8 / a..h 对应。
WAVE_COLORS = ("#4d8dff", "#2fd47a", "#f5b74a", "#f06a6a",
               "#9a7bff", "#2ed7c2", "#f2a93b", "#e86fb1")
SHOW_HEX = True

# ---- FF8（ADC）显示设置 ----
ADC_VALUE_MODE = "s32"     # s32 / u32 / f32
ADC_SCALE = 1.0

# ---- 温度显示设置（PTC / EF 共用） ----
PTC_DIVISOR = 100.0        # 固件按 0.01℃ 发送，显示时除以 100
PTC_UNIT = "℃"

PTC_NAMES = ("a", "b", "c", "d", "e", "f", "g", "h")


def _u32(b):
    return int.from_bytes(b, "big")


def _s32(b):
    return int.from_bytes(b, "big", signed=True)


def _s16(b):
    v = int.from_bytes(b, "big")
    return v - 0x10000 if v & 0x8000 else v


def _f32(b):
    v = struct.unpack(">f", b)[0]
    if v != v or abs(v) > 3.4e38:      # NaN / inf 不展示
        return None
    return round(v, 6)


# ---------------- 切帧 ----------------
def _frame_len(spec, raw, idx):
    """算出候选帧的总长度；字段越界返回 0。"""
    if "length" in spec:
        return spec["length"]
    at = spec.get("len_at")
    if at is None or idx + at + 2 > len(raw):
        return 0
    body = int.from_bytes(raw[idx + at:idx + at + 2], "big")
    total = spec.get("prefix", 0) + body + spec.get("suffix", 0)
    return total if total > 0 else 0


def _valid(spec, chunk):
    """帧尾 / 累加和校验，挡掉假帧头。"""
    if not VERIFY_TAIL:
        return True
    tail = spec.get("tail")
    if tail and chunk[-len(tail):] != tail:
        return False
    if "tail_byte" in spec and chunk[-1] != spec["tail_byte"]:
        return False
    if spec.get("checksum") == "sum8":
        from_end = spec.get("checksum_from_end", 2)
        if (sum(chunk[:-from_end]) & 0xFF) != chunk[-from_end]:
            return False
    return True


def _split_frames(raw):
    """切出所有完整帧，返回 ([(偏移, 帧字节, 规格)], 尾部剩余字节数)。"""
    frames = []
    pos = 0
    total = len(raw)
    while pos < total:
        best, spec = -1, None
        for cand in SPECS:
            idx = raw.find(cand["header"], pos)
            if idx >= 0 and (best < 0 or idx < best):
                best, spec = idx, cand
        if best < 0:
            break
        size = _frame_len(spec, raw, best)
        if size <= 0 or best + size > total:
            pos = best + 1                 # 长度不合法或还没收全，往后找
            continue
        chunk = raw[best:best + size]
        if not _valid(spec, chunk):
            pos = best + 1                 # 假帧头
            continue
        frames.append((best, chunk, spec))
        pos = best + size
    rest = total - pos if frames else total
    return frames, rest


# ---------------- 解码 ----------------
def _decode_adc(chunk):
    values = []
    for i in range(8):
        off = 4 + i * 4
        raw = chunk[off:off + 4]
        values.append({
            "ch": i + 1,
            "name": "dout%d" % (i + 1),
            "hex": "%02X %02X %02X %02X" % (raw[0], raw[1], raw[2], raw[3]),
            "u32": _u32(raw),
            "s32": _s32(raw),
            "f32": _f32(raw),
        })
    return values


def _decode_ptc(chunk):
    values = []
    for i in range(8):
        off = 4 + i * 2
        raw = chunk[off:off + 2]
        signed = _s16(raw)
        values.append({
            "ch": i + 1,
            "name": PTC_NAMES[i],
            "hex": "%02X %02X" % (raw[0], raw[1]),
            "raw": signed,
            "value": round(signed / PTC_DIVISOR, 3) if PTC_DIVISOR != 1.0 else signed,
        })
    return values


def _decode_ef(chunk):
    """EF 帧：地址 + 指令 + (L-3)/2 个 16 位温度。"""
    addr = chunk[4]
    cmd = chunk[5]
    data = chunk[6:len(chunk) - 2]          # 去掉头/长度/地址/指令、校验、帧尾
    count = len(data) // 2
    values = []
    for i in range(count):
        raw = data[i * 2:i * 2 + 2]
        signed = _s16(raw)
        values.append({
            "ch": i + 1,
            "name": PTC_NAMES[i] if i < len(PTC_NAMES) else "ch%d" % (i + 1),
            "hex": "%02X %02X" % (raw[0], raw[1]),
            "raw": signed,
            "value": round(signed / PTC_DIVISOR, 3) if PTC_DIVISOR != 1.0 else signed,
        })
    return {
        "addr": addr, "cmd": cmd, "count": count,
        "sum": chunk[-2], "sum_calc": sum(chunk[:-2]) & 0xFF,
        "values": values,
    }


DECODERS = {"adc32": _decode_adc, "ptc16": _decode_ptc, "ef16": _decode_ef}
MODULES = {"adc32": "ff8", "ptc16": "ptc", "ef16": "ef"}


def _values_of(kind, chunk):
    out = DECODERS[kind](chunk)
    return out["values"] if isinstance(out, dict) else out


def _wave_of(kind, values):
    """脚本声明给波形页的数据通道：只画真正要显示的那个值。

    - ADC：按 ADC_VALUE_MODE 选 s32 / u32 / f32 之一，通道名用 dout1..dout8；
    - 温度（PTC / EF）：用已换算好的 value（℃），通道名用 a..h；
    - 无效值（None / NaN）不进波形。
    """
    out = {}
    for v in values or []:
        name = v.get("name") or ("ch%d" % v.get("ch", 0))
        if kind == "adc32":
            num = v.get(ADC_VALUE_MODE)
        else:
            num = v.get("value")
        if isinstance(num, bool) or not isinstance(num, (int, float)):
            continue
        if num != num or abs(num) == float("inf"):
            continue
        out[name] = num
    return out


def _wave_colors_of(wave):
    """按通道出现顺序给每个数据通道分配一个颜色（8 色循环）。"""
    return {name: WAVE_COLORS[i % len(WAVE_COLORS)] for i, name in enumerate(wave)}


def parse(raw: bytes):
    if not isinstance(raw, (bytes, bytearray)):
        return None
    raw = bytes(raw)
    if len(raw) < 8:                       # EF 帧最短可以到 8 字节
        return None

    frames, rest = _split_frames(raw)
    if not frames:
        return None

    first_off, first_chunk, first_spec = frames[0]
    kind = first_spec["kind"]
    body = DECODERS[kind](first_chunk)

    fields = {
        "ok": True,
        "module": MODULES[kind],
        "kind": kind,
        "len": len(first_chunk),
        "tag": "%02X" % first_spec["header"][-1],
        "frame_count": len(frames),
        "offset": first_off,
        "extra_bytes": rest,
        "values": body["values"] if isinstance(body, dict) else body,
        "frames": [
            {"tag": "%02X" % spec["header"][-1], "kind": spec["kind"],
             "module": MODULES[spec["kind"]], "len": len(chunk), "offset": off,
             "values": _values_of(spec["kind"], chunk)}
            for off, chunk, spec in frames
        ],
    }
    if isinstance(body, dict):
        for key in ("addr", "cmd", "sum", "sum_calc"):
            if key in body:
                fields[key] = body[key]
        fields["sum_ok"] = body["sum"] == body["sum_calc"]
    # 波形通道由脚本显式声明：只画显示用的那一个值，帧元数据/其它表示不画。
    # 同时声明每个通道的颜色（8 路各一色），波形页优先用它而非默认配色。
    fields["_wave"] = _wave_of(kind, fields["values"])
    fields["_wave_colors"] = _wave_colors_of(fields["_wave"])
    return fields


# ---------------- 渲染 ----------------
FONT_UI = "font-family:'Microsoft YaHei UI','微软雅黑',sans-serif;"
FONT_MONO = "font-family:'Cascadia Mono','Consolas',monospace;"

KIND_TITLE = {"ff8": "FF8", "ptc": "PTC", "ef": "EF8"}


def _adc_text(v):
    if ADC_VALUE_MODE == "u32":
        num = v["u32"]
    elif ADC_VALUE_MODE == "f32":
        num = "--" if v["f32"] is None else ("%.4f" % v["f32"])
    else:
        num = v["s32"]
    if ADC_SCALE != 1.0 and isinstance(num, (int, float)):
        num = round(num * ADC_SCALE, 4)
    if SHOW_HEX:
        return "%s=%s[%s]" % (v["name"], num, v["hex"].replace(" ", ""))
    return "%s=%s" % (v["name"], num)


def _temp_text(v):
    return "%s=%s%s" % (v["name"], v["value"], PTC_UNIT)


def _head_text(fields):
    mod = fields["module"]
    head = "%s·%s  %dB" % (KIND_TITLE.get(mod, "?"), fields["tag"], fields["len"])
    if mod == "ef":
        head += "  addr=%02X cmd=%02X" % (fields.get("addr", 0), fields.get("cmd", 0))
        if not fields.get("sum_ok", True):
            head += "  校验错(%02X≠%02X)" % (fields.get("sum", 0), fields.get("sum_calc", 0))
    if fields["frame_count"] > 1:
        head += "  ×%d 帧(粘包)" % fields["frame_count"]
    if fields.get("extra_bytes"):
        head += "  余 %d 字节" % fields["extra_bytes"]
    return head


def render(fields: dict) -> str:
    if not fields:
        return ""
    kind = fields.get("kind")
    lines = [_head_text(fields)]
    frames = fields.get("frames") or [{"values": fields["values"], "tag": fields["tag"]}]
    for idx, frame in enumerate(frames):
        if len(frames) > 1:
            lines.append("  帧%d(%s):" % (idx + 1, frame["tag"]))
        fkind = frame.get("kind", kind)
        parts = [_temp_text(v) if fkind in ("ptc16", "ef16") else _adc_text(v)
                 for v in frame["values"]]
        for i in range(0, len(parts), VALUES_PER_LINE):
            lines.append("  " + "  ".join(parts[i:i + VALUES_PER_LINE]))
    return "\n".join(lines)


def render_html(fields: dict):
    if not fields:
        return None
    kind = fields.get("kind")
    title = KIND_TITLE.get(fields["module"], "?")
    color = {"ff8": "#1f4e79", "ptc": "#7b3f00", "ef": "#1f5c3a"}.get(fields["module"], "#333")

    head = ('<div style="%sfont-size:12px;">'
            '<span style="color:%s;font-weight:600;">%s</span>'
            '&nbsp;&nbsp;<span style="%scolor:#b00020;font-weight:600;font-size:11px;">%s</span>'
            '&nbsp;&nbsp;<span style="%scolor:#b0b0b0;font-size:11px;">%d B</span>'
            % (FONT_UI, color, title, FONT_MONO, fields["tag"], FONT_MONO, fields["len"]))
    if fields["module"] == "ef":
        head += ('&nbsp;&nbsp;<span style="%scolor:#555;font-size:11px;">addr %02X · cmd %02X</span>'
                 % (FONT_MONO, fields.get("addr", 0), fields.get("cmd", 0)))
        if not fields.get("sum_ok", True):
            head += ('&nbsp;&nbsp;<span style="%scolor:#b00020;font-size:11px;">校验错</span>'
                     % FONT_UI)
    if fields["frame_count"] > 1:
        head += ('&nbsp;&nbsp;<span style="%scolor:#b45309;font-size:11px;">粘包 ×%d</span>'
                 % (FONT_UI, fields["frame_count"]))
    if fields.get("extra_bytes"):
        head += ('&nbsp;&nbsp;<span style="%scolor:#b45309;font-size:11px;">余 %d 字节</span>'
                 % (FONT_UI, fields["extra_bytes"]))
    head += "</div>"

    frames = fields.get("frames") or [{"values": fields["values"], "kind": kind}]
    cells = []
    for frame in frames:
        fkind = frame.get("kind", kind)
        for v in frame["values"]:
            if fkind in ("ptc16", "ef16"):
                text = "%g" % v["value"]
                unit = PTC_UNIT
            else:
                val = v["s32"] if ADC_VALUE_MODE == "s32" else (
                    v["u32"] if ADC_VALUE_MODE == "u32" else v["f32"])
                text = "--" if val is None else ("%.4f" % val if isinstance(val, float) else "%d" % val)
                unit = ""
            cells.append('<span style="color:#9a9a9a;font-size:11px;">%s</span>'
                         '&nbsp;<b style="color:#16324f;">%s</b>'
                         '<span style="color:#b8b8b8;font-size:10px;">%s</span>'
                         '&nbsp;&nbsp;&nbsp;' % (v["name"], text, unit))
        if len(frames) > 1:
            cells.append('<span style="color:#b45309;font-size:10px;">|</span>&nbsp;&nbsp;&nbsp;')

    rows = []
    for i in range(0, len(cells), VALUES_PER_LINE):
        rows.append("".join(cells[i:i + VALUES_PER_LINE]))
    return head + ('<div style="%sfont-size:12px;line-height:1.9;">%s</div>'
                   % (FONT_MONO, "<br>".join(rows)))
