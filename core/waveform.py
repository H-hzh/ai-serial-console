"""实时波形的数据层（纯 Python，无 Qt 依赖，便于单测）。

职责：把接收事件里的解析字段 ``fields`` 抽成按通道存放的 (时间戳, 数值) 序列。
UI 只负责把这里的数据画成曲线，不参与数据筛选与存储。

设计约束：
- 每个通道是一个有界 ``deque``，容量固定，避免长时间运行内存无界增长；
- 只接受 ``int`` / ``float``（``bool`` 是 ``int`` 子类，必须显式排除），
  字符串 / None / 字典一律忽略，避免把状态码当数值画；
- 通道键 = ``(会话名, 字段名)``，同名不同会话互不串数据；
- 时间戳用帧自带的 ``ts``（字符串或数值均可原样保留），保证 X 轴与终端一致。
"""

from __future__ import annotations

import math
import threading
from collections import deque
from typing import Any, Iterable


class WaveformStore:
    """按 (session, field) 存放数值采样点的线程安全环形缓冲。"""

    def __init__(self, capacity: int = 2000) -> None:
        self.capacity = max(1, int(capacity))
        self._channels: dict[tuple[str, str], deque[tuple[Any, float]]] = {}
        self._seen_fields: dict[str, set[str]] = {}
        self._lock = threading.RLock()

    # ---------- 写入 ----------
    def feed_event(self, event: dict) -> list[tuple[str, str, Any, float]]:
        """从一个 rx 事件提取数值字段入库，返回本次新增的采样点列表。

        事件格式与 UI ``_pump`` 中的 ``rx`` 事件一致：
        ``event["session"]``、``event["frame"]["ts"]``、``event["frame"]["fields"]``。
        无 fields / fields 非 dict / 无数值字段时返回空列表（不算错误）。
        """
        frame = event.get("frame")
        if not isinstance(frame, dict):
            return []
        fields = frame.get("fields")
        if not isinstance(fields, dict):
            return []
        session = str(event.get("session") or frame.get("session") or "默认")
        ts = frame.get("ts", "")
        added: list[tuple[str, str, Any, float]] = []
        with self._lock:
            for key, raw in fields.items():
                name = str(key)
                if name.startswith("_"):
                    continue
                # 顶层数值 + 嵌套数值都展开成通道（温度脚本把 8 路值放 values[]）
                for path, value in _flatten_values(name, raw):
                    ch = (session, path)
                    buf = self._channels.get(ch)
                    if buf is None:
                        buf = deque(maxlen=self.capacity)
                        self._channels[ch] = buf
                    buf.append((ts, value))
                    self._seen_fields.setdefault(session, set()).add(path)
                    added.append((session, path, ts, value))
        return added

    # ---------- 读取 ----------
    def channels(self, session: str | None = None) -> list[tuple[str, str]]:
        """返回已有通道键列表；给定会话时只返回该会话的。"""
        with self._lock:
            keys = list(self._channels)
        if session is not None:
            keys = [k for k in keys if k[0] == session]
        return sorted(keys)

    def fields_for(self, session: str) -> list[str]:
        """返回某会话出现过的数值字段名（供通道勾选列表）。"""
        with self._lock:
            return sorted(self._seen_fields.get(session, set()))

    def points(self, session: str, field: str, limit: int | None = None) -> list[tuple[Any, float]]:
        """取一个通道的采样点；limit 为 None 时取全部（不超过容量）。"""
        with self._lock:
            buf = self._channels.get((session, field))
            if not buf:
                return []
            data = list(buf)
        return data[-limit:] if limit and limit > 0 else data

    def snapshot(self) -> dict[tuple[str, str], list[tuple[Any, float]]]:
        """深拷贝当前所有通道，供冻结/导出使用。"""
        with self._lock:
            return {key: list(buf) for key, buf in self._channels.items()}

    # ---------- 维护 ----------
    def clear(self, session: str | None = None) -> None:
        """清空数据；给定会话时只清该会话，否则清全部。"""
        with self._lock:
            if session is None:
                self._channels.clear()
                self._seen_fields.clear()
                return
            for key in [k for k in self._channels if k[0] == session]:
                del self._channels[key]
            self._seen_fields.pop(session, None)

    def counts(self) -> dict[tuple[str, str], int]:
        """各通道当前点数（诊断/测试用）。"""
        with self._lock:
            return {key: len(buf) for key, buf in self._channels.items()}


def _as_number(value: Any) -> float | None:
    """把字段值转成可绘制的有限浮点数；不可转换或 NaN/Inf 返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None
    return None


def _flatten_values(prefix: str, value: Any, depth: int = 0,
                    max_depth: int = 3) -> list[tuple[str, float]]:
    """把嵌套的 list/dict 数值展开成 ``前缀[下标]`` / ``前缀.键`` 通道。

    - 解析脚本常把多通道值放进 ``values`` 列表（如 8 路温度），不展开就画不出曲线；
    - 限制深度与总量，避免深层/巨型对象把通道数撑爆；
    - bool / 字符串 / None 不产生通道。
    """
    num = _as_number(value)
    if num is not None:
        return [(prefix, num)]
    if depth >= max_depth:
        return []
    out: list[tuple[str, float]] = []
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value[:64]):
            out.extend(_flatten_values(f"{prefix}[{i}]", item, depth + 1, max_depth))
    elif isinstance(value, dict):
        for key, item in list(value.items())[:64]:
            k = str(key)
            if k.startswith("_"):
                continue
            out.extend(_flatten_values(f"{prefix}.{k}", item, depth + 1, max_depth))
    return out


def numeric_fields(fields: Iterable[tuple[str, Any]]) -> dict[str, float]:
    """便捷函数：从 (key, value) 可迭代对象里筛出数值字段。"""
    out: dict[str, float] = {}
    for key, value in fields:
        num = _as_number(value)
        if num is not None:
            out[str(key)] = num
    return out
