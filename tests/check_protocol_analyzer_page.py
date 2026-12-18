"""Offscreen smoke tests for the read-only protocol analyzer page."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.protocol_analyzer_page import ProtocolAnalyzerPage  # noqa: E402


class _Bus:
    def __init__(self):
        self.calls = []

    def call(self, command, args, source=""):
        self.calls.append((command, args, source))
        return {
            "ok": True,
            "result": {
                "count": 2,
                "min_len": 4,
                "max_len": 5,
                "variable_length": True,
                "common_header": "AA",
                "common_tail": "55",
                "format": {
                    "description": "AA [长度@1:1B, 帧长=值+2, 2/2] ... [sum8@尾1B, 2/2]",
                    "matched_ratio": 1.0,
                },
                "signatures": [
                    {"protocol": "demo-like", "confidence": "medium", "reason": "test"}
                ],
                "length_fields": [
                    {"offset": 1, "width": 1, "byte_order": "big",
                     "length_bias": 2, "matches": 2}
                ],
                "checksum_candidates": [
                    {"algorithm": "sum8", "width": 1, "byte_order": "be", "ratio": 1.0}
                ],
                "byte_positions": [
                    {"offset": 0, "unique": 1, "constant": True,
                     "most_common": [{"value": "AA", "count": 2}]}
                ],
                "examples": [{"length": 4, "hex": "AA 02 01 55"}],
                "notes": ["只读测试提示"],
            },
        }


class _App:
    def __init__(self):
        self.bus = _Bus()


def main() -> int:
    qt = QApplication.instance() or QApplication([])
    app = _App()
    page = ProtocolAnalyzerPage(app)
    try:
        page.refresh()
        assert app.bus.calls == [("protocol.analyze", {"last_n": 100}, "gui")]
        assert "已分析 2 帧" in page.status.text()
        assert "帧格式推测" in page.summary.toPlainText()
        assert "长度@1" in page.summary.toPlainText()
        assert "主要字段匹配率：1.0" in page.summary.toPlainText()
        assert "公共帧头：AA" in page.summary.toPlainText()
        assert "sum8" in page.summary.toPlainText()
        assert page.positions.columnCount() == 5
        assert page.positions.rowCount() == 1
        assert page.examples.rowCount() == 1
        assert page.examples.item(0, 2).text() == "AA 02 01 55"

        page._render({"count": 1, "error": "至少需要 2 帧才能进行结构推断"})
        assert "至少需要 2 帧" in page.status.text()
        assert page.positions.rowCount() == 0
        assert page.examples.rowCount() == 0
    finally:
        page.close()
        page.deleteLater()
        qt.processEvents()

    print("check_protocol_analyzer_page: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
