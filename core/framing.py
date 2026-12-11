"""帧定界规则（delimiter framing）。

背景：FramingPolicy 原本只靠"空闲 gap_ms"切帧。设备连续发送、或 TCP 粘包时，
gap 断帧会把多帧粘成一包、或把一帧拆成两半。这里引入基于协议结构的定界规则：
    帧头 + 长度字段(可选) + 固定尾(可选) + 校验(可选)
还支持"定长帧"和"纯帧头+帧尾"模式，覆盖项目里见过的三种真实协议：
    FF8  ADC   FF FF FF F1 <8×u32大端> FF FF FF FF     定长 40
    A1   PTC   AA AA AA A1 <8×i16大端> AA AA AA AA     定长 24
    EF8  应答  EF EF <len:u16大端> addr cmd <data> sum 00   变长，总长=4+len+1
以及 485 OTA 的 FE FE len ... 协议。

设计要点：
- 规则是纯数据（dict / dataclass），便于命令层 JSON 传递和 profile 持久化。
- 所有校验/解析都是纯函数，不依赖硬件，方便离线 test。
- 帧头定位用 bytes.find 循环，自动跳过噪声与假帧头；半包留在缓冲等下一片。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class FramingRule:
    """一条帧定界规则。

    mode:
      fixed  —— 定长帧：total = length
      header —— 帧头 + 长度字段 + 固定尾：total = len_offset + len_size + body_len + tail_len
                body_len 从字节流的 len_offset 处按 len_size/len_endian 读取；
                len_adjust 是对读到的长度值的修正（EF8 的 len 不含尾字节，+1 指向 sum，
                再加 tail 的 1 字节 00，所以 len_adjust 常见为 1）。
      raw    —— 无帧头，纯长度前缀：total = len_size + body_len + tail_len
                （帧头为空时的 header 模式）

    字段：
      header      帧头 HEX 字节串，如 b"\\xef\\xef"；空表示无帧头
      length      定长模式的整帧长度
      len_offset  长度字段相对帧首的偏移（含帧头），header/raw 模式用
      len_size    长度字段字节数 1/2/4；0 表示无长度字段（只能用帧头+帧尾或定长）
      len_endian  "big"/"little"
      len_adjust  长度值修正（可正可负），total = prefix + (body_len + adjust) + tail_len
      tail        固定尾 HEX 字节串
      checksum    校验类型："sum8"/"crc16_modbus"/"" 等；空表示不校验
      cksum_from_end 校验值之后还有几个字节（含 tail）。sum8: 1 表示校验在倒数第2字节；
                    crc16_modbus: 0 表示 CRC 占最后两字节（低字节在前）
    """

    name: str = "rule"
    mode: str = "fixed"
    header: bytes = b""
    length: int = 0
    len_offset: int = 0
    len_size: int = 0
    len_endian: str = "big"
    len_adjust: int = 0
    tail: bytes = b""
    checksum: str = ""
    cksum_from_end: int = 1

    def to_dict(self) -> dict:
        hx = lambda b: " ".join(f"{x:02X}" for x in b)
        return {
            "name": self.name, "mode": self.mode, "header": hx(self.header),
            "length": self.length, "len_offset": self.len_offset,
            "len_size": self.len_size, "len_endian": self.len_endian,
            "len_adjust": self.len_adjust, "tail": hx(self.tail),
            "checksum": self.checksum, "cksum_from_end": self.cksum_from_end,
        }

    @staticmethod
    def from_dict(d: dict) -> "FramingRule":
        def _hex(key: str) -> bytes:
            raw = d.get(key, "")
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw)
            cleaned = str(raw).replace(",", " ").replace("0x", " ").replace("0X", " ")
            try:
                return bytes(int(tok, 16) for tok in cleaned.split())
            except ValueError as exc:
                raise ValueError(f"规则 {d.get('name', '?')} 的 {key} 不是合法 HEX: {raw!r}") from exc

        mode = str(d.get("mode", "fixed")).lower()
        if mode not in ("fixed", "header", "raw", "modbus"):
            raise ValueError(f"mode 只能是 fixed/header/raw/modbus，收到 {mode!r}")
        endian = str(d.get("len_endian", "big")).lower()
        if endian not in ("big", "little"):
            raise ValueError(f"len_endian 只能是 big/little，收到 {endian!r}")
        len_size = int(d.get("len_size", 0) or 0)
        if len_size not in (0, 1, 2, 4):
            raise ValueError("len_size 只能是 0/1/2/4")
        def _int(key: str, default: int = 0) -> int:
            v = d.get(key, default)
            return default if v is None else int(v)

        return FramingRule(
            name=str(d.get("name") or "rule"), mode=mode,
            header=_hex("header"), length=_int("length"),
            len_offset=_int("len_offset"), len_size=len_size,
            len_endian=endian, len_adjust=_int("len_adjust"),
            tail=_hex("tail"), checksum=str(d.get("checksum", "") or ""),
            cksum_from_end=_int("cksum_from_end", 1),
        )

    def validate(self) -> None:
        if self.mode == "fixed" and self.length <= 0:
            raise ValueError(f"规则 {self.name}: 定长模式 length 必须 > 0")
        if self.mode in ("header", "raw") and not self.header and self.len_size == 0:
            raise ValueError(f"规则 {self.name}: header 模式需要帧头或长度字段")
        if self.header and self.mode == "raw":
            raise ValueError(f"规则 {self.name}: raw 模式不能有帧头，改用 header 模式")
        if self.mode == "header" and not self.header:
            raise ValueError(f"规则 {self.name}: header 模式必须有帧头")
        if self.checksum and self.checksum not in ("sum8", "crc16_modbus"):
            raise ValueError(f"规则 {self.name}: 不支持校验 {self.checksum!r}")
        if self.mode == "modbus" and not self.checksum:
            raise ValueError(f"规则 {self.name}: modbus 模式需要 checksum=crc16_modbus")

    @staticmethod
    def _crc16_modbus(data: bytes) -> int:
        crc = 0xFFFF
        for b in data:
            crc ^= b
            for _ in range(8):
                crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        return crc & 0xFFFF

    def frame_length(self, buf: bytes) -> int:
        """已知一帧从 buf[0] 开始，返回整帧字节数；数据不足返回 0。"""
        if self.mode == "fixed":
            return self.length if len(buf) >= self.length else 0
        if self.mode == "modbus":
            # Modbus RTU 无长度字段：从站号+功能码推。03/06/10 长度在字节 2
            if len(buf) < 2:
                return 0
            fc = buf[1]
            if fc & 0x80:                 # 异常应答：站+功能码+错误码+CRC
                size = 5
            elif fc in (1, 2, 3, 4):
                if len(buf) < 3:
                    return 0
                size = 3 + buf[2] + 2     # 站+功能码+字节数+数据+CRC
            elif fc in (5, 6, 15, 16):
                size = 8                  # 站+功能码+4字节参数+CRC（写多个会更长，见下）
                if fc in (15, 16) and len(buf) >= 7:
                    size = 7 + buf[6] + 2
            else:
                return 0
            return size if len(buf) >= size else 0
        prefix = self.len_offset + self.len_size
        need = prefix + len(self.tail)
        if len(buf) < need:
            return 0
        if self.len_size:
            body = int.from_bytes(buf[self.len_offset:prefix], self.len_endian)
            body += self.len_adjust
            if body < 0:
                return 0
        else:
            body = 0
        total = prefix + body + len(self.tail)
        if total <= 0 or total > 1 << 20:      # 1 MB 上限，挡住长度字段乱跳
            return 0
        return total if len(buf) >= total else 0

    def matches(self, frame: bytes) -> bool:
        """帧尾/校验二次确认，挡掉假帧头。"""
        if self.header and not frame.startswith(self.header):
            return False
        if self.tail and not frame.endswith(self.tail):
            return False
        if self.checksum == "sum8":
            # 校验字节位于倒数第 (cksum_from_end + 1) 个；其后是 tail 等字节
            idx = len(frame) - self.cksum_from_end - 1
            if idx < 0:
                return False
            if (sum(frame[:idx]) & 0xFF) != frame[idx]:
                return False
        elif self.checksum == "crc16_modbus":
            # CRC 两字节紧邻校验主体之后，低字节在前；其后是 tail
            idx = len(frame) - self.cksum_from_end - 2
            if idx < 0:
                return False
            crc = self._crc16_modbus(frame[:idx])
            if (crc & 0xFF) != frame[idx] or (crc >> 8) != frame[idx + 1]:
                return False
        return True


# 内置模板：项目里真实见过的协议，用户可改名/微调
TEMPLATES: dict[str, dict] = {
    "adc32_ff8": {
        "name": "FF8 ADC 定长帧",
        "mode": "fixed", "header": "FF FF FF F1", "length": 40,
        "tail": "FF FF FF FF", "checksum": "",
    },
    "ptc_a1": {
        "name": "A1 温度定长帧",
        "mode": "fixed", "header": "AA AA AA A1", "length": 24,
        "tail": "AA AA AA AA", "checksum": "",
    },
    "ef16_rsp": {
        "name": "EF8 应答（长度+sum+尾）",
        "mode": "header", "header": "EF EF", "len_offset": 2, "len_size": 2,
        "len_endian": "big", "len_adjust": 0, "tail": "00", "checksum": "sum8",
        "cksum_from_end": 1,
    },
    "fefe_ota": {
        "name": "FE FE 485 OTA 帧（1字节长度）",
        "mode": "header", "header": "FE FE", "len_offset": 2, "len_size": 1,
        "len_endian": "big", "tail": "", "checksum": "sum8", "cksum_from_end": 1,
    },
    "modbus_rtu": {
        "name": "Modbus RTU（地址+功能码推长度+CRC）",
        "mode": "modbus", "len_size": 0, "tail": "", "checksum": "crc16_modbus",
        "cksum_from_end": 0,
    },
}


def make_rule(d: dict) -> FramingRule:
    rule = FramingRule.from_dict(d)
    rule.validate()
    return rule
