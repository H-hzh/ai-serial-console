"""回归：NetManager 首次使用不预置 framing 时的属性初始化（P1）。

历史 bug：_make_udp_policy() 在 return 后写了两行初始化（死代码），
导致 self.gap_ms / self._framing_rules 从未在 __init__ 建立。
后果：App 正常路径 link.connect（TCP/UDP）首次调用直接 AttributeError；
framing_status() 在 open 前调用也 AttributeError。
此前测试都先调 framing.set 才掩盖了该缺陷。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
from core.net_mgr import NetManager


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    def mk_net():
        return NetManager(on_frame=lambda *a: None, on_event=lambda e: None)

    # ---- 1. 构造后属性即存在，不必先 framing.set ----
    n = mk_net()
    ck("__init__ 建立 gap_ms", hasattr(n, "gap_ms"), str(getattr(n, "gap_ms", None)))
    ck("__init__ 建立 _framing_rules", hasattr(n, "_framing_rules"),
       str(getattr(n, "_framing_rules", None)))
    try:
        st = n.framing_status()
        ck("open 前 framing_status 不抛异常", st.get("gap_ms", -1) > 0, str(st))
    except Exception as exc:  # noqa: BLE001
        ck("open 前 framing_status 不抛异常", False, f"{type(exc).__name__}: {exc}")

    # ---- 2. 裸 NetManager 首次 open(udp) 不需要预置 framing ----
    n2 = mk_net()
    try:
        r = n2.open("udp", local_port=0)
        ck("裸 NetManager 首次 open(udp) 成功", r.get("open") is True, str(r))
    except Exception as exc:  # noqa: BLE001
        ck("裸 NetManager 首次 open(udp) 成功", False, f"{type(exc).__name__}: {exc}")
    finally:
        n2.close()

    # ---- 3. App 正常路径 link.connect（真实用户路径）----
    for kind, kw in (("udp", {"local_port": 0}),
                     ("tcp-c", {"remote_ip": "127.0.0.1", "remote_port": 1})):
        app = App()
        try:
            out = app.bus.call("link.connect", {"kind": kind, **kw}, source="audit")
            # tcp-c 连 127.0.0.1:1 通常拒绝，但绝不能是 AttributeError
            attr_err = "AttributeError" in str(out.get("error", ""))
            ck(f"App 首次 link.connect({kind}) 无属性错误", not attr_err,
               str(out.get("error", ""))[:120])
            if kind == "udp":
                ck("App 首次 link.connect(udp) 成功", out.get("ok") is True,
                   str(out.get("error", ""))[:120])
        finally:
            app.close()

    # ---- 4. 不破坏既有 framing.set 路径 ----
    n3 = mk_net()
    try:
        n3.set_framing(rules=[], gap_ms=50)
        r = n3.open("udp", local_port=0)
        # open() 自身带 gap_ms 参数（默认 30）会覆盖 set_framing 的值，属既有语义；
        # 这里只断言不抛异常、连接成功，不锁定 gap_ms 的具体归属。
        ck("先 framing.set 再 open 仍正常", r.get("open") is True, str(r))
    except Exception as exc:  # noqa: BLE001
        ck("先 framing.set 再 open 仍正常", False, f"{type(exc).__name__}: {exc}")
    finally:
        n3.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
