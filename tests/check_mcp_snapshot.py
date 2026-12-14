"""回归：MCP serial_snapshot 对命令失败的结构化处理（P3）。

历史 bug：直接 app.bus.call(...)["result"]，命令失败时返回值无 result 键，
KeyError 未捕获 → MCP 工具崩溃，外部 Agent 拿不到结构化错误。
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
from mcp_server import build


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    app = App()
    try:
        mcp = build(app)
        tool = asyncio.run(mcp.get_tool("serial_snapshot"))
        fn = tool.fn

        # ---- 1. 正常路径 ----
        try:
            raw = fn(frames=3)
            out = json.loads(raw)
            ck("正常 snapshot 返回 ok", out.get("ok") is True, raw[:160])
            ck("正常 snapshot 含 status 与 frames",
               "status" in out and "frames" in out, str(list(out)))
        except Exception as exc:  # noqa: BLE001
            ck("正常 snapshot 返回 ok", False, f"{type(exc).__name__}: {exc}")

        # ---- 2. 让 app.status 失败 ----
        original_call = app.bus.call

        def failing_call(name, *a, **kw):
            if name == "app.status":
                return {"ok": False, "command": name, "error": "injected failure",
                        "elapsed_ms": 0.0}
            return original_call(name, *a, **kw)

        app.bus.call = failing_call
        try:
            try:
                out = json.loads(fn(frames=3))
                ck("status 失败时 snapshot 不抛异常", True)
                ck("status 失败时返回结构化 error",
                   out.get("ok") is False and "error" in out, str(out))
                ck("status 失败时标注失败命令",
                   out.get("failed_command") == "app.status", str(out))
            except Exception as exc:  # noqa: BLE001
                ck("status 失败时 snapshot 不抛异常", False,
                   f"{type(exc).__name__}: {exc}")
        finally:
            app.bus.call = original_call
    finally:
        app.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
