"""HTTP JSON 控制端点（比 MCP 更适合被脚本 / Agent 直接 curl）。

    GET  /health      → 存活与命令数
    GET  /commands    → 全部命令与参数 schema
    GET  /audit       → 最近审计日志
    POST /call        → {"command": "frames.tail", "args": {"n": 5}, "allow_dangerous": false}

默认只监听 127.0.0.1。所有调用以 source="agent" 记入审计，来源 IP 一并记录。

鉴权（可选，向后兼容本机脚本）：
- 设置 token 后，所有端点（含 GET）都需要 X-RPC-Token 请求头，
  POST 也接受 JSON 体里的 token 字段；**禁止 ?token= URL 查询参数**
  （查询串会进日志/浏览器历史）。未设置 token 时全部放行，保持历史行为。
- token 来自 serve(token=...) 或环境变量 SERIAL_RPC_TOKEN。
- 单 IP 连续 token 错误 10 次后拒绝 5 分钟，防止本地爆破。

危险操作双授权：客户端 allow_dangerous=true 且服务端 dangerous_enabled 才放行；
服务端开关由 serve(dangerous_enabled=...) 或 SERIAL_RPC_ALLOW_DANGEROUS=0/1 控制，
**默认 False（安全默认）**；需要旧行为时显式传 --rpc-allow-danger 或设 =1。

请求边界：1 MB 请求体、POST 必须带合法 Content-Length、实际读取字节数必须
与 Content-Length 相等、JSON 必须是对象、10 秒读超时、最多 8 个并发调用；
超限分别返回 400/411/413/408/429。

监听安全：非回环地址（如 0.0.0.0）必须配置 token 才允许启动，避免局域网
未鉴权访问普通命令与数据；确需裸监听时显式传 allow_insecure_bind=True
或设 SERIAL_RPC_ALLOW_INSECURE_BIND=1。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from core.app import App

MAX_BODY = 1 * 1024 * 1024          # 请求体上限 1 MB，挡住超大 payload
MAX_CONCURRENT = 8                  # 同时执行的最大命令数，防止并发打爆资源
READ_TIMEOUT_S = 10                 # 单次请求读取超时
MAX_BAD_TOKEN = 10                  # 单 IP 连续 token 错误上限
BAD_TOKEN_WINDOW_S = 300            # 触发上限后的拒绝时长
# 会长时间持槽的命令（等帧/等应答）：用独立信号量，避免慢请求打满主 gate
# 让普通命令全部 429。慢命令自身也有上限，防止无限堆积。
SLOW_COMMANDS = frozenset({"frames.capture", "query"})
MAX_SLOW_CONCURRENT = 4
MAX_BAD_IPS = 256                   # bad_tokens 字典上限，超出清最旧，防无界增长


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def serve(app: App, host: str = "127.0.0.1", port: int = 8766,
          token: str = "", dangerous_enabled: bool | None = None,
          allow_insecure_bind: bool | None = None) -> ThreadingHTTPServer:
    # 环境变量兜底：显式参数 > 环境变量 > 默认（危险操作默认关闭）
    if not token:
        token = os.environ.get("SERIAL_RPC_TOKEN", "") or ""
    if dangerous_enabled is None:
        dangerous_enabled = _env_bool("SERIAL_RPC_ALLOW_DANGEROUS", False)
    is_loopback = host in ("127.0.0.1", "localhost", "::1", "")
    if not is_loopback and not token:
        if allow_insecure_bind is None:
            allow_insecure_bind = _env_bool("SERIAL_RPC_ALLOW_INSECURE_BIND", False)
        if not allow_insecure_bind:
            raise ValueError(
                f"RPC 绑定非回环地址 {host} 时必须配置 token（--rpc-token 或 "
                f"SERIAL_RPC_TOKEN）；确需裸监听请显式传 allow_insecure_bind=True")

    gate = threading.BoundedSemaphore(MAX_CONCURRENT)
    slow_gate = threading.BoundedSemaphore(MAX_SLOW_CONCURRENT)
    bad_tokens: dict[str, tuple[int, float]] = {}   # ip -> (连续错误数, 拒绝截止 monotonic)
    bad_lock = threading.Lock()

    def _prune_bad_tokens(now: float) -> None:
        """清理已过期的封禁项并限制字典规模（在 bad_lock 内调用）。"""
        for ip in [ip for ip, (_, until) in bad_tokens.items() if until and now >= until]:
            bad_tokens.pop(ip, None)
        while len(bad_tokens) > MAX_BAD_IPS:
            bad_tokens.pop(next(iter(bad_tokens)))

    class Handler(BaseHTTPRequestHandler):
        server_version = "SerialDebugRPC/0.3"

        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                self.close_connection = True

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else "?"

        def _query_token(self) -> str:
            from urllib.parse import parse_qs, urlsplit
            try:
                return (parse_qs(urlsplit(self.path).query).get("token") or [""])[0]
            except Exception:  # noqa: BLE001 - 畸形 URL 不应 500
                return ""

        def _url_token_rejected(self) -> bool:
            """URL 查询参数里的 token 一律拒绝（避免泄漏到日志与历史）。"""
            if not self._query_token():
                return False
            self._send(401, {"ok": False,
                             "error": "禁止通过 URL 查询参数传递 token，请使用 X-RPC-Token 请求头"})
            return True

        def _authorized(self, body_token: str = "") -> tuple[bool, int, str]:
            """返回 (通过?, HTTP 状态码, 错误说明)；未配置 token 时放行。"""
            if not token:
                return True, 200, ""
            ip = self._client_ip()
            now = time.monotonic()
            with bad_lock:
                _prune_bad_tokens(now)
                count, blocked_until = bad_tokens.get(ip, (0, 0.0))
                if blocked_until and now < blocked_until:
                    return False, 429, "token 错误次数过多，请稍后再试"
                if blocked_until and now >= blocked_until:
                    bad_tokens.pop(ip, None)
                    count = 0
            supplied = self.headers.get("X-RPC-Token") or body_token
            if supplied and supplied == token:
                with bad_lock:
                    bad_tokens.pop(ip, None)
                return True, 200, ""
            with bad_lock:
                count = bad_tokens.get(ip, (0, 0.0))[0] + 1
                bad_tokens[ip] = (count, now + BAD_TOKEN_WINDOW_S
                                  if count >= MAX_BAD_TOKEN else 0.0)
            return False, 401, "token 不正确"

        def do_GET(self) -> None:  # noqa: N802
            if self._url_token_rejected():
                return
            ok, code, err = self._authorized()
            if not ok:
                self._send(code, {"ok": False, "error": err})
                return
            path = self.path.split("?")[0]
            if path in ("/health", "/"):
                self._send(200, {"ok": True, "commands": len(app.bus.names()),
                                 "serial_open": app.serial.is_open,
                                 "dangerous": bool(dangerous_enabled)})
            elif path == "/commands":
                self._send(200, {"ok": True, "commands": app.bus.specs()})
            elif path == "/audit":
                self._send(200, {"ok": True, "audit": app.bus.audit(50)})
            else:
                self._send(404, {"ok": False, "error": f"未知路径 {path}"})

        def do_POST(self) -> None:  # noqa: N802
            if self._url_token_rejected():
                return
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                self._send(411, {"ok": False, "error": "POST 必须提供 Content-Length"})
                return
            try:
                length = int(raw_length)
            except (TypeError, ValueError):
                self._send(400, {"ok": False, "error": "Content-Length 不是合法整数"})
                return
            if length < 0:
                self._send(400, {"ok": False, "error": "Content-Length 不能为负数"})
                return
            if length > MAX_BODY:
                self._send(413, {"ok": False, "error": f"请求体超过 {MAX_BODY} 字节上限"})
                return
            self.connection.settimeout(READ_TIMEOUT_S)
            try:
                raw = self.rfile.read(length)
            except socket.timeout:
                self._send(408, {"ok": False, "error": "读取请求体超时"})
                return
            # 短读防护：客户端提前断开时 read() 可能少于 Content-Length。
            # 若已收到的片段恰好是合法 JSON，原来是继续执行；这里必须先拒绝。
            if len(raw) != length:
                self._send(400, {"ok": False,
                                 "error": f"请求体不完整：声明 {length} 字节，实际读取 {len(raw)} 字节"})
                return
            try:
                payload = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._send(400, {"ok": False, "error": f"请求体不是合法 JSON: {exc}"})
                return
            if not isinstance(payload, dict):
                self._send(400, {"ok": False, "error": "JSON 请求体必须是对象"})
                return
            ok, code, err = self._authorized(str(payload.get("token", "") or ""))
            if not ok:
                self._send(code, {"ok": False, "error": err})
                return
            path = self.path.split("?")[0]
            if path != "/call":
                self._send(404, {"ok": False, "error": f"未知路径 {path}"})
                return
            command = payload.get("command")
            if not command:
                self._send(400, {"ok": False, "error": "缺少 command 字段"})
                return
            args = payload.get("args", {})
            if args is None:
                args = {}
            if not isinstance(args, dict):
                self._send(400, {"ok": False, "error": "args 必须是对象"})
                return
            # 危险操作双授权：客户端请求 + 服务端开关。服务端关闭时可否掉客户端提权。
            want_danger = bool(payload.get("allow_dangerous"))
            allow_danger = want_danger and bool(dangerous_enabled)
            if want_danger and not allow_danger:
                self._send(403, {"ok": False,
                                 "error": "服务端已禁用危险操作（需 --rpc-allow-danger 或 SERIAL_RPC_ALLOW_DANGEROUS=1）"})
                return
            client = self._client_ip()
            # 慢命令（等帧/等应答）用独立槽位，避免 long-poll 打满主 gate
            # 让普通命令全部 429；两条通道各自有上限。
            slow = command in SLOW_COMMANDS
            used_gate = slow_gate if slow else gate
            limit = MAX_SLOW_CONCURRENT if slow else MAX_CONCURRENT
            if not used_gate.acquire(blocking=False):
                self._send(429, {"ok": False,
                                 "error": f"并发请求超过 {limit} 上限，请稍后重试"})
                return
            try:
                result = app.bus.call(command, args, source=f"agent:{client}",
                                      allow_dangerous=allow_danger)
            finally:
                used_gate.release()
            self._send(200, result)

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, name="rpc-server", daemon=True)
    thread.start()
    app.events.publish({"type": "rpc", "state": "listening",
                        "address": f"http://{host}:{port}",
                        "auth": bool(token), "dangerous": bool(dangerous_enabled)})
    if host not in ("127.0.0.1", "localhost", "::1"):
        app.events.publish({"type": "rpc", "state": "warning",
                            "message": f"RPC 绑定非回环地址 {host}，请确认网络边界"})
    return server
