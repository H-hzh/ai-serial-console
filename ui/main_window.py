"""PySide6 主界面。

约束：界面不直接操作 SerialManager / NetManager，所有动作都走 app.bus.call()，
所以界面上能做的事，AI 与 MCP 也一定能做到。
"""

from __future__ import annotations

import queue
import tempfile
import threading
from collections import deque
from html import escape as html_escape
from pathlib import Path

from PySide6.QtCore import QByteArray, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import (QColor, QFont, QIcon, QImage, QKeySequence, QPainter, QPixmap,
                          QShortcut, QTextCharFormat, QTextCursor, QTextDocument)
from PySide6.QtCharts import QChart, QChartView, QLineSeries, QValueAxis
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGraphicsDropShadowEffect,
    QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QSplitter, QStatusBar, QTabWidget, QTableWidget, QTableWidgetItem,
    QTextBrowser, QTextEdit, QToolButton, QVBoxLayout, QWidget,
)

from agent.llm import AgentLoop, LLMConfig
from core.waveform import WaveformStore
from ui.scenario_page import ScenarioPage
from ui.protocol_analyzer_page import ProtocolAnalyzerPage

BAUDS = ["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"]
# 波形通道配色（深浅主题通用，按主题微调对比度）
# 波形默认配色：8 色（与主题无关，深浅背景下都有足够对比度）。
# 脚本可在 fields["_wave_colors"] 里为通道指定颜色覆盖这里。
_WAVE_COLORS = ["#4d8dff", "#2fd47a", "#f5b74a", "#f06a6a",
                "#9a7bff", "#2ed7c2", "#f2a93b", "#e86fb1"]
KINDS = ["串口", "TCP 客户端", "TCP 服务端", "UDP"]
CHECKSUMS = ["crc16_modbus", "crc16_ccitt", "crc8", "lrc", "sum8", "sum16", "xor8"]
RX_CACHE = 800

# ---------------------------------------------------------------- 主题样式
# 视觉对齐 tests/ui_mockup_v2.html：深色为默认，可切浅色。
_THEME_VARS = {
    "dark": dict(bg="#0b1020", bg2="#0f1629", panel="#131c33", panel2="#18223c",
                 line="#26355c", line2="#1e2b4d", txt="#e8eefc", txt2="#a9b6d4",
                 txt3="#6c7ba3", blue="#4d8dff", green="#2fd47a", amber="#f5b74a",
                 red="#f06a6a", purple="#9a7bff", cyan="#2ed7c2", pill="#1c2f5c",
                 rxbg="#0d1426", sel="#1c2f5c"),
    "light": dict(bg="#f4f7fd", bg2="#eaf0fa", panel="#ffffff", panel2="#f7f9fe",
                  line="#dce4f2", line2="#e8eef8", txt="#1a2440", txt2="#4a5b7e",
                  txt3="#8493b2", blue="#2f6bdf", green="#1a9e5a", amber="#c8871a",
                  red="#c83838", purple="#7452d6", cyan="#169e8e", pill="#e8f0ff",
                  rxbg="#ffffff", sel="#dceaff"),
}


_ARROW_CACHE: dict[tuple[str, str], str] = {}


def _arrow_png(kind: str, color: str) -> str:
    """渲染 chevron 箭头为临时 PNG，供 QSS 的 image:url() 使用。

    Qt 样式表不支持 CSS 透明边框三角，直接写 ::down-arrow 会得到方块或空白。
    下拉框和数字框共用同一组图片，保证箭头形状/颜色/粗细一致。
    """
    key = (kind, color)
    if key in _ARROW_CACHE:
        return _ARROW_CACHE[key]
    d = "M3 6 L8 11 L13 6" if kind == "down" else "M3 10 L8 5 L13 10"
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        f'<path d="{d}" stroke="{color}" stroke-width="2" fill="none" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    img = QImage(32, 32, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    path = Path(tempfile.gettempdir()) / ("seriport_arrow_%s_%s.png" % (kind, color.lstrip("#")))
    img.save(str(path))
    url = str(path).replace("\\", "/")
    _ARROW_CACHE[key] = url
    return url


def build_qss(theme: str) -> str:
    v = _THEME_VARS[theme]
    arrow_down = _arrow_png("down", v["txt2"])
    arrow_up = _arrow_png("up", v["txt2"])
    return f"""
    /* 用 pt 而不是 px：px 会让 QFont.pointSize() 变成 -1，QComboBox 首次弹窗时 Qt 会报警 */
    QWidget{{background:{v['bg']};color:{v['txt']};font-family:'Microsoft YaHei','Segoe UI',sans-serif;font-size:9pt;}}
    QMainWindow,QDialog{{background:{v['bg']};}}
    QToolTip{{background:{v['panel2']};color:{v['txt']};border:1px solid {v['line']};border-radius:6px;padding:4px 8px;}}
    /* 顶栏 */
    #topbar{{background:{v['bg2']};border-bottom:1px solid {v['line2']};}}
    #topbar QLabel#logo{{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 {v['blue']},stop:1 {v['purple']});
        color:#fff;border-radius:9px;font-size:16px;font-weight:700;qproperty-alignment:AlignCenter;}}
    #topbar QLabel#brand{{font-size:15px;font-weight:600;color:{v['txt']};}}
    #topbar QLabel#ver{{color:{v['blue']};background:{v['pill']};border-radius:6px;padding:2px 7px;font-size:10px;font-weight:600;}}
    #topbar QLabel#connbadge{{color:{v['green']};background:{v['panel']};border:1px solid {v['line']};
        border-radius:8px;padding:5px 12px;font-weight:600;}}
    /* 导航 */
    #navpane{{background:{v['bg2']};border-right:1px solid {v['line2']};}}
    QLabel#navtitle,QPushButton#navtitle{{color:{v['txt3']};font-size:10px;letter-spacing:1px;padding:6px 12px;}}
    QPushButton#navtitle{{background:transparent;border:0;text-align:left;}}
    QPushButton#navtitle:hover{{color:{v['txt2']};}}
    QPushButton.navitem{{background:transparent;color:{v['txt2']};border:0;border-radius:9px;
        text-align:left;padding:5px 12px;font-size:12px;min-height:28px;}}
    QPushButton.navitem:hover{{background:{v['panel']};color:{v['txt']};}}
    QPushButton.navitem:checked{{background:{v['pill']};color:{v['blue']};font-weight:600;border-left:3px solid {v['blue']};}}
    QFrame.devcard{{background:{v['panel']};border:1px solid {v['line']};border-radius:11px;}}
    /* 分组框 */
    QGroupBox{{background:{v['panel']};border:1px solid {v['line']};border-radius:11px;
        margin-top:14px;padding:10px 8px 8px 8px;font-weight:600;color:{v['txt2']};}}
    QGroupBox::title{{subcontrol-origin:margin;left:12px;top:0px;padding:0 6px;color:{v['txt2']};}}
    /* 按钮 */
    QPushButton{{background:{v['panel']};color:{v['txt2']};border:1px solid {v['line']};
        border-radius:8px;padding:5px 11px;}}
    QPushButton:hover{{border-color:{v['blue']};color:{v['blue']};}}
    QPushButton:pressed{{background:{v['pill']};}}
    QPushButton:checked{{background:{v['blue']};color:#fff;border-color:{v['blue']};}}
    QPushButton:disabled{{color:{v['txt3']};border-color:{v['line2']};}}
    QPushButton#btn_send{{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 {v['blue']},stop:1 #2f6bdf);
        color:#fff;font-weight:600;border:0;padding:7px 20px;}}
    QPushButton#btn_send:hover{{background:{v['blue']};color:#fff;}}
    QToolButton{{background:{v['panel2']};color:{v['txt2']};border:1px solid {v['line']};border-radius:7px;padding:4px 9px;}}
    QToolButton:hover{{border-color:{v['blue']};color:{v['blue']};}}
    /* 输入控件 */
    QComboBox,QLineEdit,QSpinBox{{background:{v['panel']};color:{v['txt']};border:1px solid {v['line']};
        border-radius:7px;padding:4px 9px;min-height:22px;selection-background-color:{v['blue']};}}
    QComboBox:hover,QLineEdit:hover,QSpinBox:hover{{border-color:{v['blue']};}}
    QComboBox QAbstractItemView{{background:{v['panel']};color:{v['txt']};border:1px solid {v['line']};
        border-radius:7px;outline:none;selection-background-color:{v['pill']};selection-color:{v['blue']};}}
    QComboBox QAbstractItemView::item{{min-height:24px;padding:3px 8px;}}
    /* 箭头：下拉框与数字框共用同一组 chevron 图片，形状/颜色/粗细一致 */
    QComboBox::drop-down{{width:18px;border:0;subcontrol-origin:padding;subcontrol-position:right center;}}
    QComboBox::down-arrow{{image:url({arrow_down});width:11px;height:7px;}}
    QSpinBox::up-button,QSpinBox::down-button{{width:18px;background:transparent;border:0;subcontrol-origin:border;}}
    QSpinBox::up-button{{subcontrol-position:top right;}}
    QSpinBox::down-button{{subcontrol-position:bottom right;}}
    QSpinBox::up-arrow{{image:url({arrow_up});width:11px;height:6px;}}
    QSpinBox::down-arrow{{image:url({arrow_down});width:11px;height:6px;}}
    /* 标签页 */
    QTabWidget::pane{{border:1px solid {v['line2']};border-radius:8px;background:{v['bg']};}}
    QTabBar::tab{{background:transparent;color:{v['txt3']};padding:8px 16px;border-bottom:2px solid transparent;}}
    QTabBar::tab:hover{{color:{v['txt2']};}}
    QTabBar::tab:selected{{color:{v['blue']};font-weight:600;border-bottom-color:{v['blue']};}}
    /* 表格 */
    QTableWidget{{background:{v['bg']};alternate-background-color:{v['panel']};color:{v['txt']};
        border:1px solid {v['line2']};border-radius:8px;gridline-color:{v['line2']};}}
    QHeaderView::section{{background:{v['bg2']};color:{v['txt3']};border:0;border-bottom:1px solid {v['line2']};
        padding:6px 10px;font-weight:500;}}
    QTableWidget::item:selected{{background:{v['sel']};}}
    /* 文本区 */
    QTextEdit,QTextBrowser{{background:{v['rxbg']};color:{v['txt']};border:1px solid {v['line2']};
        border-radius:8px;padding:6px;}}
    /* 帧详情 */
    #detailpane{{background:{v['panel']};border-top:1px solid {v['line']};}}
    #detailpane QLabel{{font-family:'Cascadia Mono',Consolas,monospace;}}
    /* 状态栏 */
    QStatusBar{{background:{v['bg2']};color:{v['txt2']};border-top:1px solid {v['line2']};}}
    QStatusBar QLabel{{color:{v['txt2']};}}
    QScrollBar:vertical{{background:{v['bg2']};width:10px;border:0;margin:0;}}
    QScrollBar::handle:vertical{{background:{v['line']};border-radius:5px;min-height:24px;}}
    QScrollBar::handle:vertical:hover{{background:{v['txt3']};}}
    QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{{height:0;}}
    QSplitter::handle{{background:{v['line2']};}}
    QSplitter::handle:horizontal{{width:1px;}}
    QSplitter::handle:vertical{{height:1px;}}
    """


class HistoryLineEdit(QLineEdit):
    """支持 ↑/↓ 翻发送历史的输入框。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._history: list[str] = []
        self._cursor = -1
        self._draft = ""

    def set_history(self, items: list[str]) -> None:
        self._history = items or []
        self._cursor = -1

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() == Qt.Key.Key_Up:
            self._step(1)
            return
        if event.key() == Qt.Key.Key_Down:
            self._step(-1)
            return
        super().keyPressEvent(event)

    def _step(self, delta: int) -> None:
        if not self._history:
            return
        if self._cursor == -1:
            self._draft = self.text()
        new_index = self._cursor + delta
        if new_index < -1:
            new_index = -1
        if new_index >= len(self._history):
            new_index = len(self._history) - 1
        self._cursor = new_index
        self.setText(self._draft if new_index == -1 else self._history[new_index])


class FindLineEdit(QLineEdit):
    """搜索框：回车下一个、Shift+回车上一个、Esc 关闭。"""

    def __init__(self, on_next, on_prev, on_close, parent=None) -> None:
        super().__init__(parent)
        self._next = on_next
        self._prev = on_prev
        self._close = on_close

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            (self._prev if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else self._next)()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._close()
            return
        super().keyPressEvent(event)


class SettingsDialog(QDialog):
    def __init__(self, config: LLMConfig, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("模型设置")
        self.resize(460, 220)
        form = QFormLayout(self)
        self.base_url = QLineEdit(config.base_url)
        self.base_url.setPlaceholderText("https://api.deepseek.com/v1 或留空用默认")
        self.model = QLineEdit(config.model)
        self.model.setPlaceholderText("deepseek-chat / mimo-v2.5-pro ...")
        self.api_key = QLineEdit(config.api_key)
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("sk-... 只保存在内存，不写盘")
        self.allow_dangerous = QCheckBox("允许 AI 调用危险命令（断开连接、清空缓冲、删脚本）")
        self.allow_dangerous.setChecked(config.allow_dangerous)
        form.addRow("base_url", self.base_url)
        form.addRow("model", self.model)
        form.addRow("api_key", self.api_key)
        form.addRow("", self.allow_dangerous)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)


class ChecksumDialog(QDialog):
    """校验计算器：算完可以一键插到发送框。"""

    def __init__(self, app, parent=None, insert_cb=None, initial_data: str = "") -> None:
        super().__init__(parent)
        self.app = app
        self.insert_cb = insert_cb
        self.setWindowTitle("校验计算器")
        self.resize(460, 240)
        form = QFormLayout(self)
        self.cb_algo = QComboBox()
        self.cb_algo.addItems(CHECKSUMS)
        self.cb_algo.setCurrentText("sum8")          # 默认算法：sum8
        self.ed_data = QLineEdit()
        self.ed_data.setPlaceholderText("01 04 00 00 00 08")
        self.ed_data.setFont(QFont("Consolas", 10))
        if initial_data:
            self.ed_data.setText(initial_data)       # 打开时带入单帧发送框内容
        self.lb_result = QLabel("—")
        self.lb_result.setFont(QFont("Consolas", 11))
        self.lb_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lb_bytes = QLabel("—")
        self.lb_bytes.setFont(QFont("Consolas", 11))
        btn_calc = QPushButton("计算")
        btn_calc.clicked.connect(self._calc)
        btn_insert = QPushButton("插入发送框")
        btn_insert.clicked.connect(self._insert)
        row = QHBoxLayout()
        row.addWidget(btn_calc)
        row.addWidget(btn_insert)
        row.addStretch(1)
        form.addRow("算法", self.cb_algo)
        form.addRow("数据", self.ed_data)
        form.addRow("校验值", self.lb_result)
        form.addRow("字节", self.lb_bytes)
        form.addRow(row)
        self.ed_data.returnPressed.connect(self._calc)
        self._last = ""

    def set_data(self, data: str) -> None:
        """重新带入数据并复位算法默认值（复用一个窗口时用）。"""
        self.cb_algo.setCurrentText("sum8")
        self.ed_data.setText(data)
        self.lb_result.setText("—")
        self.lb_bytes.setText("—")
        self._last = ""

    def _calc(self) -> None:
        out = self.app.bus.call("checksum.calc", {
            "algo": self.cb_algo.currentText(), "data": self.ed_data.text().strip() or "00",
        }, source="ui")
        if not out["ok"]:
            self.lb_result.setText(out["error"])
            return
        result = out["result"]
        self._last = result["bytes_be"]
        self.lb_result.setText("%s   0x%s   (%d 字节输入)"
                               % (result["algo"], result["hex"], result["length"]))
        self.lb_bytes.setText("大端 %s    小端 %s" % (result["bytes_be"], result["bytes_le"]))

    def _insert(self) -> None:
        if not self._last:
            self._calc()
        if self._last and self.insert_cb:
            self.insert_cb(self._last)


class FramingDialog(QDialog):
    """帧定界规则配置：选内置模板或编辑规则 JSON，离线测试切帧后应用。"""

    def __init__(self, app, parent=None, refresh_cb=None) -> None:
        super().__init__(parent)
        self.app = app
        self.refresh_cb = refresh_cb
        self.setWindowTitle("帧定界规则")
        self.resize(660, 560)

        lay = QVBoxLayout(self)
        lay_tpl = QHBoxLayout()
        lay_tpl.addWidget(QLabel("内置模板"))
        self.cb_tpl = QComboBox()
        out = app.bus.call("framing.templates", {}, source="ui")
        self.templates = out["result"]["templates"] if out["ok"] else []
        self.cb_tpl.addItem("（自定义 / 不套模板）", "")
        for t in self.templates:
            self.cb_tpl.addItem(t["name"], t["key"])
        self.cb_tpl.currentIndexChanged.connect(self._on_template)
        lay_tpl.addWidget(self.cb_tpl, 1)
        self.btn_load = QPushButton("读入当前")
        self.btn_load.setToolTip("把当前会话已生效的规则载入编辑框")
        self.btn_load.clicked.connect(self._load_current)
        lay_tpl.addWidget(self.btn_load)
        lay.addLayout(lay_tpl)

        lay.addWidget(QLabel("规则 JSON（数组，可放多条；每条 mode: fixed/header/raw/modbus）"))
        self.ed_rules = QTextEdit()
        self.ed_rules.setFont(QFont("Consolas", 10))
        self.ed_rules.setPlaceholderText('[{"mode":"fixed","header":"FF FF FF F1","length":40,"tail":"FF FF FF FF"}]')
        lay.addWidget(self.ed_rules)

        lay.addWidget(QLabel("离线测试：粘一段原始 HEX 字节流，看规则会切成几帧（不影响连接）"))
        self.ed_stream = QLineEdit()
        self.ed_stream.setFont(QFont("Consolas", 10))
        self.ed_stream.setPlaceholderText("FF FF FF F1 00 01 ...  支持空格/逗号分隔")
        lay.addWidget(self.ed_stream)
        self.lb_test = QLabel("—")
        self.lb_test.setWordWrap(True)
        self.lb_test.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.lb_test)

        row = QHBoxLayout()
        btn_test = QPushButton("测试切帧")
        btn_test.clicked.connect(self._test)
        btn_apply = QPushButton("应用规则")
        btn_apply.setToolTip("立即应用到当前连接；对已打开的连接也生效")
        btn_apply.clicked.connect(self._apply)
        btn_clear = QPushButton("恢复空闲断帧")
        btn_clear.clicked.connect(self._clear)
        row.addWidget(btn_test)
        row.addWidget(btn_apply)
        row.addWidget(btn_clear)
        row.addStretch(1)
        lay.addLayout(row)

        self.ed_stream.returnPressed.connect(self._test)

    def _on_template(self, _idx: int) -> None:
        key = self.cb_tpl.currentData()
        if not key:
            return
        tpl = next((t for t in self.templates if t["key"] == key), None)
        if tpl:
            import json
            self.ed_rules.setPlainText(json.dumps([tpl["rule"]], ensure_ascii=False, indent=1))

    def _load_current(self) -> None:
        import json
        out = self.app.bus.call("framing.get", {}, source="ui")
        if out["ok"] and out["result"].get("rules"):
            self.ed_rules.setPlainText(json.dumps(out["result"]["rules"], ensure_ascii=False, indent=1))
            self.lb_test.setText("已载入当前规则")
        else:
            self.lb_test.setText("当前没有规则（空闲断帧模式）")

    def _rule_args(self) -> dict:
        import json
        text = self.ed_rules.toPlainText().strip()
        if not text:
            return {"rules": []}
        rules = json.loads(text)
        if not isinstance(rules, list):
            raise ValueError("规则必须是 JSON 数组")
        return {"rules": rules}

    def _test(self) -> None:
        try:
            args = self._rule_args()
        except Exception as exc:  # noqa: BLE001
            self.lb_test.setText(f"规则 JSON 错误：{exc}")
            return
        args["hex"] = self.ed_stream.text().strip()
        if not args["hex"]:
            self.lb_test.setText("请先填一段 HEX 字节流")
            return
        out = self.app.bus.call("framing.test", args, source="ui")
        if not out["ok"]:
            self.lb_test.setText(out["error"])
            return
        r = out["result"]
        frames = " | ".join(f"{i+1}:{f['len']}B[{f['rule']}]" for i, f in enumerate(r["frames"]))
        self.lb_test.setText(
            f"切出 {r['frame_count']} 帧：{frames or '无'}    "
            f"半包 {r['pending']}B    噪声丢弃 {r['noise_dropped']}B    共 {r['stream_bytes']}B")

    def _apply(self) -> None:
        try:
            args = self._rule_args()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "规则错误", f"规则 JSON 解析失败：\n{exc}")
            return
        out = self.app.bus.call("framing.set", args, source="ui")
        if not out["ok"]:
            QMessageBox.warning(self, "应用失败", out["error"])
            return
        mode = out["result"]["mode"]
        if self.refresh_cb:
            self.refresh_cb()
        QMessageBox.information(self, "已应用",
                                f"断帧模式：{mode}，规则 {len(out['result']['rules'])} 条。\n"
                                "对已打开的连接即时生效。")

    def _clear(self) -> None:
        out = self.app.bus.call("framing.clear", {}, source="ui")
        if out["ok"]:
            self.lb_test.setText("已恢复空闲断帧（gap 模式）")
            if self.refresh_cb:
                self.refresh_cb()
        else:
            QMessageBox.warning(self, "失败", out["error"])


class MainWindow(QMainWindow):
    def __init__(self, app) -> None:
        super().__init__()
        self.app = app
        self.theme = "dark"
        self.setStyleSheet(build_qss(self.theme))
        self.queue = app.events.subscribe()
        self.ai_result_q: queue.Queue = queue.Queue()
        self.ai_busy = False
        self.rx_cache: deque[dict] = deque(maxlen=RX_CACHE)
        self.agent = AgentLoop(app.bus, LLMConfig.from_env(),
                               on_event=lambda e: self.queue.put(e))
        self.setWindowTitle("串口调试助手 · AI 可控版")
        # 默认尺寸按 2560×1600 屏幕下的 1642×1417 换算比例，随当前屏幕自适应
        # 1642/2560 ≈ 64.14%，1417/1600 ≈ 88.56%
        self.resize(*self._default_size())
        self.setMinimumSize(960, 560)
        self._build_ui()
        self._refresh_all()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._pump)
        self.timer.start(60)

        # 实时波形数据层与刷新定时器（批量刷新，避免每帧重绘）
        self.wave = WaveformStore(capacity=2000)
        self.wave_dirty = False
        self.wave_timer = QTimer(self)
        self.wave_timer.timeout.connect(self._wave_flush)
        self.wave_timer.start(150)

    # ---------------- 布局 ----------------
    def _build_topbar(self) -> QWidget:
        """顶栏：品牌 + 连接徽章 + 主题切换 + 设置（对齐效果图 topbar）。"""
        bar = QWidget()
        bar.setObjectName("topbar")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(10)

        logo = QLabel("⌁")
        logo.setObjectName("logo")
        logo.setFixedSize(30, 30)
        lay.addWidget(logo)
        brand = QLabel("AI Serial Console")
        brand.setObjectName("brand")
        lay.addWidget(brand)
        ver = QLabel("v2.0")
        ver.setObjectName("ver")
        lay.addWidget(ver)

        lay.addSpacing(18)
        self.lb_target = QLabel("未连接")
        self.lb_target.setObjectName("connbadge")
        lay.addWidget(self.lb_target)
        lay.addStretch(1)

        self.btn_theme = QPushButton("◐ 浅色" if self.theme == "dark" else "◑ 深色")
        self.btn_theme.setToolTip("切换深/浅主题")
        self.btn_theme.clicked.connect(self._toggle_theme)
        lay.addWidget(self.btn_theme)

        btn_ai = QPushButton("AI 控制 ▸")
        btn_ai.setToolTip("展开 / 收起 AI 面板（Ctrl+I）")
        btn_ai.setCheckable(True)
        btn_ai.clicked.connect(lambda checked: (self.btn_ai_toggle.setChecked(checked),
                                                self._toggle_ai_panel(checked))
                               if hasattr(self, "btn_ai_toggle") else None)
        self.btn_ai_top = btn_ai
        lay.addWidget(btn_ai)

        btn_set = QPushButton("⚙ 设置")
        btn_set.clicked.connect(self._open_settings)
        lay.addWidget(btn_set)
        return bar

    def _toggle_theme(self) -> None:
        self.theme = "light" if self.theme == "dark" else "dark"
        self.setStyleSheet(build_qss(self.theme))
        self.btn_theme.setText("◐ 浅色" if self.theme == "dark" else "◑ 深色")
        v = _THEME_VARS[self.theme]
        for w in (getattr(self, "lb_dev_state", None), getattr(self, "lb_dev_ver", None),
                  getattr(self, "lb_dev_up", None)):
            if w:
                w.setStyleSheet(f"color:{v['txt2']};font-size:11px;")
        # 深/浅色下更新富文本接收区的前景色
        self._rerender_rx()
        # 波形图配色随主题切换
        self._wave_apply_theme()

    def _toggle_nav_modules(self) -> None:
        """点「工作空间」标题折叠 / 展开导航模块，箭头随状态变。"""
        visible = not self.nav_items_host.isVisible()
        self.nav_items_host.setVisible(visible)
        self.nav_title.setText(("▾ " if visible else "▸ ") + "工作空间")

    def _check_nav(self, name: str) -> None:
        """导航高亮互斥：只留一项选中。"""
        for key, btn in getattr(self, "nav_buttons", {}).items():
            btn.setChecked(key == name)
        if name != "AI 助手":
            self._last_nav = name

    def _sync_nav_from_tabs(self, index: int) -> None:
        """直接点中间标签页时，同步左侧导航高亮。"""
        name = {0: "工作台", 1: "命令集", 2: "协议解析",
                3: "场景编排", 4: "实时波形"}.get(index)
        if name:
            self._check_nav(name)

    def _build_nav(self) -> QWidget:
        """左侧：导航项 + 设备卡片 + 原有全部配置控件（保证引用不变）。"""
        pane = QWidget()
        pane.setObjectName("navpane")
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(8, 10, 8, 8)
        lay.setSpacing(4)

        # 分组标题可点：折叠 / 展开下方导航模块
        self.nav_title = QPushButton("▾ 工作空间", objectName="navtitle")
        self.nav_title.setToolTip("点击折叠 / 展开导航模块")
        self.nav_title.clicked.connect(self._toggle_nav_modules)
        lay.addWidget(self.nav_title)

        self.nav_items_host = QWidget()
        self.nav_items_lay = QVBoxLayout(self.nav_items_host)
        self.nav_items_lay.setContentsMargins(0, 0, 0, 0)
        self.nav_items_lay.setSpacing(4)
        lay.addWidget(self.nav_items_host)

        self.nav_buttons = {}
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        nav_defs = [
            ("工作台", 0), ("协议解析", 2), ("命令集", 1),
            ("场景编排", 3), ("实时波形", 4),
            ("设备配置", -1), ("AI 助手", -2), ("审计日志", -3),
        ]
        def on_nav(target, name, checked=False):
            if target == -2:
                # AI 助手项：点一次展开面板，再点一次收起
                if self.ai_panel.isVisible():
                    self._collapse_ai_panel()
                else:
                    self.btn_ai_top.setChecked(True)
                    self.btn_ai_toggle.setChecked(True)
                    self._toggle_ai_panel(True)
                return
            self._check_nav(name)
            if target == -3:
                self._status("审计日志：所有命令调用已追加到 logs/audit.log（JSONL，敏感参数已脱敏，超 2MB 轮转）")
            elif target == -1:
                self._scroll_to_config()
            else:
                self.tabs.setCurrentIndex(target)
        for i, (name, target) in enumerate(nav_defs):
            btn = QPushButton(name)
            btn.setObjectName("navitem")
            btn.setProperty("class", "navitem")
            btn.setCheckable(True)
            btn.setChecked(i == 0)
            self.nav_group.addButton(btn, i)
            btn.clicked.connect(lambda checked=False, t=target, n=name: on_nav(t, n, checked))
            # 用 setStyleSheet 复用 .navitem 外观（属性选择器）
            btn.setStyleSheet("")
            self.nav_items_lay.addWidget(btn)
            self.nav_buttons[name] = btn

        lay.addSpacing(6)
        # 设备状态卡片
        card = QFrame()
        card.setObjectName("devcard")
        card.setFrameShape(QFrame.Shape.NoFrame)
        cv = QVBoxLayout(card)
        cv.setContentsMargins(12, 10, 12, 10)
        cv.setSpacing(3)
        self.lb_dev_state = QLabel("设备状态 · 未连接")
        self.lb_dev_ver = QLabel("协议 · 空闲断帧")
        self.lb_dev_up = QLabel("帧数 · 0")
        for w in (self.lb_dev_state, self.lb_dev_ver, self.lb_dev_up):
            w.setStyleSheet(f"color:{_THEME_VARS[self.theme]['txt2']};font-size:11px;")
            cv.addWidget(w)
        lay.addWidget(card)

        # 会话 / 配置固定在滚动区上方，首次运行即可见（含保存/套用/删除）
        lay.addWidget(self._build_session_box())

        # 其余配置组（连接/脚本/统计）放进滚动区
        self.nav_cfg_scroll = QScrollArea()
        self.nav_cfg_scroll.setWidgetResizable(True)
        self.nav_cfg_scroll.setFrameShape(QFrame.Shape.NoFrame)
        # 竖向滚动即可；小窗口再叠横向滚动条会把「会话 / 配置」挤得更窄
        self.nav_cfg_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav_cfg_scroll.setWidget(self._build_left())
        lay.addWidget(self.nav_cfg_scroll, 1)
        return pane

    def _scroll_to_config(self) -> None:
        self.nav_cfg_scroll.verticalScrollBar().setValue(0)
        self._status("设备配置：在下方区域设置连接参数")

    def _build_ui(self) -> None:
        root = QWidget()
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)
        root_lay.addWidget(self._build_topbar())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_nav())       # 左：图标导航 + 设备卡片 + 配置
        splitter.addWidget(self._build_center())    # 中：tab / 表格 / 详情 / 发送
        self.ai_panel = self._build_right()
        splitter.addWidget(self.ai_panel)
        splitter.setSizes([300, 1000, 0])
        # 左栏宽度固定，窗口拉伸时只把增量给中间工作区
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        self.splitter = splitter
        root_lay.addWidget(splitter, 1)
        self.setCentralWidget(root)
        self.tabs.currentChanged.connect(self._sync_nav_from_tabs)

        self.ai_panel.setVisible(False)
        # btn_ai_toggle 保留作为状态载体（测试/Ctrl+I 依赖），可见交互走顶栏按钮
        self.btn_ai_toggle = QPushButton("AI 控制 ▸")
        self.btn_ai_toggle.setCheckable(True)
        self.btn_ai_toggle.setToolTip("展开 / 收起 AI 控制面板（Ctrl+I）")
        self.btn_ai_toggle.clicked.connect(self._toggle_ai_panel)
        self.btn_ai_toggle.setVisible(False)
        shortcut = QShortcut(QKeySequence("Ctrl+I"), self)
        shortcut.activated.connect(self._toggle_ai_shortcut)

        # 收起后右边缘的竖向拉手（与 UI 效果图一致：sparkle 图标 + 竖排文字 + 渐变 + 阴影）
        sparkle_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            'stroke="#ffffff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
            '<path d="M12 3l1.8 4.2L18 9l-4.2 1.8L12 15l-1.8-4.2L6 9l4.2-1.8z"/>'
            '<path d="M18 15l.9 2.1L21 18l-2.1.9L18 21l-.9-2.1L15 18l2.1-.9z"/>'
            '</svg>'
        )
        sparkle_pm = QPixmap(14, 14)
        sparkle_pm.fill(Qt.GlobalColor.transparent)
        _sp = QPainter(sparkle_pm)
        QSvgRenderer(QByteArray(sparkle_svg.encode())).render(_sp)
        _sp.end()

        self.ai_handle = QToolButton(self)
        self.ai_handle.setObjectName("ai_handle")
        self.ai_handle.setFixedSize(28, 104)
        self.ai_handle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.ai_handle.setIcon(QIcon(sparkle_pm))
        self.ai_handle.setIconSize(QSize(14, 14))
        self.ai_handle.setText("AI\n面\n板")
        self.ai_handle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ai_handle.setToolTip("展开 AI 控制面板（Ctrl+I）")
        self.ai_handle.setStyleSheet("""
            QToolButton#ai_handle {
                color:#fff; font-size:11px; font-weight:600;
                background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
                    stop:0 #9a7bff, stop:1 #4d8dff);
                border:none;
                border-top-left-radius:10px; border-bottom-left-radius:10px;
                border-top-right-radius:0; border-bottom-right-radius:0;
                padding:9px 2px;
            }
            QToolButton#ai_handle:hover {
                background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
                    stop:0 #b39dff, stop:1 #6aa0ff);
            }
        """)
        shadow = QGraphicsDropShadowEffect(self.ai_handle)
        shadow.setBlurRadius(16)
        shadow.setColor(QColor(77, 141, 255, 80))
        shadow.setOffset(-4, 0)
        self.ai_handle.setGraphicsEffect(shadow)
        self.ai_handle.clicked.connect(self._on_ai_handle_clicked)
        QTimer.singleShot(0, self._place_ai_handle)

        self.setStatusBar(QStatusBar())
        self._status("就绪（AI 面板已收起，Ctrl+I 展开，或点右侧 AI 拉手）")

    def _left_min_width(self) -> int:
        """左栏最小可用宽度：够放配置表单，又不出现横向滚动条。"""
        nav = self.splitter.widget(0)
        left = nav.minimumSizeHint().width() if nav is not None else 360
        form = getattr(self, "nav_cfg_scroll", None)
        if form is not None and form.widget() is not None:
            # 表单最小宽 + 左右边距 + 竖向滚动条，避免横向滚动或裁掉按钮
            left = max(left, form.widget().minimumSizeHint().width() + 28)
        return min(left, 420)

    def _apply_default_splitter_sizes(self) -> None:
        """左栏默认就收到最小可用宽度，把空间让给中间工作区。"""
        if not hasattr(self, "splitter"):
            return
        left = self._left_min_width()
        # show() 前 splitter.width() 还是 0，用窗口宽度作基准，显示后比例会自动铺满
        total = max(self.width(), self.splitter.width(), left + 240)
        self.splitter.setSizes([left, total - left, 0])

    def _toggle_ai_panel(self, checked: bool) -> None:
        # 导航高亮跟随面板：展开高亮 AI 助手，收起回到之前的导航项
        if hasattr(self, "nav_buttons"):
            if checked:
                self._check_nav("AI 助手")
            else:
                self._check_nav(getattr(self, "_last_nav", "工作台"))
        self.ai_panel.setVisible(checked)
        # 拉手在收起态是展开入口，展开态变成收起入口（贴面板左边缘）
        self.ai_handle.setVisible(True)
        self.ai_handle.setToolTip("收起 AI 面板（Ctrl+I）" if checked
                                  else "展开 AI 面板（Ctrl+I）")
        self.btn_ai_toggle.setText("AI 控制 ◂" if checked else "AI 控制 ▸")
        if hasattr(self, "btn_ai_top"):
            self.btn_ai_top.blockSignals(True)
            self.btn_ai_top.setChecked(checked)
            self.btn_ai_top.setText("AI 控制 ◂" if checked else "AI 控制 ▸")
            self.btn_ai_top.blockSignals(False)
        if checked:
            total = max(self.splitter.width(), 900)
            left, right = self._left_min_width(), 440
            self.splitter.setSizes([left, max(200, total - left - right), right])
            self.ed_ai.setFocus()
        # setSizes 会改变 splitter 几何，定位必须在其后；下一帧再钉一次防布局回弹
        self._place_ai_handle()
        QTimer.singleShot(0, self._place_ai_handle)

    def _collapse_ai_panel(self) -> None:
        """面板内 × / 展开态边缘拉手：统一收起入口。"""
        self.btn_ai_toggle.setChecked(False)
        self._toggle_ai_panel(False)

    def _toggle_ai_shortcut(self) -> None:
        """Ctrl+I：toggle() 不发 clicked，必须显式同步按钮与面板。"""
        self.btn_ai_toggle.setChecked(not self.btn_ai_toggle.isChecked())
        self._toggle_ai_panel(self.btn_ai_toggle.isChecked())

    def _on_ai_handle_clicked(self) -> None:
        # 收起态点击 → 展开；展开态点击 → 收起
        if self.ai_panel.isVisible():
            self._collapse_ai_panel()
        else:
            self.btn_ai_toggle.setChecked(True)
            self._toggle_ai_panel(True)

    def _place_ai_handle(self) -> None:
        """拉手贴边，但按实际控件位置避让底部按钮，缩放屏上也不压住「清缓冲」。"""
        cw = self.centralWidget()
        if cw is None:
            return
        w, h = self.ai_handle.width(), self.ai_handle.height()
        parent = self.ai_handle.parentWidget()

        if self.ai_panel.isVisible():
            # ai_panel 的 geometry 相对 splitter，必须映射到拉手的父坐标系
            origin = self.ai_panel.mapTo(parent, QPoint(0, 0))
            g = self.ai_panel.geometry()
            x = origin.x() - w + 1
        else:
            g = cw.geometry()
            origin = cw.mapTo(parent, QPoint(0, 0))
            x = origin.x() + g.width() - w + 1

        # 优先停在面板上部 22%；若会压到帧操作行 / 发送区，就上移到它们上方
        safe_bottom = origin.y() + g.height()
        for anchor in (getattr(self, "cb_buffer", None), getattr(self, "sendbar", None)):
            if anchor is not None:
                safe_bottom = min(safe_bottom, anchor.mapTo(parent, QPoint(0, 0)).y() - 8)
        y = origin.y() + max(8, int(g.height() * 0.22))
        y = min(y, safe_bottom - h)
        y = max(origin.y() + 8, y)
        self.ai_handle.move(x, y)
        self.ai_handle.raise_()

    def _default_size(self) -> tuple[int, int]:
        """目标默认尺寸：按 2560×1600 下 1642×1417 的比例随当前屏幕缩放。"""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            geo = screen.geometry()
            return (int(geo.width() * 1642 / 2560),
                    int(geo.height() * 1417 / 1600))
        return (1642, 1417)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # Qt 在 show() 时会先把窗口 clamp 到 minimumSize（布局最小约束），
        # 必须在 super() 之后再 resize 回目标尺寸，否则窗口只有 960×645。
        if not getattr(self, "_left_width_applied", False):
            self._left_width_applied = True
            self.resize(*self._default_size())   # 恢复比例尺寸，防止被布局压到最小
            self._apply_default_splitter_sizes()
            self._center_on_screen()

    def _center_on_screen(self) -> None:
        """首次显示时把窗口放到当前显示器可用区域正中，不干扰后续手动拖动。"""
        screen = self.screen()
        if screen is None:
            return
        frame = self.frameGeometry()
        frame.moveCenter(screen.availableGeometry().center())
        self.move(frame.topLeft())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_ai_handle()

    def _build_session_box(self) -> QGroupBox:
        """会话 / 配置组：固定在左侧滚动区上方，首次运行就能看到。"""
        g_sess = QGroupBox("会话 / 配置")
        f0 = QFormLayout(g_sess)
        self.cb_session = QComboBox()
        self.cb_session.setMinimumWidth(110)
        self.cb_session.currentTextChanged.connect(self._on_session_changed)
        row_s = QHBoxLayout()
        row_s.addWidget(self.cb_session, 1)
        btn_new_sess = QPushButton("新建")
        btn_new_sess.setToolTip("新建会话，可再开一路串口或 TCP 并行采集")
        btn_new_sess.clicked.connect(self._new_session)
        row_s.addWidget(btn_new_sess)
        f0.addRow("会话", row_s)
        self.cb_profile = QComboBox()
        self.cb_profile.setMinimumWidth(110)
        row_p = QHBoxLayout()
        row_p.addWidget(self.cb_profile, 1)
        btn_save_p = QPushButton("保存")
        btn_save_p.setToolTip("把当前连接参数 / 脚本 / 编码存成配置")
        btn_save_p.clicked.connect(self._save_profile)
        btn_apply_p = QPushButton("套用")
        btn_apply_p.clicked.connect(self._apply_profile)
        self.btn_del_p = QPushButton("删除")
        self.btn_del_p.setToolTip("删除选中的配置（需确认，不可撤销）")
        self.btn_del_p.clicked.connect(self._delete_profile)
        row_p.addWidget(btn_save_p)
        row_p.addWidget(btn_apply_p)
        row_p.addWidget(self.btn_del_p)
        f0.addRow("配置", row_p)
        # 固定高度：窗口变矮时优先压缩下方滚动区，不能把「配置」整行挤没
        g_sess.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        g_sess.setMinimumHeight(g_sess.sizeHint().height())
        return g_sess

    def _build_left(self) -> QWidget:
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 8, 8, 8)

        g_link = QGroupBox("连接")
        f = QFormLayout(g_link)
        self.form_link = f
        self.cb_kind = QComboBox()
        self.cb_kind.addItems(KINDS)
        self.cb_kind.currentIndexChanged.connect(self._apply_kind)
        f.addRow("类型", self.cb_kind)

        self.cb_port = QComboBox()
        self.cb_port.setEditable(True)
        self.cb_baud = QComboBox()
        self.cb_baud.setEditable(True)
        self.cb_baud.addItems(BAUDS)
        self.cb_baud.setCurrentText("115200")
        self.cb_bytesize = QComboBox()
        self.cb_bytesize.addItems(["8", "7", "6", "5"])
        self.cb_parity = QComboBox()
        self.cb_parity.addItems(["N", "E", "O", "M", "S"])
        self.cb_stop = QComboBox()
        self.cb_stop.addItems(["1", "1.5", "2"])
        self.cb_flow = QComboBox()
        self.cb_flow.addItems(["none", "rtscts", "xonxoff"])

        self.cb_remote_ip = QComboBox()
        self.cb_remote_ip.setEditable(True)
        self.cb_remote_ip.setMinimumWidth(150)
        self.cb_remote_ip.lineEdit().setPlaceholderText("192.168.111.10")
        self.sp_remote_port = QSpinBox()
        self.sp_remote_port.setRange(0, 65535)
        self.sp_remote_port.setValue(8989)
        self.ed_local_ip = QLineEdit()
        self.ed_local_ip.setPlaceholderText("留空 = 0.0.0.0")
        self.sp_local_port = QSpinBox()
        self.sp_local_port.setRange(0, 65535)
        self.sp_local_port.setValue(8989)

        self._serial_widgets = [self.cb_port, self.cb_baud, self.cb_bytesize,
                                self.cb_parity, self.cb_stop, self.cb_flow]

        f.addRow("端口", self.cb_port)
        f.addRow("波特率", self.cb_baud)
        f.addRow("数据位", self.cb_bytesize)
        f.addRow("校验位", self.cb_parity)
        f.addRow("停止位", self.cb_stop)
        f.addRow("流控", self.cb_flow)
        f.addRow("远端 IP", self.cb_remote_ip)
        f.addRow("远端端口", self.sp_remote_port)
        f.addRow("本地 IP", self.ed_local_ip)
        f.addRow("本地端口", self.sp_local_port)

        self.sp_gap = QSpinBox()
        self.sp_gap.setRange(1, 2000)
        self.sp_gap.setValue(15)
        self.sp_gap.setSuffix(" ms")
        gap_row = QHBoxLayout()
        gap_row.addWidget(self.sp_gap)
        btn_framing = QPushButton("规则…")
        btn_framing.setToolTip("配置帧定界规则（帧头/长度/帧尾/校验），解决连续发送粘包与 TCP 无帧边界")
        btn_framing.clicked.connect(self._open_framing)
        gap_row.addWidget(btn_framing)
        self.lb_framing = QLabel("空闲")
        self.lb_framing.setToolTip("当前断帧模式：空闲=按间隔切帧；规则=按协议结构切帧")
        gap_row.addWidget(self.lb_framing)
        f.addRow("断帧", gap_row)

        self.cb_codec = QComboBox()
        self.cb_codec.currentTextChanged.connect(self._on_codec_changed)
        f.addRow("编码", self.cb_codec)

        row = QHBoxLayout()
        self.btn_open = QPushButton("连接")
        self.btn_open.clicked.connect(self._toggle_link)
        btn_refresh = QPushButton("刷新")
        btn_refresh.clicked.connect(self._refresh_targets)
        row.addWidget(self.btn_open)
        row.addWidget(btn_refresh)
        f.addRow(row)
        lay.addWidget(g_link)

        # 单帧发送区已移到中间工作区底部（见 _build_sendbar），此处仅保留脚本与统计

        g_script = QGroupBox("解析脚本")
        sv = QVBoxLayout(g_script)
        self.cb_script = QComboBox()
        sv.addWidget(self.cb_script)
        hs = QHBoxLayout()
        self.btn_script_on = QPushButton("激活")
        self.btn_script_on.setToolTip("激活下拉里选中的解析脚本")
        self.btn_script_on.clicked.connect(self._activate_script)
        self.btn_script_off = QPushButton("停用")
        self.btn_script_off.setToolTip("停用解析脚本：数据照常接收，只是不再解析（显示原始 HEX）")
        self.btn_script_off.clicked.connect(self._deactivate_script)
        btn_dir = QPushButton("目录")
        btn_dir.clicked.connect(self._open_script_dir)
        hs.addWidget(self.btn_script_on)
        hs.addWidget(self.btn_script_off)
        hs.addWidget(btn_dir)
        sv.addLayout(hs)
        self.lb_script = QLabel("未激活")
        self.lb_script.setWordWrap(True)
        sv.addWidget(self.lb_script)
        lay.addWidget(g_script)

        self.lb_stats = QLabel("RX 0 / TX 0")
        self.lb_stats.setFont(QFont("Consolas", 9))
        lay.addWidget(self.lb_stats)
        lay.addStretch(1)
        return box

    def _build_center(self) -> QWidget:
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_rx_page(), "实时终端")
        self.tabs.addTab(self._build_macro_page(), "扩展命令")
        self.tabs.addTab(ProtocolAnalyzerPage(self.app, self.tabs), "协议解析")
        self.tabs.addTab(ScenarioPage(self.app, self.tabs), "场景编排")
        self.tabs.addTab(self._build_wave_page(), "实时波形")
        lay.addWidget(self.tabs, 1)

        # 帧详情面板（对齐效果图 detail）
        lay.addWidget(self._build_detail())
        # 发送区
        lay.addWidget(self._build_sendbar())
        return box

    def _build_wave_page(self) -> QWidget:
        """实时波形页：把解析字段里的数值画成多通道曲线。"""
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        # 控制条
        bar = QHBoxLayout()
        bar.addWidget(QLabel("通道"))
        self.wave_channel_list = QListWidget()
        self.wave_channel_list.setObjectName("waveChannels")
        self.wave_channel_list.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
        self.wave_channel_list.setMaximumHeight(58)
        self.wave_channel_list.setMinimumWidth(160)
        self.wave_channel_list.itemSelectionChanged.connect(self._wave_flush_force)
        bar.addWidget(self.wave_channel_list, 2)

        bar.addWidget(QLabel("点数"))
        self.wave_points = QSpinBox()
        self.wave_points.setRange(10, 2000)
        self.wave_points.setValue(200)
        self.wave_points.valueChanged.connect(self._wave_flush_force)
        bar.addWidget(self.wave_points)

        self.wave_pause = QCheckBox("暂停")
        self.wave_pause.toggled.connect(self._on_wave_pause)
        bar.addWidget(self.wave_pause)

        btn_clear = QPushButton("清空")
        btn_clear.setToolTip("清空所有波形数据")
        btn_clear.clicked.connect(self._wave_clear)
        bar.addWidget(btn_clear)

        btn_snap = QPushButton("冻结/继续")
        btn_snap.setToolTip("冻结当前画面便于观察，再点恢复实时")
        btn_snap.setCheckable(True)
        btn_snap.toggled.connect(self._on_wave_freeze)
        bar.addWidget(btn_snap)
        bar.addStretch(1)
        lay.addLayout(bar)

        # Y 轴范围（自动 / 手动）
        ybar = QHBoxLayout()
        self.wave_auto_y = QCheckBox("自动Y轴")
        self.wave_auto_y.setChecked(True)
        self.wave_auto_y.toggled.connect(self._on_wave_auto_y)
        ybar.addWidget(self.wave_auto_y)
        ybar.addWidget(QLabel("最小"))
        self.wave_ymin = QDoubleSpinBox()
        self.wave_ymin.setRange(-1e9, 1e9)
        self.wave_ymin.setValue(0.0)
        self.wave_ymin.setEnabled(False)
        self.wave_ymin.valueChanged.connect(self._wave_flush_force)
        ybar.addWidget(self.wave_ymin)
        ybar.addWidget(QLabel("最大"))
        self.wave_ymax = QDoubleSpinBox()
        self.wave_ymax.setRange(-1e9, 1e9)
        self.wave_ymax.setValue(100.0)
        self.wave_ymax.setEnabled(False)
        self.wave_ymax.valueChanged.connect(self._wave_flush_force)
        ybar.addWidget(self.wave_ymax)
        ybar.addStretch(1)
        lay.addLayout(ybar)

        # 图表
        self.wave_chart = QChart()
        self.wave_chart.setTitle("实时波形 · 解析字段数值随时间变化")
        self.wave_chart.legend().setVisible(True)
        self.wave_chart.legend().setAlignment(Qt.AlignmentFlag.AlignBottom)
        self.wave_axis_x = QValueAxis()
        self.wave_axis_x.setTitleText("采样序号")
        self.wave_axis_y = QValueAxis()
        self.wave_axis_y.setTitleText("数值")
        self.wave_chart.addAxis(self.wave_axis_x, Qt.AlignmentFlag.AlignBottom)
        self.wave_chart.addAxis(self.wave_axis_y, Qt.AlignmentFlag.AlignLeft)
        self.wave_view = QChartView(self.wave_chart)
        self.wave_view.setRenderHint(QPainter.RenderHint.Antialiasing)
        lay.addWidget(self.wave_view, 1)

        self.wave_hint = QLabel("等待数据：先连接设备并激活解析脚本，数值字段会自动绘制。")
        self.wave_hint.setStyleSheet("color:#8aa;padding:4px;")
        lay.addWidget(self.wave_hint)
        self._wave_series: dict[str, QLineSeries] = {}
        self._wave_frozen = False
        self._wave_apply_theme()
        return page

    def _build_detail(self) -> QWidget:
        """帧详情面板：hexdump + 字段，选中帧时更新。"""
        pane = QWidget()
        pane.setObjectName("detailpane")
        pane.setFixedHeight(96)
        lay = QHBoxLayout(pane)
        lay.setContentsMargins(12, 8, 12, 8)

        self.lb_hexdump = QLabel("0000: —  （点击上方任意帧查看字节与字段）")
        self.lb_hexdump.setWordWrap(True)
        self.lb_hexdump.setStyleSheet("color:#7a8aa8;font-size:12px;")
        lay.addWidget(self.lb_hexdump, 1)

        fields = QFrame()
        fields.setObjectName("devcard")
        fv = QHBoxLayout(fields)
        fv.setContentsMargins(10, 6, 10, 6)
        self.lb_field_info = QLabel("字段解析：—")
        self.lb_field_info.setWordWrap(True)
        self.lb_field_info.setMinimumWidth(300)
        self.lb_field_info.setStyleSheet("color:#7a8aa8;font-size:12px;")
        fv.addWidget(self.lb_field_info)
        lay.addWidget(fields, 1)
        return pane

    def _build_sendbar(self) -> QWidget:
        """发送区：输入框 + 发送按钮 + 常用指令（对齐效果图 send）。"""
        bar = QWidget()
        bar.setObjectName("detailpane")
        self.sendbar = bar          # 供 AI 拉手定位时避让，不参与任何命令逻辑
        lay = QVBoxLayout(bar)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        row = QHBoxLayout()
        self.ed_send = HistoryLineEdit()
        self.ed_send.setPlaceholderText("请输入发送内容…（HEX / ASCII，↑↓ 翻历史）")
        self.ed_send.setFont(QFont("Consolas", 11))
        self.ed_send.returnPressed.connect(self._send)
        row.addWidget(self.ed_send, 1)
        self.cb_send_codec = QComboBox()
        self.cb_send_codec.addItems(["HEX", "ASCII"])
        self.cb_send_codec.currentIndexChanged.connect(
            lambda i: self.chk_hex.setChecked(i == 0))
        row.addWidget(self.cb_send_codec)
        self.btn_send = QPushButton("➤ 发送")
        self.btn_send.setObjectName("btn_send")
        self.btn_send.clicked.connect(self._send)
        row.addWidget(self.btn_send)
        lay.addLayout(row)

        # chk_hex / sp_interval / btn_timer / btn_crc 保留，供既有方法引用
        aux = QHBoxLayout()
        self.chk_hex = QCheckBox("十六进制发送")
        self.chk_hex.setChecked(True)
        self.chk_hex.toggled.connect(
            lambda c: self.cb_send_codec.setCurrentIndex(0 if c else 1))
        btn_crc = QPushButton("校验")
        btn_crc.setToolTip("CRC16 / CRC8 / LRC 计算器，算完可插入发送框")
        btn_crc.clicked.connect(self._open_checksum)
        self.sp_interval = QSpinBox()
        self.sp_interval.setRange(10, 600000)
        self.sp_interval.setValue(1000)
        self.sp_interval.setSuffix(" ms")
        self.btn_timer = QPushButton("定时")
        self.btn_timer.setCheckable(True)
        self.btn_timer.toggled.connect(self._toggle_timer)
        aux.addWidget(self.chk_hex)
        aux.addWidget(btn_crc)
        aux.addStretch(1)
        aux.addWidget(QLabel("间隔"))
        aux.addWidget(self.sp_interval)
        aux.addWidget(self.btn_timer)
        lay.addLayout(aux)

        quick = QHBoxLayout()
        quick.addWidget(QLabel("常用指令"))
        for cmd in ("读取状态", "读寄存器", "写寄存器", "设备信息", "重启设备", "校准参数"):
            chip = QPushButton(cmd)
            chip.setStyleSheet("border-radius:14px;padding:3px 12px;font-size:11px;")
            quick.addWidget(chip)
        quick.addStretch(1)
        lay.addLayout(quick)
        return bar

    def _build_rx_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 8, 4, 8)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("过滤"))
        self.ed_filter = QLineEdit()
        self.ed_filter.setPlaceholderText("关键字 / HEX 片段")
        self.ed_filter.setClearButtonEnabled(True)
        self.ed_filter.setMaximumWidth(200)
        self.ed_filter.textChanged.connect(self._rerender_rx)
        self.cb_filter_mode = QComboBox()
        self.cb_filter_mode.addItems(["文本", "HEX"])
        self.cb_filter_mode.currentTextChanged.connect(self._rerender_rx)
        self.cb_filter_src = QComboBox()
        self.cb_filter_src.setMinimumWidth(110)
        self.cb_filter_src.addItem("全部来源")
        self.cb_filter_src.currentTextChanged.connect(self._rerender_rx)
        self.chk_highlight = QCheckBox("高亮")
        self.chk_highlight.setChecked(True)
        self.chk_highlight.toggled.connect(self._rerender_rx)
        bar.addWidget(self.ed_filter)
        bar.addWidget(self.cb_filter_mode)
        bar.addWidget(self.cb_filter_src)
        bar.addWidget(self.chk_highlight)
        bar.addStretch(1)
        self.chk_pause = QCheckBox("暂停")
        bar.addWidget(self.chk_pause)
        lay.addLayout(bar)

        # 搜索条（Ctrl+F 唤出）：只做定位与高亮，不隐藏其他行
        self.find_bar = QWidget()
        fb = QHBoxLayout(self.find_bar)
        fb.setContentsMargins(0, 0, 0, 0)
        fb.addWidget(QLabel("搜索"))
        self.ed_find = FindLineEdit(self._find_next, self._find_prev, self._hide_find)
        self.ed_find.setPlaceholderText("回车下一个 · Shift+回车上一个 · Esc 关闭")
        self.ed_find.setClearButtonEnabled(True)
        self.ed_find.textChanged.connect(self._highlight_matches)
        self.ed_find.setMaximumWidth(260)
        self.lb_find = QLabel("")
        self.lb_find.setStyleSheet("color:#888;font-size:11px")
        self.lb_find.setMinimumWidth(64)
        btn_prev = QPushButton("↑")
        btn_prev.setFixedWidth(28)
        btn_prev.clicked.connect(self._find_prev)
        btn_next = QPushButton("↓")
        btn_next.setFixedWidth(28)
        btn_next.clicked.connect(self._find_next)
        btn_close = QPushButton("×")
        btn_close.setFixedWidth(28)
        btn_close.clicked.connect(self._hide_find)
        fb.addWidget(self.ed_find)
        fb.addWidget(btn_prev)
        fb.addWidget(btn_next)
        fb.addWidget(self.lb_find)
        fb.addWidget(btn_close)
        fb.addStretch(1)
        self.find_bar.setVisible(False)
        lay.addWidget(self.find_bar)
        QShortcut(QKeySequence.StandardKey.Find, self).activated.connect(self._show_find)

        self.txt_rx = QTextEdit()
        self.txt_rx.setReadOnly(True)
        self.txt_rx.setFont(QFont("Consolas", 10))
        self.txt_rx.document().setMaximumBlockCount(5000)
        lay.addWidget(self.txt_rx, 1)

        bar2 = QHBoxLayout()
        self.lb_filter_stat = QLabel("")
        self.lb_filter_stat.setStyleSheet("color:#888;font-size:11px")
        self.lb_buffer = QLabel("")
        self.lb_buffer.setStyleSheet("color:#888;font-size:11px")
        self.lb_buffer.setToolTip("接收缓冲最多保存 2000 帧，满了自动丢最旧的；导出/AI 看到的都是这里的数据")
        btn_clear = QPushButton("清空显示")
        btn_clear.setToolTip("只清界面显示，不动帧缓冲")
        btn_clear.clicked.connect(self._clear_rx)
        btn_clear_buf = QPushButton("清缓冲")
        btn_clear_buf.setToolTip("清空接收帧缓冲（2000 帧上限的那个）——导出和 AI 都将看不到旧数据")
        btn_clear_buf.clicked.connect(self._clear_buffer)
        btn_export = QPushButton("导出 CSV")
        btn_export.clicked.connect(self._export_frames)
        btn_replay = QPushButton("回放")
        btn_replay.setToolTip("从导出的 CSV/TXT 离线重放，不用连设备")
        btn_replay.clicked.connect(self._replay_frames)
        bar2.addWidget(self.lb_filter_stat)
        bar2.addWidget(self.lb_buffer)
        self.cb_buffer = QComboBox()
        for cap in (2000, 5000, 10000, 20000, 50000):
            self.cb_buffer.addItem(("%dk" % (cap // 1000)) if cap >= 1000 else str(cap), cap)
        self.cb_buffer.setToolTip("接收缓冲上限，每帧约 7 KB 内存；改完立即生效并记住")
        self.cb_buffer.currentIndexChanged.connect(self._on_buffer_capacity)
        bar2.addWidget(self.cb_buffer)
        bar2.addStretch(1)
        bar2.addWidget(btn_replay)
        bar2.addWidget(btn_export)
        bar2.addWidget(btn_clear)
        bar2.addWidget(btn_clear_buf)
        lay.addLayout(bar2)
        return page

    def _build_macro_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 8, 4, 8)

        top = QHBoxLayout()
        top.addWidget(QLabel("命令集"))
        self.cb_macro_set = QComboBox()
        self.cb_macro_set.setMinimumWidth(120)
        self.cb_macro_set.currentTextChanged.connect(self._load_macro_set)
        top.addWidget(self.cb_macro_set)
        btn_reload = QPushButton("重新载入")
        btn_reload.clicked.connect(lambda: self._load_macro_set(self.cb_macro_set.currentText()))
        top.addWidget(btn_reload)
        top.addStretch(1)
        btn_add = QPushButton("追加行")
        btn_add.clicked.connect(self._macro_add_row)
        btn_del = QPushButton("删除行")
        btn_del.clicked.connect(self._macro_del_row)
        top.addWidget(btn_add)
        top.addWidget(btn_del)
        lay.addLayout(top)

        self.tb_macro = QTableWidget(0, 5)
        self.tb_macro.setHorizontalHeaderLabels(["启用", "HEX", "字符串", "\\n", "发送"])
        self.tb_macro.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tb_macro.verticalHeader().setDefaultSectionSize(30)
        header = self.tb_macro.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.tb_macro.setColumnWidth(0, 52)
        self.tb_macro.setColumnWidth(1, 52)
        self.tb_macro.setColumnWidth(3, 44)
        self.tb_macro.setColumnWidth(4, 66)
        lay.addWidget(self.tb_macro, 1)

        bottom = QHBoxLayout()
        self.btn_macro_save = QPushButton("保存命令集")
        self.btn_macro_save.clicked.connect(self._save_macro_set)
        bottom.addWidget(self.btn_macro_save)
        bottom.addStretch(1)
        bottom.addWidget(QLabel("间隔"))
        self.sp_macro_gap = QSpinBox()
        self.sp_macro_gap.setRange(0, 60000)
        self.sp_macro_gap.setValue(120)
        self.sp_macro_gap.setSuffix(" ms")
        bottom.addWidget(self.sp_macro_gap)
        bottom.addWidget(QLabel("等应答"))
        self.sp_macro_reply = QSpinBox()
        self.sp_macro_reply.setRange(0, 60000)
        self.sp_macro_reply.setValue(200)
        self.sp_macro_reply.setSuffix(" ms")
        bottom.addWidget(self.sp_macro_reply)
        self.btn_macro_run = QPushButton("全部发送")
        self.btn_macro_run.clicked.connect(self._macro_run_all)
        self.btn_macro_loop = QPushButton("循环发送")
        self.btn_macro_loop.setCheckable(True)
        self.btn_macro_loop.setToolTip("按间隔反复发送所有已启用的行，再点一次停止")
        self.btn_macro_loop.toggled.connect(self._macro_toggle_loop)
        bottom.addWidget(self.btn_macro_run)
        bottom.addWidget(self.btn_macro_loop)
        lay.addLayout(bottom)
        return page

    def _build_right(self) -> QWidget:
        box = QWidget()
        box.setObjectName("aipane")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # 头部：sparkle + AI 助手 + 在线徽章（对齐效果图 ai-head）
        head = QWidget()
        head.setFixedHeight(46)
        hl = QHBoxLayout(head)
        hl.setContentsMargins(14, 0, 12, 0)
        hl.setSpacing(9)
        spark = QLabel("✦")
        spark.setFixedSize(26, 26)
        spark.setStyleSheet(
            "color:#fff;background:qlineargradient(x1:0,y1:0,x2:1,y2:1,"
            "stop:0 #9a7bff,stop:1 #4d8dff);border-radius:7px;"
            "font-size:14px;qproperty-alignment:AlignCenter;")
        hl.addWidget(spark)
        title = QLabel("AI 助手")
        title.setStyleSheet("font-weight:600;font-size:13px;")
        hl.addWidget(title)
        online = QLabel("● 在线")
        online.setStyleSheet("color:%s;font-size:11px;" % _THEME_VARS[self.theme]['green'])
        hl.addWidget(online)
        hl.addStretch(1)
        # 收起按钮：面板展开后最直接的可点入口
        self.btn_ai_close = QToolButton()
        self.btn_ai_close.setText("×")
        self.btn_ai_close.setToolTip("收起 AI 面板（Ctrl+I）")
        self.btn_ai_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_ai_close.setStyleSheet(
            "QToolButton{background:transparent;border:0;color:%s;font-size:19px;"
            "padding:0 4px;border-radius:6px;}"
            "QToolButton:hover{background:%s;color:%s;}"
            % (_THEME_VARS[self.theme]['txt3'], _THEME_VARS[self.theme]['panel2'],
               _THEME_VARS[self.theme]['txt']))
        self.btn_ai_close.clicked.connect(self._collapse_ai_panel)
        hl.addWidget(self.btn_ai_close)
        lay.addWidget(head)

        # 模型行：模型名 + 设置 + 清空
        top = QHBoxLayout()
        top.setContentsMargins(12, 6, 12, 6)
        self.lb_model = QLabel(self._model_label())
        self.lb_model.setStyleSheet("color:%s;font-size:11px;" % _THEME_VARS[self.theme]['txt3'])
        btn_cfg = QPushButton("设置")
        btn_cfg.clicked.connect(self._open_settings)
        btn_reset = QPushButton("清空对话")
        btn_reset.clicked.connect(self._reset_chat)
        top.addWidget(self.lb_model, 1)
        top.addWidget(btn_cfg)
        top.addWidget(btn_reset)
        lay.addLayout(top)

        self.txt_ai = QTextBrowser()
        self.txt_ai.setFont(QFont("Microsoft YaHei", 10))
        lay.addWidget(self.txt_ai, 1)

        row = QHBoxLayout()
        row.setContentsMargins(12, 8, 12, 10)
        self.ed_ai = QLineEdit()
        self.ed_ai.setPlaceholderText("输入你的问题…")
        self.ed_ai.returnPressed.connect(self._ask_ai)
        self.btn_ai = QPushButton("➤")
        self.btn_ai.setToolTip("发送问题")
        self.btn_ai.clicked.connect(self._ask_ai)
        row.addWidget(self.ed_ai, 1)
        row.addWidget(self.btn_ai)
        lay.addLayout(row)
        return box

    # ---------------- 事件泵 ----------------
    def _pump(self) -> None:
        self.app.tick()
        while True:
            try:
                event = self.queue.get_nowait()
            except queue.Empty:
                break
            kind = event.get("type")
            if kind == "rx":
                self.rx_cache.append(event)
                self._remember_src(event)
                # 喂入波形数据层（暂停只影响列表显示，不影响采集）
                if self.wave.feed_event(event):
                    self.wave_dirty = True
                if not self.chk_pause.isChecked() and self._pass_filter(event):
                    self._append_rx(event)
            elif kind == "link":
                self._on_link(event)
            elif kind == "net":
                self._status(f"网络：{event.get('state')} {event.get('peer', '')}")
            elif kind == "framing":
                self._refresh_framing()
            elif kind == "macro_loop":
                self._on_macro_loop(event)
            elif kind == "error":
                self._status("错误：" + event.get("message", ""))
            elif kind == "ai_tool":
                self._append_ai(f"· 调用 {event['name']} → {'成功' if event.get('ok') else '失败'}",
                                color="#7a5c00")
            elif kind == "ai_error":
                self._append_ai("模型错误：" + event.get("message", ""), color="#a33")
            elif kind == "mcp":
                self._status(f"MCP {event.get('state')} {event.get('address', '')}")
        try:
            result = self.ai_result_q.get_nowait()
        except queue.Empty:
            result = None
        if result is not None:
            self.ai_busy = False
            self.btn_ai.setEnabled(True)
            if result.error:
                self._append_ai("失败：" + result.error, color="#a33")
            else:
                self._append_ai(result.reply or "(无回复)")
                self._append_ai(f"（{result.rounds} 轮，{result.elapsed_ms} ms，工具调用 {len(result.tool_calls)} 次）",
                                color="#888")
        self._update_stats()

    # ---------------- 实时波形 ----------------
    def _wave_apply_theme(self) -> None:
        """按当前主题设置图表背景/轴/图例颜色。"""
        if not hasattr(self, "wave_chart"):
            return
        v = _THEME_VARS[self.theme]
        self.wave_chart.setBackgroundBrush(QColor(v["panel"]))
        self.wave_chart.setTitleBrush(QColor(v["txt2"]))
        for axis in (self.wave_axis_x, self.wave_axis_y):
            axis.setLabelsColor(QColor(v["txt2"]))
            axis.setTitleBrush(QColor(v["txt2"]))
            axis.setGridLineColor(QColor(v["line2"]))
        self.wave_chart.legend().setLabelColor(QColor(v["txt2"]))

    def _wave_sync_channels(self) -> None:
        """把出现过的数值字段同步到通道列表（保留已勾选状态）。"""
        if not hasattr(self, "wave_channel_list"):
            return
        session = self._active_session_name()
        fields = self.wave.fields_for(session) if session else []
        selected = {self.wave_channel_list.item(i).text()
                    for i in range(self.wave_channel_list.count())
                    if self.wave_channel_list.item(i).isSelected()}
        # 显示名用 "会话/字段" 以区分同名；内部从 text 反查
        names = [f"{session}/{f}" for f in fields] if session else []
        current = {self.wave_channel_list.item(i).text()
                   for i in range(self.wave_channel_list.count())}
        if set(names) == current:
            return
        self.wave_channel_list.blockSignals(True)
        self.wave_channel_list.clear()
        for name in names:
            item = QListWidgetItem(name)
            # 保留勾选：名字一致或旧选中字段名匹配
            if name in selected or (session and name.split("/", 1)[-1] in selected):
                item.setSelected(True)
            self.wave_channel_list.addItem(item)
        self.wave_channel_list.blockSignals(False)

    def _active_session_name(self) -> str:
        """当前会话名（App 里 _active_session 是键）。"""
        return str(getattr(self.app, "_active_session", "") or "")

    def _selected_channels(self) -> list[tuple[str, str]]:
        """返回勾选的 (会话, 字段) 通道键。"""
        out: list[tuple[str, str]] = []
        for i in range(self.wave_channel_list.count()):
            item = self.wave_channel_list.item(i)
            if item.isSelected() and "/" in item.text():
                sess, field = item.text().split("/", 1)
                out.append((sess, field))
        return out

    def _wave_flush_force(self, *_args) -> None:
        """控件变化时强制重绘（忽略 dirty / 暂停标志）。"""
        self.wave_dirty = True
        self._wave_flush(force=True)

    def _on_wave_pause(self, checked: bool) -> None:
        self.wave_pause.setText("已暂停" if checked else "暂停")

    def _on_wave_auto_y(self, checked: bool) -> None:
        if hasattr(self, "wave_ymin"):
            self.wave_ymin.setEnabled(not checked)
            self.wave_ymax.setEnabled(not checked)
        self._wave_flush_force()

    def _on_wave_freeze(self, checked: bool) -> None:
        self._wave_frozen = checked

    def _wave_clear(self) -> None:
        self.wave.clear()
        self.wave_dirty = True
        self._wave_flush(force=True)

    def _wave_flush(self, force: bool = False) -> None:
        """把数据层的采样点刷到图表；仅在 dirty 且未冻结时重绘。"""
        if not hasattr(self, "wave_chart"):
            return
        if self._wave_frozen:
            return
        if not force and not self.wave_dirty:
            return
        self.wave_dirty = False
        self._wave_sync_channels()

        channels = self._selected_channels()
        limit = self.wave_points.value()
        # 清掉不再勾选或已无数据的 series
        wanted = set(channels)
        for key, series in list(self._wave_series.items()):
            if key not in wanted:
                self.wave_chart.removeSeries(series)
                del self._wave_series[key]

        ymin_all, ymax_all = None, None
        max_len = 1
        for sess, field in channels:
            points = self.wave.points(sess, field, limit=limit)
            if not points:
                continue
            series = self._wave_series.get((sess, field))
            # 颜色优先取脚本 _wave_colors 声明；否则按通道首次出现顺序取默认色，
            # 这样取消勾选时其余通道颜色不前移。每次绘制都刷新以响应脚本中途改色。
            script_color = self.wave.color_for(sess, field)
            color = script_color or _WAVE_COLORS[self.wave.order_for(sess, field) % len(_WAVE_COLORS)]
            if series is None:
                series = QLineSeries()
                series.setName(f"{sess}/{field}")
                self.wave_chart.addSeries(series)
                # 轴已在 _build_wave_page 加入 chart，这里把 series 绑到轴
                series.attachAxis(self.wave_axis_x)
                series.attachAxis(self.wave_axis_y)
                self._wave_series[(sess, field)] = series
            pen = series.pen()
            pen.setColor(QColor(color))
            pen.setWidthF(2.0)
            series.setPen(pen)
            series.replace([QPointF(float(i), p[1]) for i, p in enumerate(points)])
            vals = [p[1] for p in points]
            lo, hi = min(vals), max(vals)
            ymin_all = lo if ymin_all is None else min(ymin_all, lo)
            ymax_all = hi if ymax_all is None else max(ymax_all, hi)
            max_len = max(max_len, len(points))

        self.wave_hint.setVisible(not self._wave_series)
        if ymin_all is None:
            self.wave_axis_x.setRange(0, 10)
            self.wave_axis_y.setRange(0, 100)
            return
        self.wave_axis_x.setRange(0, max(1, max_len - 1))
        if self.wave_auto_y.isChecked():
            pad = (ymax_all - ymin_all) * 0.05 or 1.0
            self.wave_axis_y.setRange(ymin_all - pad, ymax_all + pad)
        else:
            lo, hi = self.wave_ymin.value(), self.wave_ymax.value()
            if hi > lo:
                self.wave_axis_y.setRange(lo, hi)

    # ---------------- 接收区渲染 ----------------
    def _src_label(self, event: dict) -> str:
        frame = event["frame"]
        src = str(frame.get("src") or "")
        if src.startswith("serial:"):
            src = src.split(":", 1)[1]
        return src or (event.get("session") or "默认")

    def _slot_label(self, event: dict) -> str:
        fields = event["frame"].get("fields") or {}
        slot = fields.get("slot") if isinstance(fields, dict) else None
        return f"slot {slot}" if slot else ""

    def _pass_filter(self, event: dict) -> bool:
        src_filter = self.cb_filter_src.currentText()
        if src_filter and src_filter != "全部来源":
            labels = {self._src_label(event), self._slot_label(event), event.get("session") or ""}
            if src_filter not in labels:
                return False
        keyword = self.ed_filter.text().strip()
        if not keyword:
            return True
        if self.cb_filter_mode.currentText() == "HEX":
            needle = keyword.replace(" ", "").upper()
            return needle in event["frame"]["hex"].replace(" ", "").upper()
        haystack = (event.get("decode") or "") + " " + (event.get("text") or "")
        return keyword.lower() in haystack.lower()

    def _remember_src(self, event: dict) -> None:
        for label in (self._src_label(event), self._slot_label(event)):
            if label and self.cb_filter_src.findText(label) < 0:
                self.cb_filter_src.addItem(label)

    def _render_event(self, event: dict) -> str:
        frame = event["frame"]
        seq, ts = frame["seq"], frame["ts"]
        src = ""
        if frame.get("src") and not str(frame["src"]).startswith("serial:"):
            src = " &lt;%s&gt;" % html_escape(str(frame["src"]))
        prefix = ('<span style="color:#a8a8a8;font-family:Consolas,monospace;'
                  'font-size:11px;">[%s] %s%s</span>&nbsp;' % (seq, ts, src))

        v = _THEME_VARS[self.theme]
        body = event.get("html")
        if not body:
            body = ('<span style="font-family:Consolas,monospace;font-size:12px;'
                    'color:%s;">%s</span>' % (v['txt2'], html_escape(event.get("text", ""))))
        if frame.get("note"):
            body += ('<span style="color:%s;font-size:11px;margin-left:6px;">'
                     '[%s]</span>' % (v['red'], html_escape(frame["note"])))

        fields = frame.get("fields") or {}
        modbus = fields.get("_modbus") if isinstance(fields, dict) else None
        if modbus:
            cells = []
            for row in modbus.get("registers", [])[:16]:
                name = row.get("name") or "?"
                addr = row.get("addr", 0) + 40001
                cells.append("%s %s=%s" % (addr, name, row.get("value")))
            body += ('<br><span style="color:%s;font-size:11px;">寄存器：%s</span>'
                     % (v['txt3'], " · ".join(cells)))

        keyword = self.ed_filter.text().strip()
        if keyword and self.chk_highlight.isChecked():
            body = '<span style="background:%s;">%s</span>' % (v['pill'], body)
        return prefix + body

    def _append_rx(self, event: dict) -> None:
        html = self._render_event(event)
        if not html:
            return
        cursor = self.txt_rx.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not self.txt_rx.document().isEmpty():
            cursor.insertBlock()
        cursor.insertHtml(html)
        self.txt_rx.setTextCursor(cursor)
        self.txt_rx.ensureCursorVisible()
        self._update_detail(event)

    def _update_detail(self, event: dict) -> None:
        """把最新帧填入帧详情面板（hexdump + 字段）。"""
        if not hasattr(self, "lb_hexdump"):
            return
        frame = event["frame"]
        raw_hex = frame.get("hex", "")
        parts = raw_hex.split()
        lines = []
        for off in range(0, len(parts), 16):
            chunk = parts[off:off + 16]
            asc = "".join(chr(int(b, 16)) if 32 <= int(b, 16) < 127 else "."
                          for b in chunk if len(b) == 2)
            lines.append("%04d: %-47s  %s" % (off, " ".join(chunk), asc))
        self.lb_hexdump.setText("\n".join(lines[:6]) or "0000: —")
        fields = frame.get("fields") or {}
        if isinstance(fields, dict):
            fields = {k: val for k, val in fields.items()
                      if not k.startswith("_") and k != "slot"}
        desc = "  ·  ".join("%s=%s" % (k, v) for k, v in list(fields.items())[:8])
        info = "字段解析：%s" % (desc or event.get("text", "")[:80] or "—")
        self.lb_field_info.setText(info)

    def _rerender_rx(self) -> None:
        self.txt_rx.clear()
        shown = 0
        for event in list(self.rx_cache):
            if self._pass_filter(event):
                self._append_rx(event)
                shown += 1
        total = len(self.rx_cache)
        self.lb_filter_stat.setText(f"显示 {shown} / {total} 帧" if shown != total else "")

    # ---------------- 搜索 ----------------
    def _show_find(self) -> None:
        self.find_bar.setVisible(True)
        self.ed_find.setFocus()
        self.ed_find.selectAll()
        self._highlight_matches()

    def _hide_find(self) -> None:
        self.find_bar.setVisible(False)
        self.ed_find.clear()
        self.txt_rx.setExtraSelections([])
        self.lb_find.setText("")
        self.txt_rx.setFocus()

    def _highlight_matches(self) -> None:
        """把所有命中标黄，并显示命中总数。"""
        text = self.ed_find.text()
        spans = []
        if text:
            doc = self.txt_rx.document()
            fmt = QTextCharFormat()
            fmt.setBackground(QColor("#fff3a3"))
            cursor = QTextCursor(doc)
            while len(spans) < 2000:
                cursor = doc.find(text, cursor)
                if cursor.isNull():
                    break
                sel = QTextEdit.ExtraSelection()
                sel.cursor = cursor
                sel.format = fmt
                spans.append(sel)
        self.txt_rx.setExtraSelections(spans)
        self.lb_find.setText(("%d 处" % len(spans)) if text else "")

    def _find_next(self) -> None:
        self._find_step(forward=True)

    def _find_prev(self) -> None:
        self._find_step(forward=False)

    def _find_step(self, forward: bool) -> None:
        text = self.ed_find.text()
        if not text:
            return
        flags = QTextDocument.FindFlag(0) if forward else QTextDocument.FindFlag.FindBackward
        if not self.txt_rx.find(text, flags):
            cur = self.txt_rx.textCursor()
            cur.movePosition(QTextCursor.MoveOperation.Start if forward
                             else QTextCursor.MoveOperation.End)
            self.txt_rx.setTextCursor(cur)
            self.txt_rx.find(text, flags)          # 回绕到头/尾再找一次
        self._highlight_matches()

    def _clear_rx(self) -> None:
        self.rx_cache.clear()
        self.txt_rx.clear()
        self.lb_filter_stat.setText("")

    def _sync_buffer_combo(self) -> None:
        cap = self.app.buffer.capacity
        idx = self.cb_buffer.findData(cap)
        self.cb_buffer.blockSignals(True)
        if idx < 0:
            self.cb_buffer.addItem(str(cap), cap)
            idx = self.cb_buffer.count() - 1
        self.cb_buffer.setCurrentIndex(idx)
        self.cb_buffer.blockSignals(False)

    def _on_buffer_capacity(self, _index: int) -> None:
        cap = self.cb_buffer.currentData()
        if not cap:
            return
        out = self.app.bus.call("frames.set_capacity", {"capacity": int(cap)}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        result = out["result"]
        self._status(f"缓冲上限改为 {result['capacity']} 帧（约 {result['est_mb']} MB）")
        self._update_stats()

    def _clear_buffer(self) -> None:
        stats = self.app.bus.call("frames.stats", {}, source="ui")["result"]
        used = stats.get("buffered", 0)
        if used == 0:
            self._status("缓冲已经是空的")
            return
        answer = QMessageBox.question(
            self, "清空帧缓冲",
            f"将清掉缓冲里的 {used} 帧（上限 {self.app.buffer.capacity}）。\n"
            "清掉后导出和 AI 都读不到这些数据，界面也会一起清空。继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        out = self.app.bus.call("frames.clear", {}, source="ui", allow_dangerous=True)
        if not out["ok"]:
            self._status(out["error"])
            return
        self._clear_rx()
        self._status(f"已清空帧缓冲（{out['result']['cleared']} 帧）")

    def _append_ai(self, text: str, color: str = "") -> None:
        cursor = self.txt_ai.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if color:
            self.txt_ai.append(f'<span style="color:{color}">{text}</span>')
        else:
            self.txt_ai.append(text)
        self.txt_ai.setTextCursor(cursor)
        self.txt_ai.ensureCursorVisible()

    def _status(self, text: str) -> None:
        self.statusBar().showMessage(text, 6000)

    def _update_stats(self) -> None:
        stats = self.app.bus.call("frames.stats", {}, source="ui")["result"]
        link = "TCP/UDP" if self.app.net.is_open else ("串口" if self.app.serial.is_open else "未连接")
        cap = self.app.buffer.capacity
        used = stats.get("buffered", 0)
        self.lb_stats.setText(
            f"[{self.app.session.name}] {link}  {self.app.session.codec}  帧 {stats['total_frames']}\n"
            f"RX {stats['rx_bytes']}  TX {stats['tx_bytes']}  缓冲 {used}/{cap}"
        )
        self.lb_buffer.setText(f"缓冲 {used}/{cap}")
        st = self.app.bus.call("script.state", {}, source="ui")["result"]
        active = st["active"] or "未激活"
        extra = f"  错误 {st['errors']}" if st["errors"] else ""
        self.lb_script.setText(f"当前：{active}  已解析 {st['frames_parsed']} 帧{extra}")
        # 顶栏连接徽章 + 左侧设备卡片
        if hasattr(self, "lb_target"):
            badge = f"● {link}" if link != "未连接" else "○ 未连接"
            self.lb_target.setText(badge)
        if hasattr(self, "lb_dev_state"):
            self.lb_dev_state.setText(f"设备状态 · {link}")
            self.lb_dev_ver.setText(f"协议 · {self.app.session.codec} / "
                                    f"{'规则断帧' if self.app.bus.call('framing.get', {}, source='ui')['result'].get('mode') == 'rules' else '空闲断帧'}")
            self.lb_dev_up.setText(f"帧数 · {stats['total_frames']}   缓冲 {used}/{cap}")

    # ---------------- 刷新 ----------------
    def _refresh_all(self) -> None:
        self._apply_kind()
        self._sync_buffer_combo()
        self._refresh_targets()
        self._refresh_scripts()
        self._refresh_macro_sets()
        self._refresh_sessions()
        self._refresh_profiles()
        self._refresh_codecs()
        self._refresh_history()
        self._refresh_framing()

    def _refresh_framing(self) -> None:
        out = self.app.bus.call("framing.get", {}, source="ui")
        if not out["ok"]:
            return
        r = out["result"]
        if r.get("mode") == "rules":
            n = len(r.get("rules", []))
            names = [x.get("name", "?") for x in r.get("rules", [])]
            self.lb_framing.setText(f"规则×{n}")
            self.lb_framing.setToolTip("当前：规则模式（按协议结构切帧）\n" + "\n".join(names))
            self.lb_framing.setStyleSheet("color:%s;font-weight:600;" % _THEME_VARS[self.theme]['green'])
        else:
            self.lb_framing.setText("空闲")
            self.lb_framing.setToolTip("当前：空闲断帧（按间隔切帧）")
            self.lb_framing.setStyleSheet("")

    def _refresh_targets(self) -> None:
        self._refresh_ports()
        self._refresh_hosts()

    def _refresh_ports(self) -> None:
        result = self.app.bus.call("port.list", {}, source="ui")
        current = self.cb_port.currentText()
        self.cb_port.clear()
        for item in result["result"]:
            self.cb_port.addItem(item["port"], item)
            self.cb_port.setItemData(self.cb_port.count() - 1,
                                     f"{item['port']} · {item['description']}",
                                     Qt.ItemDataRole.ToolTipRole)
        self.cb_port.addItem("loop://")
        if current:
            self.cb_port.setCurrentText(current)
        self._status(f"发现 {len(result['result'])} 个串口")

    def _refresh_hosts(self) -> None:
        out = self.app.bus.call("net.hosts", {}, source="ui")
        suggestions = (out.get("result") or {}).get("suggestions") or []
        current = self.cb_remote_ip.currentText()
        self.cb_remote_ip.blockSignals(True)
        self.cb_remote_ip.clear()
        for item in suggestions:
            self.cb_remote_ip.addItem(item["ip"])
            self.cb_remote_ip.setItemData(self.cb_remote_ip.count() - 1,
                                          "%s · %s" % (item["ip"], item["desc"]),
                                          Qt.ItemDataRole.ToolTipRole)
        if current:
            self.cb_remote_ip.setCurrentText(current)
        elif suggestions:
            self.cb_remote_ip.setCurrentText(suggestions[0]["ip"])
        self.cb_remote_ip.blockSignals(False)

    def _refresh_codecs(self) -> None:
        out = self.app.bus.call("codec.list", {}, source="ui")
        current = self.app.session.codec
        self.cb_codec.blockSignals(True)
        self.cb_codec.clear()
        self.cb_codec.addItems(out["result"])
        self.cb_codec.setCurrentText(current)
        self.cb_codec.blockSignals(False)

    def _refresh_history(self) -> None:
        out = self.app.bus.call("send.history", {"n": 50}, source="ui")
        self.ed_send.set_history(out["result"])

    def _refresh_scripts(self) -> None:
        out = self.app.bus.call("script.list", {}, source="ui")
        self.cb_script.clear()
        self.cb_script.addItem("（停用）", "")
        for item in out["result"]:
            self.cb_script.addItem(("★ " if item["active"] else "") + item["name"], item["name"])

    def _refresh_sessions(self) -> None:
        out = self.app.bus.call("session.list", {}, source="ui")
        active = self.app.session.name
        self.cb_session.blockSignals(True)
        self.cb_session.clear()
        for item in out["result"]:
            self.cb_session.addItem(item["name"] + ("  ●" if item["open"] else ""), item["name"])
            self.cb_session.setItemData(self.cb_session.count() - 1,
                                        "%s | %s | %s 帧" % (item["name"], item.get("kind") or "未连接",
                                                             item["frames"]),
                                        Qt.ItemDataRole.ToolTipRole)
        idx = self.cb_session.findData(active)
        if idx >= 0:
            self.cb_session.setCurrentIndex(idx)
        self.cb_session.blockSignals(False)

    def _refresh_profiles(self) -> None:
        out = self.app.bus.call("profile.list", {}, source="ui")
        self.cb_profile.clear()
        for item in out["result"]:
            self.cb_profile.addItem(item["name"], item["name"])
            self.cb_profile.setItemData(self.cb_profile.count() - 1,
                                        "%s · %s" % (item.get("kind") or "", item.get("target") or ""),
                                        Qt.ItemDataRole.ToolTipRole)

    # ---------------- 会话 ----------------
    def _on_session_changed(self, label: str) -> None:
        name = self.cb_session.currentData()
        if not name:
            return
        out = self.app.bus.call("session.use", {"name": name}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_codecs()
        self._refresh_scripts()
        self._sync_link_ui()
        self._status(f"已切换到会话 {name}")

    def _new_session(self) -> None:
        name, ok = QInputDialog.getText(self, "新建会话", "会话名（如 s2）：")
        if not ok or not name.strip():
            return
        out = self.app.bus.call("session.create", {"name": name.strip()}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_sessions()
        idx = self.cb_session.findData(name.strip())
        if idx >= 0:
            self.cb_session.setCurrentIndex(idx)
        self._status(f"已新建会话 {name.strip()}，可给它开另一路连接")

    # ---------------- 连接 ----------------
    def _kind(self) -> str:
        return self.cb_kind.currentText()

    def _apply_kind(self) -> None:
        kind = self._kind()
        serial_on = kind == "串口"
        for w in self._serial_widgets:
            self._row_visible(w, serial_on)
        self._row_visible(self.cb_remote_ip, kind in ("TCP 客户端", "UDP"))
        self._row_visible(self.sp_remote_port, kind in ("TCP 客户端", "UDP"))
        self._row_visible(self.ed_local_ip, kind in ("TCP 客户端", "TCP 服务端", "UDP"))
        self._row_visible(self.sp_local_port, kind in ("TCP 服务端", "UDP"))
        self.sp_gap.setValue(15 if serial_on else 30)

    def _row_visible(self, widget: QWidget, visible: bool) -> None:
        widget.setEnabled(visible)
        try:
            self.form_link.setRowVisible(widget, visible)
        except (AttributeError, TypeError):
            widget.setVisible(visible)

    def _sync_link_ui(self) -> None:
        sess = self.app.session
        self.btn_open.setText("断开" if sess.is_open else "连接")
        mapping = {"serial": "串口", "tcp-c": "TCP 客户端", "tcp-s": "TCP 服务端", "udp": "UDP"}
        if sess.kind in mapping:
            self.cb_kind.setCurrentText(mapping[sess.kind])

    def _toggle_link(self) -> None:
        sess = self.app.session
        if sess.is_open:
            out = (self.app.bus.call("port.close", {}, source="ui", allow_dangerous=True)
                   if sess.serial.is_open else
                   self.app.bus.call("link.disconnect", {}, source="ui", allow_dangerous=True))
            if not out["ok"]:
                self._status(out["error"])
            return

        kind = self._kind()
        if kind == "串口":
            args = {
                "port": self.cb_port.currentText().strip(),
                "baud": int(self.cb_baud.currentText() or 115200),
                "bytesize": int(self.cb_bytesize.currentText()),
                "parity": self.cb_parity.currentText(),
                "stopbits": float(self.cb_stop.currentText()),
                "flow": self.cb_flow.currentText(),
                "gap_ms": self.sp_gap.value(),
            }
            out = self.app.bus.call("port.open", args, source="ui")
        else:
            mapping = {"TCP 客户端": "tcp-c", "TCP 服务端": "tcp-s", "UDP": "udp"}
            local_ip = (self.ed_local_ip.text().strip()
                        if self.ed_local_ip.isVisibleTo(self) else "")
            local_port = (self.sp_local_port.value()
                          if self.sp_local_port.isVisibleTo(self) else 0)
            args = {
                "kind": mapping[kind],
                "remote_ip": self.cb_remote_ip.currentText().strip() if self.cb_remote_ip.isVisibleTo(self) else "",
                "remote_port": self.sp_remote_port.value() if self.sp_remote_port.isVisibleTo(self) else 0,
                "local_ip": local_ip,
                "local_port": local_port,
                "gap_ms": self.sp_gap.value(),
            }
            out = self.app.bus.call("link.connect", args, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_hosts()
        self._refresh_sessions()

    def _on_link(self, event: dict) -> None:
        opened = event.get("state") == "open"
        self.btn_open.setText("断开" if opened else "连接")
        if opened:
            target = event.get("port") or f"{event.get('kind')} {event.get('remote_ip', '')}:{event.get('remote_port', '')}"
            self._status("已连接 " + str(target))
        else:
            self._status("已断开")
        self._refresh_sessions()

    def _on_codec_changed(self, codec: str) -> None:
        if not codec:
            return
        out = self.app.bus.call("codec.set", {"codec": codec}, source="ui")
        if out["ok"]:
            self._status(f"编码已切换为 {codec}")

    # ---------------- 发送 ----------------
    def _send(self) -> None:
        data = self.ed_send.text().strip()
        if not data:
            return
        out = self.app.bus.call("send", {
            "data": data,
            "encoding": "hex" if self.chk_hex.isChecked() else "text",
        }, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_history()

    def _toggle_timer(self, enabled: bool) -> None:
        if enabled:
            out = self.app.bus.call("timer.start", {
                "data": self.ed_send.text().strip(),
                "interval_ms": self.sp_interval.value(),
                "encoding": "hex" if self.chk_hex.isChecked() else "text",
            }, source="ui")
            if not out["ok"]:
                self._status(out["error"])
                self.btn_timer.setChecked(False)
        else:
            self.app.bus.call("timer.stop", {}, source="ui")

    def _open_checksum(self) -> None:
        def insert(text: str) -> None:
            current = self.ed_send.text().strip()
            self.ed_send.setText((current + " " + text).strip() if current else text)
            self.chk_hex.setChecked(True)

        data = self.ed_send.text().strip()           # 直接带单帧发送框里的内容
        dlg = getattr(self, "_checksum_dlg", None)
        if dlg is None:
            dlg = ChecksumDialog(self.app, self, insert_cb=insert, initial_data=data)
            dlg.setModal(False)                      # 非阻塞：不锁主窗口
            self._checksum_dlg = dlg
        else:
            dlg.set_data(data)                       # 复用窗口，重新带入当前数据
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _open_framing(self) -> None:
        dlg = getattr(self, "_framing_dlg", None)
        if dlg is None:
            dlg = FramingDialog(self.app, self, refresh_cb=self._refresh_framing)
            dlg.setModal(False)
            self._framing_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    # ---------------- 导出 / 回放 ----------------
    def _export_frames(self) -> None:
        out = self.app.bus.call("frames.export", {"fmt": "csv"}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        result = out["result"]
        self._status(f"已导出 {result['count']} 帧 → {result['path']}")

    def _replay_frames(self) -> None:
        start_dir = str(Path.cwd() / "exports")
        path, _ = QFileDialog.getOpenFileName(self, "选择导出的 CSV/TXT", start_dir,
                                              "数据文件 (*.csv *.txt);;所有文件 (*.*)")
        if not path:
            return
        out = self.app.bus.call("frames.replay", {"path": path, "limit": 500}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        result = out["result"]
        self._status(f"回放 {result['replayed']} 帧，解析成功 {result['parsed']}，失败 {result['failed']}")
        self.tabs.setCurrentIndex(0)

    # ---------------- 配置 ----------------
    def _save_profile(self) -> None:
        name, ok = QInputDialog.getText(self, "保存配置", "配置名（如 现场柜A）：")
        if not ok or not name.strip():
            return
        out = self.app.bus.call("profile.save", {"name": name.strip()}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_profiles()
        idx = self.cb_profile.findData(name.strip())
        if idx >= 0:
            self.cb_profile.setCurrentIndex(idx)
        self._status(f"已保存配置 {name.strip()}")

    def _apply_profile(self) -> None:
        name = self.cb_profile.currentData()
        if not name:
            self._status("还没有配置，先点「保存」")
            return
        out = self.app.bus.call("profile.apply", {"name": name}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_codecs()
        self._refresh_scripts()
        self._refresh_sessions()
        self._sync_link_ui()
        self._status(f"已套用配置 {name}")

    def _delete_profile(self) -> None:
        """删除选中配置：先确认，再走 dangerous 命令。"""
        name = self.cb_profile.currentData()
        if not name:
            self._status("还没有配置，先点「保存」")
            return
        reply = QMessageBox.question(
            self, "删除配置",
            f"确定删除配置「{name}」吗？\n此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._status("已取消删除")
            return
        out = self.app.bus.call("profile.delete", {"name": name},
                                source="ui", allow_dangerous=True)
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_profiles()
        self._status(f"已删除配置 {name}")

    # ---------------- 扩展命令 ----------------
    def _refresh_macro_sets(self) -> None:
        sets = self.app.bus.call("macro.sets", {}, source="ui")["result"]
        current = self.cb_macro_set.currentText()
        self.cb_macro_set.blockSignals(True)
        self.cb_macro_set.clear()
        self.cb_macro_set.addItems(sets)
        if current in sets:
            self.cb_macro_set.setCurrentText(current)
        self.cb_macro_set.blockSignals(False)
        self._load_macro_set(self.cb_macro_set.currentText())

    def _load_macro_set(self, name: str) -> None:
        items = self.app.bus.call("macro.get", {"set": name}, source="ui")["result"]
        self.tb_macro.setRowCount(0)
        for item in items:
            self._macro_append_row(item)

    def _macro_append_row(self, item: dict | None = None) -> None:
        item = item or {"enabled": True, "encoding": "hex", "data": "", "eol": "none"}
        row = self.tb_macro.rowCount()
        self.tb_macro.insertRow(row)

        chk_enable = QTableWidgetItem()
        chk_enable.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk_enable.setCheckState(Qt.CheckState.Checked if item.get("enabled", True) else Qt.CheckState.Unchecked)
        self.tb_macro.setItem(row, 0, chk_enable)

        chk_hex = QTableWidgetItem()
        chk_hex.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk_hex.setCheckState(Qt.CheckState.Checked if item.get("encoding", "hex") == "hex" else Qt.CheckState.Unchecked)
        self.tb_macro.setItem(row, 1, chk_hex)

        data_item = QTableWidgetItem(item.get("data", ""))
        data_item.setFont(QFont("Consolas", 9))
        if item.get("label"):
            data_item.setToolTip(item["label"])
        self.tb_macro.setItem(row, 2, data_item)

        chk_nl = QTableWidgetItem()
        chk_nl.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk_nl.setCheckState(Qt.CheckState.Checked if item.get("eol", "none") != "none" else Qt.CheckState.Unchecked)
        self.tb_macro.setItem(row, 3, chk_nl)

        btn = QPushButton(str(row + 1))
        btn.setToolTip("发送这一条")
        btn.clicked.connect(lambda _=False, r=row: self._macro_send_index(r))
        self.tb_macro.setCellWidget(row, 4, btn)

    def _macro_add_row(self) -> None:
        self._macro_append_row()

    def _macro_del_row(self) -> None:
        row = self.tb_macro.currentRow()
        if row < 0:
            self._status("先选中一行")
            return
        self.tb_macro.removeRow(row)
        for r in range(self.tb_macro.rowCount()):
            btn = self.tb_macro.cellWidget(r, 4)
            if isinstance(btn, QPushButton):
                btn.setText(str(r + 1))
                btn.clicked.connect(lambda _=False, idx=r: self._macro_send_index(idx))

    def _collect_macros(self) -> list[dict]:
        items = []
        for row in range(self.tb_macro.rowCount()):
            enable_item = self.tb_macro.item(row, 0)
            hex_item = self.tb_macro.item(row, 1)
            data_item = self.tb_macro.item(row, 2)
            nl_item = self.tb_macro.item(row, 3)
            items.append({
                "label": (data_item.toolTip() if data_item else ""),
                "data": (data_item.text() if data_item else ""),
                "encoding": "hex" if (hex_item and hex_item.checkState() == Qt.CheckState.Checked) else "text",
                "eol": "crlf" if (nl_item and nl_item.checkState() == Qt.CheckState.Checked) else "none",
                "enabled": bool(enable_item and enable_item.checkState() == Qt.CheckState.Checked),
            })
        return items

    def _save_macro_set(self) -> None:
        name = self.cb_macro_set.currentText().strip()
        out = self.app.bus.call("macro.put", {"set": name, "items": self._collect_macros()}, source="ui")
        if out["ok"]:
            self._status(f"已保存命令集 {name}（{out['result']['count']} 条）")
        else:
            self._status(out["error"])

    def _macro_send_index(self, index: int) -> None:
        name = self.cb_macro_set.currentText().strip()
        self.app.bus.call("macro.put", {"set": name, "items": self._collect_macros()}, source="ui")
        out = self.app.bus.call("macro.send_item", {"set": name, "index": index}, source="ui")
        if out["ok"]:
            self._status(f"已发送第 {index + 1} 条：{out['result']['hex']}")
            self._refresh_history()
        else:
            self._status(out["error"])

    def _macro_run_all(self) -> None:
        name = self.cb_macro_set.currentText().strip()
        self.app.bus.call("macro.put", {"set": name, "items": self._collect_macros()}, source="ui")
        self.btn_macro_run.setEnabled(False)
        self._status("正在按顺序发送…")
        out = self.app.bus.call("macro.run", {
            "set": name,
            "interval_ms": self.sp_macro_gap.value(),
            "reply_ms": self.sp_macro_reply.value(),
        }, source="ui")
        self.btn_macro_run.setEnabled(True)
        if not out["ok"]:
            self._status(out["error"])
            return
        result = out["result"]
        self._status(f"批量完成：发出 {result['sent']} 条，跳过 {result['skipped']} 条")
        self.tabs.setCurrentIndex(0)

    def _macro_toggle_loop(self, enabled: bool) -> None:
        name = self.cb_macro_set.currentText().strip()
        if not enabled:
            out = self.app.bus.call("macro.loop_stop", {}, source="ui")
            self.btn_macro_loop.setText("循环发送")
            self.btn_macro_run.setEnabled(True)
            if out["ok"]:
                self._status(f"循环已停止（共跑 {out['result']['round']} 轮）")
            return

        self.app.bus.call("macro.put", {"set": name, "items": self._collect_macros()}, source="ui")
        out = self.app.bus.call("macro.loop_start", {
            "set": name,
            "interval_ms": self.sp_macro_gap.value(),
            "reply_ms": self.sp_macro_reply.value(),
            "rounds": 0,
        }, source="ui")
        if not out["ok"]:
            self.btn_macro_loop.setChecked(False)
            self._status(out["error"])
            return
        cfg = out["result"]["config"]
        self.btn_macro_loop.setText("停止循环")
        self.btn_macro_run.setEnabled(False)
        self._status(f"循环发送中：{cfg['count']} 条 / 每 {cfg['interval_ms']} ms，第 1 轮")

    def _on_macro_loop(self, event: dict) -> None:
        state = event.get("state")
        if state == "round":
            total = event.get("total")
            suffix = f" / 共 {total} 轮" if total else ""
            self._status(f"循环第 {event['round']} 轮{suffix}")
        elif state == "error":
            self.btn_macro_loop.setChecked(False)
            self.btn_macro_loop.setText("循环发送")
            self.btn_macro_run.setEnabled(True)
            self._status("循环已中止：" + event.get("error", ""))
        elif state == "stopped" and self.btn_macro_loop.isChecked():
            self.btn_macro_loop.setChecked(False)

    # ---------------- 脚本 ----------------
    def _activate_script(self) -> None:
        name = self.cb_script.currentData() or ""
        if not name:
            self._deactivate_script()
            return
        out = self.app.bus.call("script.activate", {"name": name}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_scripts()
        self._status(f"已激活 {name}")

    def _deactivate_script(self) -> None:
        out = self.app.bus.call("script.activate", {"name": ""}, source="ui")
        if not out["ok"]:
            self._status(out["error"])
            return
        self._refresh_scripts()
        self.cb_script.setCurrentIndex(0)
        self._status("已停用解析脚本：数据照常接收，接收区显示原始 HEX")

    def _open_script_dir(self) -> None:
        import subprocess
        subprocess.Popen(["explorer", str(Path(self.app.scripts.dir))])

    # ---------------- AI ----------------
    def _model_label(self) -> str:
        return self.agent.config.model or "未配置模型"

    def _open_settings(self) -> None:
        dialog = SettingsDialog(self.agent.config, self)
        if dialog.exec():
            cfg = self.agent.config
            cfg.base_url = dialog.base_url.text().strip()
            cfg.model = dialog.model.text().strip()
            cfg.api_key = dialog.api_key.text().strip()
            cfg.allow_dangerous = dialog.allow_dangerous.isChecked()
            self.lb_model.setText(self._model_label())
            self._status("模型设置已更新（仅本次运行有效）")

    def _reset_chat(self) -> None:
        self.agent.reset()
        self.txt_ai.clear()
        self._status("已清空对话上下文")

    def _ask_ai(self) -> None:
        text = self.ed_ai.text().strip()
        if not text or self.ai_busy:
            return
        if not self.agent.config.ready():
            self._append_ai("先点「设置」填入 base_url / model / api_key，或用环境变量 "
                            "OPENAI_API_KEY、OPENAI_MODEL 启动。", color="#a33")
            return
        self.ed_ai.clear()
        self._append_ai("> " + text, color="#0a5")
        self.ai_busy = True
        self.btn_ai.setEnabled(False)
        threading.Thread(target=self._ai_worker, args=(text,), daemon=True).start()

    def _ai_worker(self, text: str) -> None:
        try:
            result = self.agent.ask(text)
        except Exception as exc:  # noqa: BLE001
            from agent.llm import AgentResult
            result = AgentResult(error=f"{type(exc).__name__}: {exc}")
        self.ai_result_q.put(result)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self.app.events.unsubscribe(self.queue)
        self.app.bus.call("timer.stop", {}, source="ui")
        self.app.bus.call("macro.loop_stop", {}, source="ui")
        for sess in list(self.app.sessions.values()):
            sess.close()
        super().closeEvent(event)
