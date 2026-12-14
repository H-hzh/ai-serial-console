"""会话（Session）：一条独立连接 + 自己的帧缓冲 + 自己的解析脚本 + 自己的编码。

为什么要这层：串口和 TCP 可以同时开（比如 2 个 USB 串口 + 1 路 TCP），
每路的数据、脚本、编码互不干扰。界面一次只看一个会话，但所有会话都在后台收数据。

App 通过属性把 serial/net/buffer/scripts 转发到"当前会话"，所以原有命令实现不用改。
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from .frames import FrameBuffer
from .net_mgr import NetManager
from .script_job import JobLimits
from .scripts import ScriptEngine
from .serial_mgr import SerialManager

CODECS = ["utf-8", "gbk", "gb18030", "big5", "shift_jis", "latin-1"]


class Session:
    def __init__(self, name: str, script_dir: Path,
                 on_frame: Callable[[str, bytes, str], None],
                 on_event: Callable[[dict], None], capacity: int = 2000,
                 isolation: str | None = None,
                 job_limits: JobLimits | None = None) -> None:
        self.name = name
        self.buffer = FrameBuffer(capacity=capacity)
        self.scripts = ScriptEngine(script_dir, isolation=isolation,
                                    job_limits=job_limits)
        self.codec = "utf-8"
        self.serial = SerialManager(
            on_frame=lambda raw: on_frame(self.name, raw, ""),
            on_event=on_event,
        )
        self.net = NetManager(
            on_frame=lambda raw, src: on_frame(self.name, raw, src),
            on_event=on_event,
        )

    # ---------- 传输 ----------
    @property
    def transport(self) -> SerialManager | NetManager:
        return self.net if self.net.is_open else self.serial

    @property
    def is_open(self) -> bool:
        return self.serial.is_open or self.net.is_open

    @property
    def kind(self) -> str:
        if self.net.is_open:
            return str(self.net.params.get("kind", "net"))
        if self.serial.is_open:
            return "serial"
        return ""

    def set_framing(self, rules: list | None = None, gap_ms: int | None = None) -> dict:
        """同时应用到串口与网络（无论当前用哪个，切换时都生效）。"""
        serial = self.serial.set_framing(rules, gap_ms)
        net = self.net.set_framing(rules, gap_ms)
        return {"serial": serial, "net": net}

    def framing_status(self) -> dict:
        active = self.net if self.net.is_open else self.serial
        return {"active": "net" if self.net.is_open else "serial",
                **active.framing_status()}

    def close(self) -> list[dict]:
        results = []
        if self.serial.is_open:
            results.append({"port": self.serial.close()})
        if self.net.is_open:
            results.append({"link": self.net.close()})
        return results

    def status(self) -> dict:
        return {
            "name": self.name,
            "open": self.is_open,
            "kind": self.kind,
            "codec": self.codec,
            "script": self.scripts.active,
            "frames": self.buffer.total_frames,
            "buffered": len(self.buffer),
            "params": self.serial.params if self.serial.is_open else self.net.params,
        }

    def decode(self, raw: bytes) -> str:
        """按会话编码解码，失败退回 utf-8（忽略异常字节）。"""
        try:
            return raw.decode(self.codec, errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")

    def encode(self, text: str) -> bytes:
        try:
            return text.encode(self.codec, errors="replace")
        except LookupError:
            return text.encode("utf-8")
