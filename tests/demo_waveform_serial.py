"""演示：通过真实虚拟串口对灌入模拟温度帧，GUI 实时显示 8 路波形。

    COM6（写，模拟下位机）  ──>  COM5（读，GUI 打开）
    帧格式：FF8 adc32 帧，8 × 32 位有符号计数，正弦波动（带相位差）

运行：
    python tests/demo_waveform_serial.py

打开真实窗口并持续发帧（不会自动退出）。3 秒后截一张图到
tests/ui_waveform_live.png；关闭窗口即可停止。
"""

from __future__ import annotations

import math
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import serial  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from core.app import App  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

WRITER = "COM6"   # 模拟下位机往这里写
READER = "COM5"   # GUI 打开这里读
SHOT = ROOT / "tests" / "ui_waveform_live.png"


def ff8_frame(t: int) -> bytes:
    """40B：FF FF FF F1 + 8×u32(大端) + FF FF FF FF。"""
    vals = []
    for ch in range(8):
        # 8 路不同相位/偏置的正弦，便于在波形上区分
        v = int(4_930_000 + 260_000 * math.sin(t / 14.0 + ch * 0.72) + ch * 4_000)
        vals.append(v & 0xFFFFFFFF)
    return b"\xff\xff\xff\xf1" + b"".join(struct.pack(">I", v) for v in vals) + b"\xff\xff\xff\xff"


def main() -> int:
    qapp = QApplication.instance() or QApplication([])
    core = App()
    w = MainWindow(core)
    w.resize(1500, 940)
    w.show()
    qapp.processEvents()

    out = core.bus.call("port.open", {"port": READER, "baud": 115200}, source="demo")
    print("port.open:", out.get("ok"), out.get("error", ""))
    out = core.bus.call("script.activate", {"name": "ff8_u32_parser"}, source="demo")
    print("script.activate:", out.get("ok"), out.get("error", ""))

    widx = next((i for i in range(w.tabs.count()) if "波形" in w.tabs.tabText(i)), -1)
    if widx >= 0:
        w.tabs.setCurrentIndex(widx)

    ser = serial.Serial(WRITER, 115200)
    state = {"n": 0}

    def feed() -> None:
        state["n"] += 1
        try:
            ser.write(ff8_frame(state["n"]))
        except Exception as exc:  # noqa: BLE001
            print("write error:", exc)

    timer = QTimer(w)
    timer.timeout.connect(feed)
    timer.start(60)  # ~16 帧/秒，帧间隔 > gap_ms(15)，可正确切帧

    def setup_channels() -> None:
        w._wave_sync_channels()
        lst = w.wave_channel_list
        lst.blockSignals(True)  # 避免逐个选中时触发 sync_channels 重建列表
        # 脚本 _wave 声明后通道名就是 dout1..dout8（数据值），元数据已被脚本排除
        for i in range(lst.count()):
            text = lst.item(i).text()
            field = text.split("/", 1)[-1]
            if field.startswith("dout") and field[4:].isdigit():
                lst.item(i).setSelected(True)
        lst.blockSignals(False)
        w._wave_flush(force=True)
        qapp.processEvents()
        print("selected:", [lst.item(i).text() for i in range(lst.count())
                            if lst.item(i).isSelected()])

    QTimer.singleShot(1500, setup_channels)

    def snapshot() -> None:
        w.grab().save(str(SHOT))
        print("screenshot:", SHOT, flush=True)
        print("series:", {k: v.count() for k, v in w._wave_series.items()}, flush=True)
        print("WINDOW RUNNING - close the window to stop.", flush=True)

    QTimer.singleShot(3000, snapshot)  # 只截一次图，之后持续运行不退出

    try:
        qapp.exec()
    finally:
        timer.stop()
        ser.close()
        w.close()
        core.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
