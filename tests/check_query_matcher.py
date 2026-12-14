"""回归：query 响应匹配过滤（P1 / 主动上报与应答消歧）。

历史缺陷：_query_lock 只能保证事务不串扰，但设备主动上报帧落在事务窗口内时，
query 会把上报帧当成本次请求的应答返回。新增 response_matcher 后，只有满足
条件的帧算应答；未匹配的帧仍留在缓冲里，可被 frames.tail/capture 看到。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
from core.frames import Frame


class ReportingLink:
    """write() 时同步注入一帧主动上报 + 一帧真正的应答。"""

    REPORT = bytes.fromhex("EF EF 00 04 FF 00 01 E2")
    ANSWER = bytes.fromhex("01 03 04 00 10 20 30 3E 6B")

    def __init__(self, app):
        self.app = app
        self.writes = []

    def write(self, payload: bytes) -> None:
        self.writes.append(payload)
        self.app._on_frame_for("default", self.REPORT)
        self.app._on_frame_for("default", self.ANSWER)


class FieldLink(ReportingLink):
    """额外注入一帧带解析字段的主动上报，用于 fields 条件测试。"""

    def write(self, payload: bytes) -> None:
        super().write(payload)
        self.app.buffer.append(Frame(
            seq=self.app.buffer.next_seq(), ts=time.time(),
            raw=bytes.fromhex("AA AA 00 06 01 02"),
            direction="tx", fields={"tag": "report", "fc": 1},
        ))


def query(app, **kwargs):
    return app.cmd_query("01 03 00 00 00 02", timeout_ms=200, idle_ms=0, **kwargs)


def main() -> int:
    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    # ---- 不带 matcher：历史行为不变，两帧都返回 ----
    app1 = App()
    app1._require_link = lambda: ReportingLink(app1)
    out = query(app1)
    ck("无 matcher 时两帧都返回（兼容）", out["frame_count"] == 2, str(out["frames"]))
    ck("无 matcher 时 unmatched_frames=0", out["unmatched_frames"] == 0)
    ck("无 matcher 时 timeout=false", out["timeout"] is False)

    # ---- contains / prefix / hex 三种 HEX 条件 ----
    for label, matcher in (
        ("contains", {"contains": "01 03 04"}),
        ("hex", {"hex": "0x010304"}),
        ("prefix", {"prefix": "01 03"}),
    ):
        app = App()
        app._require_link = lambda a=app: ReportingLink(a)
        out = query(app, response_matcher=matcher)
        got = [f["hex"].replace(" ", "") for f in out["frames"]]
        ck(f"{label} 条件只返回应答帧", got == [ReportingLink.ANSWER.hex().upper()], str(got))
        ck(f"{label} 条件统计未匹配帧", out["unmatched_frames"] == 1, str(out))
        ck(f"{label} 条件 timeout=false", out["timeout"] is False)

    # ---- 长度与方向条件 ----
    app2 = App()
    app2._require_link = lambda: FieldLink(app2)
    out = query(app2, response_matcher={"min_len": 9, "max_len": 10})
    ck("长度条件只返回 9 字节应答",
       out["frame_count"] == 1 and out["frames"][0]["len"] == len(ReportingLink.ANSWER),
       str(out["frames"]))
    out = query(app2, response_matcher={"fields": {"tag": "report", "fc": 1}})
    ck("fields 条件命中解析字段帧", out["frame_count"] == 1 and out["frames"][0]["dir"] == "tx",
       str(out["frames"]))
    out = query(app2, response_matcher={"dir": "rx", "contains": "EF EF"})
    ck("多个条件叠加（dir+contains）", out["frame_count"] == 1
       and out["frames"][0]["hex"].startswith("EF EF"), str(out["frames"]))

    # ---- 无命中：超时但保留全部帧计数 ----
    app3 = App()
    app3._require_link = lambda: ReportingLink(app3)
    out = query(app3, response_matcher={"contains": "DE AD BE EF"})
    ck("无命中时 timeout=true 且 frames 为空",
       out["timeout"] is True and out["frame_count"] == 0, str(out))
    ck("无命中时 unmatched_frames 统计全部帧", out["unmatched_frames"] == 2, str(out))

    # ---- 空 matcher 拒绝 ----
    app4 = App()
    app4._require_link = lambda: ReportingLink(app4)
    try:
        query(app4, response_matcher={})
        ck("空 matcher 被拒绝", False)
    except ValueError as exc:
        ck("空 matcher 被拒绝", "matcher" in str(exc), str(exc))

    # ---- 未匹配帧仍在缓冲里，可被外部观察 ----
    frames = app3.cmd_frames_tail(5)
    ck("主动上报帧未被丢弃，可在缓冲中观察",
       any("EF EF" in f["hex"] for f in frames), str([f["hex"] for f in frames]))

    # ---- 命令总线（GUI / HTTP / MCP 共用的入口）必须透传新参数 ----
    app5 = App()
    app5._require_link = lambda: ReportingLink(app5)
    result = app5.bus.call("query", {"data": "01 03 00 00 00 02",
                                     "response_matcher": {"contains": "01 03 04"}})
    ck("命令总线透传 response_matcher", result.get("ok")
       and result["result"]["frame_count"] == 1, str(result)[:200])

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
