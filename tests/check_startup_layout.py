"""校验启动布局：下拉框无字体警告、AI 拉手不挡按钮、会话/配置两行完整。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, qInstallMessageHandler
from PySide6.QtWidgets import QApplication, QComboBox
from PySide6.QtGui import QFont

from core.app import App
from ui.main_window import MainWindow


def main() -> int:
    warnings = []

    def on_message(mode, ctx, text):
        if "QFont::setPointSize: Point size <= 0 (-1)" in text:
            warnings.append(text)

    qInstallMessageHandler(on_message)
    app = QApplication.instance() or QApplication([])
    app.setFont(QFont("Microsoft YaHei", 9))

    checks = []

    def ck(name, cond):
        checks.append((name, bool(cond)))

    w = MainWindow(App())
    w.show()                     # 必须在 show() 之后断言：Qt 会先把窗口 clamp 到 minimumSize
    app.processEvents()
    screen = QApplication.primaryScreen()
    if screen is not None:
        geo = screen.geometry()
        expected = (max(960, int(geo.width() * 1642 / 2560)),
                    max(560, int(geo.height() * 1417 / 1600)))
        ck("show() 后默认窗口尺寸按 2560×1600 目标比例自适应（未被压到最小）",
           (w.width(), w.height()) == expected)
    else:
        ck("无屏幕时回退默认尺寸", (w.width(), w.height()) == (1642, 1417))
    w.resize(1152, 648)          # 模拟紧凑屏：此前这里会挡按钮 / 挤掉配置行
    app.processEvents()

    parent = w.ai_handle.parentWidget()
    btn_top = w.cb_buffer.mapTo(parent, QPoint(0, 0)).y()
    handle = w.ai_handle.geometry()
    ck("AI 拉手不遮挡帧操作按钮", handle.bottom() < btn_top)
    ck("左栏默认宽度为最小可用值", w.splitter.sizes()[0] <= w._left_min_width() + 2)

    group = w.cb_profile.parentWidget()
    ck("会话/配置组两行都在", w.cb_profile.geometry().bottom() <= group.geometry().bottom())
    ck("删除按钮在配置行内", w.btn_del_p.geometry().bottom() <= group.geometry().bottom())
    ck("配置滚动区不显示横向滚动条",
       not w.nav_cfg_scroll.horizontalScrollBar().isVisible())

    for combo in w.findChildren(QComboBox):
        combo.showPopup()
        app.processEvents()
        combo.hidePopup()
    ck("所有下拉框展开无 setPointSize 警告", not warnings)

    w.resize(960, 560)
    app.processEvents()
    btn_top = w.cb_buffer.mapTo(parent, QPoint(0, 0)).y()
    ck("最小窗口下 AI 拉手仍不挡按钮", w.ai_handle.geometry().bottom() < btn_top)

    ok = all(v for _, v in checks)
    for name, v in checks:
        print(("OK   " if v else "FAIL ") + name)
    print(f"共 {len(checks)} 项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
