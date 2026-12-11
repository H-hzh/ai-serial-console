"""把命令表转成大模型的工具描述。"""

from __future__ import annotations

from core.bus import CommandBus


def build_tools(bus: CommandBus, allow_dangerous: bool = False) -> list[dict]:
    return bus.openai_tools(allow_dangerous=allow_dangerous)


def build_tool_index(bus: CommandBus) -> dict[str, dict]:
    return {spec["name"]: spec for spec in bus.specs()}
