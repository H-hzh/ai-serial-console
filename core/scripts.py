"""解析脚本引擎（进程隔离版）。

这是"AI 控制本程序"的核心能力：AI 可以自己写解析脚本、在已收到的历史帧上
回放验证、然后激活它并读取结构化结果，全程不需要人点界面。

脚本契约（scripts/receive/*.py）：

    def parse(raw: bytes) -> dict | None:
        '''返回结构化字段 dict；返回 None 表示该帧不解析。'''

可选：

    def render(fields: dict) -> str:
        '''自定义展示文本；不实现则用默认格式。'''
    def render_html(fields: dict) -> str:
        '''富文本渲染；不实现则界面退回纯文本。'''

## 执行边界（Phase 2 起）

**主进程永不执行用户脚本。** 默认 process 模式下：

- 主进程只读源码、查大小、做 `compile()` 语法检查（不 `exec`）；
- `LOAD` / `PARSE` / `RENDER` / `RENDER_HTML` 全部在独立子进程执行；
- `validate()` 用**临时子进程**，不借用已激活脚本的 Worker，避免污染运行时状态；
- 主进程只保存能力标记（caps），不持有任何用户函数对象。

`thread` 模式是为高频场景保留的回退兼容模式：它仍在宿主进程 daemon 线程里
`exec` 用户代码，只有 `settrace` 超时保护，**不提供故障隔离**。该模式需显式
选择（`--script-isolation thread` 或 `SERIAL_SCRIPT_ISOLATION=thread`）。

进程隔离隔离的是**崩溃与普通资源故障**，不是完整沙箱：子进程与宿主同用户权限。
受限 builtins 与禁 import 仍保留，作为纵深防御。

Windows 上 process 模式还会给每个 Worker 套一个 Job Object：内存上限
（默认 512MB）、CPU 硬上限（默认 25%）、KILL_ON_JOB_CLOSE 与超时终止整棵树。
限制不可用时不阻断功能，只在 ``script.state`` 的 ``worker.job`` 里标注降级原因；
需要"没护栏就不跑"时用 ``--script-job-required``。
"""

from __future__ import annotations

import ast
import builtins
import os
import queue
import struct
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from .script_job import JobLimits
from .script_process import (
    ProcessWorker,
    WorkerFault,
    WorkerTimeout,
)

SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "bin", "bool", "bytes", "bytearray", "chr", "dict", "divmod",
    "enumerate", "filter", "float", "format", "hex", "int", "isinstance", "len", "list",
    "map", "max", "min", "oct", "ord", "pow", "range", "repr", "reversed", "round",
    "set", "slice", "sorted", "str", "sum", "tuple", "zip", "True", "False", "None",
    "Exception", "ValueError", "TypeError", "IndexError", "KeyError",
)

MAX_SOURCE_BYTES = 512_000
# LOAD 包含子进程首次启动 / import 的开销，与单帧执行超时分开计量。
LOAD_TIMEOUT_S = 10.0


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

    仅用于 ``thread`` 回退模式。process 模式下不使用。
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
                if time.monotonic() > deadline:
                    raise ScriptTimedOut()
                return tracer

            sys.settrace(tracer)
            try:
                result = fn(raw)
                out.put((True, result))
            except BaseException as exc:  # noqa: BLE001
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
            raise ScriptTimedOut from exc


def check_loop_risk(code: str) -> list[str]:
    """静态检查可疑死循环：while True 且循环体内无 break/return。只是提示，不阻断。"""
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


def _empty_caps() -> dict[str, bool]:
    return {"parse": False, "render": False, "render_html": False}


class _ThreadExecutor:
    """回退模式：daemon 线程 + settrace；用户代码仍在主进程执行。

    仅用于显式选择的 thread 模式，保留历史行为；不提供崩溃隔离。
    """

    isolation = "thread"

    def __init__(self, timeout_s: float) -> None:
        self._worker = _ScriptWorker()
        self._ns: dict[str, Any] = {}
        self._caps = _empty_caps()
        self._code = ""
        self._timeout_s = timeout_s

    @property
    def caps(self) -> dict[str, bool]:
        return self._caps

    def health(self) -> dict:
        return {"isolation": "thread", "running": self._worker is not None}

    def load(self, code: str, timeout_s: float) -> dict:
        self._code = code
        self._ns = _compile_namespace(code)   # 回退模式：宿主 exec（已知限制）
        caps = {key: callable(self._ns.get(key)) for key in _empty_caps()}
        if not caps["parse"]:
            raise ValueError("脚本缺少 parse(raw) 函数")
        self._caps = caps
        return {"caps": caps, "warnings": check_loop_risk(code)}

    def parse(self, raw: bytes, timeout_s: float) -> Any:
        return self._call(self._ns["parse"], raw, timeout_s)

    def render(self, fields: dict, raw: bytes, timeout_s: float) -> str:
        fn = self._ns["render"]
        # 契约是 render(fields)；兼容历史双参数 render(fields, raw)。
        if self._positional_count(fn) >= 2:
            return str(self._call(lambda pair: fn(pair[0], pair[1]),
                                  (fields, raw), timeout_s))
        return str(self._call(fn, fields, timeout_s))

    def render_html(self, fields: dict, timeout_s: float) -> str | None:
        html = self._call(self._ns["render_html"], fields, timeout_s)
        return str(html) if html else None

    def frame(self, raw: bytes, timeout_s: float) -> dict:
        """一次调用完成 parse+render+render_html，与 process 模式返回同构。

        thread 回退模式下三步都在本地线程，本身没有跨进程开销；提供同构接口
        只为让 ScriptEngine.process_frame 对两种模式走同一条代码路径。
        """
        fields = self.parse(raw, timeout_s)
        if fields is not None and not isinstance(fields, dict):
            fields = {"value": fields}
        text = None
        if fields is not None and self.caps.get("render"):
            text = self.render(fields, raw, timeout_s)
        html = self.render_html(fields, timeout_s) if fields is not None else None
        return {"fields": fields, "text": text, "html": html}

    def rebuild(self, load_timeout_s: float = LOAD_TIMEOUT_S) -> dict:
        self._worker = _ScriptWorker()
        return self.load(self._code, load_timeout_s)

    def close(self) -> None:
        # daemon 线程不能强停，保持历史行为；下一轮 rebuild 会换新线程。
        self._worker = None  # type: ignore[assignment]

    def _call(self, fn, arg: Any, timeout_s: float) -> Any:
        ok, value = self._worker.call(fn, arg, timeout_s)
        if not ok:
            raise value
        return value

    @staticmethod
    def _positional_count(fn) -> int:
        import inspect
        try:
            return sum(1 for p in inspect.signature(fn).parameters.values()
                       if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))
        except (TypeError, ValueError):
            return 1


class _ProcessExecutor:
    """process 模式：所有用户代码都在独立子进程里跑。"""

    isolation = "process"

    def __init__(self, root_dir: Path, timeout_ms: int,
                 job_limits: JobLimits | None = None) -> None:
        self._w = ProcessWorker(root_dir, timeout_ms=timeout_ms, limits=job_limits)
        self._caps = _empty_caps()
        self._code = ""
        self._timeout_ms = timeout_ms

    @property
    def caps(self) -> dict[str, bool]:
        return self._caps

    def health(self) -> dict:
        return self._w.health()

    def load(self, code: str, timeout_s: float) -> dict:
        self._code = code
        meta = self._w.call("LOAD", code=code, timeout_s=timeout_s)
        self._caps = dict(meta.get("caps") or _empty_caps())
        if not self._caps.get("parse"):
            raise ValueError("脚本缺少 parse(raw) 函数")
        return meta

    def parse(self, raw: bytes, timeout_s: float) -> Any:
        return self._w.call("PARSE", raw=raw.hex(), timeout_s=timeout_s)

    def render(self, fields: dict, raw: bytes, timeout_s: float) -> str:
        return str(self._w.call("RENDER", fields=fields, raw=raw.hex(),
                                timeout_s=timeout_s))

    def render_html(self, fields: dict, timeout_s: float) -> str | None:
        html = self._w.call("RENDER_HTML", fields=fields, timeout_s=timeout_s)
        return str(html) if html else None

    def frame(self, raw: bytes, timeout_s: float) -> dict:
        """一次 IPC 完成 parse+render+render_html，把每帧三次往返降为一次。"""
        return self._w.call("FRAME", raw=raw.hex(), timeout_s=timeout_s)

    def rebuild(self, load_timeout_s: float = LOAD_TIMEOUT_S) -> dict:
        # 重启进程 + 重新 LOAD，顺带清掉模块级脏状态。
        self._w.restart()
        return self.load(self._code, load_timeout_s)

    def close(self) -> None:
        self._w.shutdown()


class ScriptEngine:
    def __init__(self, script_dir: Path, isolation: str | None = None,
                 job_limits: JobLimits | None = None) -> None:
        self.dir = Path(script_dir)
        self.job_limits = (job_limits or JobLimits.from_env()).normalized()
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        mode = isolation or os.environ.get("SERIAL_SCRIPT_ISOLATION", "process")
        self.isolation = "thread" if str(mode).lower() == "thread" else "process"
        self._active_name: str | None = None
        self._caps = _empty_caps()
        self._loaded_mtime = 0.0
        # 激活代际：每次 activate / 停用递增，用于热重载提交时的并发校验。
        self._generation = 0
        self.errors = 0
        self.last_error: str | None = None
        self.frames_parsed = 0
        self.timeout_ms = 500                 # 单帧执行超时
        self._timeouts = 0                    # 累计连续超时
        self._max_timeouts = 3                # 连续超时达到就自动停用
        self._rebuilds = 0                    # 本轮激活已重建 Worker 次数
        self._max_rebuilds = 1                # Worker 崩溃最多重建一次
        self._executor: _ThreadExecutor | _ProcessExecutor | None = None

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
        _check_syntax(code)               # 主进程只验语法，绝不执行
        path.write_text(code, encoding="utf-8")
        return {"created": path.name, "path": str(path)}

    def update(self, name: str, code: str) -> dict:
        path = self._path(name)
        _check_syntax(code)
        path.write_text(code, encoding="utf-8")
        if path.stem == self._active_name:
            # 已激活脚本被改写：下一帧前热重载，避免继续跑旧代码
            self._loaded_mtime = 0.0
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
        """在历史帧上回放，返回每个样本的解析结果或异常。

        用**临时 Worker**，与已激活脚本的 Worker 完全隔离：验证新脚本不会
        污染当前运行时的模块级状态，也不会让坏脚本打断采集。
        """
        path = self._path(name)
        if not path.exists():
            raise FileNotFoundError(f"脚本不存在: {path.name}")
        code = path.read_text(encoding="utf-8")
        _check_syntax(code)
        warnings = check_loop_risk(code)
        duration = self.timeout_ms / 1000.0
        probe = self._make_executor()
        try:
            meta = probe.load(code, LOAD_TIMEOUT_S)
            caps = meta.get("caps") or _empty_caps()
            if not caps.get("parse"):
                return {"ok": False, "error": "脚本缺少 parse(raw) 函数"}
            samples, failed = [], 0
            for i, raw in enumerate(frames[:max(1, limit)]):
                try:
                    result = probe.parse(raw, duration)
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
        finally:
            probe.close()

    def activate(self, name: str | None) -> dict:
        with self._lock:
            if not name:
                self._clear_active()
                return {"active": None}
            path = self._path(name)
            if not path.exists():
                raise FileNotFoundError(f"脚本不存在: {path.name}")
            code = path.read_text(encoding="utf-8")
            _check_syntax(code)               # 主进程只验语法，绝不执行
            warnings = check_loop_risk(code)
            ex = self._executor or self._make_executor()
            try:
                meta = ex.load(code, LOAD_TIMEOUT_S)
            except BaseException:
                # LOAD 失败（顶层代码崩溃/死循环）时必须丢弃这个 Worker
                self._close_executor()
                raise
            self._generation += 1          # 本次激活提交，作废旧的热重载校验
            self._executor = ex
            self._active_name = name
            self._caps = dict(meta.get("caps") or _empty_caps())
            self._loaded_mtime = path.stat().st_mtime
            self.errors = 0
            self.last_error = None
            self._timeouts = 0
            self._rebuilds = 0
            return {"active": name, "warnings": meta.get("warnings", warnings)}

    def deactivate(self) -> dict:
        with self._lock:
            self._clear_active()
        return {"active": None}

    def close(self) -> None:
        """幂等释放脚本 Worker 及 Job 句柄；供 Session/App 统一退出时调用。

        与 deactivate 的区别：这里明确是生命周期终点，调用后引擎不再加载脚本。
        """
        with self._lock:
            self._clear_active()

    @property
    def active(self) -> str | None:
        return self._active_name

    @property
    def has_render(self) -> bool:
        return bool(self._caps.get("render"))

    # ---------- 运行时 ----------
    def parse_frame(self, raw: bytes) -> dict | None:
        with self._lock:
            if self._active_name is None or self._executor is None:
                return None
        try:
            result = self._call_guarded("parse", raw)
            self.frames_parsed += 1
            self._timeouts = 0                # 成功一帧即清零连续超时
            if result is not None and not isinstance(result, dict):
                result = {"value": result}
            return result                     # type: ignore[return-value]
        except (ScriptTimedOut, WorkerTimeout):
            return {"__error__": self.last_error or "脚本执行超时"}
        except WorkerFault as exc:
            return {"__error__": f"脚本 Worker 故障: {exc}"}
        except Exception as exc:  # noqa: BLE001 - 脚本异常不允许打断收帧
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            return {"__error__": self.last_error}

    def process_frame(self, raw: bytes) -> dict:
        """一次调用拿到 {fields, text, html}，供采集热路径使用。

        相比分别调 parse_frame + render + render_html（每次一跨进程），这里
        走 Worker 的 FRAME 命令只跨一次进程。失败语义与 parse_frame 对齐：
        超时/故障返回带 __error__ 的 fields，text/html 退回本地推导，绝不抛异常打断收帧。
        """
        with self._lock:
            if self._active_name is None or self._executor is None:
                return {"fields": None, "text": None, "html": None}
        try:
            result = self._call_guarded("frame", raw)
            self.frames_parsed += 1
            self._timeouts = 0
            fields = result.get("fields") if isinstance(result, dict) else result
            if fields is not None and not isinstance(fields, dict):
                fields = {"value": fields}
            text = result.get("text") if isinstance(result, dict) else None
            html = result.get("html") if isinstance(result, dict) else None
            if fields is None:
                text = None
                html = None
            elif text is None and not self._caps.get("render"):
                # 脚本没定义 render：与 render() 的本地兜底保持一致
                text = "  ".join(f"{k}={v}" for k, v in fields.items())
            return {"fields": fields, "text": text, "html": html}
        except (ScriptTimedOut, WorkerTimeout):
            return {"fields": {"__error__": self.last_error or "脚本执行超时"},
                    "text": None, "html": None}
        except WorkerFault as exc:
            return {"fields": {"__error__": f"脚本 Worker 故障: {exc}"},
                    "text": None, "html": None}
        except Exception as exc:  # noqa: BLE001 - 脚本异常不允许打断收帧
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            return {"fields": {"__error__": self.last_error}, "text": None, "html": None}

    def render(self, fields: dict | None, raw: bytes) -> str:
        if fields is None:
            return " ".join(f"{b:02X}" for b in raw)
        if not self._caps.get("render"):
            return "  ".join(f"{k}={v}" for k, v in fields.items())
        try:
            return str(self._call_guarded("render", fields, bytes(raw)))
        except Exception as exc:  # noqa: BLE001
            return f"<render 失败: {exc}>"

    def render_html(self, fields: dict | None) -> str | None:
        """富文本渲染，给界面用；脚本没定义 render_html 时返回 None 由界面退回纯文本。"""
        if fields is None or not self._caps.get("render_html"):
            return None
        try:
            html = self._call_guarded("render_html", fields)
            return str(html) if html else None
        except Exception:  # noqa: BLE001 - 富文本失败不能影响收帧
            return None

    @property
    def has_html(self) -> bool:
        return bool(self._caps.get("render_html"))

    def reload_if_changed(self) -> bool:
        """脚本文件被外部（包括 AI 直接写文件）改动后自动热加载。

        进程模式下**重启 Worker 再 LOAD**，顺带清掉脚本的模块级脏状态。
        新脚本加载失败时旧 Worker 保持运行，采集不中断。
        """
        with self._lock:
            name = self._active_name
            gen = self._generation
            if not name:
                return False
            path = self._path(name)
            if not path.exists():
                return False
            mtime = path.stat().st_mtime
            if mtime <= self._loaded_mtime:
                return False
            try:
                code = path.read_text(encoding="utf-8")
                _check_syntax(code)
            except Exception:  # noqa: BLE001 - 坏脚本不该中断采集
                self._loaded_mtime = mtime
                return False

        # 锁外加载（子进程执行用户代码，可能耗时）。期间用户可能 activate(B)
        # 或 deactivate()，所以提交前必须校验代际/名称/mtime 三者未变。
        fresh = self._make_executor()
        try:
            meta = fresh.load(code, LOAD_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            fresh.close()
            return False
        with self._lock:
            # 校验三件事：激活代际没变、仍激活同一脚本、文件没在加载期间又被改。
            # 注意不能拿 _loaded_mtime 比——它在提交前本就是旧值，正常 reload 必然不同。
            current_mtime = path.stat().st_mtime if path.exists() else None
            stale = (self._generation != gen
                     or self._active_name != name
                     or current_mtime != mtime)
            if stale:
                # 状态已变化：丢弃刚建的 Worker，绝不覆盖当前 executor。
                fresh.close()
                return False
            old = self._executor
            self._executor = fresh
            self._loaded_mtime = mtime
            self._caps = dict(meta.get("caps") or _empty_caps())
            self._timeouts = 0
            self._rebuilds = 0
        if old is not None:
            old.close()
        return True

    def configure_timeout(self, timeout_ms: int, max_timeouts: int) -> dict:
        self.timeout_ms = timeout_ms
        self._max_timeouts = max_timeouts
        self._timeouts = 0
        return {"timeout_ms": self.timeout_ms, "max_timeouts": self._max_timeouts}

    def status(self) -> dict:
        worker = None
        ex = self._executor
        if ex is not None:
            try:
                worker = ex.health()
            except Exception:  # noqa: BLE001
                worker = None
        return {
            "active": self._active_name,
            "errors": self.errors,
            "last_error": self.last_error,
            "frames_parsed": self.frames_parsed,
            "timeouts": self._timeouts,
            "timeout_ms": self.timeout_ms,
            "isolation": self.isolation,
            "worker": worker,
        }

    # ---------- 内部 ----------
    def _make_executor(self) -> _ThreadExecutor | _ProcessExecutor:
        if self.isolation == "process":
            # core/scripts.py 的上级即项目根，保证 `-m core.script_worker` 可导入
            root = Path(__file__).resolve().parent.parent
            return _ProcessExecutor(root, self.timeout_ms, self.job_limits)
        return _ThreadExecutor(self.timeout_ms / 1000.0)

    def _close_executor(self) -> None:
        ex, self._executor = self._executor, None
        if ex is not None:
            try:
                ex.close()
            except Exception:  # noqa: BLE001
                pass

    def _clear_active(self) -> None:
        self._generation += 1
        self._active_name = None
        self._caps = _empty_caps()
        self._loaded_mtime = 0.0
        # 保留 _timeouts 供 script.state 展示熔断原因；下次 activate 成功时清零
        self._rebuilds = 0
        self._close_executor()

    def _invoke(self, ex: Any, op: str, args: tuple) -> Any:
        # 两种 executor 的方法签名都是 (..., timeout_s)；超时以引擎当前配置为准。
        return getattr(ex, op)(*args, self.timeout_ms / 1000.0)

    def _call_guarded(self, op: str, *args: Any) -> Any:
        """统一执行入口：超时熔断；Worker 崩溃最多重建一次并重新 LOAD。"""
        with self._lock:
            ex = self._executor
            if ex is None or self._active_name is None:
                raise RuntimeError("没有激活的脚本")
        try:
            return self._invoke(ex, op, args)
        except (ScriptTimedOut, WorkerTimeout):
            self._note_timeout()
            raise
        except WorkerFault as exc:
            if self._rebuilds >= self._max_rebuilds:
                self._deactivate_fault(f"Worker 故障且重建已达上限: {exc}")
                raise
            self._rebuilds += 1
            try:
                ex.rebuild(LOAD_TIMEOUT_S)
            except Exception as exc2:  # noqa: BLE001
                self._deactivate_fault(f"Worker 重建失败: {exc2}")
                raise
            try:
                return self._invoke(ex, op, args)
            except (ScriptTimedOut, WorkerTimeout):
                self._note_timeout()
                raise
            except WorkerFault as exc2:
                self._deactivate_fault(f"Worker 重建后仍故障: {exc2}")
                raise

    def _note_timeout(self) -> None:
        self._timeouts += 1
        self.errors += 1
        if self._timeouts >= self._max_timeouts:
            name = self._active_name
            self._clear_active()
            self.last_error = (f"脚本连续超时 {self._timeouts} 次（单帧 >{self.timeout_ms}ms），"
                               f"已自动停用以保护采集；请检查死循环或重活（原脚本 {name}）")
        else:
            self.last_error = (f"单帧执行超时（>{self.timeout_ms}ms），已丢弃该帧"
                               f"（{self._timeouts}/{self._max_timeouts}）")

    def _deactivate_fault(self, message: str) -> None:
        self.errors += 1
        name = self._active_name
        self._clear_active()
        self.last_error = f"{message}（原脚本 {name}）"

    def _path(self, name: str) -> Path:
        return safe_script_path(self.dir, name)


def _check_syntax(code: str) -> None:
    """主进程侧唯一允许的用户代码处理：语法编译，**不执行**。"""
    if not isinstance(code, str):
        raise ValueError("脚本源码必须是字符串")
    if len(code.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ValueError(f"脚本源码超过 {MAX_SOURCE_BYTES} 字节")
    compile(code, "<receive-script>", "exec")


def _compile_namespace(code: str) -> dict:
    """仅 thread 回退模式使用：在宿主进程内 exec 用户脚本。"""
    builtins_map = {n: getattr(builtins, n) for n in SAFE_BUILTIN_NAMES if hasattr(builtins, n)}
    namespace: dict = {"__builtins__": builtins_map, "__name__": "receive_script", **HELPERS}
    exec(compile(code, "<receive-script>", "exec"), namespace)  # noqa: S102
    return namespace
