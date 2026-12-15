"""把命令表转成大模型的工具描述。"""

from __future__ import annotations

from core.bus import CommandBus


def build_tools(bus: CommandBus, allow_dangerous: bool = False) -> list[dict]:
    return bus.openai_tools(allow_dangerous=allow_dangerous)
