"""波形数据层验证：数值筛选、有界环形缓冲、多会话隔离、清空与快照。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.waveform import WaveformStore, _as_number, numeric_fields  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def event(session: str, ts: str, fields: dict) -> dict:
    return {"session": session, "frame": {"ts": ts, "fields": fields}}


def main() -> int:
    # 数值筛选：bool / 字符串 / None / NaN / Inf 都不算波形数值
    ck("int 可转数值", _as_number(42) == 42.0)
    ck("float 可转数值", _as_number(3.14) == 3.14)
    ck("bool 被排除", _as_number(True) is None and _as_number(False) is None)
    ck("字符串被排除", _as_number("25") is None)
    ck("None 被排除", _as_number(None) is None)
    ck("NaN/Inf 被排除", _as_number(float("nan")) is None
       and _as_number(float("inf")) is None)
    ck("numeric_fields 批量筛选",
       numeric_fields([("a", 1), ("b", True), ("c", "x"), ("d", 2.5)]) == {"a": 1.0, "d": 2.5})

    store = WaveformStore(capacity=3)
    added = store.feed_event(event("s1", "t0", {"temp": 25.0, "flow": 10, "ok": True, "name": "x"}))
    ck("只提取数值字段（排除 bool/字符串）",
       len(added) == 2 and {a[1] for a in added} == {"temp", "flow"}, str(added))
    ck("通道按会话+字段建立", set(store.channels()) == {("s1", "temp"), ("s1", "flow")})
    ck("字段列表可枚举", store.fields_for("s1") == ["flow", "temp"])

    # 有界环形缓冲：容量 3，写入 5 点只留最后 3 点
    for i in range(5):
        store.feed_event(event("s1", f"t{i}", {"temp": i}))
    pts = store.points("s1", "temp")
    ck("环形缓冲有界（只留最后 3 点）",
       len(pts) == 3 and [p[1] for p in pts] == [2.0, 3.0, 4.0], str(pts))
    ck("时间戳随点保留", [p[0] for p in pts] == ["t2", "t3", "t4"])
    ck("limit 参数截取末尾", [p[1] for p in store.points("s1", "temp", limit=2)] == [3.0, 4.0])

    # 多会话隔离
    store.feed_event(event("s2", "u0", {"temp": 99.0}))
    ck("多会话同名字段互不串数据", store.counts()[("s1", "temp")] == 3
       and store.counts()[("s2", "temp")] == 1)
    ck("fields_for 按会话过滤", store.fields_for("s2") == ["temp"])
    ck("channels 按会话过滤", store.channels("s2") == [("s2", "temp")])

    # 快照深拷贝：改快照不影响原数据
    snap = store.snapshot()
    snap[("s1", "temp")].clear()
    ck("快照是深拷贝", len(store.points("s1", "temp")) == 3)

    # 清空：只清指定会话
    store.clear("s2")
    ck("清空指定会话不影响其他会话",
       ("s2", "temp") not in store.counts() and store.counts()[("s1", "temp")] == 3)
    store.clear()
    ck("清空全部", store.counts() == {} and store.fields_for("s1") == [])

    # 嵌套数值展开（温度脚本把 8 路值放 values[]）
    s2 = WaveformStore(capacity=10)
    added2 = s2.feed_event(event("t", "x", {
        "kind": "adc32",                      # 字符串不画
        "ok": True,                           # bool 不画
        "values": [100, 200, 300],
        "extra": {"ch_a": 1.5, "ch_b": 2.5},
    }))
    names = {a[1] for a in added2}
    ck("嵌套 list 数值展开为通道", {"values[0]", "values[1]", "values[2]"} <= names, str(names))
    ck("嵌套 dict 数值展开为通道", {"extra.ch_a", "extra.ch_b"} <= names, str(names))
    ck("嵌套里的字符串/bool 不画", "kind" not in names and "ok" not in names, str(names))
    s2.feed_event(event("t", "y", {"deep": {"a": {"b": {"c": {"d": 1}}}}}))
    ck("深度截断防通道爆炸", "deep.a.b.c.d" not in s2.fields_for("t"),
       str(s2.fields_for("t")))

    # 异常事件不崩
    ck("无 fields 事件安全忽略", store.feed_event({"session": "s", "frame": {}}) == [])
    ck("fields 非 dict 安全忽略",
       store.feed_event({"session": "s", "frame": {"fields": [1, 2]}}) == [])
    ck("无 frame 事件安全忽略", store.feed_event({"session": "s"}) == [])

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
