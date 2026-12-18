"""回归：命令能力分级（capability）与 AI 侧的强制闸门（P0）。

设计：capability 叠加在 risk 之上，AI 来源在 CommandBus.call 统一入口强制：
  - persistent / destructive 禁止 AI 直接调用
  - write_once 需 ai_intent=True（本轮明确授权）
  - read / analyze / draft 放行
非 AI 来源（gui / cli / scenario / agent）行为完全不变。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.llm import _ai_write_intent_allowed, _scenario_intent_allowed
from agent.tools import build_tools
from core.app import App
from core.bus import (AI_FORBIDDEN_CAPABILITIES, CAPABILITIES, CAPABILITY_BY_RISK,
                      Command, CommandBus)


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 1. capability 派生：默认按 risk ----
    for risk, cap in CAPABILITY_BY_RISK.items():
        c = Command("t_" + risk, "t", risk, lambda: {})
        ck(f"默认派生 {risk}→{cap}", c.capability == cap, c.capability)

    # ---- 2. 显式覆盖优先于 risk 派生 ----
    ck("scenario.save(risk=write) 覆盖为 draft",
       Command("scenario.save", "x", "write", lambda: {}).capability == "draft")
    ck("timer.start(risk=write) 覆盖为 persistent",
       Command("timer.start", "x", "write", lambda: {}).capability == "persistent")
    ck("protocol.analyze(risk=readonly) 覆盖为 analyze",
       Command("protocol.analyze", "x", "readonly", lambda: {}).capability == "analyze")
    ck("scenario.run(risk=dangerous) 仍为 destructive（无覆盖）",
       Command("scenario.run", "x", "dangerous", lambda: {}).capability == "destructive")

    # ---- 3. 非法 capability 注册被拒 ----
    cb = CommandBus()
    try:
        cb.register(Command("bad", "x", "write", lambda: {}, capability="admin"))
        ck("非法 capability 注册被拒", False, "未拒绝")
    except ValueError:
        ck("非法 capability 注册被拒", True)

    # ---- 4. 真实 App 命令表：所有 capability 合法 ----
    app = App()
    specs = app.bus.specs()
    ck("所有命令 capability 合法",
       all(s["capability"] in CAPABILITIES for s in specs),
       str([s["name"] for s in specs if s.get("capability") not in CAPABILITIES]))
    caps = {s["name"]: s["capability"] for s in specs}
    ck("send 是 write_once", caps.get("send") == "write_once", caps.get("send", ""))
    ck("query 是 write_once", caps.get("query") == "write_once", caps.get("query", ""))
    ck("timer.start 是 persistent", caps.get("timer.start") == "persistent", caps.get("timer.start", ""))
    ck("macro.loop_start 是 persistent",
       caps.get("macro.loop_start") == "persistent", caps.get("macro.loop_start", ""))
    ck("scenario.run 是 destructive", caps.get("scenario.run") == "destructive", caps.get("scenario.run", ""))
    ck("protocol.analyze 是 analyze", caps.get("protocol.analyze") == "analyze", caps.get("protocol.analyze", ""))
    ck("scenario.save 是 draft", caps.get("scenario.save") == "draft", caps.get("scenario.save", ""))

    # ---- 5. AI 来源：persistent/destructive 一律拒绝 ----
    # destructive 属危险命令，先带 allow_dangerous=True 越过 danger 闸门，
    # 以单独验证 capability 闸门确实生效（否则 danger 闸门就会拦下）。
    for name in ("timer.start", "macro.loop_start", "scenario.run", "port.close"):
        args = {"data": "00"} if name == "timer.start" else {}
        r = app.bus.call(name, args, source="ai", ai_intent=True, allow_dangerous=True)
        ck(f"AI 调用 {name} 被拒", not r["ok"] and "不得直接调用" in r.get("error", ""),
           r.get("error", ""))

    # ---- 6. AI 来源：write_once 无 ai_intent 拒绝、有则放行 ----
    r = app.bus.call("send", {"data": "00"}, source="ai")
    ck("AI send 无授权被拒", not r["ok"] and "明确授权" in r.get("error", ""), r.get("error", ""))
    # 开一个 loop:// 口用于 send 放行验证
    app.bus.call("port.open", {"port": "loop://", "baud": 115200})
    r = app.bus.call("send", {"data": "EF EF"}, source="ai", ai_intent=True)
    ck("AI send 有本轮授权放行", r["ok"], r.get("error", ""))
    r = app.bus.call("query", {"data": "00", "timeout_ms": 10}, source="ai", ai_intent=True)
    ck("AI query 有本轮授权放行", r["ok"], r.get("error", ""))

    # ---- 7. AI 来源：read/analyze/draft 放行 ----
    for name, args in (("app.status", {}), ("protocol.analyze", {"last_n": 2}),
                       ("scenario.list", {})):
        r = app.bus.call(name, args, source="ai")
        ck(f"AI 调用 {name} 放行", r["ok"], r.get("error", ""))

    # ---- 8. 非 AI 来源不受影响 ----
    r = app.bus.call("send", {"data": "AA"}, source="gui")
    ck("GUI send 无需 ai_intent", r["ok"], r.get("error", ""))
    r = app.bus.call("scenario.save",
                     {"scenario": {"name": "cap_probe", "steps": [{"type": "delay", "ms": 1}]}},
                     source="scenario")
    ck("场景来源 scenario.save 不受闸门影响", r["ok"], r.get("error", ""))

    # ---- 9. 工具过滤：AI 看不到 persistent/destructive ----
    tools = app.bus.openai_tools(allow_dangerous=True,
                                 exclude_capabilities=AI_FORBIDDEN_CAPABILITIES)
    names = {t["function"]["name"] for t in tools}
    ck("AI 工具不含 timer.start", "timer.start" not in names)
    ck("AI 工具不含 scenario.run", "scenario.run" not in names)
    ck("AI 工具仍含 send", "send" in names)
    ck("AI 工具仍含 protocol.analyze", "protocol.analyze" in names)
    tools2 = build_tools(app.bus, allow_dangerous=True,
                         exclude_capabilities=AI_FORBIDDEN_CAPABILITIES)
    names2 = {t["function"]["name"] for t in tools2}
    ck("build_tools 同样排除 persistent", "timer.start" not in names2)

    # ---- 10. AI 侧 write_once 意图判定 ----
    ck("发送指令授权 send", _ai_write_intent_allowed("send", "请发送一帧 01 03"))
    ck("描述性'发送的数据'不授权 send",
       not _ai_write_intent_allowed("send", "发送的数据在哪"))
    ck("否定发送不授权", not _ai_write_intent_allowed("send", "不要发送，只看状态"))
    ck("读日志不误触发 query 的读",
       not _ai_write_intent_allowed("query", "读取设备日志配置在哪"))
    ck("明确查询授权 query", _ai_write_intent_allowed("query", "查询一下寄存器"))
    ck("原场景闸门仍保留（向后兼容）",
       _scenario_intent_allowed("scenario.run", "请运行这个场景")
       and not _scenario_intent_allowed("scenario.run", "运行日志在哪"))

    app.close()
    # 清理探测场景
    import pathlib
    for p in pathlib.Path("profiles/scenarios").glob("cap_probe.json"):
        p.unlink(missing_ok=True)

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
