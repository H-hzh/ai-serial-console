"""实时波形 UI 验证：灌帧 → 通道自动发现 → 勾选 → 曲线数据点 → 控件行为。

用 offscreen 平台跑，不需要显示器：
    python tests/check_waveform_ui.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.app import App  # noqa: E402
from ui.main_window import MainWindow, _WAVE_COLORS  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def main() -> int:
    qapp = QApplication.instance() or QApplication([])
    core = App()
    w = MainWindow(core)
    w.resize(1280, 800)
    w.show()
    qapp.processEvents()

    # 定位波形页（原「协议解析」占位改为「实时波形」）
    wave_idx = next((i for i in range(w.tabs.count())
                     if "波形" in w.tabs.tabText(i)), -1)
    ck("存在实时波形页", wave_idx >= 0, f"tabs={[w.tabs.tabText(i) for i in range(w.tabs.count())]}")
    ck("波形页控件齐备",
       all(hasattr(w, n) for n in ("wave_chart", "wave_view", "wave_channel_list",
                                   "wave_points", "wave_pause", "wave_hint")))

    # 激活仓库内已跟踪的演示脚本（ef_demo.py 只存在于本机、被 gitignore，
    # CI 干净检出里不可用），灌入带数值字段的帧。
    activated = core.bus.call("script.activate", {"name": "demo_ef_parser"}, source="test")
    if not activated.get("ok"):
        raise AssertionError(f"仓库内演示解析脚本激活失败: {activated}")
    ck("激活仓库内演示解析脚本成功", True, str(activated))

    def feed(i: int) -> None:
        raw = bytes([0xEF, 0xEF, 0x04, 0x01, 0x02, i & 0xFF,
                     0x00, (i * 3) & 0xFF, 0x11, 0x22])
        core._on_frame_for("default", raw, "loop://")

    for i in range(12):
        feed(i)
    w._pump()
    qapp.processEvents()

    session = "default"
    ck("数据层收到数值帧", sum(w.wave.counts().values()) >= 12,
       str(w.wave.counts()))
    ck("通道列表自动发现字段", len(w.wave.fields_for(session)) >= 1,
       str(w.wave.fields_for(session)))
    if not w.wave.fields_for(session):
        raise AssertionError(
            "波形数据为空：请检查脚本解析输出；"
            f"active_script={core.session.scripts.active_name!r}, "
            f"activated={activated}, counts={w.wave.counts()}"
        )

    # 切到波形页并勾选一个通道
    w.tabs.setCurrentIndex(wave_idx)
    # Make the test's target session explicit before synchronizing the UI list.
    core._active_session = session
    w.wave_channel_list.blockSignals(False)
    w._wave_sync_channels()
    qapp.processEvents()
    channel_names = [w.wave_channel_list.item(i).text()
                     for i in range(w.wave_channel_list.count())]
    ck("通道列表非空", w.wave_channel_list.count() >= 1,
       f"active={w._active_session_name()} fields={w.wave.fields_for(session)} "
       f"items={channel_names}")

    first = w.wave_channel_list.item(0) if w.wave_channel_list.count() else None
    if first is not None:
        first.setSelected(True)
        qapp.processEvents()
        w._wave_flush(force=True)
        qapp.processEvents()
    selected_channels = w._selected_channels()
    ck("选中状态映射为内部通道键", bool(selected_channels),
       f"selected={selected_channels}, items={channel_names}")
    ck("勾选后生成曲线 series", len(w._wave_series) >= 1,
       f"series={list(w._wave_series)}, selected={selected_channels}")
    series = next(iter(w._wave_series.values()), None)
    ck("曲线含数据点", series is not None and series.count() >= 1,
       f"count={series.count() if series else 0}")

    # 点数上限：设为允许的最小值 10 后重绘，曲线点数应被截到 10（原 12）
    w.wave_points.setValue(10)
    qapp.processEvents()
    series = next(iter(w._wave_series.values()), None)
    ck("点数上限生效", series is not None and series.count() == 10,
       f"count={series.count() if series else 0}")

    # 冻结：再灌帧不应改变曲线点数
    w.wave_pause.setChecked(False)
    frozen = next((b for b in w.findChildren(type(w.btn_send))
                   if b.text() == "冻结/继续"), None)
    ck("找到冻结按钮", frozen is not None)
    if frozen is not None:
        frozen.setChecked(True)
        qapp.processEvents()
        before = series.count()
        for i in range(20):
            feed(i + 30)
        w._pump()
        qapp.processEvents()
        w._wave_flush(force=True)
        qapp.processEvents()
        ck("冻结时曲线不更新", series.count() == before, f"{before}->{series.count()}")
        frozen.setChecked(False)
        qapp.processEvents()

    # 真实温度脚本：values[] 里 8 路值应展开为可勾选通道
    import struct
    core.bus.call("script.activate", {"name": "ff8_u32_parser"}, source="test")
    for i in range(8):
        vals = [4930000 + i * 2000 + j * 1000 for j in range(8)]
        raw = (b"\xff\xff\xff\xf1"
               + b"".join(struct.pack(">I", v) for v in vals)
               + b"\xff\xff\xff\xff")
        core._on_frame_for("default", raw, "loop://")
    w._pump()
    qapp.processEvents()
    temp_fields = w.wave.fields_for("default")
    ck("温度脚本 8 路值展开为通道（脚本 _wave 声明）",
       sum(1 for f in temp_fields if f.startswith("dout") and f[4:].isdigit()) == 8,
       str([f for f in temp_fields if f.startswith("dout")]))
    ck("_wave 通道不含帧元数据/其它表示",
       not ({"len", "frame_count", "offset", "extra_bytes"} & set(temp_fields)),
       str(temp_fields[:12]))

    # 脚本声明的 _wave_colors 应覆盖 UI 默认色（ff8 脚本给 dout1 蓝色 #4d8dff）
    for i in range(w.wave_channel_list.count()):
        w.wave_channel_list.item(i).setSelected(False)
    dout1_item = next((w.wave_channel_list.item(i)
                       for i in range(w.wave_channel_list.count())
                       if w.wave_channel_list.item(i).text() == "default/dout1"), None)
    ck("通道列表含 dout1", dout1_item is not None)
    if dout1_item is not None:
        dout1_item.setSelected(True)
        w._wave_flush(force=True)
        qapp.processEvents()
        ser = w._wave_series.get(("default", "dout1"))
        ck("脚本色写入曲线 pen",
           ser is not None and ser.pen().color().name().lower() == "#4d8dff",
           ser.pen().color().name() if ser else "no series")
    ck("默认调色板为 8 色", len(_WAVE_COLORS) == 8, str(_WAVE_COLORS))
    ck("调色板均为合法 hex 颜色",
       all(c.startswith("#") and len(c) == 7 for c in _WAVE_COLORS))

    # 清空
    w._wave_clear()
    qapp.processEvents()
    ck("清空后数据层为空", w.wave.counts() == {}, str(w.wave.counts()))

    # 主题切换不崩且刷新配色
    w._toggle_theme()
    qapp.processEvents()
    ck("主题切换后波形仍可用", w.theme == "light" and hasattr(w, "wave_chart"))

    w.close()
    core.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
