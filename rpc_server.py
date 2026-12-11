"""HTTP JSON 控制端点（比 MCP 更适合被脚本 / Agent 直接 curl）。

    GET  /health      → 存活与命令数
    GET  /commands    → 全部命令与参数 schema
    GET  /audit       → 最近审计日志
    POST /call        → {"command": "frames.tail", "args": {"n": 5}, "allow_dangerous": false}

只监听 127.0.0.1。所有调用以 source="agent" 记入审计，谁发了什么都能追溯。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from core.app import App


def serve(app: App, host: str = "127.0.0.1", port: int = 8766,
          token: str = "") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "SerialDebugRPC/0.1"

        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path in ("/health", "/"):
                self._send(200, {"ok": True, "commands": len(app.bus.names()),
                                 "serial_open": app.serial.is_open})
            elif path == "/commands":
                self._send(200, {"ok": True, "commands": app.bus.specs()})
            elif path == "/audit":
                self._send(200, {"ok": True, "audit": app.bus.audit(50)})
            else:
                self._send(404, {"ok": False, "error": f"未知路径 {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path != "/call":
                self._send(404, {"ok": False, "error": f"未知路径 {path}"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw or b"{}")
            except json.JSONDecodeError as exc:
                self._send(400, {"ok": False, "error": f"请求体不是合法 JSON: {exc}"})
                return
            if token and payload.get("token") != token:
                self._send(401, {"ok": False, "error": "token 不正确"})
                return
            command = payload.get("command")
            if not command:
                self._send(400, {"ok": False, "error": "缺少 command 字段"})
                return
            result = app.bus.call(
                command,
                payload.get("args") or {},
                source="agent",
                allow_dangerous=bool(payload.get("allow_dangerous")),
            )
            self._send(200, result)

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, name="rpc-server", daemon=True)
    thread.start()
    app.events.publish({"type": "rpc", "state": "listening",
                        "address": f"http://{host}:{port}"})
    return server
