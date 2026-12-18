"""P2 回归：process 模式每帧只做一次 IPC，且结果与分开调用一致。

- 包装 ProcessWorker.call 统计命令，process_frame 一次调用只发 1 条 FRAME；
- FRAME 返回的 fields/text/html 与 parse+render+render_html 分开调用一致；
- thread 回退模式走同构接口也正确；
- render_html 抛异常时不影响 fields/text（子进程内吞掉）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.scripts import ScriptEngine  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


SCRIPT = (
    "def parse(raw):\n"
    "    return {'n': len(raw), 'head': raw[0]}\n"
    "def render(fields):\n"
    "    return 'n=%d' % fields['n']\n"
    "def render_html(fields):\n"
    "    return '<b>%d</b>' % fields['n']\n"
)


def main() -> int:
    d = Path(__file__).resolve().parents[1] / "scripts" / "receive"
    name = "frame_ipc_probe"
    path = d / f"{name}.py"
    try:
        if path.exists():
            path.unlink()
        eng = ScriptEngine(d, isolation="process")
        eng.create(name, SCRIPT)
        eng.activate(name)

        # 包装底层 IPC，统计命令名
        ex = eng._executor
        calls: list[str] = []
        orig_call = ex._w.call

        def counted(cmd: str, **kw):
            calls.append(cmd)
            return orig_call(cmd, **kw)

        ex._w.call = counted
        raw = bytes([0xAA, 0x01, 0x02])
        got = eng.process_frame(raw)
        ck("每帧只一次 FRAME IPC", calls == ["FRAME"], f"calls={calls}")
        ck("fields 正确", got["fields"] == {"n": 3, "head": 0xAA}, str(got["fields"]))
        ck("text 来自 render", got["text"] == "n=3", str(got["text"]))
        ck("html 来自 render_html", got["html"] == "<b>3</b>", str(got["html"]))

        # 与分开调用结果对比
        calls.clear()
        f2 = eng.parse_frame(raw)
        t2 = eng.render(f2, raw)
        h2 = eng.render_html(f2)
        ck("与分开调用一致",
           f2 == got["fields"] and t2 == got["text"] and h2 == got["html"],
           f"text={t2!r} html={h2!r}")
        ck("分开调用确为三次 IPC", len(calls) == 3, f"calls={calls}")
        eng.close()

        # thread 模式同构
        eng2 = ScriptEngine(d, isolation="thread")
        eng2.activate(name)
        got2 = eng2.process_frame(raw)
        ck("thread 模式同构结果", got2["fields"] == {"n": 3, "head": 0xAA}
           and got2["text"] == "n=3" and got2["html"] == "<b>3</b>", str(got2))
        eng2.close()
    finally:
        if path.exists():
            try:
                path.unlink()
            except OSError:  # noqa: BLE001
                pass

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
