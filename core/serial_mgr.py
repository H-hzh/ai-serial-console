"""串口管理：唯一持有 pyserial 句柄的对象。

GUI 和 AI 都不直接操作它，一律通过命令总线。
未来接 TCP/UDP 时，只需实现同样接口的 Transport 子类并挂到同一个总线上，
上层命令表不用改。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import serial
from serial.tools import list_ports

from .frames import FramingPolicy


class SerialManager:
    def __init__(
        self,
        on_frame: Callable[[bytes], None],
        on_event: Callable[[dict], None],
    ) -> None:
        self._on_frame = on_frame
        self._on_event = on_event
        self._ser: serial.Serial | None = None
        self._thread: threading.Thread | None = None
        self._running = threading.Event()
        self._policy = self._make_policy()
        self._framing_rules: list = []
        self._lock = threading.RLock()
        self.tx_bytes = 0
        self.rx_bytes = 0
        self.params: dict = {}

    def _make_policy(self, gap_ms: int = 15, rules: list | None = None) -> FramingPolicy:
        """统一构造断帧策略，把静默丢弃转成可追踪事件。"""
        def on_drop(reason: str, nbytes: int) -> None:
            self._on_event({"type": "framing_drop", "reason": reason,
                            "bytes": nbytes, "link": "serial"})
        return FramingPolicy(gap_ms=gap_ms, rules=rules, on_drop=on_drop)

    # ---------- 端口发现 ----------
    @staticmethod
    def list_ports() -> list[dict]:
        out = []
        for p in list_ports.comports():
            out.append({
                "port": p.device,
                "description": p.description or "",
                "hwid": p.hwid or "",
            })
        return out

    # ---------- 生命周期 ----------
    @property
    def is_open(self) -> bool:
        return self._ser is not None and self._ser.is_open

    def open(
        self,
        port: str,
        baud: int = 115200,
        bytesize: int = 8,
        parity: str = "N",
        stopbits: int = 1,
        flow: str = "none",
        gap_ms: int = 15,
        timeout: float = 0.01,
    ) -> dict:
        with self._lock:
            if self.is_open:
                raise RuntimeError("串口已打开，请先关闭")
            kwargs = dict(
                baudrate=baud,
                bytesize=bytesize,
                parity=parity,
                stopbits=stopbits,
                timeout=timeout,
                write_timeout=1.0,
            )
            # loop:// / socket:// 等虚拟端口走 serial_for_url，便于无硬件自测
            if "://" in port:
                kwargs["do_not_open"] = True
                ser = serial.serial_for_url(port, **kwargs)
                ser.open()
            else:
                ser = serial.Serial(port=port, **kwargs)
            if flow == "rtscts":
                ser.rtscts = True
            elif flow == "xonxoff":
                ser.xonxoff = True
            self._ser = ser
            self._policy = self._make_policy(gap_ms=gap_ms, rules=self._framing_rules)
            self.rx_bytes = 0
            self.tx_bytes = 0
            self.params = {
                "port": port, "baud": baud, "bytesize": bytesize,
                "parity": parity, "stopbits": stopbits, "flow": flow,
                "gap_ms": gap_ms,
            }
            self._running.set()
            self._thread = threading.Thread(target=self._reader_loop, name="serial-reader", daemon=True)
            self._thread.start()
        self._on_event({"type": "link", "state": "open", **self.params})
        return dict(self.params)

    def close(self) -> dict:
        with self._lock:
            self._running.clear()
            thread, self._thread = self._thread, None
            ser, self._ser = self._ser, None
        if thread is not None:
            thread.join(timeout=1.0)
        if ser is not None:
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass
        self._policy.reset()
        self._on_event({"type": "link", "state": "closed", **self.params})
        return {"closed": True}

    def set_framing(self, rules: list | None = None, gap_ms: int | None = None) -> dict:
        """运行时切换断帧规则；不打断已打开的串口。gap_ms 单独给时切回 gap 模式。"""
        from .framing import make_rule
        parsed = [make_rule(r) if isinstance(r, dict) else r for r in (rules or [])]
        with self._lock:
            self._framing_rules = parsed
            self._policy.set_rules(parsed)
            if gap_ms is not None:
                self._policy.gap = max(1, int(gap_ms)) / 1000.0
                if self.params:
                    self.params["gap_ms"] = gap_ms
        return {"mode": self._policy.mode, "rules": len(parsed), "open": self.is_open}

    def framing_status(self) -> dict:
        return {
            "mode": self._policy.mode,
            "rules": [r.to_dict() for r in self._policy.rules],
            "gap_ms": round(self._policy.gap * 1000, 1),
            "pending": self._policy.pending(),
            "health": self._policy.stats(),
        }

    def write(self, data: bytes) -> dict:
        with self._lock:
            if not self.is_open or self._ser is None:
                raise RuntimeError("串口未打开")
            n = self._ser.write(data)
            self.tx_bytes += n
        self._on_event({"type": "tx", "len": n, "hex": " ".join(f"{b:02X}" for b in data)})
        return {"written": n, "hex": " ".join(f"{b:02X}" for b in data)}

    # ---------- 读线程 ----------
    def _reader_loop(self) -> None:
        while self._running.is_set():
            ser = self._ser
            if ser is None:
                break
            try:
                chunk = ser.read(max(1, ser.in_waiting or 1))
            except Exception as exc:  # noqa: BLE001 - 拔线等硬件异常
                self._on_event({"type": "error", "message": f"读取失败: {exc}"})
                self._running.clear()
                break
            if chunk:
                self.rx_bytes += len(chunk)
                self._policy.feed(chunk)
            elif self._policy.ready():
                frame = self._policy.pop()
                if frame:
                    self._on_frame(frame)
        # 退出前把残留数据吐出去，避免丢尾帧
        frame = self._policy.pop()
        if frame:
            self._on_frame(frame)

    def status(self) -> dict:
        return {
            "open": self.is_open,
            "params": self.params,
            "rx_bytes": self.rx_bytes,
            "tx_bytes": self.tx_bytes,
        }

    def sleep_gap(self, seconds: float = 0.05) -> None:
        """给脚本/测试用：等一个断帧窗口。"""
        time.sleep(seconds)
