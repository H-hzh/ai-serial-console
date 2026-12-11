"""演示：一个"外部 Agent"通过 HTTP 端点完整控制程序。

这不是模拟 —— 每一步都是真实的 HTTP 调用，发给正在运行的 runsd.py --serve。
整个流程对应一句话需求：
    "抓一段数据看看长什么样，写个解析脚本，验证后激活，再看解析结果"

用法：
    python runsd.py --serve            # 另一个终端
    python tests/demo_agent_control.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

BASE = "http://127.0.0.1:8766"

import rpc  # noqa: E402


def call(command: str, args: dict | None = None, danger: bool = False) -> dict:
    return rpc.call(BASE, command, args, danger)


def get(path: str) -> dict:
    return rpc.get(BASE, path)

PARSER = '''"""EF EF 帧解析：命令字 + 三个 16 位通道值。

由 AI 通过 script.create 写入。
"""


def parse(raw: bytes):
    if len(raw) < 10 or raw[0] != 0xEF or raw[1] != 0xEF:
        return None
    return {
        "cmd": raw[3],
        "ch1": u16be(raw, 4),
        "ch2": u16be(raw, 6),
        "ch3": u16be(raw, 8),
        "sum": u16be(raw, 4) + u16be(raw, 6) + u16be(raw, 8),
    }


def render(fields: dict) -> str:
    return (f"cmd=0x{fields['cmd']:02X}  ch1={fields['ch1']}  "
            f"ch2={fields['ch2']}  ch3={fields['ch3']}  sum={fields['sum']}")
'''


def show(title: str, result: dict) -> dict:
    flag = "OK " if result.get("ok") else "ERR"
    payload = result.get("result") if result.get("ok") else result.get("error")
    text = json.dumps(payload, ensure_ascii=False, default=str)
    print(f"[{flag}] {title}: {text[:220]}")
    return payload


def main() -> int:
    print("=" * 68)
    print("步骤 1  确认服务在跑")
    print("=" * 68)
    show("app.status", call("app.status"))

    print("\n" + "=" * 68)
    print("步骤 2  打开虚拟串口，发一帧，抓回来看原始字节（先观察，不猜）")
    print("=" * 68)
    state = call("app.status")["result"]["serial"]
    if state["open"]:
        show("port.close（先释放已占用端口）", call("port.close", {}, danger=True))
    show("port.open loop://", call("port.open", {"port": "loop://", "baud": 115200, "gap_ms": 10}))
    show("frames.clear", call("frames.clear", {}, danger=True))
    reply = show("query（发+等+收，一次调用）", call("query", {"data": "EF EF 06 01 1B 58 00 64 00 C8", "timeout_ms": 400}))
    frames = reply.get("frames") if reply else None
    if not frames:
        print("没抓到帧，后面无法验证")
        return 1
    print("      原始帧 hex =", frames[0]["hex"])

    print("\n" + "=" * 68)
    print("步骤 3  写解析脚本（AI 自己生成，落盘到 scripts/receive/）")
    print("=" * 68)
    call("script.delete", {"name": "chan_parser"}, danger=True)
    show("script.create", call("script.create", {"name": "chan_parser", "code": PARSER}))

    print("\n" + "=" * 68)
    print("步骤 4  用已收到的历史帧回放验证，确认解析正确再激活")
    print("=" * 68)
    report = show("script.validate", call("script.validate", {"name": "chan_parser", "last_n": 20, "limit": 3}))
    if not report or not report.get("ok"):
        print("验证未通过，不激活")
        return 1
    for sample in report["samples"]:
        print(f"      {sample['hex']}  ->  {sample.get('fields')}")

    print("\n" + "=" * 68)
    print("步骤 5  激活脚本，再发一帧，读结构化结果")
    print("=" * 68)
    show("script.activate", call("script.activate", {"name": "chan_parser"}))
    # 发+等+收必须在一次调用里完成，拆成两次会漏掉抢跑的应答
    reply = show("query（激活后再发一帧）", call("query", {"data": "EF EF 06 02 0B B8 01 F4 03 E8", "timeout_ms": 400}))
    for frame in (reply or {}).get("frames") or []:
        print(f"      seq={frame['seq']}  hex={frame['hex']}")
        print(f"      fields={frame['fields']}")

    print("\n" + "=" * 68)
    print("步骤 6  审计：每条操作都留了痕，来源是 agent")
    print("=" * 68)
    audit = get("/audit")["audit"]
    for item in audit[-6:]:
        print(f"      {time.strftime('%H:%M:%S', time.localtime(item['ts']))}  "
              f"{item['source']:<6} {item['name']:<16} ok={item['ok']}")

    print("\n" + "=" * 68)
    print("步骤 7  扩展命令：写入一组预置帧，一键顺序发送并逐条收应答")
    print("=" * 68)
    call("macro.delete_set", {"set": "demo"}, danger=True)
    show("macro.put", call("macro.put", {"set": "demo", "items": [
        {"label": "A", "data": "EF EF 06 03 00 64 00 C8 01 2C", "encoding": "hex"},
        {"label": "B", "data": "EF EF 06 04 02 58 03 20 00 0A", "encoding": "hex"},
        {"label": "C-禁用", "data": "EF EF 04 03 00 00", "encoding": "hex", "enabled": False},
    ]}))
    run = show("macro.run", call("macro.run", {"set": "demo", "interval_ms": 30, "reply_ms": 200}))
    for item in (run or {}).get("results", []):
        fields = (item.get("frames") or [{}])[0].get("fields")
        print(f"      #{item['index']} {item['label']}  ok={item['ok']}  fields={fields}")

    print("\n" + "=" * 68)
    print("步骤 8  收尾：关串口")
    print("=" * 68)
    show("port.close", call("port.close", {}, danger=True))
    print("\n闭环完成：观察 → 写脚本 → 回放验证 → 激活 → 读结构化结果 → 批量命令集。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
