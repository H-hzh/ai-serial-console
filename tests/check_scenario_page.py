"""Offscreen smoke tests for the Scenario Runner editor (no device I/O)."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.app import App  # noqa: E402
from core.scenarios import ScenarioStore  # noqa: E402
from ui.scenario_page import ScenarioPage  # noqa: E402


def main() -> int:
    qt = QApplication.instance() or QApplication([])
    app = App()
    with tempfile.TemporaryDirectory() as temp_dir:
        # Keep this test isolated from the user's real scenario directory.
        app.scenarios = ScenarioStore(Path(temp_dir))
        page = ScenarioPage(app)
        try:
            assert page.scenarios.count() == 0

            spec = {
                "name": "UI 冒烟场景",
                "steps": [
                    {"type": "command", "command": "app.status", "args": {}},
                    {"type": "delay", "ms": 10},
                ],
            }
            saved = page._call("scenario.save", {"scenario": spec})
            assert saved["ok"], saved
            page._refresh()
            assert page.scenarios.count() == 1
            assert page.scenarios.item(0).text() == "UI 冒烟场景"

            loaded = page._call("scenario.get", {"name": "UI 冒烟场景"})
            assert loaded["ok"], loaded\n            normalized = loaded["result"]\n            assert normalized["version"] == 1\n            assert normalized["steps"][0] == {\n                "type": "command", "command": "app.status", "args": {}, "label": ""\n            }\n            assert normalized["steps"][1] == {\n                "type": "delay", "ms": 10, "label": ""\n            }
            page.scenarios.setCurrentRow(0)
            qt.processEvents()
            assert page.name.toPlainText() == "UI 冒烟场景"
            assert page.steps.rowCount() == 2

            # Dangerous operations and recursive scenario commands must not
            # be offered as ordinary command steps.
            names = [
                n for n in app.bus.names()
                if not n.startswith("scenario.") and app.bus.get(n).risk != "dangerous"
            ]
            assert "scenario.run" not in names
            assert "scenario.delete" not in names
            assert "app.status" in names

            deleted = page._call(
                "scenario.delete", {"name": "UI 冒烟场景"}, allow_dangerous=True
            )
            assert deleted["ok"], deleted
            page._refresh()
            assert page.scenarios.count() == 0
        finally:
            page.close()
            page.deleteLater()
            qt.processEvents()
            app.close()

    print("check_scenario_page: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
