"""HTTP 控制客户端：给 Agent / 脚本用。

    python tools/rpc.py health
    python tools/rpc.py commands
    python tools/rpc.py status
    python tools/rpc.py call frames.tail '{"n":5}'
    python tools/rpc.py call port.open '{"port":"COM3"}' --danger
    python tools/rpc.py guard port.close
    python tools/rpc.py shell            # 进入简易交互

退出码：命令成功 0，业务失败 1，连不上 2。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT = "http://127.0.0.1:8766"

# 关键：开了 VPN / 系统代理时，urllib 会连 127.0.0.1 也走代理，代理会回 502。
# 这里强制本地直连，ProxyHandler({}) 表示"不使用任何代理"。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _token() -> str:
    """从环境变量取 token；服务端配了 token 时客户端自动带上。"""
    return os.environ.get("SERIAL_RPC_TOKEN", "") or ""


def post(base: str, payload: dict, timeout: float = 120.0) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if _token():
        headers["X-RPC-Token"] = _token()
    req = urllib.request.Request(base + "/call", data=data, headers=headers)
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get(base: str, path: str, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(base + path)
    if _token():
        req.add_header("X-RPC-Token", _token())
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call(base: str, command: str, args: dict | None = None, danger: bool = False) -> dict:
    return post(base, {"command": command, "args": args or {}, "allow_dangerous": danger})


def main(argv: list[str]) -> int:
    base = DEFAULT
    if "--port" in argv:
        idx = argv.index("--port")
        base = f"http://127.0.0.1:{argv[idx + 1]}"
        del argv[idx:idx + 2]
    if not argv:
        print(__doc__)
        return 2

    if argv[0] == "guard":
        if len(argv) < 2:
            print("用法: rpc.py guard <command> [args_json]")
            return 2
        result = call(base, argv[1], json.loads(argv[2]) if len(argv) > 2 else {}, danger=False)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    try:
        if argv[0] == "health":
            out = get(base, "/health")
        elif argv[0] == "commands":
            out = get(base, "/commands")
        elif argv[0] == "audit":
            out = get(base, "/audit")
        elif argv[0] == "status":
            out = call(base, "app.status")
        elif argv[0] == "call":
            if len(argv) < 2:
                print("用法: rpc.py call <command> [args_json] [--danger]")
                return 2
            danger = "--danger" in argv
            args = json.loads(argv[2]) if len(argv) > 2 and not argv[2].startswith("--") else {}
            out = call(base, argv[1], args, danger=danger)
        else:
            print(f"未知子命令 {argv[0]}")
            return 2
    except urllib.error.URLError as exc:
        print(f"连不上 {base}：{exc.reason if hasattr(exc, 'reason') else exc}\n"
              f"先启动：python runsd.py --serve", file=sys.stderr)
        return 2

    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    if isinstance(out, dict) and out.get("ok") is False:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
