"""安全回归：RPC 短读防护与非回环强制鉴权（P1）。

- 客户端声明 Content-Length 大于实际发送字节并提前断开（半关闭），
  即使已收到的片段是合法 JSON，也必须拒绝执行，不能进入命令总线。
- 绑定非回环地址（0.0.0.0）时无 token 必须拒绝启动；带 token 或显式
  allow_insecure_bind=True 才允许；回环地址行为保持向后兼容。
"""
import json
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
import rpc_server


def start(app, host="127.0.0.1", **kw):
    srv = rpc_server.serve(app, host=host, port=0, **kw)
    return srv, f"http://127.0.0.1:{srv.server_port}"


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    os.environ.pop("SERIAL_RPC_TOKEN", None)
    os.environ.pop("SERIAL_RPC_ALLOW_INSECURE_BIND", None)
    os.environ.pop("SERIAL_RPC_ALLOW_DANGEROUS", None)

    # ---- 1. 短读：声明长度 > 实际字节，且片段是合法 JSON ----
    app = App()
    srv, _ = start(app)
    try:
        body = b'{"command":"app.status"}'
        before = len(app.bus.audit(50))
        req = (b"POST /call HTTP/1.1\r\n"
               + f"Host: 127.0.0.1:{srv.server_port}\r\n".encode()
               + b"Content-Type: application/json\r\n"
               + f"Content-Length: {len(body) + 40}\r\n\r\n".encode() + body)
        with socket.create_connection(("127.0.0.1", srv.server_port), timeout=5) as s:
            s.sendall(req)
            s.shutdown(socket.SHUT_WR)          # 半关闭：服务端 read 将提前返回
            raw = b""
            while True:
                part = s.recv(65536)
                if not part:
                    break
                raw += part
        head = raw.split(b"\r\n")[0]
        status = int(head.split()[1])
        after = len(app.bus.audit(50))
        ck("短读返回 400", status == 400, head.decode("utf-8", "replace"))
        ck("短读未进入命令总线（审计无新增）", after == before,
           f"before={before} after={after}")
    finally:
        srv.shutdown()
        srv.server_close()

    # ---- 2. 非回环：无 token 拒绝启动 ----
    app2 = App()
    try:
        start(app2, host="0.0.0.0")
        ck("非回环无 token 被拒绝", False, "竟然启动了")
    except ValueError as exc:
        ck("非回环无 token 被拒绝", "token" in str(exc), str(exc))
    except OSError as exc:
        # 理论上应先抛 ValueError；若环境不允许绑定也记录在案
        ck("非回环无 token 被拒绝", False, f"OSError={exc}")

    # ---- 3. 非回环带 token：允许启动且强制鉴权 ----
    app3 = App()
    srv3, base3 = start(app3, host="0.0.0.0", token="secret123")
    try:
        import urllib.request
        import urllib.error
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            opener.open(base3 + "/health", timeout=5)
            ck("非回环带 token：无凭据被拒", False, "无 token 竟然访问成功")
        except urllib.error.HTTPError as exc:
            ck("非回环带 token：无凭据被拒", exc.code == 401, str(exc.code))
        req_ok = urllib.request.Request(base3 + "/health",
                                        headers={"X-RPC-Token": "secret123"})
        with opener.open(req_ok, timeout=5) as resp:
            ck("非回环带 token：正确凭据可访问", resp.status == 200, str(resp.status))
    finally:
        srv3.shutdown()
        srv3.server_close()

    # ---- 4. 显式逃生开关 ----
    app4 = App()
    srv4, _ = start(app4, host="0.0.0.0", allow_insecure_bind=True)
    try:
        ck("显式 allow_insecure_bind 可启动", True)
    finally:
        srv4.shutdown()
        srv4.server_close()

    # ---- 5. 回环无 token 保持兼容 ----
    app5 = App()
    srv5, base5 = start(app5)
    try:
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(base5 + "/health", timeout=5) as resp:
            ck("回环无 token 向后兼容", resp.status == 200, str(resp.status))
    finally:
        srv5.shutdown()
        srv5.server_close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
