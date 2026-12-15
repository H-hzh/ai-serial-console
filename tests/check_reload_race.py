"""脚本热重载并发竞态回归：加载期间切换/停用脚本不得覆盖当前 executor。

    python tests/check_reload_race.py

用可控的假 executor 在 load() 内部阻塞，精确制造"锁外加载"窗口，
无需依赖真实进程启动耗时或调度运气。
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.scripts import ScriptEngine  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


class FakeExecutor:
    """假 executor：gate 非 None 时 load 阻塞；记录 close 调用。"""

    def __init__(self, tag: str, gate: threading.Event | None = None) -> None:
        self.tag = tag
        self.gate = gate
        self.entered = threading.Event()
        self.closed = False

    def load(self, code: str, timeout_s: float) -> dict:
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5.0)
        return {"caps": {"parse": True, "render": False, "render_html": False},
                "warnings": []}

    def parse(self, raw: bytes, timeout_s: float) -> dict:
        return {"by": self.tag}

    def render(self, fields, raw, timeout_s) -> str:
        return ""

    def render_html(self, fields, timeout_s):
        return None

    def health(self) -> dict:
        return {"tag": self.tag, "closed": self.closed}

    def close(self) -> None:
        self.closed = True


def bump_mtime(path: Path) -> None:
    """确保 mtime 严格递增（Windows 时间精度有限）。"""
    future = path.stat().st_mtime + 2.0
    os.utime(path, (future, future))


def install_factory(eng: ScriptEngine, made: list[FakeExecutor],
                    gates: list[threading.Event | None]) -> None:
    """每次 _make_executor 按顺序从 gates 取一个门（None=不阻塞）。"""
    def factory(*args, **kwargs):
        idx = len(made)
        gate = gates[idx] if idx < len(gates) else None
        ex = FakeExecutor(f"ex{idx}", gate=gate)
        made.append(ex)
        return ex
    eng._make_executor = factory  # type: ignore[method-assign]


def wait_entered(ex: FakeExecutor, timeout: float = 3.0) -> bool:
    return ex.entered.wait(timeout)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # ---------- 场景 1：reload 加载期间 activate(B)，不得覆盖 B ----------
        eng = ScriptEngine(tmp / "s1", isolation="process")
        eng.create("a", "def parse(raw):\n    return {'v':'a'}\n")
        eng.create("b", "def parse(raw):\n    return {'v':'b'}\n")
        made: list[FakeExecutor] = []
        reload_gate = threading.Event()
        # activate(a) 创建 ex0；activate(b) 复用 ex0（不会新建）；
        # reload 创建 ex1 并阻塞；窗口内 activate(a) 复用 ex2（新建，因 reload 已换 fresh）
        install_factory(eng, made, [None, reload_gate, None, None])

        eng.activate("a")    # ex0
        eng.activate("b")    # 复用 ex0（当前 b）
        b_path = eng._path("b")
        b_path.write_text("def parse(raw):\n    return {'v':'b2'}\n", encoding="utf-8")
        bump_mtime(b_path)

        result: dict = {}

        def do_reload() -> None:
            result["v"] = eng.reload_if_changed()

        t = threading.Thread(target=do_reload, daemon=True)
        t.start()
        # 等 reload 创建 ex1 并阻塞在 reload_gate
        deadline = time.time() + 3
        while time.time() < deadline and len(made) < 2:
            time.sleep(0.01)
        ck("reload 进入阻塞加载", len(made) >= 2 and wait_entered(made[1]),
           f"made={len(made)}")
        # 锁外窗口切到 a
        eng.activate("a")
        ex_a = eng._executor
        reload_gate.set()    # 放行 reload 的 fresh.load
        t.join(timeout=5)

        ck("reload 期间切换脚本，reload 返回 False", result.get("v") is False, str(result))
        ck("executor 未被 reload 覆盖（仍是 activate 的 a）", eng._executor is ex_a,
           f"current={eng._executor.tag if eng._executor else None} expected={ex_a.tag}")
        ck("reload 新建 Worker 被关闭（无泄漏）", made[1].closed,
           str([(e.tag, e.closed) for e in made]))
        ck("激活名称一致", eng.active == "a", str(eng.active))

        # ---------- 场景 2：reload 加载期间 deactivate()，不得复活 ----------
        eng2 = ScriptEngine(tmp / "s2", isolation="process")
        eng2.create("a", "def parse(raw):\n    return {'v':'a'}\n")
        made2: list[FakeExecutor] = []
        gate2 = threading.Event()
        install_factory(eng2, made2, [None, gate2])  # activate 不阻塞 / reload 阻塞

        eng2.activate("a")   # ex0
        a_path = eng2._path("a")
        a_path.write_text("def parse(raw):\n    return {'v':'a2'}\n", encoding="utf-8")
        bump_mtime(a_path)

        result2: dict = {}

        def do_reload2() -> None:
            result2["v"] = eng2.reload_if_changed()

        t2 = threading.Thread(target=do_reload2, daemon=True)
        t2.start()
        deadline = time.time() + 3
        while time.time() < deadline and len(made2) < 2:
            time.sleep(0.01)
        ck("reload2 进入阻塞加载", len(made2) >= 2 and wait_entered(made2[1]),
           f"made2={len(made2)}")
        eng2.deactivate()    # generation++，executor 关闭，active=None
        gate2.set()          # 放行 reload 的 fresh.load
        t2.join(timeout=5)

        ck("reload 期间停用，reload 返回 False", result2.get("v") is False, str(result2))
        ck("停用后 executor 为 None，未被复活", eng2._executor is None, str(eng2._executor))
        ck("停用后 active 为 None", eng2.active is None, str(eng2.active))
        ck("reload 新建 Worker 被关闭", made2[1].closed,
           str([(e.tag, e.closed) for e in made2]))

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
