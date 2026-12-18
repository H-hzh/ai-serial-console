"""Bounded JSON Scenario Runner; never executes user-provided code."""
from __future__ import annotations
import json, re, threading, time
from pathlib import Path
from typing import Any, Callable

_NAME = re.compile(r"^[\w .()\-]{1,64}$", re.UNICODE)
MAX_STEPS, MAX_BYTES, MAX_DELAY_MS, MAX_RUN_MS = 100, 256*1024, 30000, 600000

class ScenarioStore:
    def __init__(self, root: Path):
        self.root=Path(root); self.root.mkdir(parents=True, exist_ok=True); self._lock=threading.RLock()
    def _path(self, name: str) -> Path:
        name=str(name or "").strip()
        if not _NAME.fullmatch(name) or name in {".",".."}: raise ValueError("场景名称无效")
        return self.root/(name+".json")
    @staticmethod
    def validate(data: dict) -> dict:
        if not isinstance(data,dict): raise ValueError("scenario 必须是对象")
        name=str(data.get("name","")).strip()
        if not name or not _NAME.fullmatch(name) or name in {".",".."}: raise ValueError("场景名称无效")
        steps=data.get("steps")
        if not isinstance(steps,list) or not 1<=len(steps)<=MAX_STEPS: raise ValueError(f"steps 必须为 1~{MAX_STEPS} 项")
        clean=[]
        for i,s in enumerate(steps):
            if not isinstance(s,dict): raise ValueError(f"步骤 {i+1} 必须是对象")
            kind=s.get("type","command"); label=str(s.get("label",""))[:120]
            if kind=="command":
                command=str(s.get("command","")).strip(); args=s.get("args",{})
                if not command or not isinstance(args,dict): raise ValueError(f"步骤 {i+1} command/args 无效")
                clean.append({"type":kind,"command":command,"args":args,"label":label})
            elif kind=="delay":
                ms=int(s.get("ms",0))
                if not 0<=ms<=MAX_DELAY_MS: raise ValueError("delay 超出 0~30000ms")
                clean.append({"type":kind,"ms":ms,"label":label})
            elif kind=="assert":
                check=s.get("check"); path=s.get("path","")
                if check not in ("truthy","equals","contains","exists") or not isinstance(path,str): raise ValueError(f"步骤 {i+1} 断言无效")
                item={"type":kind,"check":check,"path":path,"label":label}
                if "value" in s: item["value"]=s["value"]
                clean.append(item)
            else: raise ValueError(f"不支持步骤类型: {kind}")
        return {"version":1,"name":name,"steps":clean}
    def save(self,data:dict)->dict:
        clean=self.validate(data); path=self._path(clean["name"]); raw=json.dumps(clean,ensure_ascii=False,indent=2)
        if len(raw.encode("utf-8"))>MAX_BYTES: raise ValueError("场景文件超过 256KB")
        with self._lock:
            tmp=path.with_suffix(".json.tmp"); tmp.write_text(raw,encoding="utf-8"); tmp.replace(path)
        return {"saved":clean["name"],"steps":len(clean["steps"]),"path":str(path)}
    def get(self,name:str)->dict:
        with self._lock: data=json.loads(self._path(name).read_text(encoding="utf-8"))
        return self.validate(data)
    def list(self)->list[dict]:
        out=[]
        with self._lock:
            for p in sorted(self.root.glob("*.json")):
                try:
                    d=json.loads(p.read_text(encoding="utf-8")); out.append({"name":d.get("name",p.stem),"steps":len(d.get("steps",[]))})
                except (OSError,ValueError,TypeError): out.append({"name":p.stem,"steps":0,"invalid":True})
        return out
    def delete(self,name:str)->dict:
        p=self._path(name)
        with self._lock: p.unlink()
        return {"deleted":p.stem}

BACKGROUND_CMDS = frozenset({"timer.start", "macro.loop_start", "macro.run"})
FORBIDDEN_CAPS = frozenset({"persistent", "destructive"})


def preflight(spec: dict, command_exists, check_args, capability_of) -> dict:
    """纯静态预检：只查命令存在性、参数 schema、能力、结构上限。

    绝不调用真实 handler——三个回调都是只读查询：
      command_exists(name) -> bool
      check_args(name, args) -> dict（校验后参数，或抛异常）
      capability_of(name) -> str
    返回 {ok, errors, warnings, stats}；errors 非空则禁止执行。
    """
    errors: list[str] = []
    warnings: list[str] = []
    clean = ScenarioStore.validate(spec)          # 结构校验（步数/延时/断言类型）
    commands: list[str] = []
    background: list[str] = []
    total_delay_ms = 0
    data_bytes = 0
    for i, step in enumerate(clean["steps"], 1):
        if step["type"] == "delay":
            total_delay_ms += step["ms"]
            continue
        if step["type"] == "assert":
            if not step.get("path", ""):
                errors.append(f"步骤 {i}: assert 缺少 path")
            continue
        name = step["command"]
        commands.append(name)
        if not command_exists(name):
            errors.append(f"步骤 {i}: 未知命令 {name}")
            continue
        try:
            checked = check_args(name, step["args"])
        except Exception as exc:  # noqa: BLE001 - 转成预检错误
            errors.append(f"步骤 {i}: 命令 {name} 参数无效: {exc}")
            continue
        cap = capability_of(name)
        # 后台任务类命令允许场景启动（结束按 owner 回收），其余 persistent /
        # destructive 命令拒绝。macro.run 是同步跑完的，也归入可允许的后台类。
        if cap in FORBIDDEN_CAPS and name not in BACKGROUND_CMDS:
            errors.append(f"步骤 {i}: 命令 {name} 属于 {cap} 能力，场景禁止调用")
        if name in BACKGROUND_CMDS:
            background.append(name)
            warnings.append(f"步骤 {i}: {name} 会启动后台任务，场景结束将自动回收")
        # 粗略统计发送数据量：data 字段（hex/文本）按字符计
        for key in ("data", "payload", "code"):
            val = checked.get(key)
            if isinstance(val, str):
                data_bytes += len(val)
    if total_delay_ms > MAX_RUN_MS:
        errors.append(f"总延时 {total_delay_ms}ms 超过单次运行上限 {MAX_RUN_MS}ms")
    if data_bytes > MAX_BYTES:
        errors.append(f"场景发送数据总量超过 {MAX_BYTES} 字节上限")
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "stats": {
            "steps": len(clean["steps"]),
            "commands": commands,
            "background_tasks": background,
            "total_delay_ms": total_delay_ms,
            "data_bytes": data_bytes,
        },
    }


def _get_path(value:Any,path:str)->Any:
    cur=value
    for part in filter(None,path.split(".")):
        if isinstance(cur,dict) and part in cur: cur=cur[part]
        elif isinstance(cur,list) and part.isdigit() and int(part)<len(cur): cur=cur[int(part)]
        else: raise KeyError(f"结果路径不存在: {path}")
    return cur

class _Missing:
    """断言路径不存在的哨兵：走正常断言失败，而不是抛异常变成步骤故障。"""
    def __repr__(self):
        return "<missing>"


MISSING = _Missing()


def _get_path_or_missing(value: Any, path: str) -> Any:
    try:
        return _get_path(value, path)
    except (KeyError, IndexError, TypeError):
        return MISSING


def _assert_passed(check: str, actual: Any, value: Any = None) -> bool:
    """断言判断；contains 对标量退化为相等，避免 int in int 的 TypeError。"""
    if actual is MISSING:
        return False   # 路径不存在：所有断言都判失败，语义清晰
    if check == "truthy":
        return bool(actual)
    if check == "equals":
        return actual == value
    if check == "contains":
        if isinstance(actual, (str, bytes, list, tuple, set, dict)):
            try:
                return value in actual
            except TypeError:
                return False
        return actual == value
    return actual is not None


class ScenarioRunner:
    def __init__(self,call:Callable[[str,dict],dict]):
        self._call=call; self._lock=threading.Lock(); self._active=False; self._cancel=threading.Event()
    def status(self)->dict: return {"running":self._active,"stop_requested":self._cancel.is_set()}
    def stop(self)->dict:
        self._cancel.set(); return {"stop_requested":True,"running":self._active}
    def run(self,scenario:dict,timeout_ms:int=MAX_RUN_MS,on_finish=None)->dict:
        spec=ScenarioStore.validate(scenario); timeout_ms=max(1,min(int(timeout_ms),MAX_RUN_MS))
        if not self._lock.acquire(False): raise RuntimeError("已有场景正在执行")
        self._active=True; self._cancel.clear(); start=time.monotonic(); results=[]; last=None
        elapsed=lambda: round((time.monotonic()-start)*1000, 1)
        try:
            for i,step in enumerate(spec["steps"]):
                if self._cancel.is_set(): return {"ok":False,"cancelled":True,"completed":i,"total":len(spec["steps"]),"results":results,"elapsed_ms":elapsed()}
                if (time.monotonic()-start)*1000>timeout_ms: return {"ok":False,"timeout":True,"completed":i,"total":len(spec["steps"]),"results":results,"elapsed_ms":elapsed()}
                row={"index":i,"type":step["type"],"label":step.get("label","")}
                try:
                    if step["type"]=="delay":
                        # stop 立即打断等待（不等满 ms），且算「已取消」而非「步骤失败」。
                        if self._cancel.wait(step["ms"]/1000):
                            results.append(row)
                            return {"ok":False,"cancelled":True,"completed":i,
                                    "total":len(spec["steps"]),"results":results,"elapsed_ms":elapsed()}
                        last={"delayed_ms":step["ms"]}
                    elif step["type"]=="command":
                        response=self._call(step["command"],step["args"])
                        if not response.get("ok"): raise RuntimeError(response.get("error","命令失败"))
                        last=response.get("result"); row.update(command=step["command"],result=last)
                    else:
                        actual=_get_path_or_missing(last, step.get("path", "")); check=step["check"]
                        passed=_assert_passed(check, actual, step.get("value"))
                        row.update(check=check,
                                   actual=None if actual is MISSING else actual,
                                   passed=passed)
                        if actual is MISSING:
                            row["path_missing"] = True
                        if not passed: raise AssertionError("场景断言失败")
                    row["ok"]=True
                except Exception as exc:
                    row.update(ok=False,error=f"{type(exc).__name__}: {exc}"); results.append(row)
                    return {"ok":False,"failed_step":i,"completed":i,"total":len(spec["steps"]),"results":results,"elapsed_ms":elapsed()}
                results.append(row)
                # 命令/断言期间若收到 stop（软停止无法打断已发出的命令），
                # 命令会正常执行完，但这里立刻收尾，不再进入下一步。
                if self._cancel.is_set():
                    return {"ok":False,"cancelled":True,"completed":i+1,
                            "total":len(spec["steps"]),"results":results,"elapsed_ms":elapsed()}
            return {"ok":True,"completed":len(results),"total":len(spec["steps"]),"results":results,"elapsed_ms":elapsed()}
        finally:
            self._active=False
            if on_finish is not None:
                try: on_finish()
                except Exception: pass  # 回收失败不能吞掉场景结果
            self._lock.release()
