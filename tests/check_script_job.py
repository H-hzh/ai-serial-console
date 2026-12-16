"""Windows Job Object 资源护栏验证。

覆盖：
- JobLimits 环境变量/显式参数/归一化；
- ExtendedLimit 回读：内存上限 + KILL_ON_JOB_CLOSE；
- CpuRateControl 回读与实际 CPU 时间（硬上限生效）；
- 子进程 + 孙进程随 TerminateJobObject 一起退出；
- 内存超限时子进程分配失败（不拖垮宿主）；
- 非 Windows / 不支持时降级，strict 模式拒绝；
- ProcessWorker 接入后 health() 暴露 job 状态、超时清理孙进程。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import script_job as jobmod                     # noqa: E402
from core.script_job import (                             # noqa: E402
    IS_WINDOWS,
    JobError,
    JobLimits,
    NullJobGuard,
    WinJobGuard,
    create_job_guard,
)
from core.script_process import ProcessWorker, WorkerFault  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return f" {pid} " in f" {out} "
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def spawn_hook(flag: Path, go: Path) -> subprocess.Popen:
    """启动后先等 go 闸门，放行才派生孙进程。

    Windows 不保证"父进程后来加入 Job"时，加入之前已存在的孙进程会自动
    归入同一个 Job。因此必须先把主进程 assign 进 Job，再放行派生动作，
    否则测的只是启动时序运气，不是 Job 的进程树约束。
    """
    code = (
        "import os, sys, time, subprocess\n"
        "while not os.path.exists(sys.argv[2]):\n"
        "    time.sleep(0.01)\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    return subprocess.Popen([sys.executable, "-c", code, str(flag), str(go)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> int:
    # ---- 1. 配置解析 ----
    old = {k: os.environ.get(k) for k in (
        jobmod.ENV_MEMORY_MB, jobmod.ENV_CPU_PERCENT, jobmod.ENV_REQUIRED)}
    try:
        for key in old:
            os.environ.pop(key, None)
        d = JobLimits.from_env()
        ck("默认内存上限 512MB / CPU 25%",
           d.memory_mb == 512 and d.cpu_percent == 25 and not d.required, str(d))

        os.environ[jobmod.ENV_MEMORY_MB] = "128"
        os.environ[jobmod.ENV_CPU_PERCENT] = "10"
        os.environ[jobmod.ENV_REQUIRED] = "1"
        e = JobLimits.from_env()
        ck("环境变量生效", e.memory_mb == 128 and e.cpu_percent == 10 and e.required, str(e))
        r = JobLimits.resolve(memory_mb=64, cpu_percent=None)
        ck("显式参数覆盖环境变量、其余回退",
           r.memory_mb == 64 and r.cpu_percent == 10 and r.required, str(r))
        n = JobLimits(memory_mb=-5, cpu_percent=999).normalized()
        ck("参数被夹到合法区间", n.memory_mb == 0 and n.cpu_percent == 100, str(n))
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # ---- 2. 非 Windows / 禁用降级 ----
    was_windows = jobmod.IS_WINDOWS
    try:
        jobmod.IS_WINDOWS = False
        g = create_job_guard(JobLimits())
        ck("非 Windows 返回 NullJobGuard", isinstance(g, NullJobGuard)
           and "非 Windows" in g.describe().get("reason", ""), str(g.describe()))
        try:
            create_job_guard(JobLimits(required=True))
            ck("strict 模式非 Windows 拒绝", False, "未抛错")
        except JobError:
            ck("strict 模式非 Windows 拒绝", True)
    finally:
        jobmod.IS_WINDOWS = was_windows

    g0 = create_job_guard(JobLimits(memory_mb=0, cpu_percent=0))
    ck("两项限制均关闭时降级", isinstance(g0, NullJobGuard)
       and g0.describe()["status"] == "inactive", str(g0.describe()))

    if not IS_WINDOWS:
        print(f"{len(checks)} checks on non-Windows platform, skipped OS-specific cases")
        return 0 if all(ok for _, ok, _ in checks) else 1

    # ---- 3. WinJobGuard 建立 + 回读 ----
    limits = JobLimits(memory_mb=128, cpu_percent=10)
    guard = WinJobGuard(limits)
    try:
        d = guard.describe()
        ck("Job 建立且状态 active", d["status"] == "active" and d["assigned"] is False, str(d))
        ck("内存/CPU 限制均已设置", d["memory"] == "ok" and d["cpu"] == "ok", str(d))

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                wintypes.LPVOID, wintypes.DWORD,
                                                wintypes.PDWORD]
        k.QueryInformationJobObject.restype = wintypes.BOOL
        info = jobmod._ExtendedLimitInfo()
        needed = wintypes.DWORD()
        ok = k.QueryInformationJobObject(guard._handle,
                                         jobmod.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                         ctypes.byref(info), ctypes.sizeof(info),
                                         ctypes.byref(needed))
        flags = info.BasicLimitInformation.LimitFlags
        ck("回读 KILL_ON_JOB_CLOSE + 内存标志",
           bool(ok) and bool(flags & jobmod.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
           and bool(flags & jobmod.JOB_OBJECT_LIMIT_PROCESS_MEMORY)
           and bool(flags & jobmod.JOB_OBJECT_LIMIT_JOB_MEMORY)
           and info.ProcessMemoryLimit == 128 * 1024 * 1024,
           f"ok={ok} flags=0x{flags:04X} mem={info.ProcessMemoryLimit}")

        cpu = jobmod._CpuRateControlInfo()
        needed2 = wintypes.DWORD()
        ok2 = k.QueryInformationJobObject(guard._handle,
                                          jobmod.JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION,
                                          ctypes.byref(cpu), ctypes.sizeof(cpu),
                                          ctypes.byref(needed2))
        ck("回读 CPU 硬上限 10% (CpuRate=1000)",
           bool(ok2) and bool(cpu.ControlFlags & jobmod.JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP)
           and cpu.CpuRate == 1000,
           f"ok={ok2} flags=0x{cpu.ControlFlags:X} rate={cpu.CpuRate}")
    finally:
        guard.close()

    # ---- 4. 孙进程随 Job 一起被清理 ----
    with tempfile.TemporaryDirectory() as td:
        flag = Path(td) / "grandchild.pid"
        go = Path(td) / "go"
        proc = spawn_hook(flag, go)
        try:
            guard = WinJobGuard(JobLimits(memory_mb=0, cpu_percent=0))
            guard.assign(proc)
            go.write_text("1")           # 主进程已在 Job 内，才允许派生孙进程
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if flag.exists() and flag.read_text().strip().isdigit():
                    break
                time.sleep(0.02)
            ck("孙进程已派生并写入 PID",
               flag.exists() and flag.read_text().strip().isdigit(), str(flag))
            grand_pid = int(flag.read_text().strip()) if flag.exists() and flag.read_text().strip().isdigit() else -1
            ck("孙进程启动后存活", grand_pid > 0 and alive(grand_pid), str(grand_pid))
            guard.terminate()
            proc.wait(timeout=5)
            time.sleep(0.2)
            ck("TerminateJobObject 终止主子进程", proc.poll() is not None, str(proc.poll()))
            ck("孙进程一并退出（无孤儿）", not alive(grand_pid), f"pid={grand_pid}")
            guard.close()
            ck("close 幂等", guard.describe()["status"] == "closed", str(guard.describe()))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)

    # ---- 5. 内存硬限制 ----
    # 同样加闸门：必须确保分配动作发生在 assign 之后。
    with tempfile.TemporaryDirectory() as td:
        go = Path(td) / "go"
        alloc = ("import os, sys, time\n"
                 "while not os.path.exists(sys.argv[1]):\n"
                 "    time.sleep(0.01)\n"
                 "try:\n"
                 "    buf = bytearray(200 * 1024 * 1024)\n"
                 "    print('ALLOCATED', len(buf))\n"
                 "except MemoryError:\n"
                 "    print('MEMORY_ERROR')\n")
        guard = WinJobGuard(JobLimits(memory_mb=64, cpu_percent=0))
        try:
            probe = subprocess.Popen([sys.executable, "-c", alloc, str(go)],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True)
            guard.assign(probe)
            go.write_text("1")
            out, _ = probe.communicate(timeout=20)
            ck("超 64MB 分配被拒绝", "MEMORY_ERROR" in out and "ALLOCATED" not in out,
               out.strip()[:120])
        finally:
            guard.terminate()
            guard.close()

    # ---- 6. CPU 硬上限：子进程自己报告 process_time ----
    # 不用宿主的 GetProcessTimes：Python 3.14 的 Popen._handle 是 subprocess.Handle，
    # 句柄被 _cleanup() 回收/复用后该调用会间歇性返回 0（实测踩过）。
    # 进程内 time.process_time() 用自身句柄，稳定且直接反映 CPU 配额。
    with tempfile.TemporaryDirectory() as td:
        go = Path(td) / "go"
        busy = ("import os, sys, time\n"
                "while not os.path.exists(sys.argv[1]):\n"
                "    time.sleep(0.01)\n"
                "cpu0 = time.process_time()\n"
                "wall0 = time.perf_counter()\n"
                "while time.perf_counter() - wall0 < 1.0:\n"
                "    pass\n"
                "print(time.process_time() - cpu0)\n")

        def measure_cpu(guard: WinJobGuard | None) -> float:
            cg = guard
            proc = subprocess.Popen([sys.executable, "-c", busy, str(go)],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                if cg is not None:
                    cg.assign(proc)
                go.write_text("1")
                out, _ = proc.communicate(timeout=25)
                return float(out.strip().splitlines()[-1])
            finally:
                if cg is not None:
                    cg.terminate()
                    cg.close()
                elif proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                go.unlink(missing_ok=True)

        limited_cpu = measure_cpu(WinJobGuard(JobLimits(memory_mb=0, cpu_percent=1)))
        plain_cpu = measure_cpu(None)
        ck("CPU 硬上限压低进程实际 CPU 时间",
           plain_cpu > 0.5 and limited_cpu < plain_cpu * 0.6,
           f"limited={limited_cpu:.3f}s unrestricted={plain_cpu:.3f}s")

    # ---- 7. ProcessWorker 接入 ----
    with tempfile.TemporaryDirectory() as td:
        w = ProcessWorker(ROOT, timeout_ms=3000,
                          limits=JobLimits(memory_mb=128, cpu_percent=10))
        w.start()
        ck("Worker 在 Job 内可正常响应", w.call("PING").get("pong") is True,
           str(w.health()))
        h = w.health()
        ck("Worker health 暴露 job 状态",
           h["job"]["platform"] == "windows" and h["job"]["status"] == "active"
           and h["job"]["assigned"] and h["job"]["memory"] == "ok",
           str(h.get("job")))
        pid = h["pid"]
        ck("Worker 进程存活", bool(pid) and alive(int(pid)), str(pid))
        w.shutdown()
        time.sleep(0.2)
        ck("shutdown 后 Worker 退出", not alive(int(pid)), str(pid))

    # ---- 8. 超时 kill 时同一 Job 内的孙进程一起清理 ----
    with tempfile.TemporaryDirectory() as td:
        flag = Path(td) / "grandchild.pid"
        go = Path(td) / "go"
        w = ProcessWorker(ROOT, timeout_ms=300,
                          limits=JobLimits(memory_mb=128, cpu_percent=10))
        w.start()
        proc = spawn_hook(flag, go)
        try:
            w._job.assign(proc)       # 模拟用户脚本派生的后代落在同一 Job
            go.write_text("1")        # assign 完成后才允许派生
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if flag.exists() and flag.read_text().strip().isdigit():
                    break
                time.sleep(0.02)
            grand_pid = int(flag.read_text().strip()) if flag.exists() and flag.read_text().strip().isdigit() else -1
            ck("模拟后代进程已派生", grand_pid > 0 and alive(grand_pid), str(grand_pid))
            w.call("LOAD", code="def parse(raw):\n    while True:\n        pass\n", timeout_s=10)
            try:
                w.call("PARSE", raw="00", timeout_s=0.4)
            except Exception:
                pass
            time.sleep(0.3)
            ck("超时 kill 终止 Job 内主进程", proc.poll() is not None, str(proc.poll()))
            ck("超时 kill 清理 Job 内孙进程", not alive(grand_pid), f"pid={grand_pid}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            w.shutdown()

    # ---- 9. strict 模式与降级运行 ----
    try:
        jobmod.IS_WINDOWS = False
        w = ProcessWorker(ROOT, timeout_ms=200, limits=JobLimits(required=True))
        try:
            w.start()
            ck("strict 模式拒绝无护栏裸跑", False, "start() 未抛错")
        except JobError:
            ck("strict 模式拒绝无护栏裸跑", True)
            ck("strict 失败后不留 Worker", w.pid is None, str(w.pid))
        w2 = ProcessWorker(ROOT, timeout_ms=2000, limits=JobLimits(required=False))
        w2.start()
        try:
            pong = w2.call("PING", timeout_s=5)
            ck("降级模式 Worker 仍可用", pong.get("pong") is True, str(pong))
            ck("降级模式 health 写明原因",
               w2.health()["job"]["status"] == "inactive"
               and "非 Windows" in w2.health()["job"].get("reason", ""),
               str(w2.health()["job"]))
        finally:
            w2.shutdown()
    finally:
        jobmod.IS_WINDOWS = True

    # ---- 10. 配置链路 ----
    from core.app import App
    from core.scripts import ScriptEngine

    with tempfile.TemporaryDirectory() as td:
        eng = ScriptEngine(Path(td) / "cfg", isolation="process",
                           job_limits=JobLimits(memory_mb=96, cpu_percent=8))
        eng.create("p", "def parse(raw):\n    return {'ok': True}\n")
        eng.activate("p")
        d = eng.status()["worker"]["job"]
        ck("ScriptEngine 透传 Job 配置到 Worker",
           d["memory_mb"] == 96 and d["cpu_percent"] == 8 and d["status"] == "active",
           str(d))
        eng.deactivate()

    app = App(job_limits=JobLimits(memory_mb=64, cpu_percent=6))
    ck("App 透传 Job 配置到会话",
       app.script_job_limits.memory_mb == 64
       and app.session.scripts.job_limits.cpu_percent == 6,
       f"app={app.script_job_limits} session={app.session.scripts.job_limits}")

    # ---- 11. P1 故障注入：限制设置失败时 strict 必须拒绝 ----
    orig_mem, orig_cpu = WinJobGuard._apply_memory, WinJobGuard._apply_cpu

    def fail_memory(self) -> None:
        self._errors["memory"] = "注入: 设置内存上限失败 (Win32 err=9999)"

    def fail_cpu(self) -> None:
        self._errors["cpu"] = "注入: 设置 CPU 硬上限失败 (Win32 err=9999)"

    try:
        for label, mem_fn, cpu_fn in [
            ("内存", fail_memory, orig_cpu),
            ("CPU", orig_mem, fail_cpu),
            ("内存+CPU", fail_memory, fail_cpu),
        ]:
            WinJobGuard._apply_memory, WinJobGuard._apply_cpu = mem_fn, cpu_fn
            try:
                WinJobGuard(JobLimits(memory_mb=64, cpu_percent=5, required=True))
                ck(f"strict 拒绝{label}限制失败", False, "未抛 JobError")
            except JobError as exc:
                ck(f"strict 拒绝{label}限制失败", "资源限制" in str(exc), str(exc)[:100])
            g = WinJobGuard(JobLimits(memory_mb=64, cpu_percent=5, required=False))
            d = g.describe()
            ck(f"非 strict {label}失败标记 degraded",
               d["status"] == "degraded" and "reason" in d, str(d)[:140])
            g.close()

        # strict 失败后 ProcessWorker 不得留下裸跑进程
        WinJobGuard._apply_memory, WinJobGuard._apply_cpu = fail_memory, fail_cpu
        w3 = ProcessWorker(ROOT, timeout_ms=200,
                           limits=JobLimits(memory_mb=64, cpu_percent=5, required=True))
        try:
            w3.start()
            ck("strict 限制失败时 Worker 不启动", False, "start 未抛错")
        except JobError:
            ck("strict 限制失败时 Worker 不启动", w3.pid is None, str(w3.pid))
    finally:
        WinJobGuard._apply_memory, WinJobGuard._apply_cpu = orig_mem, orig_cpu

    # ---- 12. 生命周期：atexit 注销 / 幂等 / App.close ----
    import atexit as _atexit
    from core.scripts import ScriptEngine as _ScriptEngine

    # _ncallbacks() is an internal registration counter and does not shrink
    # when unregister() removes a callback. Verify the actual register/unregister
    # lifecycle calls instead of relying on that implementation detail.
    from unittest.mock import patch

    with patch.object(_atexit, "register", wraps=_atexit.register) as register_cb, \
            patch.object(_atexit, "unregister", wraps=_atexit.unregister) as unregister_cb:
        w = ProcessWorker(ROOT, timeout_ms=2000)
        w.start()
        w.shutdown()
        w.shutdown()
        ck("shutdown 幂等并注销 atexit 回调",
           register_cb.call_count == 1 and unregister_cb.call_count == 1,
           f"register={register_cb.call_count} unregister={unregister_cb.call_count}")
    try:
        w.start()
        ck("关闭后不再启动 Worker", False, "start 未抛错")
    except WorkerFault:
        ck("关闭后不再启动 Worker", True)

    with tempfile.TemporaryDirectory() as td:
        eng2 = _ScriptEngine(Path(td) / "life", isolation="process")
        eng2.create("p", "def parse(raw):\\n    return {'ok': 1}\\n")
        with patch.object(_atexit, "register", wraps=_atexit.register) as register_cb, \
                patch.object(_atexit, "unregister", wraps=_atexit.unregister) as unregister_cb:
            for _ in range(5):
                eng2.validate("p", [b"\\x01"], 1)
            ck("validate 多次不累积 atexit 回调",
               register_cb.call_count == 5 and unregister_cb.call_count == 5,
               f"register={register_cb.call_count} unregister={unregister_cb.call_count}")
        eng2.activate("p")
        wpid = eng2.status()["worker"]["pid"]
        eng2.close()
        eng2.close()
        time.sleep(0.2)
        ck("ScriptEngine.close 幂等并释放 Worker",
           wpid is not None and not alive(int(wpid)) and eng2.active is None, str(wpid))

    app2 = App()
    life_name = "job_lifecycle_test"
    s = app2.session.scripts
    if life_name in [x["name"] for x in s.list()]:
        s.delete(life_name)
    s.create(life_name, "def parse(raw):\n    return {'ok': 1}\n")
    s.activate(life_name)
    apid = s.status()["worker"]["pid"]
    ck("App.close 前 Worker 存活", bool(apid) and alive(int(apid)), str(apid))
    app2.close()
    app2.close()
    time.sleep(0.2)
    ck("App.close 统一释放 Worker",
       apid is not None and not alive(int(apid)) and s.active is None, str(apid))
    if (s.dir / f"{life_name}.py").exists():
        s.delete(life_name)

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
