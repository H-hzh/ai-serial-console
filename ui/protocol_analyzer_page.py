"""Read-only protocol analysis view backed by protocol.analyze."""
from __future__ import annotations


from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)


class ProtocolAnalyzerPage(QWidget):
    """Displays heuristic findings only; never changes framing or device state."""

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("协议分析（只读启发式）"))
        toolbar.addStretch(1)
        self.limit = 100
        self.refresh_button = QPushButton("分析最近帧")
        self.refresh_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.refresh_button)
        root.addLayout(toolbar)

        self.status = QLabel("点击“分析最近帧”读取接收缓冲区；至少需要 2 帧。")
        root.addWidget(self.status)

        split = QSplitter()
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.addWidget(QLabel("分析结论 / 候选字段"))
        self.summary = QTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setPlaceholderText("分析结果将在这里显示")
        left_layout.addWidget(self.summary)
        left_layout.addWidget(QLabel("字节位置分布"))
        self.positions = QTableWidget(0, 5)
        self.positions.setHorizontalHeaderLabels(["偏移", "不同值数", "固定", "样本", "常见值（次数）"])
        self.positions.horizontalHeader().setStretchLastSection(True)
        left_layout.addWidget(self.positions)
        split.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(QLabel("最近样本（HEX）"))
        self.examples = QTableWidget(0, 3)
        self.examples.setHorizontalHeaderLabels(["#", "长度", "HEX"])
        self.examples.horizontalHeader().setStretchLastSection(True)
        right_layout.addWidget(self.examples)
        split.addWidget(right)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)
        root.addWidget(split, 1)

    def _call(self, command, args=None):
        return self.app.bus.call(command, args or {}, source="gui")

    def refresh(self):
        self.refresh_button.setEnabled(False)
        try:
            response = self._call("protocol.analyze", {"last_n": self.limit})
            if not response.get("ok"):
                self.status.setText(response.get("error", "分析命令失败"))
                self.summary.clear()
                self.positions.setRowCount(0)
                self.examples.setRowCount(0)
                return
            result = response.get("result") or {}
            self._render(result)
        except Exception as exc:
            self.status.setText(f"分析失败：{type(exc).__name__}: {exc}")
        finally:
            self.refresh_button.setEnabled(True)

    def _render(self, result):
        count = int(result.get("count", 0) or 0)
        if result.get("error"):
            self.status.setText(result["error"])
            self.summary.setPlainText("尚无足够样本。请先连接设备并接收至少两帧。")
            self.positions.setRowCount(0)
            self.examples.setRowCount(0)
            return

        self.status.setText(
            f"已分析 {count} 帧 | 帧长 {result.get('min_len', 0)}~"
            f"{result.get('max_len', 0)} 字节 | 变长："
            f"{'是' if result.get('variable_length') else '否'}"
        )
        fmt = result.get("format") or {}
        sections = ["帧格式推测："]
        sections.append(f"- {fmt.get('description') or '样本不足，无法给出稳定格式'}")
        if fmt.get("matched_ratio") is not None:
            sections.append(f"- 主要字段匹配率：{fmt['matched_ratio']}")
        sections.extend([
            "",
            f"公共帧头：{result.get('common_header') or '未发现'}",
            f"公共帧尾：{result.get('common_tail') or '未发现'}",
            "",
            "协议特征候选：",
        ])
        signatures = result.get("signatures") or []
        sections.extend(
            f"- {item.get('protocol')}（置信度：{item.get('confidence')}）：{item.get('reason')}"
            for item in signatures
        )
        if not signatures:
            sections.append("- 暂无明显特征")
        sections.extend(["", "长度字段候选："])
        lengths = result.get("length_fields") or []
        sections.extend(
            f"- 偏移 {item.get('offset')}，宽度 {item.get('width')}，"
            f"{item.get('byte_order')}，长度偏差 {item.get('length_bias')}，"
            f"匹配 {item.get('matches')}/{item.get('samples', item.get('matches'))} 帧"
            f"（{item.get('ratio', '—')}，置信度 {item.get('confidence', '—')}）"
            for item in lengths
        )
        if not lengths:
            sections.append("- 未发现稳定候选")
        sections.extend(["", "校验候选："])
        checksums = result.get("checksum_candidates") or []
        sections.extend(
            f"- {item.get('algorithm')}，{item.get('byte_order', 'be')}，"
            f"{item.get('width')} 字节，匹配 {item.get('matches')}/{item.get('samples')}，"
            f"匹配率 {item.get('ratio')}，负载种类 {item.get('value_kinds', '—')}，"
            f"置信度 {item.get('confidence', '—')}"
            for item in checksums
        )
        if not checksums:
            sections.append("- 未发现稳定候选")
        sections.extend(["", "注意事项："])
        sections.extend(f"- {note}" for note in result.get("notes", []))
        self.summary.setPlainText("\n".join(sections))

        positions = result.get("byte_positions") or []
        self.positions.setRowCount(len(positions))
        for row, item in enumerate(positions):
            common = ", ".join(
                f"{value.get('value')} ({value.get('count')})"
                for value in item.get("most_common", [])
            )
            values = [
                str(item.get("offset", "")), str(item.get("unique", "")),
                "是" if item.get("constant") else "否",
                str(item.get("samples", "")), common,
            ]
            for col, value in enumerate(values):
                self.positions.setItem(row, col, QTableWidgetItem(value))

        examples = result.get("examples") or []
        self.examples.setRowCount(len(examples))
        for row, item in enumerate(examples):
            values = [str(row + 1), str(item.get("length", "")), str(item.get("hex", ""))]
            for col, value in enumerate(values):
                self.examples.setItem(row, col, QTableWidgetItem(value))
