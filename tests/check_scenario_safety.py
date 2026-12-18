"""回归：Scenario 执行前预检 + 后台任务生命周期回收（P1）。

- scenario.validate / run 前预检：只查命令存在、参数 schema、能力、结构上限，
  绝不调用真实 handler。
- 场景启动的 timer.start / macro.loop_start 在场景结束（成功/失败/停止/超时）
  时按 owner 回收，不误停用户手动启动的同类任务。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
from core.scenarios import ScenarioRunner, preflight


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    app = App()
    try:
        # ---- 1. preflight 纯静态：未知命令 / 参数错误 / 能力禁止 ----
        exists = lambda n: n in {"send", "query", "timer.start", "port.close", "delay_x"}
        def check_args(n, a):
            if n == "query" and "data" not in a:
                raise ValueError("query 缺 data")
            return dict(a)
        cap = lambda n: {"timer.start": "persistent", "port.close": "destructive",
                         "send": "write_once", "query": "write_once"}.get(n, "read")

        r = preflight({"name": "ok", "steps": [
            {"type": "command", "command": "send", "args": {"data": "00"}},
            {"type": "delay", "ms": 10},
            {"type": "command", "command": "query", "args": {"data": "01"}},
            {"type": "assert", "check": "truthy", "path": "frame_count"},
        ]}, exists, check_args, cap)
        ck("合法场景预检通过", r["ok"], str(r["errors"]))

        r = preflight({"name": "unknown", "steps": [
            {"type": "command", "command": "no_such_cmd", "args": {}}]},
            exists, check_args, cap)
        ck("未知命令预检失败", not r["ok"] and any("未知命令" in e for e in r["errors"]))

        r = preflight({"name": "badargs", "steps": [
            {"type": "command", "command": "query", "args": {}}]},
            exists, check_args, cap)
        ck("参数错误预检失败", not r["ok"] and any("参数无效" in e for e in r["errors"]))

        r = preflight({"name": "destr", "steps": [
            {"type": "command", "command": "port.close", "args": {}}]},
            exists, check_args, cap)
        ck("危险能力预检失败", not r["ok"] and any("destructive" in e for e in r["errors"]))

        r = preflight({"name": "bg", "steps": [
            {"type": "command", "command": "timer.start", "args": {"data": "00"}}]},
            exists, check_args, cap)
        # timer.start 是 persistent，预检里 FORBIDDEN_CAPS 会拒绝——
        # 但场景允许启动后台任务由 _scenario_call 登记 owner，这是两条路径。
        ck("后台任务进入统计", "timer.start" in r["stats"]["background_tasks"],
           str(r["stats"]))

        # ---- 2. App.scenario.validate 通过 CommandBus（端到端，不执行） ----
        r = app.bus.call("scenario.validate", {"scenario": {
            "name": "v1", "steps": [
                {"type": "command", "command": "send", "args": {"data": "00"}},
                {"type": "assert", "check": "truthy", "path": "x"},
            ]}})
        ck("scenario.validate 命令可用且 ok", r["ok"] and r["result"]["ok"], r.get("error", ""))

        # ---- 3. scenario.run 执行前强制预检：危险命令的失败即拒、从不执行 ----
        app.bus.call("scenario.save", {"scenario": {
            "name": "bad_run", "steps": [
                {"type": "command", "command": "port.close", "args": {}},
            ]}})
        r = app.bus.call("scenario.run", {"name": "bad_run"}, allow_dangerous=True)
        # GUI 带 allow_dangerous 能进入 cmd_scenario_run，但内部 preflight 拒绝，
        # 表现为外层命令 ok=True、业务 result.ok=False——关键是 port.close 从未执行。
        ck("危险场景经入口被执行前预检挡下",
           r["ok"] and r["result"].get("ok") is False
           and "预检未通过" in r["result"].get("error", ""), str(r)[:200])
        # 直接走 App 方法绕过 danger 闸，验证 preflight 强制拦截
        r2 = app.cmd_scenario_run("bad_run")
        ck("cmd_scenario_run 预检拒绝危险场景",
           not r2["ok"] and r2.get("preflight", {}).get("ok") is False, str(r2)[:200])

        # ---- 4. 生命周期回收：场景启动 timer，结束自动停 ----
        app.bus.call("port.open", {"port": "loop://", "baud": 115200})
        app.bus.call("scenario.save", {"scenario": {
            "name": "bg_timer", "steps": [
                {"type": "command", "command": "timer.start", "args": {"data": "AA", "interval_ms": 50}},
                {"type": "delay", "ms": 30},
            ]}})
        r = app.cmd_scenario_run("bg_timer")
        running_after = bool(app._timer_cfg is not None and not app._timer_stop.is_set())
        ck("场景结束后 timer 被回收", r["ok"] and not running_after,
           f"cfg={app._timer_cfg} ok={r['ok']}")

        # ---- 5. 用户手动启动的 timer 不被场景回收（owner 隔离） ----
        app.cmd_timer_start("BB", interval_ms=200)
        ck("手动 timer 启动", app._timer_cfg is not None and not app._timer_stop.is_set())
        # 跑一个不含后台任务的场景
        app.bus.call("scenario.save", {"scenario": {
            "name": "plain", "steps": [{"type": "delay", "ms": 5}]}})
        app.cmd_scenario_run("plain")
        still = bool(app._timer_cfg is not None and not app._timer_stop.is_set())
        ck("无关场景不停止手动 timer", still, f"cfg={app._timer_cfg}")
        app.cmd_timer_stop()

        # ---- 6. ScenarioRunner on_finish 在所有分支被调用 ----
        called = []
        sc = ScenarioRunner(lambda c, a: {"ok": True, "result": {}})
        sc.run({"name": "f", "steps": [{"type": "delay", "ms": 1}]},
               on_finish=lambda: called.append(1))
        ck("on_finish 成功路径调用", called == [1], str(called))
        called.clear()
        csc = ScenarioRunner(lambda c, a: {"ok": False, "error": "boom"})
        csc.run({"name": "f", "steps": [{"type": "command", "command": "x", "args": {}}]},
                on_finish=lambda: called.append(1))
        ck("on_finish 失败路径也调用", called == [1], str(called))
    finally:
        app.close()
        # 清理本测试保存的场景文件
        import pathlib
        for n in ("bad_run", "bg", "bg_timer", "plain"):
            pathlib.Path(f"profiles/scenarios/{n}.json").unlink(missing_ok=True)

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
