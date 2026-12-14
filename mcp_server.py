"""MCP 服务端：把同一张命令表暴露给外部 Agent（WorkBuddy / Claude / Cursor）。

必须跑在应用进程内 —— 串口是独占资源，另起进程去开同一个 COM 口会和界面冲突。
"""

from __future__ import annotations

import json
import threading
from typing import Any

from core.app import App


def build(app: App):
    from fastmcp import FastMCP

    mcp = FastMCP("serial-debug")

    @mcp.tool()
    def serial_list_commands() -> str:
        """列出本程序支持的全部命令及其参数 schema 和风险等级。"""
        return json.dumps(app.bus.specs(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def serial_call(command: str, args_json: str = "{}") -> str:
        """调用一条命令。args_json 是 JSON 对象字符串。

        常用：port.open / port.status / send / frames.tail / frames.capture /
        script.create / script.update / script.validate / script.activate / app.status
        """
        try:
            args: dict[str, Any] = json.loads(args_json) if args_json.strip() else {}
        except json.JSONDecodeError as exc:
            return json.dumps({"ok": False, "error": f"args_json 不是合法 JSON: {exc}"},
                              ensure_ascii=False)
        result = app.bus.call(command, args, source="mcp", allow_dangerous=False)
        return json.dumps(result, ensure_ascii=False)

    @mcp.tool()
    def serial_snapshot(frames: int = 10) -> str:
        """一次性拿到当前状态和最近若干帧，作为观察起点。"""
        # bus.call 失败时返回的是 {ok:false, error}，没有 "result" 键；
        # 直接 [result] 解包会 KeyError 崩掉 MCP 工具，外部 Agent 拿不到结构化错误。
        payload: dict[str, Any] = {"ok": True}
        for key, command, args in (
            ("status", "app.status", {}),
            ("frames", "frames.tail", {"n": frames}),
        ):
            result = app.bus.call(command, args, source="mcp")
            if not result.get("ok"):
                payload = {"ok": False, "error": f"{command} 失败: {result.get('error', '')}",
                           "failed_command": command}
                break
            payload[key] = result["result"]
        return json.dumps(payload, ensure_ascii=False)

    return mcp


def serve(app: App, host: str = "127.0.0.1", port: int = 8765,
          block: bool = False) -> threading.Thread | None:
    """在后台线程里启动 MCP 服务。返回线程对象，block=True 时直接阻塞。"""
    mcp = build(app)

    def run() -> None:
        last_error: Exception | None = None
        for transport in ("http", "streamable-http", "sse"):
            try:
                app.events.publish({"type": "mcp", "state": "starting",
                                    "address": f"http://{host}:{port}/mcp", "transport": transport})
                mcp.run(transport=transport, host=host, port=port, show_banner=False)
                return
            except TypeError:
                # 不同版本的 fastmcp 参数名不一致，退化为最少参数
                try:
                    mcp.run(transport=transport)
                    return
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
            except Exception as exc:  # noqa: BLE001 - 传输方式不被支持时换下一种
                last_error = exc
        app.events.publish({"type": "mcp", "state": "failed",
                            "message": f"MCP 启动失败: {last_error}"})

    thread = threading.Thread(target=run, name="mcp-server", daemon=True)
    thread.start()
    if block:
        thread.join()
        return None
    return thread
