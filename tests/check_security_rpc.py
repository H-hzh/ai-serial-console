"""安全回归：HTTP RPC 鉴权、危险操作默认策略与请求边界（P0/P1）。

覆盖：
- 未配置 token 时普通命令保持向后兼容（本机脚本无凭据可调）
- 危险操作服务端默认禁用；显式 dangerous_enabled=True 仍兼容旧脚本
- 配置 token 后 GET（含 /audit）与 POST 都要求鉴权
- X-RPC-Token 头 / JSON 体 token 可通过；?token= URL 参数被拒（防日志泄漏）
- 单 IP token 连续错误 10 次后 429 限流
- 请求边界：无/非法/负数 Content-Length、非对象 JSON、args 非对象、并发上限
- 请求体超过上限返回 413；来源 IP 记入审计
"""
import concurrent.futures
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
from core.bus import Command
import rpc_server

# 强制本地直连，避免系统代理干扰
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(base, path, method="GET", payload=None, headers=None):
    data = None
    hdr = {"Content-Type": "application/json"}
    hdr.update(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers=hdr, method=method)
    try:
        with _OPENER.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def raw_request(port, method, path, body=None, headers=None):
    """用裸 socket 手工构造请求，避免 http.client 自动补 Content-Length。"""
    hdr = {"Host": f"127.0.0.1:{port}", "Connection": "close",
           "Content-Type": "application/json"}
    hdr.update(headers or {})
    lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in hdr.items()]
    payload = body or b""
    chunked = any(k.lower() == "transfer-encoding" for k in hdr)
    has_length = any(k.lower() == "content-length" for k in hdr)
    if body is not None and not chunked and not has_length:
        lines.append(f"Content-Length: {len(payload)}")
    req = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + payload
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(req)
        chunks = []
        while True:
            part = sock.recv(65536)
            if not part:
                break
            chunks.append(part)
    raw = b"".join(chunks)
    head, _, resp_body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n")[0].split()[1])
    try:
        out = json.loads(resp_body.decode("utf-8")) if resp_body else {}
    except ValueError:
        out = {"raw": resp_body.decode("utf-8", "replace")}
    return status, out


def start(app, **kw):
    srv = rpc_server.serve(app, host="127.0.0.1", port=0, **kw)
    return srv, f"http://127.0.0.1:{srv.server_port}"


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 场景1：无 token（兼容） ----
    os.environ.pop("SERIAL_RPC_TOKEN", None)
    os.environ.pop("SERIAL_RPC_ALLOW_DANGEROUS", None)
    app1 = App()
    srv1, base1 = start(app1)
    try:
        code, out = request(base1, "/health")
        ck("无 token 时 /health 放行", code == 200 and out.get("ok"))
        code, out = request(base1, "/call", "POST", {"command": "app.status"})
        ck("无 token 时 /call 放行", code == 200 and out.get("ok"))
        code, out = request(base1, "/call", "POST",
                            {"command": "frames.clear", "allow_dangerous": True})
        ck("危险操作默认禁用（客户端提权无效）", code == 403 and not out.get("ok"),
           str((code, out))[:120])
        code, out = request(base1, "/health")
        ck("/health 暴露 dangerous=false 默认状态", out.get("dangerous") is False,
           str(out)[:120])
    finally:
        srv1.shutdown(); srv1.server_close()

    # ---- 场景1b：显式开启危险操作的兼容路径 ----
    app1b = App()
    srv1b, base1b = start(app1b, dangerous_enabled=True)
    try:
        code, out = request(base1b, "/call", "POST",
                            {"command": "frames.clear", "allow_dangerous": True})
        ck("显式开启后危险操作兼容旧脚本", code == 200 and out.get("ok"), str(out)[:120])
    finally:
        srv1b.shutdown(); srv1b.server_close()

    # ---- 场景2：配置 token ----
    app2 = App()
    srv2, base2 = start(app2, token="secret123")
    try:
        code, out = request(base2, "/health")
        ck("有 token 时 /health 未鉴权被拒", code == 401, str(code))
        code, out = request(base2, "/audit")
        ck("有 token 时 /audit 未鉴权被拒", code == 401, str(code))
        code, out = request(base2, "/call", "POST", {"command": "app.status"})
        ck("有 token 时 /call 未鉴权被拒", code == 401, str(code))

        code, out = request(base2, "/health", headers={"X-RPC-Token": "secret123"})
        ck("X-RPC-Token 头鉴权通过", code == 200 and out.get("ok"))
        code, out = request(base2, "/audit?token=secret123")
        ck("?token= 查询参数被拒（防 URL 泄漏）", code == 401, str(code))
        code, out = request(base2, "/call?token=secret123", "POST",
                            {"command": "app.status"})
        ck("POST 查询参数 token 也被拒", code == 401, str(code))
        code, out = request(base2, "/call", "POST",
                            {"command": "app.status", "token": "secret123"})
        ck("JSON 体 token 鉴权通过", code == 200 and out.get("ok"))
        code, out = request(base2, "/health", headers={"X-RPC-Token": "wrong"})
        ck("错误 token 被拒", code == 401)
    finally:
        srv2.shutdown(); srv2.server_close()

    # ---- 场景3：服务端禁用危险操作（显式参数） ----
    app3 = App()
    srv3, base3 = start(app3, dangerous_enabled=False)
    try:
        code, out = request(base3, "/call", "POST",
                            {"command": "frames.clear", "allow_dangerous": True})
        ck("服务端禁用危险操作时 403", code == 403 and not out.get("ok"), str((code, out))[:120])
        code, out = request(base3, "/call", "POST", {"command": "app.status"})
        ck("禁用危险操作不影响普通命令", code == 200 and out.get("ok"))
    finally:
        srv3.shutdown(); srv3.server_close()

    # ---- 场景4：请求体与 JSON 边界 ----
    app4 = App()
    srv4, base4 = start(app4)
    try:
        port = srv4.server_port
        # Send only the oversized Content-Length header. The server is required
        # to reject it before reading a body, so sending 1MB can race its close
        # and cause a client-side BrokenPipeError rather than testing HTTP 413.
        code, out = raw_request(port, "POST", "/call", headers={
            "Content-Length": str(rpc_server.MAX_BODY + 1)
        })
        ck("超大请求体返回 413", code == 413, str(code))

        code, out = raw_request(port, "POST", "/call", b'{"command":"app.status"}',
                                {"Content-Length": "-1"})
        ck("负数 Content-Length 返回 400", code == 400, str((code, out))[:120])
        code, out = raw_request(port, "POST", "/call", b'{"command":"app.status"}',
                                {"Content-Length": "abc"})
        ck("非法 Content-Length 返回 400", code == 400, str((code, out))[:120])
        code, out = raw_request(port, "POST", "/call", b'{"command":"app.status"}',
                                {"Transfer-Encoding": "chunked"})
        ck("缺少 Content-Length 返回 411", code == 411, str((code, out))[:120])
        code, out = raw_request(port, "POST", "/call", b'[1,2,3]')
        ck("非对象 JSON 返回 400", code == 400, str((code, out))[:120])
        code, out = raw_request(port, "POST", "/call",
                                b'{"command":"app.status","args":[]}')
        ck("args 非对象返回 400", code == 400, str((code, out))[:120])
    finally:
        srv4.shutdown(); srv4.server_close()

    # ---- 场景5：来源 IP 进审计 ----
    app5 = App()
    srv5, base5 = start(app5)
    try:
        request(base5, "/call", "POST", {"command": "app.status"})
        audit = app5.bus.audit(5)
        ck("审计 source 含来源 IP", any("agent:" in (a.get("source") or "") for a in audit),
           str([a.get("source") for a in audit]))
    finally:
        srv5.shutdown(); srv5.server_close()

    # ---- 场景6：token 错误次数限制 ----
    app6 = App()
    srv6, base6 = start(app6, token="secret123")
    try:
        codes = [request(base6, "/health", headers={"X-RPC-Token": "bad"})[0]
                 for _ in range(rpc_server.MAX_BAD_TOKEN + 1)]
        ck("token 连续错误达到上限后 429", codes[:-1] == [401] * rpc_server.MAX_BAD_TOKEN
           and codes[-1] == 429, str(codes))
    finally:
        srv6.shutdown(); srv6.server_close()

    # ---- 场景7：并发上限 ----
    app7 = App()
    srv7, base7 = start(app7)
    try:
        # 用一个可控的阻塞命令占满闸门，避免依赖 frames.capture(700ms) 的时序：
        # 先让 MAX_CONCURRENT 个请求真正进入 handler，再放行，结果才是确定性的。
        release = threading.Event()
        entered = threading.Semaphore(0)

        def hold():
            entered.release()
            release.wait(10)
            return {"held": True}

        app7.bus.register(Command("test.hold", "并发上限测试用阻塞命令", "readonly", hold))

        def slow_call(_):
            return request(base7, "/call", "POST",
                           {"command": "test.hold", "args": {}})[0]

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            futures = [pool.submit(slow_call, _)
                       for _ in range(16)]
            for _ in range(rpc_server.MAX_CONCURRENT):
                if not entered.acquire(timeout=5):
                    break
            # 等被拒的 8 个请求都收到 429 再放行；否则晚到的请求会在放行后
            # 拿到 200，200 的数量又会变成随调度浮动的假失败。
            deadline = time.time() + 5
            expected_rejected = 16 - rpc_server.MAX_CONCURRENT
            while sum(f.done() for f in futures) < expected_rejected and time.time() < deadline:
                time.sleep(0.01)
            release.set()
            codes = [f.result(timeout=10) for f in futures]

        ck("并发请求超过上限时 429",
           codes.count(200) == rpc_server.MAX_CONCURRENT
           and codes.count(429) == 16 - rpc_server.MAX_CONCURRENT,
           f"200={codes.count(200)} 429={codes.count(429)}")
    finally:
        srv7.shutdown(); srv7.server_close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
