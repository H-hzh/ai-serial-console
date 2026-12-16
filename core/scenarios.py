"""Scenario Runner: bounded, persisted, auditable command sequences.

Scenario files are data only (JSON); they never execute Python or shell code.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

MAX_SCENARIOS = 200
MAX_STEPS = 200
MAX_STEP_DELAY_MS = 60_000
MAX_RUN_TIMEOUT_MS = 30 * 60 * 1000
NAME_RE = re.compile(r"^[\\w .()\\-]{1,64}$", re.UNICODE)


class ScenarioStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    @staticmethod
    def validate_name(name: str) -> str:
        value = str(name or "").strip()
        if not NAME_RE.fullmatch(value) or value in {".", ".."}:
            raise ValueError("场景名称仅允许字母、数字、中文、空格、点、括号、下划线和短横线，长度 1~64")
        if value.startswith(".") or ".." in value or "/" in value or "\\\\" in value:
            raise ValueError("非法场景名称")
        return value

    def _path(self, name: str) -> Path:
        return self.root / (self.validate_name(name) + ".json")

    @staticmethod
    def validate(payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("场景内容必须是 JSON 对象")
        name = ScenarioStore.validate_name(payload.get("name", ""))
        steps = payload.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps 必须是非空数组")
        if len(steps) > MAX_STEPS:
            raise ValueError(f"单个场景最多 {MAX_STEPS} 步")
        normalized = []
        for index, raw in enumerate(steps):
            if not isinstance(raw, dict):
                raise ValueError(f"第 {index + 1} 步必须是对象")
            kind = raw.get("type", "command")
            if kind == "delay":
                ms = raw.get("ms", 0)
                if isinstance(ms, bool) or not isinstance(ms, int) or not 0 <= ms <= MAX_STEP_DELAY_MS:
                    raise ValueError(f"第 {index + 1} 步 delay.ms 必须在 0~{MAX_STEP_DELAY_MS}")
                normalized.append({"type": "delay", "ms": ms, "label": str(raw.get("label", ""))[:120]})
            elif kind == "command":
                command = str(raw.get("command", "")).strip()
                args = raw.get("args", {})
                expect = raw.get("expect", {})
                if not command or len(command) > 128:
                    raise ValueError(f"第 {index + 1} 步缺少有效 command")
                if not isinstance(args, dict) or not isinstance(expect, dict):
                    raise ValueError(f"第 {index + 1} 步 args/expect 必须是对象")
                normalized.append({
                    "type": "command", "command": command, "args": args,
                    "expect": expect, "label": str(raw.get("label", ""))[:120],
                })
            else:
                raise ValueError(f"第 {index + 1} 步 type 仅支持 command/delay")
        timeout_ms = payload.get("timeout_ms", MAX_RUN_TIMEOUT_MS)
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or not 100 <= timeout_ms <= MAX_RUN_TIMEOUT_MS:
            raise ValueError(f"timeout_ms 必须在 100~{MAX_RUN_TIMEOUT_MS}")
        return {"version": 1, "name": name, "description": str(payload.get("description", ""))[:500],
                "timeout_ms": timeout_ms, "steps": normalized}

    def list(self) -> list[dict]:
        with self._lock:
            rows = []
            for path in sorted(self.root.glob("*.json")):
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                    rows.append({"name": path.stem, "description": str(item.get("description", "")),
                                 "steps": len(item.get("steps", []))})
                except (OSError, json.JSONDecodeError, AttributeError):
                    rows.append({"name": path.stem, "error": "场景文件损坏"})
            return rows

    def read(self, name: str) -> dict:
        path = self._path(name)
        with self._lock:
            payload = json.loads(path.read_text(encoding="utf-8"))
        return self.validate(payload)

    def save(self, payload: dict) -> dict:
        item = self.validate(payload)
        path = self._path(item["name"])
        encoded = json.dumps(item, ensure_ascii=False, indent=2)
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(encoded, encoding="utf-8")
            os.replace(tmp, path)
        return {"saved": item["name"], "steps": len(item["steps"]), "path": str(path)}

    def delete(self, name: str) -> dict:
        path = self._path(name)
        with self._lock:
            if not path.exists():
                raise FileNotFoundError(name)
            path.unlink()
        return {"deleted": path.stem}


class ScenarioRunner:
    """Executes safe CommandBus operations sequentially; one active run per App."""

    def __init__(self, store: ScenarioStore, bus: Any,
                 on_event: Callable[[dict], None] | None = None) -> None:
        self.store = store
        self.bus = bus
        self.on_event = on_event or (lambda event: None)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._running = False
        self._status: dict[str, Any] = {"running": False, "state": "idle"}

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def stop(self) -> dict:
        with self._lock:
            was = self._running
            self._stop.set()
        return {"stopping": was}

    @staticmethod
    def _subset(actual: Any, expected: Any) -> bool:
        if isinstance(expected, dict):
            return isinstance(actual, dict) and all(
                key in actual and ScenarioRunner._subset(actual[key], value)
                for key, value in expected.items())
        if isinstance(expected, list):
            return isinstance(actual, list) and len(actual) >= len(expected) and all(
                ScenarioRunner._subset(actual[i], value) for i, value in enumerate(expected))
        return actual == expected

    def run(self, name: str, source: str = "scenario") -> dict:
        scenario = self.store.read(name)
        with self._lock:
            if self._running:
                raise RuntimeError("已有 Scenario Runner 任务正在执行")
            self._running = True
            self._stop.clear()
            run_id = uuid.uuid4().hex[:12]
            started = time.monotonic()
            deadline = started + scenario["timeout_ms"] / 1000.0
            self._status = {"running": True, "state": "running", "run_id": run_id,
                            "name": scenario["name"], "step": 0,
                            "total": len(scenario["steps"]), "started_at": time.time()}
        results: list[dict] = []
        failure: str | None = None
        state = "passed"
        try:
            for index, step in enumerate(scenario["steps"]):
                if self._stop.is_set():
                    state = "stopped"
                    break
                if time.monotonic() >= deadline:
                    state, failure = "failed", "场景总超时"
                    break
                self._set_step(index + 1, len(scenario["steps"]))
                t0 = time.monotonic()
                row: dict[str, Any] = {"index": index, "label": step.get("label", ""),
                                       "type": step["type"]}
                try:
                    if step["type"] == "delay":
                        remaining = min(step["ms"] / 1000.0, max(0.0, deadline - time.monotonic()))
                        if self._stop.wait(remaining) and step["ms"] / 1000.0 > remaining:
                            state = "stopped"
                        row.update(ok=not self._stop.is_set(), delay_ms=step["ms"])
                    else:
                        command = step["command"]
                        if command.startswith("scenario."):
                            raise PermissionError("场景不能递归调用 scenario.* 命令")
                        spec = self.bus.get(command)
                        if spec.risk == "dangerous":
                            raise PermissionError(f"场景禁止调用危险命令: {command}")
                        response = self.bus.call(command, step.get("args", {}), source=source,
                                                  allow_dangerous=False)
                        row["response"] = response
                        expected = step.get("expect") or {}
                        if not response.get("ok"):
                            raise RuntimeError(response.get("error", "命令执行失败"))
                        if "result" in expected and not self._subset(response.get("result"), expected["result"]):
                            raise AssertionError("result 与 expect.result 不匹配")
                        if "not_timeout" in expected and expected["not_timeout"]:
                            result = response.get("result")
                            if isinstance(result, dict) and result.get("timeout"):
                                raise AssertionError("请求超时")
                        if "equals" in expected and response.get("result") != expected["equals"]:
                            raise AssertionError("result 与 expect.equals 不相等")
                        row["ok"] = True
                except Exception as exc:
                    row.update(ok=False, error=f"{type(exc).__name__}: {exc}")
                    state, failure = "failed", row["error"]
                row["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 2)
                results.append(row)
                self._emit({"type": "scenario", "event": "step", "run_id": run_id, **row})
                if state != "passed":
                    break
        finally:
            elapsed = round((time.monotonic() - started) * 1000, 2)
            summary = {"run_id": run_id, "name": scenario["name"], "state": state,
                       "passed": sum(1 for x in results if x.get("ok")),
                       "failed": sum(1 for x in results if not x.get("ok")),
                       "total": len(scenario["steps"]), "completed": len(results),
                       "elapsed_ms": elapsed, "failure": failure, "results": results}
            with self._lock:
                self._running = False
                self._status = {"running": False, "state": state, **summary}
            self._emit({"type": "scenario", "event": "finished", **summary})
        return summary

    def _set_step(self, current: int, total: int) -> None:
        with self._lock:
            self._status.update(step=current, total=total)

    def _emit(self, event: dict) -> None:
        try:
            self.on_event(event)
        except Exception:
            pass
