"""把命令表转成大模型的工具描述。"""

from __future__ import annotations

from core.bus import CommandBus


def build_tools(bus: CommandBus, allow_dangerous: bool = False,
                exclude_capabilities: tuple[str, ...] = ()) -> list[dict]:
    """给 AI 的工具列表。默认可排除 persistent/destructive 能力，
    让模型看不到这些工具；真正的强制点在 CommandBus.call()。"""
    return bus.openai_tools(allow_dangerous=allow_dangerous,
                            exclude_capabilities=exclude_capabilities)
