"""帧模型、环形缓冲与断帧策略。"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from .framing import FramingRule


@dataclass
class Frame:
    seq: int
    ts: float
    raw: bytes
    direction: str = "rx"
    fields: dict | None = None
    note: str = ""
    src: str = ""

    def to_dict(self, with_fields: bool = True) -> dict:
        out = {
            "seq": self.seq,
            "ts": time.strftime("%H:%M:%S", time.localtime(self.ts)) + f".{int(self.ts * 1000) % 1000:03d}",
            "dir": self.direction,
            "len": len(self.raw),
            "hex": " ".join(f"{b:02X}" for b in self.raw),
        }
        if self.src:
            out["src"] = self.src
        if self.note:
            out["note"] = self.note
        if with_fields:
            out["fields"] = self.fields
        return out


class FrameBuffer:
    """有界环形缓冲。AI 观察数据只允许通过 tail/capture，避免上下文爆炸。"""

    def __init__(self, capacity: int = 2000) -> None:
        self.capacity = capacity
        self._frames: list[Frame] = []
        self._lock = threading.RLock()
        self._seq = 0
        self.total_bytes = 0
        self.total_frames = 0

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def append(self, frame: Frame) -> None:
        with self._lock:
            self._frames.append(frame)
            self.total_frames += 1
            self.total_bytes += len(frame.raw)
            if len(self._frames) > self.capacity:
                del self._frames[: len(self._frames) - self.capacity]

    def tail(self, n: int = 20, with_fields: bool = True) -> list[dict]:
        with self._lock:
            items = self._frames[-max(1, n):]
            return [f.to_dict(with_fields) for f in items]

    def frames_since(self, seq: int, with_fields: bool = True) -> list[dict]:
        with self._lock:
            return [f.to_dict(with_fields) for f in self._frames if f.seq > seq]

    def raw_frames(self, n: int = 50) -> list[Frame]:
        with self._lock:
            return list(self._frames[-max(1, n):])

    def last_seq(self) -> int:
        with self._lock:
            return self._frames[-1].seq if self._frames else 0

    def resize(self, capacity: int) -> int:
        """调整上限；超出部分从最旧的开始丢。"""
        with self._lock:
            self.capacity = max(100, int(capacity))
            if len(self._frames) > self.capacity:
                del self._frames[: len(self._frames) - self.capacity]
            return self.capacity

    def clear(self) -> int:
        with self._lock:
            count = len(self._frames)
            self._frames.clear()
            return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)


class FramingPolicy:
    """两种断帧模式：

    gap（默认，零回归）——字节流停止 gap_ms 后切成一帧，与常见串口助手一致；
    rules ——按协议结构定界（帧头/长度/帧尾/校验），解决连续发送粘包与 TCP 字节流无边界。

    规则模式下 feed() 会立刻把凑齐的完整帧放进 _ready 队列；半包留在 _acc 等下一片；
    ready() 只看队列，不再依赖时间，所以设备不间断发送也能正确切分。

    线程边界：feed / ready / pop / reset / stats / pending / set_rules 全部由 RLock
    保护，采集线程喂数据、命令线程读统计可安全并发。on_drop 回调在同线程锁内触发，
    回调里不要跨线程同步等待本对象的其它操作（RLock 只保证同一线程可重入）。
    """

    def __init__(self, gap_ms: int = 15, max_frame_bytes: int = 8192,
                 rules: list[FramingRule] | None = None,
                 overflow_policy: str = "drop",
                 on_drop: Any | None = None,
                 modbus_stale_s: float = 5.0) -> None:
        self.gap = max(1, gap_ms) / 1000.0
        self.max_frame_bytes = max_frame_bytes
        # Modbus 半包最长等待时间：超时后丢弃残包，避免半包长期占用缓冲。
        # 设 0 关闭超时（仅靠长度上限兜底）。默认 5s 远大于正常 RTU 帧间隔。
        self.modbus_stale_s = max(0.0, float(modbus_stale_s))
        self.rules: list[FramingRule] = list(rules or [])
        # 超长帧策略：drop=历史行为（超限丢弃，兼容）；emit=超限数据作为一帧吐出不丢
        self.overflow_policy = "emit" if overflow_policy == "emit" else "drop"
        self.on_drop = on_drop          # 可选回调 on_drop(reason, nbytes)
        self._lock = threading.RLock()   # feed / ready / pop / stats 共用同一把锁
        self._acc = bytearray()
        self._last_byte_ts = 0.0
        self._ready: deque[bytes] = deque()
        # 可观测性统计（累计，跨 reset 不清零，便于长期监控）
        self.dropped_bytes = 0
        self.dropped_chunks = 0
        self.overflows = 0
        self.modbus_stale_drops = 0     # 半包超时丢弃次数
        self.modbus_bound_drops = 0     # 超限裁剪丢弃次数

    def _note_drop(self, reason: str, nbytes: int) -> None:
        if nbytes <= 0:
            return
        self.dropped_bytes += nbytes
        self.dropped_chunks += 1
        if self.on_drop is not None:
            try:
                self.on_drop(reason, nbytes)
            except Exception:  # noqa: BLE001 - 统计回调不该影响采集
                pass

    def stats(self) -> dict:
        """断帧健康度：待处理半包 + 累计丢弃/超限，供 UI 与命令层观测。"""
        with self._lock:
            return {
                "mode": self.mode,
                "pending": len(self._acc) if self.rules else 0,
                "dropped_bytes": self.dropped_bytes,
                "dropped_chunks": self.dropped_chunks,
                "overflows": self.overflows,
                "overflow_policy": self.overflow_policy,
                "modbus_stale_drops": self.modbus_stale_drops,
                "modbus_bound_drops": self.modbus_bound_drops,
                "modbus_auto_collisions": sum(
                    getattr(r, "auto_collisions", 0) for r in self.rules),
            }

    @property
    def mode(self) -> str:
        return "rules" if self.rules else "gap"

    def set_rules(self, rules: list[FramingRule] | None) -> None:
        """运行时换规则（不打断已建立的连接）。"""
        with self._lock:
            self.rules = list(rules or [])
            self._acc.clear()
            self._ready.clear()

    def _is_modbus(self) -> bool:
        return bool(self.rules) and all(r.mode == "modbus" for r in self.rules)

    def _bound_modbus(self) -> None:
        """Modbus 无帧头，_find_header() 恒返回 0，通用 _bound() 的 no_header
        分支永远进不去。这里独立处理：超限且没有 CRC 有效帧时，从最后一个
        合法站地址字节处裁剪，保证缓冲回落到上限内并计入丢弃统计。
        """
        if len(self._acc) <= self.max_frame_bytes:
            return
        buf = bytes(self._acc)
        keep = -1
        for i, b in enumerate(buf):
            if b <= 247:                   # 合法 Modbus 站地址
                keep = i
        excess = len(buf) if keep < 0 else max(keep, len(buf) - self.max_frame_bytes)
        self.overflows += 1
        self.modbus_bound_drops += 1
        self._note_drop("modbus_bound_overflow", excess)
        del self._acc[:excess]

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            if self.rules:
                # 新数据到来时先判半包超时：跨过 stale 窗口的残包不再与后续字节拼接
                if (self._is_modbus() and self.modbus_stale_s > 0 and self._acc
                        and time.time() - self._last_byte_ts > self.modbus_stale_s):
                    self.modbus_stale_drops += 1
                    self._note_drop("modbus_stale", len(self._acc))
                    self._acc.clear()
                self._acc.extend(chunk)
                self._last_byte_ts = time.time()
                self._extract()
                if self._is_modbus():
                    self._bound_modbus()
                else:
                    self._bound()
            else:
                self._acc.extend(chunk)
                self._last_byte_ts = time.time()
                if len(self._acc) >= self.max_frame_bytes:
                    self._handle_overflow()

    def _handle_overflow(self) -> None:
        """gap 模式缓冲超限：原来静默 pop() 丢弃返回值，现在明确计数并可吐出不丢。"""
        self.overflows += 1
        n = len(self._acc)
        if self.overflow_policy == "emit":
            # 不丢数据：把满缓冲作为一帧送入 ready 队列，交给调用方
            self._ready.append(bytes(self._acc))
            self._acc.clear()
        else:
            self._note_drop("gap_overflow", n)
            self._acc.clear()

    def _bound(self) -> None:
        """防止噪声把缓冲撑爆：超限且没有帧头时从头丢到只剩一个最大帧。"""
        if len(self._acc) <= self.max_frame_bytes:
            return
        if self._find_header() < 0:
            excess = len(self._acc) - self.max_frame_bytes
            self.overflows += 1
            self._note_drop("no_header_overflow", excess)
            del self._acc[:excess]

    def _find_header(self) -> int:
        """返回缓冲里最早的可能帧起点；没有明确帧头（raw/modbus）返回 0。"""
        best = -1
        for rule in self.rules:
            if rule.header:
                idx = bytes(self._acc).find(rule.header)
            elif rule.mode in ("raw", "modbus"):
                idx = 0
            else:
                idx = -1
            if idx >= 0 and (best < 0 or idx < best):
                best = idx
        return best

    def _extract_modbus(self) -> bool:
        """Modbus 无帧头：逐字节搜索 CRC 有效的帧起点，跳过噪声前缀。

        单纯用 frame_length()==0 判断半包会把噪声误当成半包而永远卡住缓冲
        （随机噪声模糊测试 200 组只恢复 34 组）。这里直接扫描所有可能起点，
        找到 CRC 通过的整帧就切出；找不到才当作半包等待后续字节。
        """
        # memoryview 避免对每个起点做 O(n) 的 bytes 切片拷贝：
        # 原实现 buf = bytes(self._acc) 后再 buf[i:] 会在每个起点复制剩余全部字节，
        # 8KB 缓冲最坏 O(n²)。这里用只读视图零拷贝扫描，CRC 也走查表实现。
        # 有效帧可能位于缓冲尾部（前面全是噪声），不能截断起点范围，
        # 必须扫到 len(view)-1；零拷贝视图 + CRC 查表已把每起点成本降到 O(帧长)。
        view = memoryview(self._acc)
        total = len(view)
        for rule in self.rules:
            if rule.mode != "modbus":
                continue
            for i in range(total):
                if view[i] > 247:              # 合法 Modbus 站地址 0~247
                    continue
                size = rule.frame_length(view[i:])
                if size <= 0 or i + size > total:
                    continue
                if not rule._crc_valid(view[i:i + size]):
                    continue
                # 删除/追加前必须释放视图，否则 bytearray 带导出不能 resize。
                view.release()
                if i:
                    self._note_drop("noise_prefix", i)
                    del self._acc[:i]
                self._ready.append(bytes(self._acc[:size]))
                del self._acc[:size]
                return True
        view.release()   # 本轮没命中也要释放，避免下次 feed 时残留导出
        return False

    def _extract(self) -> None:
        """循环切出所有完整帧；假帧头则跳过一个字节重找。"""
        guard = 0
        while self._acc and guard < 10000:
            guard += 1
            if self.rules and all(r.mode == "modbus" for r in self.rules):
                if self._extract_modbus():
                    continue
                break                          # 没有 CRC 有效帧 → 半包，等下一片
            start = self._find_header()
            if start < 0:
                # 没有帧头：丢弃前面的噪声，只保留末尾 max(header)-1 字节
                max_head = max((len(r.header) for r in self.rules if r.header), default=0)
                if max_head and len(self._acc) > max_head - 1:
                    n = len(self._acc) - (max_head - 1)
                    self._note_drop("noise_no_header", n)
                    del self._acc[:n]
                break
            if start > 0:
                self._note_drop("noise_prefix", start)
                del self._acc[:start]
            size = 0
            hit: FramingRule | None = None
            for rule in self.rules:
                if rule.header and not self._acc.startswith(rule.header):
                    continue
                n = rule.frame_length(bytes(self._acc))
                if n > 0 and rule.matches(bytes(self._acc[:n])):
                    hit, size = rule, n
                    break
            if hit is None:
                # 可能是假帧头或半包：半包（长度不够）直接等下一片；
                # 有足够字节但校验不过，丢一个字节重找
                incomplete = any(
                    (not r.header or self._acc.startswith(r.header))
                    and r.frame_length(bytes(self._acc)) == 0
                    for r in self.rules
                )
                if incomplete and len(self._acc) < self.max_frame_bytes:
                    break
                self._note_drop("bad_frame_byte", 1)
                del self._acc[:1]
                continue
            self._ready.append(bytes(self._acc[:size]))
            del self._acc[:size]

    def ready(self, now: float | None = None) -> bool:
        with self._lock:
            # 溢出帧（emit 策略）与规则帧都在 _ready 里，优先吐出
            if self._ready:
                return True
            if self.rules or not self._acc:
                return False
            now = time.time() if now is None else now
            return (now - self._last_byte_ts) >= self.gap

    def pop(self) -> bytes | None:
        with self._lock:
            if self._ready:
                return self._ready.popleft()
            if self.rules or not self._acc:
                return None
            out = bytes(self._acc)
            self._acc.clear()
            return out

    def pending(self) -> int:
        """当前还没凑齐的半包字节数（gap 模式下恒为 0）。"""
        with self._lock:
            return len(self._acc) if self.rules else 0

    def reset(self) -> None:
        with self._lock:
            self._acc.clear()
            self._last_byte_ts = 0.0
            self._ready.clear()
