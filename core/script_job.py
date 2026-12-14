"""脚本子进程的 Windows Job Object 资源护栏。

只做 OS 级资源约束，不参与 JSONL 协议，也不执行用户代码：

- **内存**：ProcessMemoryLimit + JobMemoryLimit，超限后子进程的内存提交失败
  （用户脚本收到 MemoryError），不会把整机拖进换页风暴；
- **CPU**：CPU_RATE_CONTROL_HARD_CAP，整个 Job（含孙进程）共享硬上限；
- **进程树**：KILL_ON_JOB_CLOSE + TerminateJobObject，超时/kill/退出时
  连同用户脚本自行派生的后代进程一起清理；
- **降级**：非 Windows、老系统不支持 CPU 限制、或宿主已在不兼容的 Job 中时，
  返回 NullJobGuard 并写明原因；strict 模式下才拒绝启动 Worker。

实现细节（踩过的坑）：

- ``JOB_OBJECT_LIMIT_CPU_RATE_CONTROL`` 属于 *Notification* 位（0x40000），
  不在 ``JOB_OBJECT_EXTENDED_LIMIT_VALID_FLAGS``（0x7fff）里。把它塞进
  ExtendedLimitInformation.LimitFlags 会导致 SetInformationJobObject 失败。
  CPU 硬限制必须用 JobObjectCpuRateControlInformation (15) 单独设置。
- CpuRate 单位是 1/100 百分比，10000 = 100%。
- 关闭 Job 句柄本身就会触发 KILL_ON_JOB_CLOSE，所以 close() 必须幂等。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

IS_WINDOWS = os.name == "nt"

ENV_MEMORY_MB = "SERIAL_SCRIPT_JOB_MEMORY_MB"
ENV_CPU_PERCENT = "SERIAL_SCRIPT_JOB_CPU_PERCENT"
ENV_REQUIRED = "SERIAL_SCRIPT_JOB_REQUIRED"

DEFAULT_MEMORY_MB = 512
DEFAULT_CPU_PERCENT = 25

# winnt.h
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION = 15

JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4

MAX_MEMORY_MB = 8192
MAX_CPU_PERCENT = 100


class JobError(RuntimeError):
    """Job Object 建立或关联失败。"""


@dataclass(frozen=True)
class JobLimits:
    """OS 级资源上限。0 表示禁用该项。"""

    memory_mb: int = DEFAULT_MEMORY_MB
    cpu_percent: int = DEFAULT_CPU_PERCENT
    required: bool = False

    @classmethod
    def from_env(cls) -> "JobLimits":
        def _int(name: str, default: int) -> int:
            try:
                return int(os.environ.get(name, "").strip())
            except (ValueError, AttributeError):
                return default

        required = os.environ.get(ENV_REQUIRED, "").strip().lower() in ("1", "true", "yes", "on")
        return cls(memory_mb=_int(ENV_MEMORY_MB, DEFAULT_MEMORY_MB),
                   cpu_percent=_int(ENV_CPU_PERCENT, DEFAULT_CPU_PERCENT),
                   required=required)

    @classmethod
    def resolve(cls, memory_mb: int | None = None, cpu_percent: int | None = None,
                required: bool | None = None) -> "JobLimits":
        """显式参数优先，未给出的项回退到环境变量。"""
        env = cls.from_env()
        return cls(
            memory_mb=env.memory_mb if memory_mb is None else memory_mb,
            cpu_percent=env.cpu_percent if cpu_percent is None else cpu_percent,
            required=env.required if required is None else required,
        )

    def normalized(self) -> "JobLimits":
        return JobLimits(
            memory_mb=max(0, min(MAX_MEMORY_MB, int(self.memory_mb))),
            cpu_percent=max(0, min(MAX_CPU_PERCENT, int(self.cpu_percent))),
            required=bool(self.required),
        )

    def describe(self) -> dict:
        return {"memory_mb": self.memory_mb, "cpu_percent": self.cpu_percent,
                "required": self.required}


# ---------- ctypes 结构（仅 Windows 上真正使用） ----------
class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _BasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInfo),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _CpuRateControlInfo(ctypes.Structure):
    # 原始结构是 DWORD ControlFlags + union{DWORD CpuRate, DWORD Weight, ...}。
    # 这里只用到 CpuRate，union 宽度与 DWORD 相同。
    _fields_ = [
        ("ControlFlags", wintypes.DWORD),
        ("CpuRate", wintypes.DWORD),
    ]


def _kernel32() -> Any:
    if not IS_WINDOWS:
        raise JobError("非 Windows 平台，不支持 Job Object")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                          wintypes.LPVOID, wintypes.DWORD]
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                            wintypes.LPVOID, wintypes.DWORD,
                                            wintypes.PDWORD]
    k.QueryInformationJobObject.restype = wintypes.BOOL
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.AssignProcessToJobObject.restype = wintypes.BOOL
    k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateJobObject.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    return k


def _err(k: Any, action: str) -> str:
    code = ctypes.get_last_error()
    return f"{action} 失败 (Win32 err={code})"


class WinJobGuard:
    """真正的 Job Object 持有者；每个 Worker 一个独立 Job。"""

    platform = "windows"

    def __init__(self, limits: JobLimits) -> None:
        self.limits = limits.normalized()
        self._k = _kernel32()
        self._handle: Any = None
        self._errors: dict[str, str] = {}
        self._assigned = False
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    def _open(self) -> None:
        h = self._k.CreateJobObjectW(None, None)
        if not h:
            raise JobError(_err(self._k, "CreateJobObject"))
        self._handle = wintypes.HANDLE(h)

        # 第一步：只设 KILL_ON_JOB_CLOSE，这是进程树清理的底线。
        base = _ExtendedLimitInfo()
        base.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._k.SetInformationJobObject(self._handle,
                                               JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                               ctypes.byref(base), ctypes.sizeof(base)):
            raise JobError(_err(self._k, "设置 KILL_ON_JOB_CLOSE"))

        self._apply_memory()
        self._apply_cpu()

        # strict 语义：只要有一项已启用的资源限制没生效，就不能算护栏就绪。
        # 不能把"Job 创建成功"等同于"资源限制全部生效"。
        if self.limits.required:
            reason = self.degraded_reason
            if reason:
                raise JobError(f"strict 模式要求资源限制全部生效: {reason}")

    def _apply_memory(self) -> None:
        """设置内存上限；失败只记入 _errors，由 strict 校验决定是否拒绝。"""
        if not self.limits.memory_mb:
            return
        byte_limit = self.limits.memory_mb * 1024 * 1024
        info = _ExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        info.ProcessMemoryLimit = byte_limit
        info.JobMemoryLimit = byte_limit
        if self._k.SetInformationJobObject(self._handle,
                                           JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                           ctypes.byref(info), ctypes.sizeof(info)):
            self._errors.pop("memory", None)
        else:
            self._errors["memory"] = _err(self._k, "设置内存上限")

    def _apply_cpu(self) -> None:
        """设置 CPU 硬上限；CPU_RATE_CONTROL 是 notification 位，绝不能
        写进 ExtendedLimitInformation.LimitFlags（0x40000 不在 0x7fff 内）。"""
        if not self.limits.cpu_percent:
            return
        cpu = _CpuRateControlInfo()
        cpu.ControlFlags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
        cpu.CpuRate = self.limits.cpu_percent * 100
        if self._k.SetInformationJobObject(self._handle,
                                           JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION,
                                           ctypes.byref(cpu), ctypes.sizeof(cpu)):
            self._errors.pop("cpu", None)
        else:
            self._errors["cpu"] = _err(self._k, "设置 CPU 硬上限")

    @property
    def degraded_reason(self) -> str | None:
        failed = [f"{key}: {value}" for key, value in self._errors.items()
                  if key in ("memory", "cpu")]
        return "; ".join(failed) if failed else None

    def assign(self, proc: Any) -> None:
        handle = getattr(proc, "_handle", None)
        if handle is None:
            raise JobError("Popen 没有可用的进程句柄")
        if not self._handle:
            raise JobError("Job 已关闭")
        if not self._k.AssignProcessToJobObject(self._handle, wintypes.HANDLE(handle)):
            raise JobError(_err(self._k, "AssignProcessToJobObject"))
        self._assigned = True

    def terminate(self) -> None:
        """终止 Job 内全部进程（含孙进程）。幂等，失败留给调用方 kill 兜底。"""
        if not self._handle:
            return
        if not self._k.TerminateJobObject(self._handle, 1):
            self._errors["terminate"] = _err(self._k, "TerminateJobObject")

    def close(self) -> None:
        if self._handle:
            h, self._handle = self._handle, None
            if not self._k.CloseHandle(h):
                self._errors["close"] = _err(self._k, "CloseHandle")

    def describe(self) -> dict:
        out = self.limits.describe()
        status = "closed" if not self._handle else (
            "degraded" if self.degraded_reason else "active")
        out.update({
            "platform": self.platform,
            "status": status,
            "kill_on_close": True,
            "assigned": self._assigned,
            "memory": self._errors.get("memory", "ok" if self.limits.memory_mb else "disabled"),
            "cpu": self._errors.get("cpu", "ok" if self.limits.cpu_percent else "disabled"),
        })
        if self.degraded_reason:
            out["reason"] = self.degraded_reason
        for key in ("terminate", "close"):
            if key in self._errors:
                out[key] = self._errors[key]
        return out


class NullJobGuard:
    """不可用时的显式降级：接口一致，describe() 说明原因。"""

    def __init__(self, limits: JobLimits, reason: str) -> None:
        self.limits = limits.normalized()
        self.reason = reason

    @property
    def degraded_reason(self) -> str:
        return self.reason

    def assign(self, proc: Any) -> None:
        return None

    def terminate(self) -> None:
        return None

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        out = self.limits.describe()
        out.update({
            "platform": "windows" if IS_WINDOWS else os.name,
            "status": "inactive",
            "kill_on_close": False,
            "assigned": False,
            "memory": "disabled",
            "cpu": "disabled",
            "reason": self.reason,
        })
        return out


JobGuard = WinJobGuard | NullJobGuard


def create_job_guard(limits: JobLimits | None = None) -> JobGuard:
    """建立 Job；不可用时默认降级，strict 模式抛 JobError 让调用方拒绝启动。"""
    cfg = (limits or JobLimits.from_env()).normalized()
    if not IS_WINDOWS:
        guard: JobGuard = NullJobGuard(cfg, "非 Windows 平台，OS 级限制不可用")
        if cfg.required:
            raise JobError(guard.reason)
        return guard
    if not cfg.memory_mb and not cfg.cpu_percent:
        guard = NullJobGuard(cfg, "内存与 CPU 限制均关闭")
        if cfg.required:
            raise JobError(guard.reason)
        return guard
    try:
        return WinJobGuard(cfg)
    except JobError as exc:
        if cfg.required:
            raise
        return NullJobGuard(cfg, f"Job Object 不可用: {exc}")
