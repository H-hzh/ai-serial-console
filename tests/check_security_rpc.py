"""安全回归：HTTP RPC 鉴权与危险操作服务端授权（P1）。

覆盖：
- 未配置 token 时保持向后兼容（本机脚本无凭据可调）
- 配置 token 后 GET（含 /audit）与 POST 都要求鉴权
- X-RPC-Token 头 / ?token= 查询参数 / JSON 体 token 三种方式都能通过
- 危险操作服务端开关关闭时，客户端 allow_dangerous=true 也被否决（403）
- 请求体超过上限返回 413
- 来源 IP 记入审计 source
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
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
        ck("无 token 时客户端可申请危险操作（兼容）", code == 200 and out.get("ok"),
           str(out)[:120])
    finally:
        srv1.shutdown(); srv1.server_close()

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
        ck("?token= 查询参数鉴权通过", code == 200 and out.get("ok"))
        code, out = request(base2, "/call?token=secret123", "POST",
                            {"command": "app.status"})
        ck("查询参数对 POST 也生效", code == 200 and out.get("ok"))
        code, out = request(base2, "/call", "POST",
                            {"command": "app.status", "token": "secret123"})
        ck("JSON 体 token 鉴权通过", code == 200 and out.get("ok"))
        code, out = request(base2, "/health", headers={"X-RPC-Token": "wrong"})
        ck("错误 token 被拒", code == 401)
    finally:
        srv2.shutdown(); srv2.server_close()

    # ---- 场景3：服务端禁用危险操作 ----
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

    # ---- 场景4：请求体上限 ----
    app4 = App()
    srv4, base4 = start(app4)
    try:
        code, out = request(base4, "/call", "POST",
                            {"command": "app.status", "pad": "x" * (1024 * 1024 + 100)})
        ck("超大请求体返回 413", code == 413, str(code))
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

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
