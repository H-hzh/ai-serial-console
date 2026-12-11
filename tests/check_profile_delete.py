"""校验：配置行删除按钮 —— 确认后删除、取消保留、dangerous 放行。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from core.app import App
from ui.main_window import MainWindow

TMP = "__selftest_del__"


def main() -> int:
    app = QApplication.instance() or QApplication([])
    w = MainWindow(App())
    w.resize(1280, 780)
    w.show()
    app.processEvents()

    checks = []

    def ck(name, cond):
        checks.append((name, bool(cond)))

    def names():
        return [w.cb_profile.itemData(i) for i in range(w.cb_profile.count())]

    def pick_yes():
        QMessageBox.question = staticmethod(
            lambda *a, **k: QMessageBox.StandardButton.Yes)

    def pick_no():
        QMessageBox.question = staticmethod(
            lambda *a, **k: QMessageBox.StandardButton.No)

    original = QMessageBox.question

    try:
        ck("配置行有删除按钮", hasattr(w, "btn_del_p") and w.btn_del_p.isVisible())

        # 造一条临时配置，避免动到用户真实配置
        out = w.app.bus.call("profile.save", {"name": TMP}, source="ui")
        ck("临时配置创建成功", out["ok"])
        w._refresh_profiles()
        app.processEvents()
        ck("临时配置出现在下拉框", TMP in names())
        w.cb_profile.setCurrentIndex(w.cb_profile.findData(TMP))
        ck("临时配置被选中", w.cb_profile.currentData() == TMP)

        # 取消：配置必须保留
        pick_no()
        w.btn_del_p.click()
        app.processEvents()
        ck("点取消后配置仍在", TMP in names())

        # 确认：dangerous 放行后必须消失
        pick_yes()
        w.btn_del_p.click()
        app.processEvents()
        ck("确认后配置被删除", TMP not in names())

        # 空下拉框时点删除不应崩溃
        w.cb_profile.clear()
        app.processEvents()
        w.btn_del_p.click()
        app.processEvents()
        ck("无配置时点删除不崩溃", True)
    finally:
        QMessageBox.question = original
        # 兜底清理：测试残留的临时配置
        if TMP in names():
            w.app.bus.call("profile.delete", {"name": TMP},
                           source="ui", allow_dangerous=True)
            w._refresh_profiles()
            app.processEvents()
        w.close()

    ok = all(cond for _, cond in checks)
    for name, cond in checks:
        print(("OK   " if cond else "FAIL ") + name)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
