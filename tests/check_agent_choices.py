"""回归：AgentLoop.ask() 对异常 choices 响应的防护（P2）。

历史 bug：resp.choices[0].message 无校验，模型返回空 choices（限流/内容审查/
异常响应）时 IndexError。GUI 因 worker 层 try 兜底不崩，但 CLI/MCP 直调会抛。
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.llm import AgentLoop, LLMConfig
from core.bus import CommandBus


def _install_fake_openai(create_fn):
    """替换 sys.modules['openai']，返回可恢复的原模块。"""
    fake = types.ModuleType("openai")
    fake.OpenAI = lambda **kw: types.SimpleNamespace(
        chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(create=create_fn)))
    prev = sys.modules.get("openai")
    sys.modules["openai"] = fake
    return prev


def _restore(name, prev):
    if prev is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = prev


class _Msg:
    def __init__(self, content="ok", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, message=None):
        self.message = message


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    def mk_agent():
        events = []
        a = AgentLoop(CommandBus(), LLMConfig(api_key="x", model="m"),
                      on_event=events.append)
        return a, events

    # ---- 1. 空 choices ----
    prev = _install_fake_openai(lambda **kw: types.SimpleNamespace(choices=[]))
    try:
        a, events = mk_agent()
        r = a.ask("hi")
        ck("空 choices 返回结构化 error 而非抛异常",
           bool(r.error) and "choices" in r.error, str(r.error))
        ck("空 choices 发 ai_error 事件",
           any(e.get("type") == "ai_error" for e in events), str(events))
    finally:
        _restore("openai", prev)

    # ---- 2. choices 非列表 ----
    prev = _install_fake_openai(lambda **kw: types.SimpleNamespace(choices="bad"))
    try:
        a, _ = mk_agent()
        r = a.ask("hi")
        ck("choices 非列表返回结构化 error", bool(r.error), str(r.error))
    finally:
        _restore("openai", prev)

    # ---- 3. choice 缺 message ----
    prev = _install_fake_openai(lambda **kw: types.SimpleNamespace(choices=[_Choice(message=None)]))
    try:
        a, _ = mk_agent()
        r = a.ask("hi")
        ck("缺 message 返回结构化 error",
           bool(r.error) and "message" in r.error, str(r.error))
    finally:
        _restore("openai", prev)

    # ---- 4. 正常响应不受影响 ----
    prev = _install_fake_openai(
        lambda **kw: types.SimpleNamespace(choices=[_Choice(message=_Msg(content="hello"))]))
    try:
        a, _ = mk_agent()
        r = a.ask("hi")
        ck("正常响应仍返回 reply", r.reply == "hello" and not r.error,
           f"reply={r.reply!r} error={r.error!r}")
    finally:
        _restore("openai", prev)

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
