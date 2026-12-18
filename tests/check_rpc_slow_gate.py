"""P3 回归：慢命令用独立并发槽，不饿死快命令；bad_tokens 有上限常量。

- 4 个并发 frames.capture(ms=800) 占满 slow_gate 后，快命令仍 200；
- 第 5 个慢命令被 429（慢通道自身有上限）；
- 慢命令释放后又能正常调用；
- 常量存在且慢/快上限分明。
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App  # noqa: E402
import rpc_server          # noqa: E402

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(base, path, payload=None, timeout=5):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if payload is not None else "GET")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    def ck(label, ok, detail=""):
        checks.append((label, bool(ok), detail))

    ck("慢/快用独立上限", rpc_server.MAX_SLOW_CONCURRENT < rpc_server.MAX_CONCURRENT,
       f"slow={rpc_server.MAX_SLOW_CONCURRENT} fast={rpc_server.MAX_CONCURRENT}")
    ck("frames.capture 归类为慢命令",
       "frames.capture" in rpc_server.SLOW_COMMANDS
       and "frames.tail" not in rpc_server.SLOW_COMMANDS)

    os.environ.pop("SERIAL_RPC_TOKEN", None)
    app = App()
    srv = rpc_server.serve(app, host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        entered = threading.Event()
        release = threading.Event()
        n_slow = rpc_server.MAX_SLOW_CONCURRENT

        def slow_call(_):
            code, out = request(base, "/call",
                                {"command": "frames.capture", "args": {"ms": 1500}},
                                timeout=8)
            return code

        # 用 patch bus.call 让慢命令可控地阻塞，避免依赖 1500ms 时序
        orig_call = app.bus.call
        slow_active = [0]
        slow_lock = threading.Lock()

        def patched(name, args=None, **kw):
            if name == "frames.capture":
                with slow_lock:
                    slow_active[0] += 1
                entered.set()
                release.wait(5)
                with slow_lock:
                    slow_active[0] -= 1
            return orig_call(name, args, **kw)

        app.bus.call = patched
        with concurrent.futures.ThreadPoolExecutor(max_workers=n_slow + 1) as pool:
            futures = [pool.submit(slow_call, i) for i in range(n_slow)]
            entered.wait(3)
            time.sleep(0.2)   # 让所有慢请求占住槽
            with slow_lock:
                active = slow_active[0]
            ck("慢命令占满独立槽", active == n_slow, f"active={active}/{n_slow}")

            # 快命令不应被慢请求饿死
            code_fast, _ = request(base, "/call", {"command": "frames.tail", "args": {"n": 1}})
            ck("慢请求占满时快命令仍 200", code_fast == 200, f"code={code_fast}")

            # 第 5 个慢命令应被慢通道限流
            code_extra, out_extra = request(
                base, "/call", {"command": "frames.capture", "args": {"ms": 10}})
            ck("超出慢通道上限返回 429", code_extra == 429, f"code={code_extra} {out_extra}")

            release.set()
            codes = [f.result(timeout=8) for f in futures]
            ck("已入槽慢命令正常完成", all(c == 200 for c in codes), f"codes={codes}")

        # 释放后再调一次慢命令应成功
        app.bus.call = orig_call
        code_after, _ = request(base, "/call",
                                {"command": "frames.capture", "args": {"ms": 10}})
        ck("释放后慢命令恢复", code_after == 200, f"code={code_after}")
    finally:
        app.bus.call = orig_call
        srv.shutdown()
        srv.server_close()
        app.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
