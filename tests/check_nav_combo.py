"""校验：左侧导航高亮互斥、标签页切换联动、下拉框原生箭头可见。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from core.app import App
from ui.main_window import MainWindow


def main() -> int:
    app = QApplication.instance() or QApplication([])
    w = MainWindow(App())
    w.resize(1280, 780)
    w.show()
    app.processEvents()

    checks = []

    def ck(name, cond):
        checks.append((name, bool(cond)))

    def checked_names():
        return [name for name, btn in w.nav_buttons.items() if btn.isChecked()]

    ck("初始仅工作台高亮", checked_names() == ["工作台"])
    for name in ("协议解析", "命令集", "设备配置", "AI 助手", "审计日志", "工作台"):
        w.nav_buttons[name].click()
        app.processEvents()
        ck("点击 %s 后仅其高亮" % name, checked_names() == [name])

    w.tabs.setCurrentIndex(1)
    app.processEvents()
    ck("切到扩展命令→命令集高亮", checked_names() == ["命令集"])
    w.tabs.setCurrentIndex(0)
    app.processEvents()
    ck("切回实时终端→工作台高亮", checked_names() == ["工作台"])
    for index, name in ((2, "协议解析"), (3, "场景编排"), (4, "实时波形")):
        w.tabs.setCurrentIndex(index)
        app.processEvents()
        ck("切到标签 %d→%s高亮" % (index, name), checked_names() == [name])
        w.nav_buttons[name].click()
        app.processEvents()
        ck("点击%s→切到标签 %d" % (name, index), w.tabs.currentIndex() == index)
    w.tabs.setCurrentIndex(0)
    app.processEvents()

    # 下拉框与数字框必须共用图片箭头；空自定义按钮会画成无色块
    # AI 助手导航项：第一次展开面板，再点一次收起，高亮回到原项
    if w.ai_panel.isVisible():
        w._collapse_ai_panel(); app.processEvents()
    w.nav_buttons["协议解析"].click(); app.processEvents()
    ck("切到协议解析", checked_names() == ["协议解析"])
    w.nav_buttons["AI 助手"].click(); app.processEvents()
    ck("点 AI 助手展开面板", w.ai_panel.isVisible())
    ck("展开时高亮 AI 助手", checked_names() == ["AI 助手"])
    w.nav_buttons["AI 助手"].click(); app.processEvents()
    ck("再点 AI 助手收起面板", not w.ai_panel.isVisible())
    ck("收起后高亮回到协议解析", checked_names() == ["协议解析"])

    # 「工作空间」标题折叠 / 展开导航模块
    ck("初始导航模块可见", w.nav_items_host.isVisible())
    ck("初始标题箭头为展开", w.nav_title.text().startswith("▾"))
    w.nav_title.click(); app.processEvents()
    ck("点标题后模块隐藏", not w.nav_items_host.isVisible())
    ck("折叠后标题箭头为收起", w.nav_title.text().startswith("▸"))
    w.nav_title.click(); app.processEvents()
    ck("再点标题后模块重现", w.nav_items_host.isVisible())
    ck("展开后标题箭头复位", w.nav_title.text().startswith("▾"))

    qss = w.styleSheet()
    ck("下拉箭头使用图片", "QComboBox::down-arrow{image:url(" in qss)
    ck("数字框上下箭头共用图片",
       "QSpinBox::up-arrow{image:url(" in qss
       and "QSpinBox::down-arrow{image:url(" in qss)
    ck("下拉弹层样式保留", "QComboBox QAbstractItemView::item" in qss)

    geo = w.cb_buffer.geometry()
    pos = w.cb_buffer.mapTo(w, QPoint(0, 0))
    shot = os.path.join(os.path.dirname(__file__), "ui_combo_arrow.png")
    w.grab().toImage().copy(
        max(0, pos.x() - 110), max(0, pos.y() - 12),
        geo.width() + 140, geo.height() + 24,
    ).save(shot)

    ok = all(cond for _, cond in checks)
    for name, cond in checks:
        print(("OK   " if cond else "FAIL ") + name)
    print("截图:", shot)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
