"""Scenario Runner visual editor.

All scenario operations go through CommandBus. The dangerous run command is only
called after an explicit confirmation dialog; execution happens off the UI thread.
"""
from __future__ import annotations

import json
import threading

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QInputDialog, QLabel,
    QListWidget, QMessageBox, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)


class _Signals(QObject):
    finished = Signal(dict)


class ScenarioPage(QWidget):
    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self._signals = _Signals(self)
        self._signals.finished.connect(self._on_run_finished)
        self._running = False
        self._selected_row = -1       # 当前正在编辑的步骤行
        self._suppress_select = False  # 防止切行回拉时递归
        self._build()
        self._refresh()
        self._poll = QTimer(self)
        self._poll.timeout.connect(self._refresh_status)
        self._poll.start(500)

    def _build(self):
        root = QVBoxLayout(self)
        split = QSplitter()
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.addWidget(QLabel("场景列表"))
        self.scenarios = QListWidget()
        self.scenarios.currentTextChanged.connect(self._load)
        ll.addWidget(self.scenarios, 1)
        row = QHBoxLayout()
        for label, slot in (("新建", self._new), ("删除", self._delete), ("刷新", self._refresh)):
            b = QPushButton(label)
            b.clicked.connect(slot)
            row.addWidget(b)
        ll.addLayout(row)
        split.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        top = QHBoxLayout()
        top.addWidget(QLabel("场景名称"))
        self.name = QTextEdit()
        self.name.setMaximumHeight(38)
        self.name.setPlaceholderText("输入场景名称")
        top.addWidget(self.name, 1)
        rl.addLayout(top)

        rl.addWidget(QLabel("步骤（选择一行后可编辑下方 JSON；支持 command / delay / assert）"))
        self.steps = QTableWidget(0, 4)
        self.steps.setHorizontalHeaderLabels(["#", "类型", "内容", "状态"])
        self.steps.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.steps.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.steps.currentCellChanged.connect(self._select_step)
        self.steps.horizontalHeader().setStretchLastSection(True)
        rl.addWidget(self.steps, 2)

        actions = QHBoxLayout()
        for label, slot in (("添加命令", self._add_command), ("添加延时", self._add_delay),
                            ("添加断言", self._add_assert), ("删除步骤", self._remove_step),
                            ("上移", lambda: self._move_step(-1)), ("下移", lambda: self._move_step(1))):
            b = QPushButton(label)
            b.clicked.connect(slot)
            actions.addWidget(b)
        rl.addLayout(actions)

        rl.addWidget(QLabel("当前步骤 JSON"))
        self.step_json = QTextEdit()
        self.step_json.setPlaceholderText('{"type":"command","command":"...","args":{}}')
        rl.addWidget(self.step_json, 1)

        bottom = QHBoxLayout()
        save = QPushButton("保存场景")
        save.clicked.connect(self._save)
        self.run_button = QPushButton("执行场景")
        self.run_button.clicked.connect(self._run)
        self.stop_button = QPushButton("请求停止")
        self.stop_button.clicked.connect(self._stop)
        self.stop_button.setEnabled(False)
        bottom.addWidget(save)
        bottom.addWidget(self.run_button)
        bottom.addWidget(self.stop_button)
        bottom.addStretch(1)
        self.status = QLabel("就绪")
        bottom.addWidget(self.status)
        rl.addLayout(bottom)
        rl.addWidget(QLabel("执行结果 / 日志"))
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(150)
        rl.addWidget(self.log)
        split.addWidget(right)
        split.setSizes([230, 900])
        root.addWidget(split)

    def _call(self, command, args=None, allow_dangerous=False):
        return self.app.bus.call(command, args or {}, source="gui",
                                 allow_dangerous=allow_dangerous)

    def _refresh(self):
        current = self.name.toPlainText().strip() if hasattr(self, "name") else ""
        out = self._call("scenario.list")
        if not out.get("ok"):
            self.status.setText(out.get("error", "读取场景失败"))
            return
        selected = self.scenarios.currentItem().text() if self.scenarios.currentItem() else current
        self.scenarios.blockSignals(True)
        self.scenarios.clear()
        for item in out["result"]:
            self.scenarios.addItem(item["name"])
        matches = self.scenarios.findItems(selected, Qt.MatchFlag.MatchExactly) if selected else []
        if matches:
            self.scenarios.setCurrentItem(matches[0])
        self.scenarios.blockSignals(False)

    def _load(self, name):
        if not name:
            return
        out = self._call("scenario.get", {"name": name})
        if not out.get("ok"):
            self.status.setText(out.get("error", "读取失败"))
            return
        data = out["result"]
        self.name.setPlainText(data["name"])
        self._render_steps(data["steps"])

    def _render_steps(self, steps):
        # 整表重建：先清空编辑状态，避免把旧行内容提交到新表的同名行
        self._selected_row = -1
        self._suppress_select = True
        self.steps.setRowCount(0)
        for i, step in enumerate(steps):
            row = self.steps.rowCount()
            self.steps.insertRow(row)
            kind = step.get("type", "command")
            detail = step.get("command", "") if kind == "command" else (
                f'{step.get("ms", 0)} ms' if kind == "delay" else
                f'{step.get("check", "")}: {step.get("path", "")}')
            for col, value in enumerate((str(i + 1), kind, str(detail), "待执行")):
                self.steps.setItem(row, col, QTableWidgetItem(value))
            self.steps.item(row, 0).setData(32, step)
        if self.steps.rowCount():
            self.steps.selectRow(0)
        self._suppress_select = False
        self._select_step(0 if self.steps.rowCount() else -1)

    def _steps_data(self):
        result = []
        for row in range(self.steps.rowCount()):
            item = self.steps.item(row, 0)
            if item:
                result.append(item.data(32))
        return result

    def _select_step(self, row, *_):
        if self._suppress_select:
            return
        if row < 0 or row >= self.steps.rowCount():
            self._selected_row = -1
            return
        # 切到另一行前，先把编辑框里的内容提交回旧行，避免未保存的编辑丢失。
        if self._selected_row >= 0 and self._selected_row != row \
                and self._selected_row < self.steps.rowCount():
            if not self._commit_step_editor(self._selected_row):
                # 提交失败：把选中行拉回旧行，不允许带脏内容切换
                self._suppress_select = True
                self.steps.selectRow(self._selected_row)
                self._suppress_select = False
                return
        self._selected_row = row
        self._suppress_select = True
        data = self.steps.item(row, 0).data(32)
        self.step_json.setPlainText(json.dumps(data, ensure_ascii=False, indent=2))
        self._suppress_select = False

    def _commit_step_editor(self, row=None):
        if row is None:
            row = self._selected_row
        if row < 0 or row >= self.steps.rowCount():
            return True
        try:
            value = json.loads(self.step_json.toPlainText())
            if not isinstance(value, dict):
                raise ValueError("步骤必须是 JSON 对象")
            self.steps.item(row, 0).setData(32, value)
            kind = value.get("type", "command")
            detail = value.get("command", "") if kind == "command" else (
                f'{value.get("ms", 0)} ms' if kind == "delay" else
                f'{value.get("check", "")}: {value.get("path", "")}')
            self.steps.item(row, 1).setText(kind)
            self.steps.item(row, 2).setText(str(detail))
            return True
        except Exception as exc:
            QMessageBox.warning(self, "步骤 JSON 无效", str(exc))
            return False

    def _add_step(self, step):
        if not self._commit_step_editor():
            return
        steps = self._steps_data()
        steps.append(step)
        self._render_steps(steps)
        self._select_step(self.steps.rowCount() - 1)

    def _add_command(self):
        names = [n for n in self.app.bus.names()
                 if not n.startswith("scenario.") and self.app.bus.get(n).risk != "dangerous"]
        name, ok = QInputDialog.getItem(self, "添加命令步骤", "选择只读/普通写入命令", names, 0, False)
        if ok and name:
            self._add_step({"type": "command", "command": name, "args": {}})

    def _add_delay(self):
        self._add_step({"type": "delay", "ms": 500})

    def _add_assert(self):
        self._add_step({"type": "assert", "check": "truthy", "path": ""})

    def _remove_step(self):
        row = self.steps.currentRow()
        if row < 0:
            return
        # 删除当前行即放弃该行未提交的编辑；用统一重建同步选中/编辑状态
        steps = self._steps_data()
        if row < len(steps):
            del steps[row]
        self._render_steps(steps)

    def _move_step(self, delta):
        row = self.steps.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= self.steps.rowCount():
            return
        if not self._commit_step_editor():
            return
        steps = self._steps_data()
        steps[row], steps[target] = steps[target], steps[row]
        self._render_steps(steps)
        self._select_step(target)

    def _renumber(self):
        for row in range(self.steps.rowCount()):
            self.steps.item(row, 0).setText(str(row + 1))

    def _new(self):
        name, ok = QInputDialog.getText(self, "新建场景", "场景名称")
        if ok and name.strip():
            self.name.setPlainText(name.strip())
            self._render_steps([{"type": "command", "command": "app.status", "args": {}}])

    def _save(self):
        if not self._commit_step_editor():
            return
        data = {"name": self.name.toPlainText().strip(), "steps": self._steps_data()}
        out = self._call("scenario.save", {"scenario": data})
        if not out.get("ok"):
            QMessageBox.warning(self, "保存失败", out.get("error", "未知错误"))
            return False
        self.status.setText(f'已保存：{out["result"].get("saved", data["name"])}')
        self._refresh()
        return True

    def _delete(self):
        item = self.scenarios.currentItem()
        if not item:
            return
        name = item.text()
        if QMessageBox.question(self, "删除场景", f"确定删除场景「{name}」？") != QMessageBox.StandardButton.Yes:
            return
        out = self._call("scenario.delete", {"name": name}, allow_dangerous=True)
        if not out.get("ok"):
            QMessageBox.warning(self, "删除失败", out.get("error", "未知错误"))
            return
        self._refresh()

    def _run(self):
        if self._running:
            return
        if not self._commit_step_editor():
            return
        name = self.name.toPlainText().strip()
        if not name:
            QMessageBox.warning(self, "无法执行", "请先填写场景名称并保存。")
            return
        if QMessageBox.warning(
            self, "危险操作确认",
            "场景可能向真实设备发送数据或改变设备状态。\n请确认设备连接与步骤内容。\n\n仍要执行吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        if not self._save():
            return
        self._running = True
        self.run_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.status.setText("正在执行…")
        self.log.clear()
        def worker():
            result = self._call("scenario.run", {"name": name}, allow_dangerous=True)
            self._signals.finished.emit(result)
        threading.Thread(target=worker, name="scenario-ui-run", daemon=True).start()

    def _stop(self):
        out = self._call("scenario.stop")
        self.status.setText(out.get("error", "已请求停止；当前命令完成后生效"))

    def _on_run_finished(self, out):
        self._running = False
        self.run_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        if not out.get("ok"):
            self.status.setText(out.get("error", "执行失败"))
            self.log.append(json.dumps(out, ensure_ascii=False, indent=2))
            return
        result = out.get("result", {})
        self.status.setText("执行成功" if result.get("ok") else "执行失败")
        self.log.setPlainText(json.dumps(result, ensure_ascii=False, indent=2))
        for i, row in enumerate(result.get("results", [])):
            if i < self.steps.rowCount():
                self.steps.item(i, 3).setText("成功" if row.get("ok") else "失败")

    def _refresh_status(self):
        if not self._running:
            return
        out = self._call("scenario.status")
        if out.get("ok"):
            state = out["result"]
            self.status.setText("运行中" + ("（已请求停止）" if state.get("stop_requested") else ""))
