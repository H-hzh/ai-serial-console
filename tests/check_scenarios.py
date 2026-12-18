"""Scenario Runner regression tests."""
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.scenarios import ScenarioRunner, ScenarioStore


def main():
    with tempfile.TemporaryDirectory() as td:
        store = ScenarioStore(Path(td))
        scenario = {
            "name": "基础通信",
            "steps": [
                {"type": "command", "command": "demo", "args": {}},
                {"type": "assert", "check": "equals", "path": "connected", "value": True},
                {"type": "delay", "ms": 0},
            ],
        }
        assert store.save(scenario)["steps"] == 3
        assert store.get("基础通信")["name"] == "基础通信"
        assert store.list()[0]["steps"] == 3
        try:
            store.save({"name": "../escape", "steps": [{"type": "delay", "ms": 0}]})
            raise AssertionError("path traversal")
        except ValueError:
            pass
        bad_scenarios = (
            {"name": "x", "steps": []},
            {"name": "x", "steps": [{"type": "delay", "ms": 30001}]},
            {"name": "x", "steps": [{"type": "shell"}]},
        )
        for bad in bad_scenarios:
            try:
                store.validate(bad)
                raise AssertionError("invalid scenario accepted")
            except ValueError:
                pass
        calls = []

        def call(cmd, args):
            calls.append(cmd)
            return {"ok": True, "result": {"connected": True}}

        runner = ScenarioRunner(call)
        result = runner.run(scenario)
        assert result["ok"] and result["completed"] == 3 and calls == ["demo"]
        fail = runner.run({
            "name": "fail",
            "steps": [
                {"type": "command", "command": "demo", "args": {}},
                {"type": "assert", "check": "truthy", "path": "missing"},
            ],
        })
        assert not fail["ok"] and fail["failed_step"] == 1
        assert "elapsed_ms" in result and "elapsed_ms" in fail
        assert isinstance(result["elapsed_ms"], (int, float))

        # contains 断言遇到标量（int）时不应抛 TypeError
        def scalar_call(cmd, args):
            return {"ok": True, "result": {"count": 12}}
        scalar_runner = ScenarioRunner(scalar_call)
        scalar_ok = scalar_runner.run({
            "name": "scalar",
            "steps": [
                {"type": "command", "command": "demo", "args": {}},
                {"type": "assert", "check": "contains", "path": "count", "value": 12},
            ],
        })
        assert scalar_ok["ok"] and scalar_ok["results"][1]["passed"]
        scalar_bad = scalar_runner.run({
            "name": "scalar_bad",
            "steps": [
                {"type": "command", "command": "demo", "args": {}},
                {"type": "assert", "check": "contains", "path": "count", "value": 2},
            ],
        })
        assert not scalar_bad["ok"] and "TypeError" not in scalar_bad["results"][1]["error"]

        # 取消与超时分支也必须返回统一结构（含 elapsed_ms）
        holder = {}

        def cancel_call(cmd, args):
            holder["runner"].stop()
            return {"ok": True, "result": {}}

        cancelling = ScenarioRunner(cancel_call)
        holder["runner"] = cancelling
        cancelled = cancelling.run({
            "name": "cancel",
            "steps": [
                {"type": "command", "command": "demo", "args": {}},
                {"type": "command", "command": "demo", "args": {}},
            ],
        })
        assert cancelled.get("cancelled") and "elapsed_ms" in cancelled
        timed = runner.run({
            "name": "timeout",
            "steps": [
                {"type": "delay", "ms": 50},
                {"type": "command", "command": "demo", "args": {}},
            ],
        }, timeout_ms=1)
        assert timed.get("timeout") and "elapsed_ms" in timed

        # stop 打断 delay：应返回 cancelled，而不是 failed_step
        delayed = ScenarioRunner(lambda c, a: {"ok": True, "result": {}})
        threading.Timer(0.03, delayed.stop).start()
        dres = delayed.run({
            "name": "stop_delay",
            "steps": [{"type": "delay", "ms": 500},
                      {"type": "command", "command": "demo", "args": {}}],
        })
        assert dres.get("cancelled") and "failed_step" not in dres, dres
        assert dres["results"][0]["type"] == "delay" and "error" not in dres["results"][0], dres["results"]

        # 命令执行期间 stop：命令正常完成后立刻收尾，不再进入下一步
        def late_call(cmd, args):
            if cmd == "first":
                holder["late_runner"].stop()
            return {"ok": True, "result": {}}
        late_runner = ScenarioRunner(late_call)
        holder["late_runner"] = late_runner
        lres = late_runner.run({
            "name": "stop_during_cmd",
            "steps": [{"type": "command", "command": "first", "args": {}},
                      {"type": "command", "command": "second", "args": {}}],
        })
        assert lres.get("cancelled") and lres["completed"] == 1, lres
        assert lres["results"][0]["ok"], lres["results"]
    print("check_scenarios: PASS")


if __name__ == "__main__":
    main()
