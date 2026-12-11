"""命令总线与事件总线。

设计要点：GUI、AI、MCP 三路客户端只允许通过 CommandBus 调用能力，
不允许直接碰 SerialManager。命令表是唯一真相源，同时生成
- OpenAI function calling 的 tools schema
- MCP 工具描述
- 权限分级校验
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

RISK_LEVELS = {"readonly": 0, "write": 1, "dangerous": 2}


@dataclass
class Command:
    """一条可被 GUI / AI 调用的命令。"""

    name: str
    summary: str
    risk: str
    handler: Callable[..., Any]
    params: dict[str, dict] = field(default_factory=dict)
    returns: str = ""

    def json_schema(self) -> dict:
        props: dict[str, dict] = {}
        required: list[str] = []
        for pname, spec in self.params.items():
            item = {"type": spec.get("type", "string"), "description": spec.get("desc", "")}
            if "enum" in spec:
                item["enum"] = spec["enum"]
            if "items" in spec:
                item["items"] = spec["items"]
            if "default" in spec:
                item["default"] = spec["default"]
            props[pname] = item
            if spec.get("required"):
                required.append(pname)
        schema = {"type": "object", "properties": props}
        if required:
            schema["required"] = required
        return schema

    def to_openai_tool(self) -> dict:
        desc = self.summary
        if self.returns:
            desc = f"{desc}\n返回值：{self.returns}"
        desc = f"{desc}\n风险等级：{self.risk}"
        return {
            "type": "function",
            "function": {"name": self.name, "description": desc, "parameters": self.json_schema()},
        }

    def describe(self) -> dict:
        return {
            "name": self.name,
            "summary": self.summary,
            "risk": self.risk,
            "params": self.params,
            "returns": self.returns,
        }


class CommandBus:
    def __init__(self, audit_size: int = 800) -> None:
        self._commands: dict[str, Command] = {}
        self._audit: deque[dict] = deque(maxlen=audit_size)
        self._lock = threading.RLock()

    def register(self, cmd: Command) -> None:
        with self._lock:
            if cmd.name in self._commands:
                raise ValueError(f"命令重复注册: {cmd.name}")
            if cmd.risk not in RISK_LEVELS:
                raise ValueError(f"非法风险等级: {cmd.risk}")
            self._commands[cmd.name] = cmd

    def get(self, name: str) -> Command:
        cmd = self._commands.get(name)
        if cmd is None:
            raise KeyError(f"未知命令: {name}，可用命令 {sorted(self._commands)}")
        return cmd

    def names(self) -> list[str]:
        return sorted(self._commands)

    def specs(self) -> list[dict]:
        return [self._commands[n].describe() for n in self.names()]

    def openai_tools(self, allow_dangerous: bool = False) -> list[dict]:
        return [
            c.to_openai_tool()
            for c in (self._commands[n] for n in self.names())
            if allow_dangerous or c.risk != "dangerous"
        ]

    def call(
        self,
        name: str,
        args: dict | None = None,
        source: str = "gui",
        allow_dangerous: bool = False,
    ) -> dict:
        """统一入口。任何来源的调用都会落到这里，并留下审计记录。"""
        args = dict(args or {})
        started = time.time()
        record = {"ts": started, "source": source, "name": name, "args": args}
        try:
            cmd = self.get(name)
            if cmd.risk == "dangerous" and not allow_dangerous:
                raise PermissionError(
                    f"命令 {name} 属于危险操作，需显式授权（allow_dangerous=True）"
                )
            clean = self._coerce_args(cmd, args)
            result = cmd.handler(**clean)
            out = {"ok": True, "command": name, "result": result,
                   "elapsed_ms": round((time.time() - started) * 1000, 1)}
            record.update(ok=True)
            return out
        except Exception as exc:  # noqa: BLE001 - 统一转成结构化错误回给调用方
            out = {
                "ok": False,
                "command": name,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": round((time.time() - started) * 1000, 1),
            }
            record.update(ok=False, error=out["error"])
            return out
        finally:
            with self._lock:
                self._audit.append(record)

    @staticmethod
    def _coerce_args(cmd: Command, args: dict) -> dict:
        """按 schema 做轻量类型收敛，LLM 常把整数写成字符串。"""
        clean: dict[str, Any] = {}
        for pname, spec in cmd.params.items():
            if pname in args and args[pname] is not None:
                value = args[pname]
                ptype = spec.get("type", "string")
                try:
                    if ptype == "integer":
                        value = int(value)
                    elif ptype == "number":
                        value = float(value)
                    elif ptype == "boolean":
                        value = bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes")
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"参数 {pname} 期望 {ptype}，收到 {value!r}") from exc
                clean[pname] = value
            elif spec.get("required"):
                raise ValueError(f"缺少必填参数 {pname}")
            elif "default" in spec:
                clean[pname] = spec["default"]
        return clean

    def audit(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._audit)[-limit:]


class EventBus:
    """核心层向客户端广播事件（收到帧、状态变化、AI 输出）。

    每个订阅者拿到自己的 queue，避免 UI 线程被串口线程阻塞。
    """

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.RLock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=4000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass
