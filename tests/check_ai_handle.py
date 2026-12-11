"""校验：AI 面板双向拉手、面板内 × 收起、顶栏按钮状态化、缩放重定位。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from core.app import App
from ui.main_window import MainWindow


def main():
    app = QApplication.instance() or QApplication([])
    w = MainWindow(App())
    w.show()
    app.processEvents()

    checks = []

    def ck(name, cond):
        checks.append((name, bool(cond)))

    def near(a, b, tol=2):
        return abs(a - b) <= tol

    # 初始：面板收起，拉手在右边缘
    ck("初始 AI 面板收起", not w.ai_panel.isVisible())
    ck("初始拉手可见", w.ai_handle.isVisible())
    ck("拉手图标非空", not w.ai_handle.icon().isNull())
    ck("拉手竖排文字", chr(10) in w.ai_handle.text() and "面" in w.ai_handle.text())
    ck("拉手阴影效果", w.ai_handle.graphicsEffect() is not None)
    g0 = w.ai_handle.geometry()
    cg = w.centralWidget().geometry()
    parent = w.ai_handle.parentWidget()
    ck("收起态拉手贴右边缘", near(g0.right(), cg.right()))
    ck("收起态拉手位于窗口上部", g0.center().y() < cg.height() * 0.4)
    btn_top = w.cb_buffer.mapTo(parent, QPoint(0, 0)).y()
    ck("收起态拉手不遮挡帧操作按钮", g0.bottom() < btn_top)

    # 点拉手 → 展开；拉手仍在，但移到面板左缘且提示改为收起
    w.ai_handle.click()
    app.processEvents()
    ck("点拉手后面板展开", w.ai_panel.isVisible())
    ck("展开态拉手仍可见", w.ai_handle.isVisible())
    ck("展开态拉手提示改为收起", "收起" in w.ai_handle.toolTip())
    g1 = w.ai_handle.geometry()
    parent = w.ai_handle.parentWidget()
    panel_left = w.ai_panel.mapTo(parent, QPoint(0, 0)).x()
    ck("展开态拉手贴面板左缘", near(g1.right(), panel_left))
    ck("按钮同步为展开态", w.btn_ai_toggle.isChecked())
    ck("顶栏按钮文字为展开态", "◂" in w.btn_ai_top.text())

    # 展开态点拉手 → 收起（无需拖动）
    w.ai_handle.click()
    app.processEvents()
    ck("展开态点拉手即收起", not w.ai_panel.isVisible())
    ck("收起后拉手回到右缘", near(w.ai_handle.geometry().right(),
                                   w.centralWidget().geometry().right()))

    # 面板内 × 收起
    w.btn_ai_top.click()
    app.processEvents()
    ck("顶栏按钮可展开", w.ai_panel.isVisible())
    ck("关闭按钮存在且可见", w.btn_ai_close.isVisible())
    w.btn_ai_close.click()
    app.processEvents()
    ck("点面板内 × 即收起", not w.ai_panel.isVisible())
    ck("× 收起后顶栏按钮同步", not w.btn_ai_top.isChecked())
    ck("× 收起后文字为收起态", "▸" in w.btn_ai_top.text())

    # Ctrl+I 展开 / 收起
    w._toggle_ai_shortcut()
    app.processEvents()
    ck("Ctrl+I 等效展开", w.ai_panel.isVisible())
    w._toggle_ai_shortcut()
    app.processEvents()
    ck("Ctrl+I 等效收起", not w.ai_panel.isVisible())

    # 缩放后拉手仍贴边
    w.resize(1100, 700)
    app.processEvents()
    g2 = w.ai_handle.geometry()
    ck("缩放后收起态仍贴右缘",
       near(g2.right(), w.centralWidget().geometry().right()))
    w._toggle_ai_shortcut()
    app.processEvents()
    g3 = w.ai_handle.geometry()
    ck("缩放后展开态仍贴面板左缘",
       near(g3.right(), w.ai_panel.mapTo(w.ai_handle.parentWidget(), QPoint(0, 0)).x()))

    # 截图（展开态，能看到 × 与左缘拉手）
    w.resize(1280, 800)
    app.processEvents()
    shot = os.path.join(os.path.dirname(__file__), "ui_ai_handle.png")
    w.grab().save(shot)

    ok = all(v for _, v in checks)
    for name, v in checks:
        print(("OK   " if v else "FAIL ") + name)
    print("共 %d 项，截图: %s" % (len(checks), shot))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
