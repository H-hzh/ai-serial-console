"""回归：第三批 P2 加固——严格参数校验、exists 断言、GUI 步骤编辑不丢失。"""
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
from core.bus import Command, CommandBus  # noqa: E402
from core.scenarios import ScenarioRunner  # noqa: E402
from core.scenarios import ScenarioStore  # noqa: E402
from ui.scenario_page import ScenarioPage  # noqa: E402


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 1. _coerce_args：浮点不再被静默截断 ----
    cb = CommandBus()
    cb.register(Command("n", "整数参数", "write", lambda n: {"n": n},
                        params={"n": {"type": "integer"}}))
    r = cb.call("n", {"n": 3})
    ck("整数 3 正常接受", r["ok"] and r["result"]["n"] == 3, r.get("error", ""))
    r = cb.call("n", {"n": 3.9})
    ck("浮点 3.9 被拒绝（不截断为 3）", not r["ok"] and "integer" in r.get("error", ""),
       r.get("error", ""))
    r = cb.call("n", {"n": "3"})
    ck("字符串 '3' 仍收敛为整数", r["ok"] and r["result"]["n"] == 3, r.get("error", ""))

    # ---- 2. _coerce_args：未知布尔串不再静默 False ----
    cb2 = CommandBus()
    cb2.register(Command("b", "布尔参数", "write", lambda v: {"v": v},
                         params={"v": {"type": "boolean"}}))
    for good, expect in (("true", True), ("YES", True), ("0", False), ("off", False)):
        r = cb2.call("b", {"v": good})
        ck(f"布尔 '{good}' 正确解析", r["ok"] and r["result"]["v"] is expect,
           r.get("error", ""))
    r = cb2.call("b", {"v": "ture"})
    ck("拼错布尔串 'ture' 被拒绝（不静默 False）",
       not r["ok"] and "boolean" in r.get("error", ""), r.get("error", ""))

    # ---- 3. exists 断言：路径不存在是正常失败，不是步骤异常 ----
    runner = ScenarioRunner(lambda c, a: {"ok": True, "result": {"a": {"b": 1}}})
    res = runner.run({"name": "missing", "steps": [
        {"type": "command", "command": "x", "args": {}},
        {"type": "assert", "check": "exists", "path": "a.missing.deep"},
    ]})
    ck("exists 路径缺失为断言失败（非 KeyError 异常）",
       not res["ok"] and "failed_step" in res, str(res)[:200])
    row = res["results"][-1]
    ck("缺失断言行标记 path_missing 且 actual 可序列化",
       row.get("path_missing") is True and "actual" in row, str(row))
    import json
    ck("结果可 JSON 序列化（无哨兵泄漏）", bool(json.dumps(res)), "")
    # exists 存在的路径仍通过
    ok = runner.run({"name": "exists_ok", "steps": [
        {"type": "command", "command": "x", "args": {}},
        {"type": "assert", "check": "exists", "path": "a.b"},
    ]})
    ck("exists 路径存在仍通过", ok["ok"], str(ok)[:200])

    # ---- 4. GUI：切换步骤前提交旧编辑，不丢失 ----
    QApplication.instance() or QApplication([])
    app = App()
    with tempfile.TemporaryDirectory() as tmp:
        app.scenarios = ScenarioStore(Path(tmp))
        page = ScenarioPage(app)
        try:
            page._render_steps([
                {"type": "command", "command": "app.status", "args": {}},
                {"type": "delay", "ms": 500},
            ])
            # 编辑第 0 行的 JSON（改 command），不显式提交
            edited = '{"type": "command", "command": "port.status", "args": {}}'
            page.step_json.setPlainText(edited)
            # 切到第 1 行：应自动把编辑内容提交回第 0 行
            page.steps.selectRow(1)
            data0 = page.steps.item(0, 0).data(32)
            ck("切行前旧步骤编辑被提交",
               data0.get("command") == "port.status", str(data0))
            # 第 1 行正常加载
            data1 = page.steps.item(1, 0).data(32)
            ck("切行后新步骤正常加载", data1.get("type") == "delay", str(data1))
            # 保存后落盘的是编辑后的内容
            saved = page._call("scenario.save", {"scenario": {
                "name": "edit_keep", "steps": page._steps_data()}})
            ck("落盘包含编辑后的命令", saved["ok"], saved.get("error", ""))
            got = page._call("scenario.get", {"name": "edit_keep"})["result"]
            ck("落盘命令为 port.status",
               got["steps"][0]["command"] == "port.status", str(got["steps"][0]))
        finally:
            page.close()
            app.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
