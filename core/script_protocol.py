"""脚本 Worker 的 IPC 协议（JSON Lines）。

设计约束（来自第二轮进程隔离方案审查）：

- 每条消息带唯一 request_id，响应必须回传同一个 id。
- 不用 pickle：fields 由用户脚本生成，在宿主反序列化任意对象等于新增 RCE。
- 明确支持类型：None/bool/int/float/str/bytes/list/tuple/dict(str 键)。
  不支持的类型返回**序列化错误**，绝不静默 ``str()`` 降级——否则 UI 表面正常、
  数据却已被破坏。
- 递归大小预算：编码过程中就扣减预算，超限立即失败，不能先构造大对象再序列化。
- stdout 专用于协议，Worker 的诊断/用户 print 全部进 stderr。

本模块被宿主与 Worker 共同导入，不得有副作用。
"""

from __future__ import annotations

import json
import math
from typing import Any, Iterator

MAX_MESSAGE_BYTES = 1_000_000     # 单条 JSON 消息上限（含请求与响应）
MAX_SOURCE_BYTES = 512_000        # 脚本源码上限
MAX_DEPTH = 16
MAX_KEYS = 200
MAX_ITEMS = 2000
MAX_STR_CHARS = 65_536
MAX_KEY_CHARS = 256

_BYTES_TAG = "__seriport_bytes_v1__"


class SerializationError(ValueError):
    """值无法安全序列化（类型不支持、超限、NaN 等）。"""


class ProtocolError(ValueError):
    """消息帧本身非法（JSON 坏、不是对象、缺字段、超限）。"""


class MessageTooLarge(ProtocolError):
    """消息超过字节上限：Worker 收到后终止，而非仅跳过这一条。"""


def _charge(budget: list[int], amount: int) -> None:
    budget[0] -= amount
    if budget[0] < 0:
        raise SerializationError("IPC 消息超过大小预算")


def _encode(value: Any, depth: int, budget: list[int]) -> Any:
    if depth > MAX_DEPTH:
        raise SerializationError(f"对象嵌套超过 {MAX_DEPTH} 层")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        # JSON 数字在部分客户端里只有 53 位精度，越界会静默丢精度
        if not -(1 << 53) <= value < (1 << 53):
            raise SerializationError("整数超出安全范围（±2^53）")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SerializationError("浮点数不能是 NaN/Infinity")
        return value
    if isinstance(value, str):
        if len(value) > MAX_STR_CHARS:
            raise SerializationError(f"字符串超过 {MAX_STR_CHARS} 字符")
        _charge(budget, len(value) + 2)
        return value
    if isinstance(value, bytes):
        if len(value) > MAX_STR_CHARS:
            raise SerializationError(f"bytes 超过 {MAX_STR_CHARS} 字节")
        hexed = value.hex()
        _charge(budget, len(hexed) + len(_BYTES_TAG) + 16)
        return {_BYTES_TAG: hexed}
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_ITEMS:
            raise SerializationError(f"序列超过 {MAX_ITEMS} 项")
        _charge(budget, 2)
        return [_encode(item, depth + 1, budget) for item in value]
    if isinstance(value, dict):
        if len(value) > MAX_KEYS:
            raise SerializationError(f"字典超过 {MAX_KEYS} 个键")
        _charge(budget, 2)
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SerializationError("字典键必须是字符串")
            if len(key) > MAX_KEY_CHARS:
                raise SerializationError(f"字典键超过 {MAX_KEY_CHARS} 字符")
            if key == _BYTES_TAG:
                raise SerializationError(f"字典键 {_BYTES_TAG!r} 是协议保留字")
            _charge(budget, len(key) + 3)
            out[key] = _encode(item, depth + 1, budget)
        return out
    raise SerializationError(f"不支持的 IPC 类型: {type(value).__name__}")


def _decode(value: Any, depth: int) -> Any:
    if depth > MAX_DEPTH:
        raise ProtocolError(f"消息嵌套超过 {MAX_DEPTH} 层")
    if isinstance(value, list):
        if len(value) > MAX_ITEMS:
            raise ProtocolError(f"消息序列超过 {MAX_ITEMS} 项")
        return [_decode(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > MAX_KEYS:
            raise ProtocolError(f"消息字典超过 {MAX_KEYS} 个键")
        if len(value) == 1 and _BYTES_TAG in value:
            raw = value[_BYTES_TAG]
            if not isinstance(raw, str):
                raise ProtocolError("bytes 标记的值必须是 hex 字符串")
            try:
                return bytes.fromhex(raw)
            except ValueError as exc:
                raise ProtocolError("bytes 标记的值不是合法 hex") from exc
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ProtocolError("消息字典键必须是字符串")
            out[key] = _decode(item, depth + 1)
        return out
    if isinstance(value, float) and not math.isfinite(value):
        raise ProtocolError("消息含非有限浮点数")
    return value


def dumps(envelope: dict) -> str:
    """把消息编码为单行 JSON；类型/预算不合规立即抛出，不生成半截消息。"""
    if not isinstance(envelope, dict):
        raise SerializationError("IPC 消息必须是对象")
    budget = [MAX_MESSAGE_BYTES]
    encoded = _encode(envelope, 0, budget)
    text = json.dumps(encoded, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise SerializationError("IPC 消息超过大小上限")
    return text


def loads(line: str) -> dict:
    """解析一行 JSON 消息，校验信封（id/cmd）与边界。

    行尾的 ``\\r\\n`` 是流分隔符，不属于消息本身，先剥掉再算长度；
    否则一条正好 ``MAX_MESSAGE_BYTES`` 字节的合法消息加上换行符会被
    误判为超限。
    """
    body = line[:-1] if line.endswith("\n") else line
    if body.endswith("\r"):
        body = body[:-1]
    if len(body.encode("utf-8", "replace")) > MAX_MESSAGE_BYTES:
        raise MessageTooLarge("IPC 消息超过大小上限")
    try:
        obj = json.loads(line)
    except (ValueError, TypeError) as exc:
        raise ProtocolError(f"IPC 消息不是合法 JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("IPC 消息必须是 JSON 对象")
    value = _decode(obj, 0)
    if not isinstance(value, dict):
        raise ProtocolError("IPC 消息顶层必须是对象")
    rid = value.get("id")
    if not isinstance(rid, int) or isinstance(rid, bool) or rid < 0:
        raise ProtocolError("IPC 消息缺少合法 request_id")
    cmd = value.get("cmd")
    if not isinstance(cmd, str) or not cmd:
        raise ProtocolError("IPC 消息缺少 cmd")
    return value


def iter_lines(stream: Any, limit: int = MAX_MESSAGE_BYTES) -> Iterator[str]:
    """有界行读取：在读取阶段就截断超长行，避免整行先进内存再校验。

    ``loads()`` 的 1MB 检查是解码后的第二道防线；这里是第一道。文本流的
    ``readline(size)`` 以字符计，UTF-8 多字节字符的最坏情况会在 loads() 里
    按字节精确拒绝，但读取本身已被限制在 limit+1 个字符内。
    """
    while True:
        line = stream.readline(limit + 1)
        if not line:
            return
        if len(line) > limit and not line.endswith("\n"):
            raise MessageTooLarge("IPC 输入行超过长度上限")
        yield line
