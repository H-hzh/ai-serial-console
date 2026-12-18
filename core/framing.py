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


def _build_crc16_modbus_table() -> tuple[int, ...]:
    """Modbus CRC16 查表：把每字节 8 次位移缩成 1 次查表 + 2 次位移。"""
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        table.append(crc & 0xFFFF)
    return tuple(table)


_CRC16_MODBUS_TABLE = _build_crc16_modbus_table()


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
      direction     modbus 专用：master=按请求长度切、slave=按响应长度切、
                    auto=两方向候选 + CRC 消歧（默认，向后兼容）。
                    工业现场建议显式指定，避免 CRC 碰撞时短帧前缀被误切。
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
    direction: str = "auto"
    # 运行时诊断计数：auto 模式下 CRC 多候选碰撞次数。不参与 to_dict/from_dict，
    # 因此不会写入配置或污染命令 schema；仅供 stats() 暴露给现场诊断。
    auto_collisions: int = field(default=0, repr=False, compare=False)

    def to_dict(self) -> dict:
        hx = lambda b: " ".join(f"{x:02X}" for x in b)
        return {
            "name": self.name, "mode": self.mode, "header": hx(self.header),
            "length": self.length, "len_offset": self.len_offset,
            "len_size": self.len_size, "len_endian": self.len_endian,
            "len_adjust": self.len_adjust, "tail": hx(self.tail),
            "checksum": self.checksum, "cksum_from_end": self.cksum_from_end,
            "direction": self.direction,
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
            direction=str(d.get("direction", "auto") or "auto").lower(),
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
        if self.direction not in ("auto", "master", "slave"):
            raise ValueError(f"规则 {self.name}: direction 只能是 auto/master/slave")

    @staticmethod
    def _crc16_modbus(data) -> int:
        """Modbus CRC16（低字节在前），查表实现，接受 bytes/memoryview。

        必须先与旧逐位实现逐字节等价：用同一个表按反射多项式 0xA001 生成。
        """
        crc = 0xFFFF
        table = _CRC16_MODBUS_TABLE
        for b in data:                      # memoryview 迭代直接给 int
            crc = (crc >> 8) ^ table[(crc ^ b) & 0xFF]
        return crc & 0xFFFF

    def frame_length(self, buf: bytes) -> int:
        """已知一帧从 buf[0] 开始，返回整帧字节数；数据不足返回 0。"""
        if self.mode == "fixed":
            return self.length if len(buf) >= self.length else 0
        if self.mode == "modbus":
            return self._modbus_frame_length(buf)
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

    @staticmethod
    def _looks_like_modbus_start(addr: int, fc: int) -> bool:
        """剩余字节是否像下一帧的开头（合法站地址 + 已知功能码）。"""
        return 0 <= addr <= 247 and (fc in (1, 2, 3, 4, 5, 6, 15, 16) or bool(fc & 0x80))

    def _modbus_frame_length(self, buf: bytes) -> int:
        """Modbus RTU 请求/响应双向分帧（direction=master/slave/auto）。

        难点：请求和响应用同一功能码，但长度规则不同——
          03 读请求  = 站+FC+起始2+数量2+CRC = 8（buf[2] 是地址高位，不是字节数）
          03 读响应  = 站+FC+字节数+数据+CRC = 3+buf[2]+2
          10 写请求  = 站+FC+地址2+数量2+字节数+数据+CRC = 7+buf[6]+2
          10 写响应  = 站+FC+地址2+数量2+CRC = 8（buf[6] 是数量高位，不是字节数）
        master 只按请求长度、slave 只按响应长度；auto 枚举两方向候选并用 CRC 消歧。
        多个候选 CRC 同时通过（碰撞）时：若短帧之后像下一帧起点则按连续多帧切短帧，
        否则判定短帧是长帧前缀，取更长的候选。
        """
        if len(buf) < 2:
            return 0
        fc = buf[1]
        if fc & 0x80:                     # 异常响应：站+FC|80+异常码+CRC
            candidates = [5]
        elif fc in (1, 2, 3, 4):          # 读线圈/离散输入/保持/输入寄存器
            response = 5 + buf[2] if len(buf) >= 3 else 0
            if self.direction == "master":
                candidates = [8]
            elif self.direction == "slave":
                candidates = [response] if response else []
            else:
                candidates = [8] + ([response] if response else [])
        elif fc in (5, 6):                # 写单线圈/单寄存器：请求响应都是 8
            candidates = [8]
        elif fc in (15, 16):              # 写多个线圈/寄存器
            write = 7 + buf[6] + 2 if len(buf) >= 7 else 0
            if self.direction == "master":
                candidates = [write] if write else []
            elif self.direction == "slave":
                candidates = [8]
            else:
                candidates = [8] + ([write] if write else [])
        else:
            return 0                      # 未知功能码：等更多字节或走噪声清理

        candidates = [s for s in candidates if 0 < s <= (1 << 20)]
        valid = sorted({s for s in candidates
                        if len(buf) >= s and self._crc_valid(buf[:s])})
        if len(valid) > 1:
            self.auto_collisions += 1     # 诊断：auto 模式出现 CRC 多候选歧义
            for size in valid[:-1]:       # 短帧优先，但要先排除"长帧前缀碰撞"
                rest = buf[size:]
                if len(rest) >= 2 and self._looks_like_modbus_start(rest[0], rest[1]):
                    return size
            return valid[-1]
        if valid:
            return valid[0]
        # 没有 CRC 通过的：若还有候选没收全 → 半包，返回 0 让 _extract 等待；
        # 全部收齐却都不过 → 交 matches 判废（返回非 0 触发丢字节重找）。
        if any(s > len(buf) for s in candidates):
            return 0
        return min(candidates, default=0)

    def _crc_valid(self, frame: bytes) -> bool:
        """校验 Modbus RTU 整帧 CRC（低字节在前）。"""
        if len(frame) < 4:
            return False
        crc = self._crc16_modbus(frame[:-2])
        return frame[-2] == (crc & 0xFF) and frame[-1] == (crc >> 8)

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
