"""内置 AI 代理：OpenAI 兼容协议的 tool calling 循环。

兼容 MiMo / DeepSeek 等任何提供 /v1/chat/completions 的服务：
    OPENAI_BASE_URL=https://api.deepseek.com/v1
    OPENAI_API_KEY=sk-...
    OPENAI_MODEL=deepseek-chat
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from core.bus import AI_FORBIDDEN_CAPABILITIES, CommandBus

from .prompt import SYSTEM_PROMPT
from .tools import build_tools

MAX_TOOL_ROUNDS = 8

_SCENARIO_INTENT = {
    "scenario.save": ("保存", "存储"),
    "scenario.run": ("执行", "运行", "启动"),
    "scenario.delete": ("删除", "移除"),
    "scenario.stop": ("停止", "终止", "中止"),
}


_NEGATIONS = (
    "不要", "不用", "不需", "不需要", "无需", "别", "勿", "莫", "暂不", "禁止",
    "不想", "不能", "不会", "不可", "未能", "没有授权", "未授权", "未经授权",
    "尚未授权", "没有", "未", "不",
)
# 动作词后接这些成分时是描述/名词（"运行时"、"执行器"、"保存的文件"），不是祈使指令
_NON_IMPERATIVE = (
    "时", "中", "后", "前", "的", "了", "过", "着", "器", "日志", "情况",
    "结果", "状态", "报错", "错误", "失败", "成功", "速度", "时间", "环境",
    "模式", "参数", "配置", "记录", "文件", "机制", "详情", "内容", "说明",
    "示例", "脚本", "命令", "功能", "方式", "方法",
)
_CLAUSE_SPLIT = re.compile(r"[，,。；;！!？?\n、]")


# write_once 命令的动作词：本轮用户消息要出现明确的"发送/写入"意图才放行。
# 未列出的 write_once 命令用回退词表；fail closed。
_WRITE_ONCE_INTENT = {
    "send": ("发送", "下发", "写入", "发一帧", "发一下", "发出"),
    "query": ("查询", "请求", "读一下", "读一帧", "读到"),
    "port.open": ("打开", "开启", "连接", "开串口"),
    "link.connect": ("连接", "建立", "接入"),
    "framing.set": ("设置", "设为", "改成", "配置"),
    "script.activate": ("激活", "启用", "应用"),
    "frames.replay": ("重放", "回放", "重发"),
}
_WRITE_ONCE_FALLBACK = ("发送", "下发", "写入", "执行", "运行", "启动",
                       "打开", "连接", "设置", "激活", "应用", "发送一帧")


def _has_explicit_intent(actions: tuple[str, ...], text: str) -> bool:
    """分句 + 否定窗口 + 非祈使后缀判定。任一句出现未否定的动作词即放行。"""
    for clause in _CLAUSE_SPLIT.split(text):
        for action in actions:
            start = 0
            while True:
                idx = clause.find(action, start)
                if idx < 0:
                    break
                start = idx + len(action)
                if any(neg in clause[:idx] for neg in _NEGATIONS):
                    continue
                tail = clause[start:]
                if any(tail.startswith(x) for x in _NON_IMPERATIVE):
                    continue
                return True
    return False


def _scenario_intent_allowed(command: str, message: str) -> bool:
    """Fail closed: scenario mutations/execution need explicit intent in this turn."""
    actions = _SCENARIO_INTENT.get(command)
    if actions is None:
        return True
    return _has_explicit_intent(actions, str(message or "").lower())


def _ai_write_intent_allowed(command: str, message: str) -> bool:
    """write_once 命令：本轮消息需有明确写意图。用于把意图结果传给总线闸门。"""
    actions = _WRITE_ONCE_INTENT.get(command, _WRITE_ONCE_FALLBACK)
    return _has_explicit_intent(actions, str(message or "").lower())


@dataclass
class LLMConfig:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = 0.2
    max_rounds: int = MAX_TOOL_ROUNDS
    allow_dangerous: bool = False
    history_limit: int = 24

    @classmethod
    def from_env(cls) -> "LLMConfig":
        return cls(
            base_url=os.environ.get("OPENAI_BASE_URL", ""),
            api_key=os.environ.get("OPENAI_API_KEY", ""),
            model=os.environ.get("OPENAI_MODEL", ""),
            allow_dangerous=os.environ.get("SERIPORT_AI_ALLOW_DANGEROUS", "") == "1",
        )

    def ready(self) -> bool:
        return bool(self.api_key and self.model)

    def public(self) -> dict:
        """给界面用的配置快照，绝不回传 api_key 明文。"""
        return {
            "base_url": self.base_url or "(默认 https://api.openai.com/v1)",
            "model": self.model,
            "api_key_set": bool(self.api_key),
            "allow_dangerous": self.allow_dangerous,
        }


@dataclass
class AgentResult:
    reply: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    rounds: int = 0
    elapsed_ms: int = 0
    error: str | None = None


class AgentLoop:
    def __init__(self, bus: CommandBus, config: LLMConfig | None = None,
                 on_event: Callable[[dict], None] | None = None) -> None:
        self.bus = bus
        self.config = config or LLMConfig.from_env()
        self.on_event = on_event or (lambda e: None)
        self.history: list[dict] = []

    # ---------- 对外 ----------
    def ask(self, message: str) -> AgentResult:
        started = time.time()
        if not self.config.ready():
            return AgentResult(
                error="未配置模型：需要 api_key 与 model（可用环境变量 OPENAI_API_KEY / OPENAI_MODEL）"
            )
        try:
            from openai import OpenAI
        except ImportError:
            return AgentResult(error="未安装 openai SDK：pip install openai")

        client = OpenAI(
            api_key=self.config.api_key,
            base_url=self.config.base_url or None,
        )
        tools = build_tools(self.bus, allow_dangerous=self.config.allow_dangerous,
                            exclude_capabilities=AI_FORBIDDEN_CAPABILITIES)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(self.history[-self.config.history_limit:])
        messages.append({"role": "user", "content": message})

        calls: list[dict] = []
        for round_no in range(1, self.config.max_rounds + 1):
            try:
                resp = client.chat.completions.create(
                    model=self.config.model,
                    messages=messages,
                    tools=tools,
                    temperature=self.config.temperature,
                )
            except Exception as exc:  # noqa: BLE001 - 网络/额度/鉴权错误统一回报
                self.on_event({"type": "ai_error", "message": str(exc)})
                return AgentResult(error=f"模型调用失败: {exc}",
                                   rounds=round_no - 1,
                                   elapsed_ms=int((time.time() - started) * 1000))

            # 限流 / 内容审查 / 异常响应可能返回空 choices 或非列表，
            # 直接 choices[0] 会 IndexError/TypeError。这里转成结构化错误回报。
            choices = getattr(resp, "choices", None)
            if not isinstance(choices, list) or not choices:
                self.on_event({"type": "ai_error", "message": "模型返回空 choices"})
                return AgentResult(error="模型返回空响应（choices 为空），请稍后重试或换模型",
                                   rounds=round_no - 1,
                                   elapsed_ms=int((time.time() - started) * 1000))
            msg = getattr(choices[0], "message", None)
            if msg is None:
                self.on_event({"type": "ai_error", "message": "模型响应缺少 message"})
                return AgentResult(error="模型响应缺少 message 字段",
                                   rounds=round_no - 1,
                                   elapsed_ms=int((time.time() - started) * 1000))
            tool_calls = getattr(msg, "tool_calls", None)
            if not tool_calls:
                text = msg.content or ""
                self.history.extend([{"role": "user", "content": message},
                                     {"role": "assistant", "content": text}])
                return AgentResult(reply=text, tool_calls=calls, rounds=round_no,
                                   elapsed_ms=int((time.time() - started) * 1000))

            messages.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                    for tc in tool_calls
                ],
            })
            for tc in tool_calls:
                name = tc.function.name
                raw_args = tc.function.arguments or "{}"
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    args = {}
                # 能力闸门（AI 侧第一道；CommandBus.call 是强制第二道）。
                # 模型可能幻觉出未暴露的工具名，这里按命令真实 capability 兜住。
                try:
                    capability = self.bus.get(name).capability
                except KeyError:
                    result = {"ok": False, "command": name,
                              "error": f"未知命令: {name}"}
                    calls.append({"name": name, "args": args, "ok": False,
                                  "elapsed_ms": 0})
                    self.on_event({"type": "ai_tool", "name": name, "args": args,
                                   "ok": False})
                    messages.append({"role": "tool", "tool_call_id": tc.id,
                                     "content": json.dumps(result, ensure_ascii=False)})
                    continue

                if capability in AI_FORBIDDEN_CAPABILITIES:
                    result = {
                        "ok": False, "command": name,
                        "error": (f"命令 {name} 属于 {capability} 能力，AI 不得直接调用；"
                                  "如需执行请在界面手动操作。"),
                    }
                elif not _scenario_intent_allowed(name, message):
                    result = {
                        "ok": False,
                        "command": name,
                        "error": ("本轮用户消息没有明确授权该场景操作；"
                                  "请先向用户展示方案，并等待其明确要求保存、执行、删除或停止。"),
                    }
                else:
                    # write_once 需本轮明确写意图；总线据此放行/拒绝。
                    ai_intent = (capability == "write_once"
                                 and _ai_write_intent_allowed(name, message))
                    result = self.bus.call(name, args, source="ai",
                                           allow_dangerous=self.config.allow_dangerous,
                                           ai_intent=ai_intent)
                calls.append({"name": name, "args": args, "ok": result.get("ok"),
                              "elapsed_ms": result.get("elapsed_ms")})
                self.on_event({"type": "ai_tool", "name": name, "args": args, "ok": result.get("ok")})
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False)[:8000],
                })

        return AgentResult(
            reply="已达到工具调用轮数上限，先停在这里。可以让我继续。",
            tool_calls=calls, rounds=self.config.max_rounds,
            elapsed_ms=int((time.time() - started) * 1000),
        )

    def reset(self) -> None:
        self.history.clear()
