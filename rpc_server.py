"""HTTP JSON 控制端点（比 MCP 更适合被脚本 / Agent 直接 curl）。

    GET  /health      → 存活与命令数
    GET  /commands    → 全部命令与参数 schema
    GET  /audit       → 最近审计日志
    POST /call        → {"command": "frames.tail", "args": {"n": 5}, "allow_dangerous": false}

默认只监听 127.0.0.1。所有调用以 source="agent" 记入审计，来源 IP 一并记录。

鉴权（可选，向后兼容本机脚本）：
- 设置 token 后，所有端点（含 GET）都需要 X-RPC-Token 请求头或 ?token= 查询参数；
  POST 也接受 JSON 体里的 token 字段。未设置 token 时全部放行，保持历史行为。
- token 来自 serve(token=...) 或环境变量 SERIAL_RPC_TOKEN。
危险操作双授权：客户端 allow_dangerous=true 且服务端 dangerous_enabled 才放行；
服务端开关由 serve(dangerous_enabled=...) 或 SERIAL_RPC_ALLOW_DANGEROUS=0/1 控制，
默认 True 以兼容现有脚本；设为 False 后，客户端无法仅凭 allow_dangerous 取得权限。
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from core.app import App

MAX_BODY = 1 * 1024 * 1024          # 请求体上限 1 MB，挡住超大 payload


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def serve(app: App, host: str = "127.0.0.1", port: int = 8766,
          token: str = "", dangerous_enabled: bool | None = None) -> ThreadingHTTPServer:
    # 环境变量兜底：显式参数 > 环境变量 > 默认
    if not token:
        token = os.environ.get("SERIAL_RPC_TOKEN", "") or ""
    if dangerous_enabled is None:
        dangerous_enabled = _env_bool("SERIAL_RPC_ALLOW_DANGEROUS", True)

    class Handler(BaseHTTPRequestHandler):
        server_version = "SerialDebugRPC/0.2"

        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self, query_token: str = "", body_token: str = "") -> bool:
            """未配置 token 时放行；配置后必须匹配请求头 / 查询参数 / JSON 体之一。"""
            if not token:
                return True
            supplied = (self.headers.get("X-RPC-Token") or query_token or body_token)
            return supplied == token

        def _query_token(self) -> str:
            from urllib.parse import parse_qs, urlsplit
            try:
                return (parse_qs(urlsplit(self.path).query).get("token") or [""])[0]
            except Exception:  # noqa: BLE001 - 畸形 URL 不应 500
                return ""

        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized(query_token=self._query_token()):
                self._send(401, {"ok": False, "error": "token 不正确"})
                return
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
            query_token = self._query_token()
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._send(413, {"ok": False, "error": f"请求体超过 {MAX_BODY} 字节上限"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw or b"{}")
            except json.JSONDecodeError as exc:
                self._send(400, {"ok": False, "error": f"请求体不是合法 JSON: {exc}"})
                return
            if not self._authorized(query_token=query_token,
                                    body_token=str(payload.get("token", "") or "")):
                self._send(401, {"ok": False, "error": "token 不正确"})
                return
            path = self.path.split("?")[0]
            if path != "/call":
                self._send(404, {"ok": False, "error": f"未知路径 {path}"})
                return
            command = payload.get("command")
            if not command:
                self._send(400, {"ok": False, "error": "缺少 command 字段"})
                return
            # 危险操作双授权：客户端请求 + 服务端开关。服务端关闭时可否掉客户端提权。
            want_danger = bool(payload.get("allow_dangerous"))
            allow_danger = want_danger and bool(dangerous_enabled)
            if want_danger and not allow_danger:
                self._send(403, {"ok": False,
                                 "error": "服务端已禁用危险操作（SERIAL_RPC_ALLOW_DANGEROUS=0）"})
                return
            client = self.client_address[0] if self.client_address else "?"
            result = app.bus.call(
                command,
                payload.get("args") or {},
                source=f"agent:{client}",
                allow_dangerous=allow_danger,
            )
            self._send(200, result)

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, name="rpc-server", daemon=True)
    thread.start()
    app.events.publish({"type": "rpc", "state": "listening",
                        "address": f"http://{host}:{port}",
                        "auth": bool(token), "dangerous": bool(dangerous_enabled)})
    return server
