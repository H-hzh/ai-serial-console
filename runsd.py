"""入口：图形界面 / 命令行 / 自测。

    python runsd.py                 启动界面，并在 127.0.0.1:8765 起 MCP 服务
    python runsd.py --no-mcp        只启动界面
    python runsd.py --cli           命令行模式（便于脚本化与远程调）
    python runsd.py --selftest      无硬件自测（用 loop:// 虚拟串口）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.app import App  # noqa: E402
from core.script_job import JobLimits  # noqa: E402

DEMO_SCRIPT = '''"""示例解析脚本：按 EF EF 帧头解析。

演示脚本能力：取帧头、长度、通道值。
"""

def parse(raw: bytes):
    if len(raw) < 4 or raw[0] != 0xEF or raw[1] != 0xEF:
        return None
    length = raw[2]
    return {
        "cmd": raw[3],
        "len": length,
        "payload_len": len(raw) - 4,
        "u16_4": u16be(raw, 4),
        "crc16": hexs(struct.pack("<H", crc16_modbus(raw[:-2] if len(raw) > 2 else raw)), True),
    }
'''


def ensure_demo_script(app: App) -> None:
    target = app.scripts.dir / "demo_ef_parser.py"
    if not target.exists():
        target.write_text(DEMO_SCRIPT, encoding="utf-8")


# ---------------- 命令行 ----------------
HELP = """可用命令：
  ports                          列出串口
  open <端口> [波特率]            打开串口（可用 loop://）
  close                          关闭
  send <HEX 或文本> [-t]          -t 表示按文本发送
  timer <ms> <数据> / timer stop   定时发送
  tail [n]                       最近 n 帧
  capture <ms> [hex片段]          抓取若干毫秒的帧
  clear                          清空帧缓冲
  scripts / activate <名> / read <名> / validate <名> [n]
  status                         汇总状态
  audit [n]                      审计日志
  ai <一句话>                     交给内置模型（需环境变量）
  call <命令> <json>              直接调任意命令
  quit
"""


def cli(app: App) -> int:
    print(HELP)
    while True:
        try:
            line = input("sd> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("quit", "exit", "q"):
            return 0
        if line in ("help", "?"):
            print(HELP)
            continue
        try:
            print(run_cli_line(app, line))
        except Exception as exc:  # noqa: BLE001
            print(f"错误: {type(exc).__name__}: {exc}")


def run_cli_line(app: App, line: str) -> str:
    parts = line.split()
    head, rest = parts[0], parts[1:]
    if head == "ports":
        return json.dumps(app.bus.call("port.list", {})["result"], ensure_ascii=False, indent=2)
    if head == "open":
        args = {"port": rest[0]}
        if len(rest) > 1:
            args["baud"] = int(rest[1])
        return _fmt(app.bus.call("port.open", args))
    if head == "close":
        return _fmt(app.bus.call("port.close", {}, allow_dangerous=True))
    if head == "send":
        text = " ".join(rest)
        encoding = "text" if text.endswith(" -t") else "hex"
        text = text[:-3].strip() if encoding == "text" else text
        return _fmt(app.bus.call("send", {"data": text, "encoding": encoding}))
    if head == "timer":
        if rest and rest[0] == "stop":
            return _fmt(app.bus.call("timer.stop", {}))
        return _fmt(app.bus.call("timer.start", {"interval_ms": int(rest[0]),
                                                 "data": " ".join(rest[1:])}))
    if head == "tail":
        n = int(rest[0]) if rest else 20
        return json.dumps(app.bus.call("frames.tail", {"n": n})["result"], ensure_ascii=False, indent=2)
    if head == "capture":
        ms = int(rest[0]) if rest else 1000
        args = {"ms": ms, "contains": rest[1] if len(rest) > 1 else ""}
        return json.dumps(app.bus.call("frames.capture", args)["result"], ensure_ascii=False, indent=2)
    if head == "clear":
        return _fmt(app.bus.call("frames.clear", {}, allow_dangerous=True))
    if head == "scripts":
        return json.dumps(app.bus.call("script.list", {})["result"], ensure_ascii=False, indent=2)
    if head == "activate":
        return _fmt(app.bus.call("script.activate", {"name": rest[0] if rest else ""}))
    if head == "read":
        return app.bus.call("script.read", {"name": rest[0]})["result"]["code"]
    if head == "validate":
        args = {"name": rest[0]}
        if len(rest) > 1:
            args["last_n"] = int(rest[1])
        return json.dumps(app.bus.call("script.validate", args)["result"], ensure_ascii=False, indent=2)
    if head == "status":
        return json.dumps(app.bus.call("app.status", {})["result"], ensure_ascii=False, indent=2)
    if head == "audit":
        return json.dumps(app.bus.call("app.audit", {"limit": int(rest[0]) if rest else 10})["result"],
                          ensure_ascii=False, indent=2, default=str)
    if head == "ai":
        from agent.llm import AgentLoop, LLMConfig
        agent = AgentLoop(app.bus, LLMConfig.from_env(), on_event=lambda e: None)
        result = agent.ask(" ".join(rest))
        return result.reply or ("错误: " + (result.error or "无回复"))
    if head == "call":
        name = rest[0]
        args = json.loads(" ".join(rest[1:])) if len(rest) > 1 else {}
        return json.dumps(app.bus.call(name, args), ensure_ascii=False, indent=2, default=str)
    return f"未知命令: {head}（输入 help 查看）"


def _fmt(result: dict) -> str:
    if result.get("ok"):
        return json.dumps(result["result"], ensure_ascii=False, default=str)
    return "错误: " + result.get("error", "")


# ---------------- 自测 ----------------
def selftest() -> int:
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))

    app = App()
    ensure_demo_script(app)

    check("命令表已注册", len(app.bus.names()) >= 15, f"{len(app.bus.names())} 条")

    out = app.bus.call("port.open", {"port": "loop://", "baud": 115200, "gap_ms": 10})
    check("打开虚拟串口 loop://", out["ok"], out.get("error", ""))

    out = app.bus.call("query", {"data": "EF EF 04 01 12 34 56 78", "timeout_ms": 400})
    check("query 发+等+收（单次调用）", out["ok"] and out["result"]["frame_count"] >= 1,
          out.get("error", "") if not out["ok"] else f"{out['result']['elapsed_ms']} ms")

    frames = out["result"]["frames"] if out["ok"] else []
    check("回环收到帧", len(frames) >= 1, f"{len(frames)} 帧, hex={frames[0]['hex'] if frames else '-'}")

    # ---- 帧定界规则 ----
    out = app.bus.call("framing.templates", {})
    check("framing.templates 列出模板", out["ok"] and len(out["result"]["templates"]) >= 4,
          f"{len(out['result']['templates'])} 个" if out["ok"] else out.get("error", ""))

    # 造两帧 EF8（长度+sum+尾），拼上噪声与一个半包
    def _ef8(addr, cmd, d1, d2):
        body = bytes([addr, cmd, d1, d2])
        f = bytes.fromhex("EF EF") + (len(body) + 1).to_bytes(2, "big") + body
        return f + bytes([sum(f) & 0xFF]) + bytes.fromhex("00")

    ef = _ef8(1, 1, 0x12, 0x34)
    stream_hex = "AA BB " + ef.hex(" ") + " " + ef.hex(" ") + " " + ef.hex(" ")[:17]
    out = app.bus.call("framing.test", {"template": "ef16_rsp", "hex": stream_hex})
    r = out["result"] if out["ok"] else {}
    check("framing.test 切出粘包+半包", out["ok"] and r.get("frame_count") == 2
          and r.get("pending", 0) > 0 and r.get("noise_dropped", 0) > 0,
          json.dumps(r, ensure_ascii=False)[:140] if out["ok"] else out.get("error", ""))

    # 定长 FF8：两帧 + 半包
    ff8 = bytes.fromhex("FF FF FF F1") + bytes(range(32)) + bytes.fromhex("FF FF FF FF")
    out = app.bus.call("framing.test", {"template": "adc32_ff8",
                                        "hex": (ff8 + ff8 + ff8[:15]).hex(" ")})
    r = out["result"] if out["ok"] else {}
    check("framing.test 定长帧切分", out["ok"] and r.get("frame_count") == 2
          and all(f["len"] == 40 for f in r["frames"]) and r.get("pending") == 15,
          f"frames={r.get('frame_count')} pending={r.get('pending')}" if out["ok"] else out.get("error", ""))

    # Modbus RTU：功能码推长度 + CRC16，两帧连发
    mb_body = bytes.fromhex("01 03 04 00 01 00 02")
    crc = 0xFFFF
    for _b in mb_body:
        crc ^= _b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    mb = mb_body + bytes([crc & 0xFF, crc >> 8])
    out = app.bus.call("framing.test", {"template": "modbus_rtu",
                                        "hex": ("FF " + mb.hex(" ") + " " + mb.hex(" "))})
    r = out["result"] if out["ok"] else {}
    check("framing.test Modbus RTU", out["ok"] and r.get("frame_count") == 2
          and all(f["len"] == 9 for f in r["frames"]),
          f"frames={r.get('frame_count')}" if out["ok"] else out.get("error", ""))

    out = app.bus.call("framing.set", {"template": "ef16_rsp"})
    check("framing.set 设置规则", out["ok"] and out["result"]["mode"] == "rules",
          out.get("error", ""))
    out = app.bus.call("framing.get", {})
    check("framing.get 回读规则", out["ok"] and out["result"]["mode"] == "rules"
          and len(out["result"]["rules"]) == 1, out.get("error", ""))
    # 规则模式下 loop:// 连续自环仍能按协议切帧
    # 同样给慢 CPU 留重试窗口：单次 250ms 快照可能赶在接收线程之前。
    app.bus.call("frames.clear", {}, allow_dangerous=True)
    out = app.bus.call("send", {"data": ef.hex(" ")})
    got = []
    for _ in range(3):
        got = app.bus.call("frames.capture", {"ms": 250})["result"]
        if any(f["hex"] == ef.hex(" ").upper() for f in got):
            break
        out = app.bus.call("send", {"data": ef.hex(" ")})
    check("规则模式下回环帧正确", out["ok"] and any(f["hex"] == ef.hex(" ").upper() for f in got),
          f"{len(got)} 帧" if out["ok"] else out.get("error", ""))
    out = app.bus.call("framing.clear", {})
    check("framing.clear 恢复 gap", out["ok"] and out["result"]["mode"] == "gap",
          out.get("error", ""))

    # ---- 脚本超时熔断（防死循环卡死收帧）----
    out = app.bus.call("script.timeout", {"timeout_ms": 120, "max_timeouts": 2})
    check("script.timeout 设置阈值", out["ok"] and out["result"]["timeout_ms"] == 120,
          out.get("error", ""))
    hang_code = "def parse(raw):\n    while True:\n        pass\n"
    if (app.scripts.dir / "selftest_hang.py").exists():
        app.bus.call("script.delete", {"name": "selftest_hang"}, allow_dangerous=True)
    out = app.bus.call("script.create", {"name": "selftest_hang", "code": hang_code})
    check("死循环脚本有静态风险提示",
          out["ok"] and any("while True" in w for w in out["result"].get("warnings", [])),
          str(out["result"].get("warnings"))[:100] if out["ok"] else out.get("error", ""))
    out = app.bus.call("script.activate", {"name": "selftest_hang"})
    check("激活死循环脚本带警告", out["ok"] and bool(out["result"].get("warnings")),
          out.get("error", ""))
    t0 = time.time()
    f1 = app.scripts.parse_frame(b"AB")           # 走超时，不卡死
    elapsed = time.time() - t0
    app.scripts.parse_frame(b"AB")                # 第二次 -> 达到阈值自动停用（有副作用，不接返回值）
    state = app.bus.call("script.state", {})["result"]
    check("死循环帧被超时挡下", "__error__" in f1 and "超时" in f1["__error__"] and elapsed < 1.0,
          f"{elapsed:.3f}s {f1.get('__error__', '')[:50]}")
    check("连续超时自动停用脚本", state["active"] is None and state["timeouts"] >= 2,
          f"active={state['active']} timeouts={state['timeouts']}")
    app.bus.call("script.delete", {"name": "selftest_hang"}, allow_dangerous=True)
    app.bus.call("script.timeout", {"timeout_ms": 500, "max_timeouts": 3})  # 恢复默认

    if (app.scripts.dir / "selftest_parser.py").exists():
        app.bus.call("script.delete", {"name": "selftest_parser"}, allow_dangerous=True)

    out = app.bus.call("script.create", {"name": "selftest_parser",
                                          "code": "def parse(raw):\n"
                                                  "    if len(raw) < 4:\n"
                                                  "        return None\n"
                                                  "    return {'head': hexs(raw[:2], True), 'u16': u16be(raw, 2)}\n"})
    check("创建解析脚本", out["ok"], out.get("error", ""))

    out = app.bus.call("script.validate", {"name": "selftest_parser", "last_n": 5})
    check("历史帧回放验证", out["ok"] and out["result"].get("ok"),
          json.dumps(out["result"], ensure_ascii=False)[:120] if out["ok"] else out.get("error", ""))

    out = app.bus.call("script.activate", {"name": "selftest_parser"})
    check("激活解析脚本", out["ok"] and out["result"]["active"] == "selftest_parser")

    app.bus.call("frames.clear", {}, allow_dangerous=True)
    # 首次解析要跨进程 IPC，慢机器上 300ms 窗口可能抢在解析线程之前快照，
    # 重试几次再判定，避免 CI 上偶发“无字段”。
    parsed = []
    for _ in range(3):
        app.bus.call("send", {"data": "EF EF 04 01 AA BB", "encoding": "hex"})
        frames = app.bus.call("frames.capture", {"ms": 300})["result"]
        parsed = [f for f in frames if f.get("fields")]
        if parsed:
            break
    check("激活后帧带解析字段", bool(parsed),
          json.dumps(parsed[0]["fields"], ensure_ascii=False) if parsed else "无字段")

    out = app.bus.call("port.close", {}, allow_dangerous=True)
    check("关闭串口", out["ok"])
    check("危险命令默认被拦", app.bus.call("port.close", {})["ok"] is False)
    check("未知命令返回结构化错误", app.bus.call("no.such", {})["ok"] is False)

    # ---- TCP：起一个本地回显服务，验证 tcp-c 全链路 ----
    import socket
    import threading

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    tcp_port = srv.getsockname()[1]

    def echo_server() -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        while True:
            data = conn.recv(4096)
            if not data:
                break
            conn.sendall(data)

    threading.Thread(target=echo_server, daemon=True).start()

    out = app.bus.call("link.connect", {"kind": "tcp-c", "remote_ip": "127.0.0.1",
                                        "remote_port": tcp_port, "gap_ms": 20})
    check("TCP 客户端连接", out["ok"], out.get("error", ""))

    out = app.bus.call("query", {"data": "EF EF 04 01 12 34", "timeout_ms": 500})
    check("TCP 上 query 收到应答", out["ok"] and out["result"]["frame_count"] >= 1,
          out.get("error", "") if not out["ok"] else json.dumps(
              out["result"]["frames"][0], ensure_ascii=False)[:110])

    out = app.bus.call("link.status", {})
    check("link.status 报告对端", out["ok"] and bool(out["result"]["peers"]),
          str(out["result"].get("peers") if out["ok"] else out.get("error")))

    out = app.bus.call("link.connect", {"kind": "tcp-c", "remote_ip": "127.0.0.1", "remote_port": 1})
    check("重复连接被拒绝", out["ok"] is False and "已打开" in out.get("error", ""))

    # ---- 扩展命令 ----
    check("默认命令集存在", "默认" in app.bus.call("macro.sets", {})["result"])
    out = app.bus.call("macro.put", {"set": "selftest", "items": [
        {"label": "a", "data": "01 04 00 00 00 08", "encoding": "hex"},
        {"label": "b", "data": "AA BB", "encoding": "hex"},
        {"label": "跳过", "data": "CC", "encoding": "hex", "enabled": False},
    ]})
    check("macro.put 写入命令集", out["ok"] and out["result"]["count"] == 3, out.get("error", ""))

    out = app.bus.call("macro.run", {"set": "selftest", "interval_ms": 20, "reply_ms": 150})
    check("macro.run 批量发送", out["ok"] and out["result"]["sent"] == 2 and out["result"]["skipped"] == 1,
          f"sent={out['result']['sent']} skipped={out['result']['skipped']}" if out["ok"] else out.get("error", ""))

    out = app.bus.call("macro.send_item", {"set": "selftest", "index": 1})
    check("macro.send_item 单条发送", out["ok"] and out["result"]["hex"] == "AA BB", out.get("error", ""))

    out = app.bus.call("macro.remove_item", {"set": "selftest", "index": 2})
    check("macro.remove_item 删除条目", out["ok"] and out["result"]["count"] == 2, out.get("error", ""))

    out = app.bus.call("macro.loop_start", {"set": "selftest", "interval_ms": 30,
                                            "reply_ms": 80, "rounds": 1})
    check("macro.loop_start 启动循环", out["ok"], out.get("error", ""))
    status = None
    for _ in range(80):
        status = app.bus.call("macro.loop_status", {})["result"]
        if not status["running"]:
            break
        time.sleep(0.05)
    check("按轮数跑完自动停", bool(status) and status["running"] is False and status["round"] >= 1,
          json.dumps(status, ensure_ascii=False)[:110] if status else "")

    app.bus.call("macro.loop_start", {"set": "selftest", "interval_ms": 20, "rounds": 0})
    time.sleep(0.2)
    mid = app.bus.call("macro.loop_status", {})["result"]
    out = app.bus.call("macro.loop_stop", {})
    after = app.bus.call("macro.loop_status", {})["result"]
    check("无限循环可手动停止", mid["running"] and out["ok"] and after["running"] is False,
          f"跑到第 {mid['round']} 轮后停止")

    check("macro.delete_set 需授权",
          app.bus.call("macro.delete_set", {"set": "selftest"})["ok"] is False)
    app.bus.call("macro.delete_set", {"set": "selftest"}, allow_dangerous=True)

    # ---- 会话 / 编码 / 校验 / 导出回放 / 配置 / Modbus 映射 ----
    out = app.bus.call("session.create", {"name": "selftest_s2"})
    check("session.create 新建会话", out["ok"], out.get("error", ""))
    app.bus.call("session.use", {"name": "selftest_s2"})
    check("session.use 切换会话", app.bus.call("app.status", {})["result"]["session"] == "selftest_s2")
    app.bus.call("session.use", {"name": "default"})

    out = app.bus.call("codec.set", {"codec": "gbk"})
    check("codec.set 切 GBK", out["ok"] and out["result"]["codec"] == "gbk")
    out = app.bus.call("send", {"data": "中文", "encoding": "text"})
    check("按 GBK 编码发送", out["ok"] and out["result"]["hex"] == "D6 D0 CE C4",
          out["result"].get("hex", "") if out["ok"] else out.get("error", ""))
    app.bus.call("codec.set", {"codec": "utf-8"})

    out = app.bus.call("checksum.calc", {"algo": "crc16_modbus", "data": "12 34"})
    check("CRC16-Modbus 计算", out["ok"] and out["result"]["hex"] == "C70C"
          and out["result"]["bytes_le"] == "0C C7",
          out["result"]["hex"] if out["ok"] else out.get("error", ""))
    out = app.bus.call("checksum.calc", {"algo": "lrc", "data": "01 04 00 00 00 08"})
    check("LRC 计算", out["ok"] and out["result"]["hex"] == "F3")

    out = app.bus.call("frames.export", {"fmt": "csv"})
    check("frames.export 导出 CSV", out["ok"] and out["result"]["count"] >= 1,
          out.get("error", "") if not out["ok"] else out["result"]["path"])
    export_path = out["result"]["path"] if out["ok"] else ""
    out = app.bus.call("frames.replay", {"path": export_path, "limit": 20})
    check("frames.replay 离线回放", out["ok"] and out["result"]["replayed"] >= 1,
          out.get("error", "") if not out["ok"] else f"回放 {out['result']['replayed']} 帧")

    out = app.bus.call("modbus.map.put", {"slave": 1, "registers": {"0": {"name": "温度1", "unit": "℃"}}})
    check("modbus.map.put 写映射", out["ok"], out.get("error", ""))
    import struct as _struct
    _resp = _struct.pack(">HHH", 1, 0, 0x13) + bytes([1, 4, 16]) + b"".join(
        _struct.pack(">h", v) for v in range(2500, 2580, 10))
    app._last_request[1] = {"start": 0, "qty": 8}
    _fields = {"values": [{"ch": i + 1, "value": 25.0 + i, "kind": "T"} for i in range(8)]}
    app._annotate_modbus(_fields, _resp)
    _mb = _fields.get("_modbus") or {}
    check("Modbus 映射自动附加寄存器名",
          _mb.get("registers", [{}])[0].get("name") == "温度1",
          str(_mb)[:110])

    # ---- 校准 / 协议分析 / OTA / 配置分享 ----
    calib_csv = Path(__file__).resolve().parent / "exports" / "uid8读取adc.csv"
    if calib_csv.exists():
        out = app.bus.call("calib.analyze", {"path": str(calib_csv)})
        check("calib.analyze 分析校准 CSV", out["ok"] and len(out["result"]["channels"]) == 8
              and out["result"]["frames_adc"] > 0,
              f"ADC帧 {out['result']['frames_adc']}" if out["ok"] else out.get("error", ""))
        out = app.bus.call("calib.export", {"path": str(calib_csv)})
        check("calib.export 导出数据行", out["ok"] and out["result"]["rows"] >= 0,
              out.get("error", ""))
    else:
        check("calib.analyze（跳过：无 CSV）", True, str(calib_csv))

    out = app.bus.call("checksum.infer", {"data": "01 04 00 00 00 08 F3"})
    check("checksum.infer 反推 LRC", out["ok"] and out["result"]["best"] == "lrc",
          str(out["result"].get("best")) if out["ok"] else out.get("error", ""))

    out = app.bus.call("frames.inspect", {"last_n": 10})
    check("frames.inspect 有结果", out["ok"] and "count" in out["result"],
          out.get("error", ""))

    built = app.bus.call("ota.build", {"addr": 255, "cmd": 0x11, "payload": "00 00 10 00"})
    parsed = app.bus.call("ota.parse", {"hex": built["result"]["hex"]}) if built["ok"] else built
    check("ota.build/parse 往返", built["ok"] and parsed["ok"]
          and parsed["result"]["frames"][0]["checksum_ok"],
          built.get("error", "") if not built["ok"] else built["result"]["hex"])

    exported = app.bus.call("profile.export", {"name": "selftest_share"})
    imported = app.bus.call("profile.import", {"path": exported["result"]["path"],
                                               "name": "selftest_import"}) if exported["ok"] else exported
    check("profile.export/import 往返", exported["ok"] and imported["ok"]
          and imported["result"]["name"] == "selftest_import",
          exported.get("error", "") if not exported["ok"] else "")
    app.bus.call("profile.delete", {"name": "selftest_import"}, allow_dangerous=True)

    out = app.bus.call("profile.save", {"name": "selftest_cfg"})
    check("profile.save 保存配置", out["ok"], out.get("error", ""))
    check("profile.list 含新配置",
          any(x["name"] == "selftest_cfg" for x in app.bus.call("profile.list", {})["result"]))
    check("profile.delete 需授权",
          app.bus.call("profile.delete", {"name": "selftest_cfg"})["ok"] is False)
    app.bus.call("profile.delete", {"name": "selftest_cfg"}, allow_dangerous=True)

    out = app.bus.call("link.disconnect", {}, allow_dangerous=True)
    check("断开 TCP", out["ok"])
    srv.close()

    tools = app.bus.openai_tools(allow_dangerous=False)
    names = [t["function"]["name"] for t in tools]
    check("生成 LLM 工具 schema", len(tools) >= 40 and "link.disconnect" not in names,
          f"{len(tools)} 个工具, 危险命令已过滤")

    check("审计日志有记录", len(app.bus.audit(50)) >= 5)
    app.close()
    print("\n结论：" + ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


# ---------------- 主入口 ----------------
def main() -> int:
    parser = argparse.ArgumentParser(description="串口调试助手 · AI 可控版")
    parser.add_argument("--cli", action="store_true", help="命令行模式")
    parser.add_argument("--serve", action="store_true", help="无界面常驻服务，供外部 Agent 控制")
    parser.add_argument("--selftest", action="store_true", help="无硬件自测")
    parser.add_argument("--no-mcp", action="store_true", help="不启动 MCP 服务")
    parser.add_argument("--no-rpc", action="store_true", help="不启动 HTTP 控制端点")
    parser.add_argument("--mcp-port", type=int, default=8765)
    parser.add_argument("--rpc-port", type=int, default=8766)
    parser.add_argument("--rpc-token", default="", help="HTTP 控制端点访问 token（也可用 SERIAL_RPC_TOKEN）")
    parser.add_argument("--rpc-allow-danger", action="store_true",
                        help="显式允许 HTTP 端点的危险命令（默认禁用；也可用 SERIAL_RPC_ALLOW_DANGEROUS=1）")
    parser.add_argument("--rpc-no-danger", action="store_true",
                        help="兼容旧参数；危险命令现在默认已禁用，此开关可显式强制关闭")
    parser.add_argument("--script-isolation", choices=("process", "thread"), default=None,
                        help="脚本执行隔离模式：process（默认，独立子进程）/ thread（回退兼容，宿主线程内执行）。"
                             "也可用 SERIAL_SCRIPT_ISOLATION 环境变量；显式参数优先")
    parser.add_argument("--script-memory-mb", type=int, default=None,
                        help="每个脚本 Worker 的 Job Object 内存上限（MB，默认 512；0=禁用）。"
                             "也可用 SERIAL_SCRIPT_JOB_MEMORY_MB")
    parser.add_argument("--script-cpu-percent", type=int, default=None,
                        help="每个脚本 Worker 的 CPU 硬上限百分比（1~100，默认 25；0=禁用）。"
                             "也可用 SERIAL_SCRIPT_JOB_CPU_PERCENT")
    parser.add_argument("--script-job-required", action="store_true", default=None,
                        help="严格模式：OS 级护栏不可用时拒绝启动脚本 Worker，而不是降级运行。"
                             "也可用 SERIAL_SCRIPT_JOB_REQUIRED=1")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    app = App(
        isolation=args.script_isolation,
        job_limits=JobLimits.resolve(memory_mb=args.script_memory_mb,
                                     cpu_percent=args.script_cpu_percent,
                                     required=args.script_job_required),
    )
    ensure_demo_script(app)

    if not args.no_mcp:
        import mcp_server
        mcp_server.serve(app, port=args.mcp_port)

    if not args.no_rpc:
        import rpc_server
        danger = True if args.rpc_allow_danger else (False if args.rpc_no_danger else None)
        rpc_server.serve(app, port=args.rpc_port, token=args.rpc_token,
                         dangerous_enabled=danger)

    if args.serve:
        print("控制端点已就绪")
        print(f"  HTTP  http://127.0.0.1:{args.rpc_port}/call     （推荐，curl 即可）")
        print(f"  MCP   http://127.0.0.1:{args.mcp_port}/mcp")
        print("  CLI   python tools/rpc.py call frames.tail '{\"n\":5}'")
        print("Ctrl+C 退出")
        try:
            while True:
                time.sleep(0.1)
                app.tick()
        except KeyboardInterrupt:
            print()
            return 0
        finally:
            app.close()

    if args.cli:
        try:
            return cli(app)
        finally:
            if app.serial.is_open:
                app.bus.call("port.close", {}, allow_dangerous=True)
            app.close()

    from PySide6.QtWidgets import QApplication
    from ui.main_window import MainWindow

    qt = QApplication(sys.argv)
    qt.setApplicationName("SerialDebugAI")
    # 显式设置默认字体：Qt 默认字体的 pointSize 是 -1，部分控件在渲染时会触发
    # "QFont::setPointSize: Point size <= 0 (-1)" 警告；给个正数字号即可消除
    from PySide6.QtGui import QFont
    qt.setFont(QFont("Microsoft YaHei", 9))
    window = MainWindow(app)
    window.show()
    try:
        return qt.exec()
    finally:
        app.close()


if __name__ == "__main__":
    raise SystemExit(main())
