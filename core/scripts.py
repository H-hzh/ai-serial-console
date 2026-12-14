"""解析脚本引擎。

这是"AI 控制本程序"的核心能力：AI 可以自己写解析脚本、在已收到的历史帧上
回放验证、然后激活它并读取结构化结果，全程不需要人点界面。

脚本契约（scripts/receive/*.py）：

    def parse(raw: bytes) -> dict | None:
        '''返回结构化字段 dict；返回 None 表示该帧不解析。'''

可选：

    def render(fields: dict) -> str:
        '''自定义展示文本；不实现则用默认格式。'''

出于安全考虑，脚本在受限命名空间中执行：不允许 import，只提供白名单内建函数
和 struct 及若干字节处理助手。这能挡住 AI 生成的明显越权代码，但不构成沙箱，
不要运行来源不明的脚本。
"""

from __future__ import annotations

import builtins
import queue
import struct
import threading
import time
import traceback
from pathlib import Path

SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "bin", "bool", "bytes", "bytearray", "chr", "dict", "divmod",
    "enumerate", "filter", "float", "format", "hex", "int", "isinstance", "len", "list",
    "map", "max", "min", "oct", "ord", "pow", "range", "repr", "reversed", "round",
    "set", "slice", "sorted", "str", "sum", "tuple", "zip", "True", "False", "None",
    "Exception", "ValueError", "TypeError", "IndexError", "KeyError",
)


def safe_script_path(base_dir: Path, name: str) -> Path:
    """把外部传入的脚本名解析为 ``base_dir`` 下的 .py 路径。

    统一白名单过滤（禁止 ``/``、``\\``、绝对路径与空名），再用 ``resolve()``
    二次校验结果必须仍直接位于 ``base_dir`` 内，防止 ``../../evil`` 之类穿越。
    脚本创建/更新/删除与配置导入共用这一套规则。
    """
    if not isinstance(name, str):
        raise ValueError("脚本名必须是字符串")
    # 显式拒绝路径分隔符与父目录片段，不静默净化成怪名字
    if "/" in name or "\\" in name or ".." in name or name.strip().startswith("."):
        raise ValueError(f"非法脚本名: {name!r}")
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "_- .()").strip()
    if not safe:
        raise ValueError("脚本名不能为空")
    if len(safe) > 80:
        raise ValueError(f"脚本名过长（最多 80 字符）: {name[:40]!r}...")
    # Windows 保留设备名（含扩展名，如 CON.py）在 NTFS 上无法作为普通文件使用
    stem = safe.split(".")[0].strip().upper()
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} \
        | {f"LPT{i}" for i in range(1, 10)}
    if stem in reserved:
        raise ValueError(f"脚本名使用了 Windows 保留名称: {stem}")
    base = Path(base_dir).resolve()
    dest = (base / f"{safe}.py").resolve()
    if dest.parent != base:
        raise ValueError(f"非法脚本名: {name!r}")
    return dest


def _u16be(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 2], "big")


def _u16le(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 2], "little")


def _u32be(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 4], "big")


def _s16be(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 2], "big", signed=True)


def _crc16_modbus(b: bytes) -> int:
    crc = 0xFFFF
    for byte in b:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


HELPERS = {
    "struct": struct,
    "u16be": _u16be, "u16le": _u16le, "u32be": _u32be, "s16be": _s16be,
    "u16": _u16be, "s16": _s16be,
    "crc16_modbus": _crc16_modbus,
    "hexs": lambda b, sp: (" " if sp else "").join(f"{x:02X}" for x in b),
}

class ScriptTimedOut(Exception):
    """单帧解析超时：脚本可能陷入死循环或做了重活。"""


class _ScriptWorker:
    """守护线程里执行用户脚本，主线程用队列带超时取结果。

    为什么不直接 parse(raw)：脚本是 AI 生成的可信度有限的代码，一个 while True
    就能卡死收帧线程、让整个程序停止响应。放进 daemon 线程 + settrace 逐行计时，
    超时立刻抛异常中断脚本，线程恢复空闲；既不卡采集也不空转烧 CPU。
    """

    def __init__(self) -> None:
        self._tasks: queue.Queue = queue.Queue(maxsize=1)
        self._thread = threading.Thread(target=self._loop, name="script-worker", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        import sys
        while True:
            fn, raw, out, deadline = self._tasks.get()

            def tracer(frame, event, arg):            # noqa: ANN001 - trace 回调签名固定
                # 逐行检查：超时立刻抛异常，让死循环脚本真正停下来（线程不空转）
                if time.monotonic() > deadline:
                    raise ScriptTimedOut()
                return tracer

            sys.settrace(tracer)
            try:
                result = fn(raw)
                out.put((True, result))
            except BaseException as exc:  # noqa: BLE001 - 任何异常都要回传，不能让 worker 死掉
                try:
                    out.put((False, exc))
                except Exception:  # noqa: BLE001
                    pass
            finally:
                sys.settrace(None)

    def call(self, fn, raw: bytes, timeout: float) -> tuple[bool, object]:
        out: queue.Queue = queue.Queue(maxsize=1)
        deadline = time.monotonic() + timeout
        self._tasks.put((fn, raw, out, deadline))
        try:
            return out.get(timeout=timeout + 0.5)     # type: ignore[no-any-return]
        except queue.Empty as exc:
            # trace 未能中断（如 C 扩展死循环），退回超时异常
            raise ScriptTimedOut from exc


def check_loop_risk(code: str) -> list[str]:
    """静态检查可疑死循环：while True 且循环体内无 break/return。只是提示，不阻断。"""
    import ast
    warnings: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return warnings
    for node in ast.walk(tree):
        if not isinstance(node, ast.While):
            continue
        test = node.test
        infinite = isinstance(test, ast.Constant) and test.value is True
        if not infinite:
            continue
        has_exit = any(isinstance(n, (ast.Break, ast.Return)) for n in ast.walk(node))
        if not has_exit:
            warnings.append(f"第 {node.lineno} 行 while True 循环体内没有 break/return，"
                            "可能导致解析超时被自动停用")
    return warnings


TEMPLATE = '''"""解析脚本：{name}

契约：
    def parse(raw: bytes) -> dict | None
返回 dict 作为该帧的结构化字段；返回 None 表示丢弃该帧的解析结果。

可用助手：u16be/u16le/u32be/s16be/u16/s16/crc16_modbus/hexs/struct
不允许 import。
"""


def parse(raw: bytes):
    if len(raw) < 4:
        return None
    return {{
        "len": len(raw),
        "head": hexs(raw[:2], True),
        "u16_2": u16be(raw, 2),
    }}
'''


class ScriptEngine:
    def __init__(self, script_dir: Path) -> None:
        self.dir = Path(script_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active_name: str | None = None
        self._parse = None
        self._render = None
        self._render_html = None
        self._loaded_mtime = 0.0
        self.errors = 0
        self.last_error: str | None = None
        self.frames_parsed = 0
        self.timeout_ms = 500                 # 单帧解析超时
        self._timeouts = 0                    # 累计超时
        self._max_timeouts = 3                # 连续超时达到就自动停用
        self._worker: _ScriptWorker | None = None
        self._new_worker()

    # ---------- 管理 ----------
    def list(self) -> list[dict]:
        items = []
        with self._lock:
            for path in sorted(self.dir.glob("*.py")):
                items.append({
                    "name": path.stem,
                    "file": path.name,
                    "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime)),
                    "active": path.stem == self._active_name,
                })
        return items

    def template(self, name: str = "my_parser") -> str:
        return TEMPLATE.format(name=name)

    def create(self, name: str, code: str | None = None) -> dict:
        path = self._path(name)
        if path.exists():
            raise FileExistsError(f"脚本已存在: {path.name}，用脚本更新命令覆盖")
        code = code if code else self.template(name)
        self._compile(code)  # 先验语法，别把坏脚本落盘
        path.write_text(code, encoding="utf-8")
        return {"created": path.name, "path": str(path)}

    def update(self, name: str, code: str) -> dict:
        path = self._path(name)
        self._compile(code)
        path.write_text(code, encoding="utf-8")
        return {"updated": path.name, "path": str(path), "bytes": len(code)}

    def read(self, name: str) -> str:
        return self._path(name).read_text(encoding="utf-8")

    def delete(self, name: str) -> dict:
        path = self._path(name)
        if not path.exists():
            raise FileNotFoundError(name)
        if self._active_name == name:
            self.deactivate()
        path.unlink()
        return {"deleted": path.name}

    # ---------- 校验与激活 ----------
    def validate(self, name: str, frames: list[bytes], limit: int = 5) -> dict:
        """在历史帧上回放，返回每个样本的解析结果或异常。"""
        path = self._path(name)
        if not path.exists():
            raise FileNotFoundError(f"脚本不存在: {path.name}")
        code = path.read_text(encoding="utf-8")
        ns = self._compile(code)
        parse = ns.get("parse")
        if not callable(parse):
            return {"ok": False, "error": "脚本缺少 parse(raw) 函数"}
        warnings = check_loop_risk(code)
        samples, failed = [], 0
        for i, raw in enumerate(frames[:max(1, limit)]):
            try:
                result = self._call_guarded(parse, raw)
                samples.append({
                    "index": i,
                    "hex": " ".join(f"{b:02X}" for b in raw[:24]) + (" ..." if len(raw) > 24 else ""),
                    "fields": result,
                })
            except Exception as exc:  # noqa: BLE001
                failed += 1
                samples.append({
                    "index": i,
                    "hex": " ".join(f"{b:02X}" for b in raw[:24]),
                    "error": f"{type(exc).__name__}: {exc}",
                    "trace": traceback.format_exc(limit=2),
                })
        return {"ok": failed == 0, "tested": len(samples), "failed": failed,
                "samples": samples, "warnings": warnings}

    def activate(self, name: str | None) -> dict:
        with self._lock:
            if not name:
                self._active_name, self._parse, self._render = None, None, None
                return {"active": None}
            path = self._path(name)
            if not path.exists():
                raise FileNotFoundError(f"脚本不存在: {path.name}")
            ns = self._compile(path.read_text(encoding="utf-8"))
            if not callable(ns.get("parse")):
                raise ValueError("脚本缺少 parse(raw) 函数")
            self._active_name = name
            self._parse = ns["parse"]
            self._render = ns.get("render") if callable(ns.get("render")) else None
            self._render_html = ns.get("render_html") if callable(ns.get("render_html")) else None
            self._loaded_mtime = path.stat().st_mtime
            self.errors = 0
            self.last_error = None
            self._timeouts = 0
            self._new_worker()
            warnings = check_loop_risk(path.read_text(encoding="utf-8"))
            return {"active": name, "warnings": warnings}

    def deactivate(self) -> dict:
        return self.activate(None)

    @property
    def active(self) -> str | None:
        return self._active_name

    @property
    def has_render(self) -> bool:
        """当前脚本是否自带 render()，自带则展示文本已包含字段，界面不要重复拼接。"""
        return self._render is not None

    # ---------- 运行时 ----------
    def parse_frame(self, raw: bytes) -> dict | None:
        with self._lock:
            parse = self._parse
        if parse is None:
            return None
        try:
            result = self._call_guarded(parse, raw)
            self.frames_parsed += 1
            self._timeouts = 0                # 成功一帧即清零连续超时
            if result is not None and not isinstance(result, dict):
                result = {"value": result}
            return result                     # type: ignore[return-value]
        except ScriptTimedOut:
            return {"__error__": self.last_error or "脚本执行超时"}
        except Exception as exc:  # noqa: BLE001 - 脚本异常不允许打断收帧
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            return {"__error__": self.last_error}

    def render(self, fields: dict | None, raw: bytes) -> str:
        if fields is None:
            return " ".join(f"{b:02X}" for b in raw)
        render = self._render
        if render is not None:
            try:
                return str(render(fields))
            except Exception as exc:  # noqa: BLE001
                return f"<render 失败: {exc}>"
        return "  ".join(f"{k}={v}" for k, v in fields.items())

    def render_html(self, fields: dict | None) -> str | None:
        """富文本渲染，给界面用；脚本没定义 render_html 时返回 None 由界面退回纯文本。"""
        if fields is None:
            return None
        fn = self._render_html
        if fn is None:
            return None
        try:
            html = fn(fields)
            return str(html) if html else None
        except Exception:  # noqa: BLE001 - 富文本失败不能影响收帧
            return None

    @property
    def has_html(self) -> bool:
        return self._render_html is not None

    def reload_if_changed(self) -> bool:
        """脚本文件被外部（包括 AI 直接写文件）改动后自动热加载。"""
        with self._lock:
            if not self._active_name:
                return False
            path = self._path(self._active_name)
            if not path.exists():
                return False
            mtime = path.stat().st_mtime
            if mtime <= self._loaded_mtime:
                return False
        try:
            self.activate(self._active_name)
            return True
        except Exception:  # noqa: BLE001 - 坏脚本不该中断采集
            return False

    def configure_timeout(self, timeout_ms: int, max_timeouts: int) -> dict:
        self.timeout_ms = timeout_ms
        self._max_timeouts = max_timeouts
        self._timeouts = 0
        return {"timeout_ms": self.timeout_ms, "max_timeouts": self._max_timeouts}

    def status(self) -> dict:
        return {
            "active": self._active_name,
            "errors": self.errors,
            "last_error": self.last_error,
            "frames_parsed": self.frames_parsed,
            "timeouts": self._timeouts,
            "timeout_ms": self.timeout_ms,
        }

    # ---------- 内部 ----------
    def _new_worker(self) -> None:
        self._worker = _ScriptWorker()

    def _call_guarded(self, fn, raw: bytes) -> object:
        """在 worker 里跑脚本；settrace 超时中断，连续超时熔断停用。"""
        assert self._worker is not None
        try:
            ok, value = self._worker.call(fn, raw, self.timeout_ms / 1000.0)
            if not ok and isinstance(value, ScriptTimedOut):
                raise ScriptTimedOut from value
        except ScriptTimedOut:
            self._timeouts += 1
            self.errors += 1
            if self._timeouts >= self._max_timeouts:
                name = self._active_name
                self.deactivate()
                self.last_error = (f"脚本连续超时 {self._timeouts} 次（单帧 >{self.timeout_ms}ms），"
                                   f"已自动停用以保护采集；请检查死循环或重活（原脚本 {name}）")
            else:
                self.last_error = f"单帧解析超时（>{self.timeout_ms}ms），已丢弃该帧（{self._timeouts}/{self._max_timeouts}）"
            raise
        if not ok:
            raise value                       # type: ignore[misc]
        return value

    def _path(self, name: str) -> Path:
        return safe_script_path(self.dir, name)

    @staticmethod
    def _compile(code: str) -> dict:
        builtins_map = {n: getattr(builtins, n) for n in SAFE_BUILTIN_NAMES if hasattr(builtins, n)}
        namespace: dict = {"__builtins__": builtins_map, "__name__": "receive_script", **HELPERS}
        compiled = compile(code, "<receive-script>", "exec")  # 语法错误在这里抛
        exec(compiled, namespace)  # noqa: S102 - 有意执行用户/AI 脚本
        return namespace
