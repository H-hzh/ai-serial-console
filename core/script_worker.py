"""脚本执行子进程入口。

``python -m core.script_worker`` 启动后进入 JSON Lines 请求循环：

    -> {"id": 1, "cmd": "LOAD", "code": "..."}
    <- {"id": 1, "cmd": "LOAD", "ok": true, "value": {"caps": {...}}}

宿主与 Worker 之间只走协议：stdout 专用于协议帧，用户脚本的任何 print /
诊断信息都被重定向到 stderr。所有用户脚本代码（LOAD 时的顶层代码、PARSE、
RENDER、RENDER_HTML）都只在这个进程里执行。
"""

from __future__ import annotations

import builtins
import sys
import traceback
from typing import Any

from . import script_protocol as proto
from .scripts import HELPERS, SAFE_BUILTIN_NAMES, check_loop_risk

# 先把真正的 stdout 保存下来：此后任何用户代码都碰不到协议通道。
_PROTO_OUT = sys.stdout
try:
    _PROTO_OUT.reconfigure(newline="\n", line_buffering=True)
except AttributeError:  # pragma: no cover - 非文本流兜底
    pass
sys.stdout = sys.stderr


def _reply(envelope: dict) -> None:
    _PROTO_OUT.write(proto.dumps(envelope) + "\n")
    _PROTO_OUT.flush()


def _load(code: str) -> tuple[dict, dict]:
    """在子进程内执行脚本顶层代码，返回 (命名空间, 元信息)。只执行一次。"""
    if not isinstance(code, str):
        raise ValueError("LOAD 的 code 必须是字符串")
    if len(code.encode("utf-8")) > proto.MAX_SOURCE_BYTES:
        raise ValueError(f"脚本源码超过 {proto.MAX_SOURCE_BYTES} 字节")
    builtins_map = {n: getattr(builtins, n)
                    for n in SAFE_BUILTIN_NAMES if hasattr(builtins, n)}
    namespace: dict[str, Any] = {
        "__builtins__": builtins_map,
        "__name__": "receive_script",
        **HELPERS,
    }
    exec(compile(code, "<receive-script>", "exec"), namespace)  # noqa: S102 - 子进程内执行
    caps = {
        "parse": callable(namespace.get("parse")),
        "render": callable(namespace.get("render")),
        "render_html": callable(namespace.get("render_html")),
    }
    if not caps["parse"]:
        raise ValueError("脚本缺少 parse(raw) 函数")
    return namespace, {"caps": caps, "warnings": check_loop_risk(code)}


def main() -> int:
    namespace: dict[str, Any] = {}
    caps: dict[str, bool] = {}

    # 与 proto.iter_lines 相同的有界读取：超长行在读阶段就阻断，
    # 不让 1MB+ 的一整行先进入 Worker 内存。
    while True:
        line = sys.stdin.readline(proto.MAX_MESSAGE_BYTES + 1)
        if not line:
            break
        if len(line) > proto.MAX_MESSAGE_BYTES and not line.endswith("\n"):
            _reply({"id": 0, "cmd": "INVALID", "ok": False,
                    "error": "IPC 输入行超过长度上限"})
            return 2
        try:
            req = proto.loads(line)
        except proto.MessageTooLarge as exc:
            # 字节超限（多字节 UTF-8 时字符数未超、字节数超）与读取阶段
            # 超长同等对待：回 INVALID 后终止，不留持续灌入的空间。
            _reply({"id": 0, "cmd": "INVALID", "ok": False, "error": str(exc)})
            return 2
        except proto.ProtocolError as exc:
            _reply({"id": 0, "cmd": "INVALID", "ok": False, "error": str(exc)})
            continue

        rid, cmd = req["id"], req["cmd"]
        try:
            if cmd == "PING":
                import os
                value: Any = {"pong": True, "pid": os.getpid()}
            elif cmd == "LOAD":
                namespace, value = _load(req["code"])
                caps = value["caps"]
            elif cmd == "PARSE":
                if not caps.get("parse"):
                    raise ValueError("尚未 LOAD 带 parse(raw) 的脚本")
                raw = bytes.fromhex(req["raw"])
                value = namespace["parse"](raw)
            elif cmd == "RENDER":
                if not caps.get("render"):
                    raise ValueError("脚本没有 render()")
                import inspect
                raw = bytes.fromhex(req["raw"])
                fn = namespace["render"]
                # 契约是 render(fields)；兼容历史双参数 render(fields, raw)。
                try:
                    positional = [p for p in inspect.signature(fn).parameters.values()
                                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
                    two_args = len(positional) >= 2
                except (TypeError, ValueError):  # 内建函数等取不到签名时按契约单参数
                    two_args = False
                value = str(fn(req.get("fields"), raw) if two_args
                            else fn(req.get("fields")))
            elif cmd == "RENDER_HTML":
                if not caps.get("render_html"):
                    value = None
                else:
                    html = namespace["render_html"](req.get("fields"))
                    value = str(html) if html else None
            elif cmd == "FRAME":
                # 一次 IPC 完成 parse → render → render_html，避免每帧三次跨进程往返。
                # 各步骤独立容错：render 失败不影响 fields，html 失败不影响 text，
                # 与宿主侧分别调用三条命令的行为保持一致。
                if not caps.get("parse"):
                    raise ValueError("尚未 LOAD 带 parse(raw) 的脚本")
                import inspect
                raw = bytes.fromhex(req["raw"])
                fields = namespace["parse"](raw)
                if fields is not None and not isinstance(fields, dict):
                    fields = {"value": fields}
                text = None
                if fields is not None and caps.get("render"):
                    fn = namespace["render"]
                    try:
                        positional = [p for p in inspect.signature(fn).parameters.values()
                                      if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
                        two_args = len(positional) >= 2
                    except (TypeError, ValueError):
                        two_args = False
                    try:
                        text = str(fn(fields, raw) if two_args else fn(fields))
                    except BaseException:  # noqa: BLE001 - render 失败退回文本，不丢帧
                        text = None
                html = None
                if fields is not None and caps.get("render_html"):
                    try:
                        rendered = namespace["render_html"](fields)
                        html = str(rendered) if rendered else None
                    except BaseException:  # noqa: BLE001 - 富文本失败不影响主流程
                        html = None
                value = {"fields": fields, "text": text, "html": html}
            elif cmd == "SHUTDOWN":
                _reply({"id": rid, "cmd": cmd, "ok": True, "value": {"bye": True}})
                return 0
            else:
                raise ValueError(f"未知 Worker 命令: {cmd}")
            _reply({"id": rid, "cmd": cmd, "ok": True, "value": value})
        except BaseException as exc:  # noqa: BLE001 - 任何异常都要回传，Worker 不能静默死掉
            _reply({
                "id": rid, "cmd": cmd, "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "trace": traceback.format_exc(limit=3),
            })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
