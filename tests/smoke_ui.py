"""界面冒烟测试：构造主窗口、灌入假帧、截图退出。

不需要真实串口，也不需要人盯着看，可以在 CI 或远程环境跑。
    python tests/smoke_ui.py [输出图片路径]
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.app import App  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402


def mbap(unit: int, fc: int, data: bytes) -> bytes:
    body = bytes([unit, fc, len(data)]) + data
    return struct.pack(">HHH", 1, 0, len(body)) + body


def temp_resp(unit: int, base: float) -> bytes:
    vals = [int((base + i * 0.1) * 100) for i in range(8)]
    return mbap(unit, 4, b"".join(struct.pack(">h", v) for v in vals))


def th_resp(unit: int) -> bytes:
    vals = []
    for i in range(8):
        vals += [2400 + i * 10, 5500 + i * 100]
    return mbap(unit, 4, b"".join(struct.pack(">h", v) for v in vals))


def leak_resp(unit: int) -> bytes:
    segs = [-10000] * 40
    segs[1] = 350
    segs[7] = 690
    segs[12] = 100
    segs[20] = 910
    segs[5] = 9999          # 故障
    segs[9] = -32640        # 未接
    return mbap(unit, 4, bytes([40, 10, 200, 4]) + b"".join(struct.pack(">h", v) for v in segs))


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tests" / "ui_smoke.png"
    qt = QApplication(sys.argv[:1])
    core = App()
    window = MainWindow(core)
    window.resize(1280, 780)
    window.show()
    qt.processEvents()

    # 灌入几帧，验证渲染路径（富文本解析 + 无脚本的 HEX 回退）
    core.bus.call("script.activate", {"name": "w2l8ws_parser"})
    for raw in (temp_resp(1, 25.3), temp_resp(2, 26.1), th_resp(5),
                leak_resp(7), leak_resp(8)):
        core._on_frame_for("default", raw, "127.0.0.1:8989")
    core._on_frame_for("default", bytes([0xEF, 0xEF, 0x04, 0x01, 0x12, 0x34]), "loop://")
    window._pump()
    qt.processEvents()

    shot = window.grab()
    ok = shot.save(str(out))
    print(f"截图{'已保存' if ok else '保存失败'}: {out}")
    print(f"窗口标题: {window.windowTitle()}")
    print(f"接收区行数: {window.txt_rx.document().blockCount()}")
    print(f"状态栏: {window.lb_stats.text().replace(chr(10), ' | ')}")
    print(f"脚本状态: {window.lb_script.text()}")

    # 切到扩展命令页再截一张，验证表格与按钮渲染
    window.tabs.setCurrentIndex(1)
    qt.processEvents()
    macro_shot = out.with_name(out.stem + "_macro.png")
    ok2 = window.grab().save(str(macro_shot))
    print(f"扩展命令页截图: {macro_shot} {'OK' if ok2 else 'FAIL'}")
    print(f"命令集: {window.cb_macro_set.currentText()}  行数: {window.tb_macro.rowCount()}")
    rows = window._collect_macros()
    print(f"表格内容: {rows[:2]}")

    # 连接类型切换：串口模式隐藏网络字段，TCP 模式反之
    print(f"串口模式  端口字段可见={window.cb_port.isVisibleTo(window)}  "
          f"远端IP可见={window.cb_remote_ip.isVisibleTo(window)}")
    window.cb_kind.setCurrentText("TCP 客户端")
    qt.processEvents()
    print(f"TCP模式   端口字段可见={window.cb_port.isVisibleTo(window)}  "
          f"远端IP可见={window.cb_remote_ip.isVisibleTo(window)}")
    tcp_shot = out.with_name(out.stem + "_tcp.png")
    ok3 = window.grab().save(str(tcp_shot))
    print(f"TCP 模式截图: {tcp_shot} {'OK' if ok3 else 'FAIL'}")

    # AI 面板默认收起，Ctrl+I / 按钮展开
    print(f"AI 面板默认可见={window.ai_panel.isVisibleTo(window)}  "
          f"按钮文字={window.btn_ai_toggle.text()}")
    window.btn_ai_toggle.setChecked(True)
    window._toggle_ai_panel(True)
    qt.processEvents()
    print(f"展开后可见={window.ai_panel.isVisibleTo(window)}  "
          f"按钮文字={window.btn_ai_toggle.text()}")
    ai_shot = out.with_name(out.stem + "_ai.png")
    ok4 = window.grab().save(str(ai_shot))
    print(f"AI 展开截图: {ai_shot} {'OK' if ok4 else 'FAIL'}")

    # 扩展命令页的循环发送：接虚拟串口，点一下循环，确认在跑，再停
    window.tabs.setCurrentIndex(1)
    window.btn_ai_toggle.setChecked(False)
    window._toggle_ai_panel(False)
    core.bus.call("port.open", {"port": "loop://", "baud": 115200, "gap_ms": 10})
    window.btn_macro_loop.setChecked(True)
    qt.processEvents()
    for _ in range(8):
        window._pump()
        qt.processEvents()
    loop_state = core.bus.call("macro.loop_status", {})["result"]
    print(f"循环发送中: running={loop_state['running']} 轮次={loop_state['round']} "
          f"按钮={window.btn_macro_loop.text()}")
    loop_shot = out.with_name(out.stem + "_loop.png")
    ok5 = window.grab().save(str(loop_shot))
    window.btn_macro_loop.setChecked(False)
    qt.processEvents()
    stopped = core.bus.call("macro.loop_status", {})["result"]
    print(f"停止后: running={stopped['running']} 按钮={window.btn_macro_loop.text()}")
    core.bus.call("port.close", {}, allow_dangerous=True)
    print(f"循环发送截图: {loop_shot} {'OK' if ok5 else 'FAIL'}")

    window.close()
    return 0 if (ok and ok2 and ok3 and ok4 and ok5) else 1


if __name__ == "__main__":
    raise SystemExit(main())
