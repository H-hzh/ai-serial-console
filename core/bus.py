"""命令总线与事件总线。

设计要点：GUI、AI、MCP 三路客户端只允许通过 CommandBus 调用能力，
不允许直接碰 SerialManager。命令表是唯一真相源，同时生成
- OpenAI function calling 的 tools schema
- MCP 工具描述
- 权限分级校验
"""

from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

RISK_LEVELS = {"readonly": 0, "write": 1, "dangerous": 2}

# 操作能力分级（叠加在 risk 之上，不改变现有三级语义）。
# read/analyze/draft 对 AI 默认放行；write_once 需本轮用户明确授权；
# persistent/destructive 禁止 AI 直接调用——只能由 GUI/CLI/RPC 执行。
CAPABILITIES = ("read", "analyze", "draft", "write_once", "persistent", "destructive")
CAPABILITY_BY_RISK = {"readonly": "read", "write": "write_once", "dangerous": "destructive"}
# 显式覆盖：分析类、本地草稿/配置类、持续后台任务类；未列出的按 risk 派生。
CAPABILITY_OVERRIDES = {
    # 分析/推断（只读）
    "protocol.analyze": "analyze", "checksum.infer": "analyze", "checksum.calc": "analyze",
    "frames.inspect": "analyze", "calib.analyze": "analyze", "framing.test": "analyze",
    "ota.parse": "analyze", "ota.packets": "analyze", "ota.build": "analyze",
    # 草稿/本地配置（不直接向设备发业务数据）
    "scenario.save": "draft", "script.create": "draft", "script.update": "draft",
    "macro.put": "draft", "macro.add_item": "draft", "macro.remove_item": "draft",
    "profile.save": "draft", "profile.export": "draft", "profile.import": "draft",
    "frames.export": "draft", "calib.export": "draft", "framing.set": "draft",
    "framing.clear": "draft", "frames.set_capacity": "draft", "codec.set": "draft",
    "modbus.map.put": "draft", "script.timeout": "draft", "session.create": "draft",
    "session.use": "draft", "script.activate": "draft",
    # 持续后台任务（场景/AI 不得遗留）
    "timer.start": "persistent", "macro.loop_start": "persistent", "macro.run": "persistent",
}
# AI 来源下禁止直接调用的能力；工具列表也不暴露。
AI_FORBIDDEN_CAPABILITIES = ("persistent", "destructive")

# 严格参数校验：默认开启，未知参数直接报错（避免 AI 拼错参数却静默用默认值）。
# 设 BUS_STRICT_ARGS=0 可退回"忽略未知参数"的旧行为，兼容不规范的旧客户端。
STRICT_ARGS = os.environ.get("BUS_STRICT_ARGS", "1").strip().lower() not in (
    "0", "false", "no", "off")

# 审计落盘：单行 JSON（JSONL），超过该大小轮转为 .1（覆盖旧备份）。
AUDIT_MAX_BYTES = 2 * 1024 * 1024
# 参数名命中这些子串时值替换为 "***"，避免凭据写进持久日志。
# 匹配前会把键名里的 - 和 _ 去掉，所以 api_key / X-API-KEY / apikey 都能命中。
_AUDIT_SECRET_HINTS = ("token", "password", "passwd", "secret", "credential",
                       "apikey", "authorization")
_AUDIT_MASK = "***"

# 值级兜底：凭据塞进普通键（如 data / message / code）时也能拦住。
# 只匹配带明确身份前缀的密钥形状，**不做**泛化的长串/base64 检测——
# 那是串口工具的核心正常数据（HEX 帧、编码后载荷），误伤会让审计失去意义。
_SECRET_VALUE_PATTERNS = [
    re.compile(r"\b(?:sk|sk-proj)-[A-Za-z0-9_-]{16,}\b"),      # OpenAI / 兼容 API key
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),            # GitHub token
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),          # Slack token
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),                      # AWS access key id
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I),   # Authorization: Bearer xxx
]
# 内联赋值：api_key=xxx / "password": "xxx" 等，键命中敏感词就打掉右侧值。
_INLINE_SECRET = re.compile(
    r"(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)\b"
    r"\s*[:=]\s*['\"]?([^\s'\",;}]{4,})"
)


def _scrub_string(text: str) -> str:
    out = text
    for pat in _SECRET_VALUE_PATTERNS:
        try:
            out = pat.sub(_AUDIT_MASK, out)
        except re.error:  # pragma: no cover - 常量正则不会出错，防御性兜底
            pass
    return _INLINE_SECRET.sub(lambda m: f"{m.group(1)}={_AUDIT_MASK}", out)


def _scrub_args(args: dict) -> dict:
    """脱敏审计参数：键名含敏感词的值打码，值里的凭据形状做正则兜底，递归处理。"""
    out: dict[str, Any] = {}
    for key, value in args.items():
        k = str(key).lower().replace("-", "").replace("_", "")
        if any(h in k for h in _AUDIT_SECRET_HINTS):
            out[key] = _AUDIT_MASK
        else:
            out[key] = _scrub_value(value)
    return out


def _scrub_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _scrub_args(value)
    if isinstance(value, (list, tuple)):
        return [_scrub_value(v) for v in value]
    if isinstance(value, str):
        return _scrub_string(value)
    return value


@dataclass
class Command:
    """一条可被 GUI / AI 调用的命令。"""

    name: str
    summary: str
    risk: str
    handler: Callable[..., Any]
    params: dict[str, dict] = field(default_factory=dict)
    returns: str = ""
    capability: str = ""  # 空则按 risk 派生 / 显式覆盖表推断

    def __post_init__(self) -> None:
        if not self.capability:
            self.capability = CAPABILITY_OVERRIDES.get(
                self.name, CAPABILITY_BY_RISK.get(self.risk, "read"))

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
        desc = f"{desc}\n风险等级：{self.risk}\n操作能力：{self.capability}"
        return {
            "type": "function",
            "function": {"name": self.name, "description": desc, "parameters": self.json_schema()},
        }

    def describe(self) -> dict:
        return {
            "name": self.name,
            "summary": self.summary,
            "risk": self.risk,
            "capability": self.capability,
            "params": self.params,
            "returns": self.returns,
        }


class CommandBus:
    def __init__(self, audit_size: int = 800,
                 audit_log: str | Path | None = None) -> None:
        self._commands: dict[str, Command] = {}
        self._audit: deque[dict] = deque(maxlen=audit_size)
        self._lock = threading.RLock()
        self._audit_log = Path(audit_log) if audit_log else None

    def register(self, cmd: Command) -> None:
        with self._lock:
            if cmd.name in self._commands:
                raise ValueError(f"命令重复注册: {cmd.name}")
            if cmd.risk not in RISK_LEVELS:
                raise ValueError(f"非法风险等级: {cmd.risk}")
            if cmd.capability not in CAPABILITIES:
                raise ValueError(f"非法操作能力: {cmd.capability}")
            self._commands[cmd.name] = cmd

    def get(self, name: str) -> Command:
        cmd = self._commands.get(name)
        if cmd is None:
            raise KeyError(f"未知命令: {name}，可用命令 {sorted(self._commands)}")
        return cmd

    def has(self, name: str) -> bool:
        return name in self._commands

    def check_args(self, name: str, args: dict | None = None) -> dict:
        """只做参数校验、不执行 handler——供场景预检等静态分析使用。"""
        cmd = self.get(name)
        return self._coerce_args(cmd, dict(args or {}))

    def names(self) -> list[str]:
        return sorted(self._commands)

    def specs(self) -> list[dict]:
        return [self._commands[n].describe() for n in self.names()]

    def openai_tools(self, allow_dangerous: bool = False,
                     exclude_capabilities: tuple[str, ...] = ()) -> list[dict]:
        """生成 OpenAI function tools。

        exclude_capabilities：给 AI 用时排除的能力（如 persistent/destructive），
        让模型看不到这些工具。这是第一道闸；真正的强制点在 call()。
        """
        return [
            c.to_openai_tool()
            for c in (self._commands[n] for n in self.names())
            if (allow_dangerous or c.risk != "dangerous")
            and c.capability not in exclude_capabilities
        ]

    def call(
        self,
        name: str,
        args: dict | None = None,
        source: str = "gui",
        allow_dangerous: bool = False,
        ai_intent: bool = False,
    ) -> dict:
        """统一入口。任何来源的调用都会落到这里，并留下审计记录。

        AI 能力闸门（source 以 ai 开头）：在权限入口强制执行，不能只在提示词约束。
          - persistent / destructive：一律拒绝 AI 直接调用
          - write_once：需 ai_intent=True（本轮用户明确授权），默认拒绝
          - read / analyze / draft：放行
        GUI / CLI / MCP / 场景执行等非 AI 来源行为不变。
        """
        args = dict(args or {})
        started = time.time()
        record = {"ts": started, "source": source, "name": name, "args": args}
        try:
            cmd = self.get(name)
            if cmd.risk == "dangerous" and not allow_dangerous:
                raise PermissionError(
                    f"命令 {name} 属于危险操作，需显式授权（allow_dangerous=True）"
                )
            if source.startswith("ai"):
                cap = cmd.capability
                if cap in AI_FORBIDDEN_CAPABILITIES:
                    raise PermissionError(
                        f"AI 不得直接调用 {cap} 类命令 {name}；请在界面手动操作")
                if cap == "write_once" and not ai_intent:
                    raise PermissionError(
                        f"命令 {name} 会向设备写数据，需本轮明确授权（ai_intent=True）")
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
            # 统一脱敏：内存、磁盘、HTTP /audit 看到的是同一份脱敏记录。
            # 凭据绝不进任何审计出口（内存队列 / 磁盘 / API）。
            record["args"] = _scrub_args(record.get("args") or {})
            with self._lock:
                self._audit.append(record)
                self._append_audit_file(record)

    def _append_audit_file(self, record: dict) -> None:
        """把审计记录追加到磁盘 JSONL。任何失败都静默，绝不影响命令本身。

        record 已在 call() 里脱敏，这里直接用，不再重复处理。
        """
        path = self._audit_log
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 轮转：超限把当前文件改名为 .1（覆盖旧备份），再写新文件。
            if path.exists() and path.stat().st_size >= AUDIT_MAX_BYTES:
                os.replace(path, path.with_suffix(path.suffix + ".1"))
            line_obj = dict(record)
            line_obj["ts"] = round(record["ts"], 3)
            line = json.dumps(line_obj, ensure_ascii=False, default=str)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001 - 审计是旁路，写盘失败不能影响命令
            pass

    @staticmethod
    def _coerce_args(cmd: Command, args: dict) -> dict:
        """按 schema 做类型收敛与校验。

        - LLM 常把整数写成字符串，这里按 type 收敛；
        - 严格模式下未知参数直接报错（拼错的参数不该静默丢弃）；
        - enum / min / max / min_len / max_len 由服务端校验。
        """
        if STRICT_ARGS:
            unknown = [k for k in args if k not in cmd.params]
            if unknown:
                raise ValueError(
                    f"命令 {cmd.name} 的未知参数: {', '.join(map(str, unknown))}；"
                    f"可用参数: {', '.join(cmd.params) or '无'}")
        clean: dict[str, Any] = {}
        for pname, spec in cmd.params.items():
            if pname in args and args[pname] is not None:
                value = args[pname]
                ptype = spec.get("type", "string")
                try:
                    if ptype == "integer":
                        # 浮点带小数部分不允许静默截断（3.9 → 3 会改变语义）
                        if isinstance(value, float) and not value.is_integer():
                            raise ValueError(f"参数 {pname} 期望整数，收到小数 {value!r}")
                        value = int(value)
                    elif ptype == "number":
                        value = float(value)
                    elif ptype == "boolean":
                        if isinstance(value, str):
                            low = value.strip().lower()
                            if low in ("1", "true", "yes", "on"):
                                value = True
                            elif low in ("0", "false", "no", "off"):
                                value = False
                            else:
                                # 未知布尔串不能静默变 False（如拼错的 "ture"）
                                raise ValueError(f"参数 {pname} 期望布尔值，收到 {value!r}")
                        else:
                            value = bool(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"参数 {pname} 期望 {ptype}，收到 {value!r}") from exc
                # enum / 范围 / 长度校验（spec 里声明了才查，向前兼容）
                if "enum" in spec and value not in spec["enum"]:
                    raise ValueError(f"参数 {pname} 必须是 {spec['enum']} 之一，收到 {value!r}")
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    if "min" in spec and value < spec["min"]:
                        raise ValueError(f"参数 {pname} 不能小于 {spec['min']}，收到 {value}")
                    if "max" in spec and value > spec["max"]:
                        raise ValueError(f"参数 {pname} 不能大于 {spec['max']}，收到 {value}")
                if "min_len" in spec and isinstance(value, (str, list, tuple, dict)) \
                        and len(value) < spec["min_len"]:
                    raise ValueError(f"参数 {pname} 长度不能小于 {spec['min_len']}")
                if "max_len" in spec and isinstance(value, (str, list, tuple, dict)) \
                        and len(value) > spec["max_len"]:
                    raise ValueError(f"参数 {pname} 长度不能大于 {spec['max_len']}")
                clean[pname] = value
            elif spec.get("required"):
                raise ValueError(f"缺少必填参数 {pname}")
            elif "default" in spec:
                clean[pname] = spec["default"]
        return clean

    def audit(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._audit)[-limit:]


class MonitoredQueue(queue.Queue):
    """带丢失统计的订阅队列；对外仍是普通 Queue，调用方 `.get()` 不变。"""

    def __init__(self, maxsize: int = 4000) -> None:
        super().__init__(maxsize=maxsize)
        self.dropped = 0        # 因队列满被丢弃的事件数
        self.published = 0      # 成功入队数
        self._stat_lock = threading.Lock()

    def note_drop(self) -> None:
        with self._stat_lock:
            self.dropped += 1

    def note_publish(self) -> None:
        with self._stat_lock:
            self.published += 1

    def stats(self) -> dict:
        with self._stat_lock:
            return {"size": self.qsize(), "maxsize": self.maxsize,
                    "dropped": self.dropped, "published": self.published}


class EventBus:
    """核心层向客户端广播事件（收到帧、状态变化、AI 输出）。

    每个订阅者拿到自己的 queue，避免 UI 线程被串口线程阻塞。慢消费者
    队列满时事件丢弃但仍计数，可通过 stats() 观测，不阻塞发布线程。
    """

    def __init__(self) -> None:
        self._subs: list[MonitoredQueue] = []
        self._lock = threading.RLock()

    def subscribe(self) -> MonitoredQueue:
        q = MonitoredQueue(maxsize=4000)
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
                q.note_publish()
            except queue.Full:
                q.note_drop()          # 丢事件留痕，但不阻塞发布方

    def stats(self) -> dict:
        """各订阅者队列积压/丢失快照（诊断用，不影响消费）。"""
        with self._lock:
            subs = list(self._subs)
        return {"subscribers": len(subs),
                "queues": [q.stats() for q in subs],
                "total_dropped": sum(q.stats()["dropped"] for q in subs)}
