"""命令参数校验回归：未知键报错 + enum/范围/长度 + 兼容开关 + 正常调用不受影响。

    python tests/check_arg_validation.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import bus as bus_mod  # noqa: E402
from core.bus import Command, CommandBus  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def make_bus() -> CommandBus:
    cb = CommandBus()
    cb.register(Command("t.echo", "回显", "readonly",
                        lambda value=None, mode="a", count=None, name=None:
                        {"value": value, "mode": mode, "count": count, "name": name},
                        params={"value": {"type": "string"},
                                "mode": {"type": "string", "enum": ["a", "b"], "default": "a"},
                                "count": {"type": "integer", "min": 1, "max": 10},
                                "name": {"type": "string", "min_len": 2, "max_len": 5}}))
    return cb


def main() -> int:
    orig_strict = bus_mod.STRICT_ARGS
    try:
        bus_mod.STRICT_ARGS = True
        cb = make_bus()

        # 1) 未知键 / 拼写错误
        out = cb.call("t.echo", {"value": "x", "intervel_ms": 10}, source="test")
        ck("拼错的参数被拒绝", out["ok"] is False and "未知参数" in out["error"], str(out))
        ck("错误信息列出拼错的键", "intervel_ms" in out["error"], str(out.get("error")))
        ck("未知键拒绝时命令未执行", "result" not in out, str(out))

        # 2) enum 校验
        out = cb.call("t.echo", {"value": "x", "mode": "c"}, source="test")
        ck("enum 非法值被拒绝", out["ok"] is False and "enum" not in out["error"]
           and "必须是" in out["error"], str(out))

        # 3) min / max
        out = cb.call("t.echo", {"count": 0}, source="test")
        ck("低于 min 被拒绝", out["ok"] is False and "不能小于" in out["error"], str(out))
        out = cb.call("t.echo", {"count": 11}, source="test")
        ck("超过 max 被拒绝", out["ok"] is False and "不能大于" in out["error"], str(out))

        # 4) min_len / max_len
        out = cb.call("t.echo", {"name": "x"}, source="test")
        ck("短于 min_len 被拒绝", out["ok"] is False and "长度不能小于" in out["error"], str(out))
        out = cb.call("t.echo", {"name": "longname"}, source="test")
        ck("长于 max_len 被拒绝", out["ok"] is False and "长度不能大于" in out["error"], str(out))

        # 5) 类型收敛 + 合法值正常执行
        out = cb.call("t.echo", {"value": "x", "count": "5", "name": "abc", "mode": "b"},
                      source="test")
        ck("合法参数执行成功", out["ok"] is True, str(out))
        ck("整数字符串收敛为 int", out["result"]["count"] == 5, str(out.get("result")))
        ck("enum 合法值通过", out["result"]["mode"] == "b", str(out.get("result")))

        # 6) 兼容开关：关闭严格模式后未知键被忽略（旧行为）
        bus_mod.STRICT_ARGS = False
        cb2 = make_bus()
        out = cb2.call("t.echo", {"value": "x", "intervel_ms": 10}, source="test")
        ck("兼容模式忽略未知键", out["ok"] is True, str(out))
        ck("兼容模式未打印未知键警告到结果", "intervel_ms" not in str(out.get("result")), str(out))
    finally:
        bus_mod.STRICT_ARGS = orig_strict

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
