"""示例解析脚本：按 EF EF 帧头解析。

演示脚本能力：取帧头、长度、通道值。
"""

def parse(raw: bytes):
    if len(raw) < 4 or raw[0] != 0xEF or raw[1] != 0xEF:
        return None
    length = raw[2]
    return {
        "cmd": raw[3],
        "len": length,
        "payload_len": len(raw) - 4,
        "u16_4": u16be(raw, 4),
        "crc16": hexs(struct.pack("<H", crc16_modbus(raw[:-2] if len(raw) > 2 else raw)), True),
        "_wave": {"u16_4": u16be(raw, 4)},
    }
