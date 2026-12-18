"""应用装配层：把核心对象接起来，并把全部能力注册成命令。

命令表是 AI 与 GUI 的共同入口，参考 core/commands 中的注册顺序。
"""

from __future__ import annotations

import bisect
import csv
import json
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .bus import Command, CommandBus, EventBus
from .framing import TEMPLATES as FRAMING_TEMPLATES, make_rule
from .frames import Frame, FrameBuffer, FramingPolicy
from .macros import DEFAULT_SET, MacroItem, MacroStore
from .net_mgr import NetManager, local_ipv4_addresses
from .script_job import JobLimits
from .scripts import ScriptEngine, check_loop_risk, safe_script_path
from .serial_mgr import SerialManager
from .scenarios import ScenarioStore, ScenarioRunner
from .protocol_analyzer import analyze_frames
from .session import CODECS, Session

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = ROOT / "scripts" / "receive"
MACRO_DIR = ROOT / "profiles" / "commands"
PROFILE_DIR = ROOT / "profiles"
HOSTS_FILE = PROFILE_DIR / "net_hosts.json"
HISTORY_FILE = PROFILE_DIR / "send_history.json"
PROFILES_FILE = PROFILE_DIR / "sessions.json"
SETTINGS_FILE = PROFILE_DIR / "settings.json"
AUDIT_LOG = ROOT / "logs" / "audit.log"
FRAME_KB = 7.14          # 单帧实测内存占用（含解析字段）
MAX_SCRIPT_BYTES = 256 * 1024   # 导入脚本源码上限，挡住超大/恶意 payload
MAX_PROFILE_BYTES = 1 * 1024 * 1024  # 导入配置文件上限
MODBUS_FILE = PROFILE_DIR / "modbus_map.json"
EXPORT_DIR = ROOT / "exports"

CHECKSUM_ALGOS = ["crc16_modbus", "crc16_ccitt", "crc8", "lrc", "sum8", "sum16", "xor8"]
MAX_SESSIONS = 32    # 会话数上限：每个会话持一组脚本 Worker/Job 句柄，防止无界累积


def _checksum(algo: str, data: bytes) -> int:
    if algo == "crc16_modbus":
        crc = 0xFFFF
        for b in data:
            crc ^= b
            for _ in range(8):
                crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        return crc
    if algo == "crc16_ccitt":
        crc = 0xFFFF
        for b in data:
            crc ^= b << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        return crc
    if algo == "crc8":
        crc = 0
        for b in data:
            crc ^= b
            for _ in range(8):
                crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
        return crc
    if algo == "lrc":
        return (-sum(data)) & 0xFF
    if algo == "sum8":
        return sum(data) & 0xFF
    if algo == "sum16":
        return sum(data) & 0xFFFF
    if algo == "xor8":
        out = 0
        for b in data:
            out ^= b
        return out
    raise ValueError(f"不支持的算法 {algo}")


def _parse_ts(text: str) -> float | None:
    """把导出 CSV 里的 "2026-10-31 17:34:05.819" 转成 epoch 秒。"""
    text = (text or "").strip()
    if not text:
        return None
    head, _, frac = text.partition(".")
    try:
        base = time.mktime(time.strptime(head, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None
    ms = 0
    if frac:
        frac = (frac + "000")[:3]
        if frac.isdigit():
            ms = int(frac)
    return base + ms / 1000.0


def _extract_hex_records(path: Path) -> list[tuple[str, str]]:
    """抽 (原始时间, HEX) 对；TXT 没有时间列时时间留空。"""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    records: list[tuple[str, str]] = []
    if path.suffix.lower() == ".csv":
        for row in csv.DictReader(text.splitlines()):
            cell = (row.get("hex") or "").strip()
            if cell:
                records.append(((row.get("time") or "").strip(), cell))
        return records
    for line in text.splitlines():
        if not line.strip():
            continue
        tokens = [t for t in line.replace(",", " ").split() if len(t) == 2
                  and all(c in "0123456789abcdefABCDEF" for c in t)]
        if len(tokens) >= 2:
            records.append(("", " ".join(tokens)))
    return records


class App:
    def __init__(self, isolation: str | None = None,
                 job_limits: JobLimits | None = None) -> None:
        # None = 由 ScriptEngine 按 SERIAL_SCRIPT_ISOLATION 决定（默认 process）
        self.script_isolation = isolation
        self.script_job_limits = (job_limits or JobLimits.from_env()).normalized()
        self.bus = CommandBus(audit_log=AUDIT_LOG)
        self.events = EventBus()
        self.macros = MacroStore(MACRO_DIR)
        self.scenarios = ScenarioStore(PROFILE_DIR / "scenarios")
        self.scenario_runner = ScenarioRunner(self._scenario_call)
        self.settings: dict = self._load_json(SETTINGS_FILE, {}) or {}
        self.buffer_capacity = int(self.settings.get("buffer_capacity", 10000))
        self.sessions: dict[str, Session] = {}
        self._active_session = "default"
        self.sessions["default"] = self._new_session("default")
        self.send_history: deque[str] = deque(self._load_json(HISTORY_FILE, []) or [], maxlen=50)
        # 单设备事务锁：串行化 query 的"记录起点→发送→等待→读取"，防止并发串扰
        self._query_lock = threading.RLock()
        self._last_request: dict[int, dict] = {}
        self._timer_stop = threading.Event()
        self._timer_thread: threading.Thread | None = None
        self._timer_cfg: dict | None = None
        self._loop_stop = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._loop_cfg: dict | None = None
        self._loop_round = 0
        self._loop_last_error: str | None = None
        # 场景生命周期：记录由场景启动的后台任务 owner token，结束按 owner 回收，
        # 不误停用户手动启动的 timer / macro loop。
        self._scenario_owner: str | None = None
        self._scenario_owned: dict[str, set[str]] = {}
        self.started_at = time.time()
        self._closed = False
        self.close_warnings: list[str] = []   # close() 时未能退出的线程名，供诊断
        self._register_commands()

    # ---------- 会话 ----------
    def _new_session(self, name: str) -> Session:
        return Session(name, SCRIPT_DIR, on_frame=self._on_frame_for,
                       on_event=self._on_event, capacity=self.buffer_capacity,
                       isolation=self.script_isolation,
                       job_limits=self.script_job_limits)

    @property
    def session(self) -> Session:
        return self.sessions[self._active_session]

    @property
    def serial(self) -> SerialManager:
        return self.session.serial

    @property
    def net(self) -> NetManager:
        return self.session.net

    @property
    def buffer(self) -> FrameBuffer:
        return self.session.buffer

    @property
    def scripts(self) -> ScriptEngine:
        return self.session.scripts

    @property
    def active(self) -> SerialManager | NetManager:
        """当前生效的连接：TCP/UDP 优先，否则串口。"""
        return self.session.transport

    def _require_link(self) -> SerialManager | NetManager:
        link = self.active
        if not link.is_open:
            raise RuntimeError("没有打开的连接（串口或 TCP/UDP）")
        return link

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        """临时文件 + fsync + os.replace：要么完整替换，要么原文件不动。

        os.replace 替换的是路径本身，若 path 被换成符号链接也只替换链接，
        不会跟随写入目录外目标——缓解 resolve() 与写入之间的 TOCTOU 竞争。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                        dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _atomic_write_text(path: Path, text: str) -> None:
        App._atomic_write_bytes(path, text.encode("utf-8"))

    @staticmethod
    def _save_json(path: Path, payload: Any) -> None:
        App._atomic_write_bytes(path,
                                json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))

    # ---------- 事件 ----------
    def _on_frame_for(self, session_name: str, raw: bytes, src: str = "",
                      ts: float | None = None) -> None:
        sess = self.sessions.get(session_name)
        if sess is None:
            return
        # 一次 IPC 拿到解析字段与渲染结果（旧实现是 parse+render+render_html 三次往返）。
        rendered = sess.scripts.process_frame(raw)
        fields = rendered["fields"]
        if not src and sess.serial.is_open:
            src = f"serial:{sess.serial.params.get('port', '')}"
        frame = Frame(seq=sess.buffer.next_seq(),
                      ts=ts if ts is not None else time.time(),
                      raw=raw, fields=fields, src=src)
        if fields and "__error__" in fields:
            frame.note = "脚本解析异常"
        self._annotate_modbus(fields, raw)
        sess.buffer.append(frame)
        text = rendered["text"]
        if text is None:
            text = (" ".join(f"{b:02X}" for b in raw) if fields is None
                    else "  ".join(f"{k}={v}" for k, v in fields.items()))
        self.events.publish({
            "type": "rx",
            "session": session_name,
            "frame": frame.to_dict(with_fields=True),
            "text": text,
            "html": rendered["html"],
            "decode": sess.decode(raw),
            "custom_render": sess.scripts.has_render,
        })

    def _on_event(self, event: dict) -> None:
        self.events.publish(event)

    # ---------- 命令注册 ----------
    def _register_commands(self) -> None:
        r = self.bus.register
        r(Command("port.list", "列出本机可用串口（含描述与硬件 ID）", "readonly",
                  self.cmd_port_list, returns="ports: [{port, description, hwid}]"))
        r(Command("port.open", "打开串口。port 支持 COM3 这类真实端口，也支持 loop:// 虚拟口用于无硬件自测", "write",
                  self.cmd_port_open, params={
                      "port": {"type": "string", "desc": "端口名，如 COM3 或 loop://", "required": True},
                      "baud": {"type": "integer", "desc": "波特率", "default": 115200},
                      "bytesize": {"type": "integer", "desc": "数据位 5/6/7/8", "default": 8},
                      "parity": {"type": "string", "desc": "校验位 N/E/O/M/S", "default": "N"},
                      "stopbits": {"type": "number", "desc": "停止位 1/1.5/2", "default": 1},
                      "flow": {"type": "string", "desc": "流控 none/rtscts/xonxoff", "default": "none"},
                      "gap_ms": {"type": "integer", "desc": "空闲断帧毫秒数", "default": 15},
                  }, returns="打开后的串口参数"))
        r(Command("port.close", "关闭当前串口连接", "dangerous", self.cmd_port_close,
                  returns="{closed: true}"))
        r(Command("port.status", "查询串口是否打开、当前参数、收发字节计数", "readonly",
                  self.cmd_port_status, returns="{open, params, rx_bytes, tx_bytes}"))
        r(Command("link.connect", "建立 TCP/UDP 连接。kind=tcp-c 主动连远端；tcp-s 监听本地端口；udp 绑定本地端口并向远端发", "write",
                  self.cmd_link_connect, params={
                      "kind": {"type": "string", "desc": "连接类型", "enum": ["tcp-c", "tcp-s", "udp"], "required": True},
                      "remote_ip": {"type": "string", "desc": "远端 IP（tcp-c 必填；udp 可选）", "default": ""},
                      "remote_port": {"type": "integer", "desc": "远端端口（tcp-c 必填；udp 可选）", "default": 0},
                      "local_ip": {"type": "string", "desc": "本地绑定 IP，空表示 0.0.0.0", "default": ""},
                      "local_port": {"type": "integer", "desc": "本地端口（tcp-s/udp 必填，tcp-c 可留 0）", "default": 0},
                      "gap_ms": {"type": "integer", "desc": "TCP 流的空闲断帧毫秒（流式协议靠它切帧）", "default": 30},
                  }, returns="连接后的状态 {open, kind, params, peers}"))
        r(Command("link.disconnect", "断开 TCP/UDP 连接", "dangerous", self.cmd_link_disconnect,
                  returns="{closed: true, peers: n}"))
        r(Command("link.status", "查询 TCP/UDP 连接状态、客户端列表、最近活跃对端", "readonly",
                  self.cmd_link_status, returns="{open, kind, params, peers, last_peer}"))
        r(Command("net.hosts", "远端 IP 候选：本机回环、本机网卡地址、最近连过的地址", "readonly",
                  self.cmd_net_hosts, returns="{local, recent, suggestions:[{ip, desc}]}"))
        r(Command("send", "向当前连接发送数据。encoding=hex 时 data 为空格分隔的十六进制字符串", "write",
                  self.cmd_send, params={
                      "data": {"type": "string", "desc": "要发送的数据；hex 模式如 '01 04 00 00 00 08'", "required": True},
                      "encoding": {"type": "string", "desc": "hex 或 text", "enum": ["hex", "text"], "default": "hex"},
                      "eol": {"type": "string", "desc": "追加行尾 none/cr/lf/crlf", "enum": ["none", "cr", "lf", "crlf"], "default": "none"},
                      "target": {"type": "string", "desc": "TCP 服务端模式下指定目标客户端 ip:port，空则发给最近活跃的", "default": ""},
                  }, returns="{written, hex, target}"))
        r(Command("timer.start", "启动定时重复发送（调试轮询）", "write", self.cmd_timer_start, params={
                      "data": {"type": "string", "desc": "要循环发送的数据", "required": True},
                      "interval_ms": {"type": "integer", "desc": "发送间隔毫秒", "default": 1000},
                      "encoding": {"type": "string", "desc": "hex 或 text", "enum": ["hex", "text"], "default": "hex"},
                  }, returns="{started: true, config}"))
        r(Command("timer.stop", "停止定时发送", "write", self.cmd_timer_stop, returns="{stopped: true}"))
        r(Command("query", "发送一帧并等待应答，在同一个调用内返回收到的帧。避免 send+capture 两次调用之间的竞态（应答可能比第二次调用先到）", "write",
                  self.cmd_query, params={
                      "data": {"type": "string", "desc": "要发送的数据", "required": True},
                      "encoding": {"type": "string", "desc": "hex 或 text", "enum": ["hex", "text"], "default": "hex"},
                      "timeout_ms": {"type": "integer", "desc": "等首帧的最长时间", "default": 300},
                      "idle_ms": {"type": "integer", "desc": "收到首帧后再等多久收齐剩余帧", "default": 40},
                      "response_matcher": {"type": "object",
                                           "desc": "应答过滤：hex/contains/prefix/dir/min_len/max_len/fields（可叠加）；不传则任意新帧都算应答",
                                           "default": None},
                  }, returns="{sent, frames:[...], frame_count, unmatched_frames, timeout, seq_start, seq_end, elapsed_ms}"))
        r(Command("frames.tail", "读取最近 N 帧（含时间戳、HEX、解析字段）。AI 观察数据首选这个，不要拉全量", "readonly",
                  self.cmd_frames_tail, params={
                      "n": {"type": "integer", "desc": "取最近多少帧", "default": 20},
                      "with_fields": {"type": "boolean", "desc": "是否包含脚本解析字段", "default": True},
                  }, returns="frames: [{seq, ts, dir, len, hex, fields}]"))
        r(Command("frames.capture", "阻塞抓取指定时长内收到的所有帧，可按 HEX 片段过滤。适合观察一段持续输出", "readonly",
                  self.cmd_frames_capture, params={
                      "ms": {"type": "integer", "desc": "抓取时长毫秒", "default": 1000},
                      "contains": {"type": "string", "desc": "只保留 HEX 中包含该片段的帧，如 'EF EF'", "default": ""},
                      "limit": {"type": "integer", "desc": "最多返回多少帧", "default": 50},
                      "since_seq": {"type": "integer", "desc": "从哪个序号之后开始算；传 -1 表示从当前时刻算。主动发送后想保证不漏应答，先取 last_seq 再传进来", "default": -1},
                  }, returns="frames 列表，结构同 frames.tail"))
        r(Command("framing.templates", "列出内置帧定界模板（FF8/A1/EF8/485 OTA/Modbus）及其规则参数", "readonly",
                  self.cmd_framing_templates, returns="templates: [{key, name, rule}]"))
        r(Command("framing.get", "查看当前会话的断帧模式与规则（含半包字节数）", "readonly",
                  self.cmd_framing_get, returns="{active, mode, rules, gap_ms, pending}"))
        r(Command("framing.set", "设置帧定界规则。传 template=内置模板名，或 rules=[{mode,header,length,...}] 自定义；"
                  "不传 rules 但传 gap_ms 则切回空闲断帧。对已打开的连接即时生效", "write",
                  self.cmd_framing_set, params={
                      "template": {"type": "string", "desc": "内置模板 key（见 framing.templates），可叠加多个用逗号分隔", "default": ""},
                      "rules": {"type": "array", "desc": "自定义规则数组，每项含 mode/header/length/len_offset/len_size 等", "default": []},
                      "gap_ms": {"type": "integer", "desc": "空闲断帧毫秒；给定时切回 gap 模式", "default": 0},
                  }, returns="{mode, rules, serial, net}"))
        r(Command("framing.clear", "清空帧定界规则，恢复空闲断帧", "write",
                  self.cmd_framing_clear, returns="{mode: gap, gap_ms}"))
        r(Command("framing.test", "离线测试：把一段 HEX 字节流喂给当前规则，返回切出的帧与半包诊断，不碰真实连接", "readonly",
                  self.cmd_framing_test, params={
                      "hex": {"type": "string", "desc": "待切分的 HEX 字节流，如 'FF FF FF F1 ...'", "required": True},
                      "rules": {"type": "array", "desc": "规则数组；空则用当前会话已设置的规则", "default": []},
                      "template": {"type": "string", "desc": "内置模板 key，可叠加多个用逗号分隔", "default": ""},
                  }, returns="{mode, frames:[{hex,len,rule}], pending, noise_dropped}"))
        r(Command("frames.clear", "清空接收帧缓冲", "dangerous", self.cmd_frames_clear,
                  returns="{cleared: 帧数}"))
        r(Command("frames.set_capacity", "调整接收帧缓冲上限并记住（每帧约 7 KB 内存）", "write",
                  self.cmd_frames_set_capacity, params={
                      "capacity": {"type": "integer", "desc": "帧数，100~200000", "required": True}},
                  returns="{capacity, buffered, est_mb}"))
        r(Command("frames.stats", "接收统计：总帧数、总字节、缓冲内帧数、脚本解析计数", "readonly",
                  self.cmd_frames_stats, returns="{total_frames, total_bytes, buffered}"))
        r(Command("script.list", "列出 scripts/receive 下的所有解析脚本及当前激活项", "readonly",
                  self.cmd_script_list, returns="scripts: [{name, file, mtime, active}]"))
        r(Command("script.read", "读取某个解析脚本的源码", "readonly", self.cmd_script_read,
                  params={"name": {"type": "string", "desc": "脚本名（不含 .py）", "required": True}},
                  returns="{name, code}"))
        r(Command("script.create", "新建解析脚本。不传 code 时生成带注释的模板", "write", self.cmd_script_create, params={
                      "name": {"type": "string", "desc": "脚本名（不含 .py），如 modbus_parser", "required": True},
                      "code": {"type": "string", "desc": "完整脚本源码；为空则生成模板", "default": ""},
                  }, returns="{created, path}"))
        r(Command("script.update", "覆盖写入解析脚本源码。写入前先做语法校验，语法错不会落盘", "write",
                  self.cmd_script_update, params={
                      "name": {"type": "string", "desc": "脚本名", "required": True},
                      "code": {"type": "string", "desc": "完整脚本源码", "required": True},
                  }, returns="{updated, path, bytes}"))
        r(Command("script.validate", "用缓冲里的历史帧回放某个脚本，返回每帧解析结果或异常。写脚本后必须先跑这个", "readonly",
                  self.cmd_script_validate, params={
                      "name": {"type": "string", "desc": "脚本名", "required": True},
                      "last_n": {"type": "integer", "desc": "取最近多少帧做回放", "default": 30},
                      "limit": {"type": "integer", "desc": "最多返回多少个样本", "default": 5},
                  }, returns="{ok, tested, failed, samples}"))
        r(Command("script.activate", "激活某个解析脚本（传空字符串表示停用）。激活后新收到的帧会自动解析", "write",
                  self.cmd_script_activate, params={
                      "name": {"type": "string", "desc": "脚本名；空字符串表示停用", "default": ""},
                  }, returns="{active}"))
        r(Command("script.delete", "删除解析脚本文件", "dangerous", self.cmd_script_delete, params={
                      "name": {"type": "string", "desc": "脚本名", "required": True}},
                  returns="{deleted}"))
        r(Command("script.state", "当前脚本状态：激活项、解析帧数、错误数、超时次数、隔离模式，以及 Worker 的 OS 级资源护栏（Windows Job Object）状态", "readonly",
                  self.cmd_script_state, returns="{active, errors, last_error, frames_parsed, timeouts, timeout_ms, isolation, worker{pid, broken, rebuilds, running, job}}"))
        r(Command("script.timeout", "设置单帧解析超时与自动停用阈值。防死循环脚本卡死收帧；连续超时达阈值会停用脚本", "write",
                  self.cmd_script_timeout, params={
                      "timeout_ms": {"type": "integer", "desc": "单帧超时毫秒，50~5000", "default": 500},
                      "max_timeouts": {"type": "integer", "desc": "连续多少次超时自动停用，1~20", "default": 3},
                  }, returns="{timeout_ms, max_timeouts}"))
        r(Command("macro.sets", "列出所有扩展命令集（对应界面上的命令集下拉）", "readonly",
                  self.cmd_macro_sets, returns="sets: [名称]"))
        r(Command("macro.get", "取某个命令集的全部条目", "readonly", self.cmd_macro_get,
                  params={"set": {"type": "string", "desc": "命令集名称，空则默认集", "default": ""}},
                  returns="items: [{label, data, encoding, eol, enabled}]"))
        r(Command("macro.put", "整体覆盖保存一个命令集（AI 一次写入整张扩展命令表）", "write",
                  self.cmd_macro_put, params={
                      "set": {"type": "string", "desc": "命令集名称，空则默认集", "default": ""},
                      "items": {"type": "array", "desc": "条目数组，每项 {label, data, encoding, eol, enabled}",
                                "required": True, "items": {"type": "object"}},
                  }, returns="{saved, count, path}"))
        r(Command("macro.add_item", "向命令集追加一条扩展命令", "write", self.cmd_macro_add, params={
                      "set": {"type": "string", "desc": "命令集名称，空则默认集", "default": ""},
                      "data": {"type": "string", "desc": "数据（hex 或文本）", "required": True},
                      "encoding": {"type": "string", "desc": "hex 或 text", "enum": ["hex", "text"], "default": "hex"},
                      "eol": {"type": "string", "desc": "行尾 none/cr/lf/crlf", "enum": ["none", "cr", "lf", "crlf"], "default": "none"},
                      "label": {"type": "string", "desc": "备注名", "default": ""},
                  }, returns="{index, count}"))
        r(Command("macro.remove_item", "按索引删除命令集里的一条（0 基）", "write", self.cmd_macro_remove, params={
                      "set": {"type": "string", "desc": "命令集名称", "default": ""},
                      "index": {"type": "integer", "desc": "0 基索引", "required": True},
                  }, returns="{removed, count}"))
        r(Command("macro.send_item", "发送命令集里指定的一条（0 基索引）", "write", self.cmd_macro_send_item, params={
                      "set": {"type": "string", "desc": "命令集名称", "default": ""},
                      "index": {"type": "integer", "desc": "0 基索引", "required": True},
                  }, returns="{written, hex, item}"))
        r(Command("macro.run", "按顺序发送命令集里所有 enabled 的条目，并在每条之后抓应答。用于一键轮询/回归", "write",
                  self.cmd_macro_run, params={
                      "set": {"type": "string", "desc": "命令集名称", "default": ""},
                      "interval_ms": {"type": "integer", "desc": "两条之间的间隔", "default": 120},
                      "reply_ms": {"type": "integer", "desc": "每条之后等应答的时间，0 表示不等", "default": 200},
                  }, returns="{sent, skipped, results: [{index, data, ok, frames}]}"))
        r(Command("macro.delete_set", "删除整个命令集文件", "dangerous", self.cmd_macro_delete, params={
                      "set": {"type": "string", "desc": "命令集名称", "required": True}},
                  returns="{deleted}"))
        r(Command("macro.loop_start", "循环发送：反复按顺序发送命令集里所有已启用条目，直到 macro.loop_stop。rounds>0 时跑完指定轮数自动停", "write",
                  self.cmd_macro_loop_start, params={
                      "set": {"type": "string", "desc": "命令集名称，空则默认集", "default": ""},
                      "interval_ms": {"type": "integer", "desc": "两条之间的间隔", "default": 120},
                      "reply_ms": {"type": "integer", "desc": "每条之后等应答的时间，0 表示不等", "default": 0},
                      "rounds": {"type": "integer", "desc": "跑多少轮，0 表示一直循环到手动停止", "default": 0},
                  }, returns="{started, config}"))
        r(Command("macro.loop_stop", "停止循环发送", "write", self.cmd_macro_loop_stop,
                  returns="{stopped, was}"))
        r(Command("macro.loop_status", "循环发送状态：是否在跑、第几轮、配置、最近错误", "readonly",
                  self.cmd_macro_loop_status, returns="{running, round, config, last_error}"))
        # ---- 校准分析 ----
        r(Command("calib.analyze", "分析导出的 CSV（F1 ADC + A1 温度帧），找 A1 稳定窗口并给出 8 路中位计数/电阻/校准系数 K/ppm。"
                  "对应 tools/calib_from_csv.py", "readonly", self.cmd_calib_analyze, params={
                      "path": {"type": "string", "desc": "CSV 路径（frames.export 导出的）", "required": True},
                      "ref": {"type": "number", "desc": "基准计数（对应 1000Ω），默认 4930386.347", "default": 4930386.347},
                      "band": {"type": "number", "desc": "稳定判据：A1 温度极差上限 ℃", "default": 0.1},
                      "min_frames": {"type": "integer", "desc": "稳定段最少帧数", "default": 5},
                      "nomin": {"type": "boolean", "desc": "True=不反序(A1 a..h→dout1..8)，默认反序", "default": False},
                  }, returns="{channels:[{dout,a1,stable:{counts,ohm,k,ppm,...}}], frames_adc, frames_temp}"))
        r(Command("calib.export", "把校准分析出的稳定段数据行导出为 TXT（每行 8 路计数，制表符分隔，可直接粘进 Excel）", "write",
                  self.cmd_calib_export, params={
                      "path": {"type": "string", "desc": "源 CSV 路径", "required": True},
                      "out": {"type": "string", "desc": "输出 TXT 路径，空则自动放 exports/", "default": ""},
                      "band": {"type": "number", "desc": "稳定判据 ℃", "default": 0.1},
                      "min_frames": {"type": "integer", "desc": "稳定段最少帧数", "default": 5},
                  }, returns="{path, rows}"))
        # ---- 协议分析 ----
        r(Command("checksum.infer", "反推校验算法：给定一帧数据，尝试所有算法看哪个校验字段吻合。用于接陌生设备时判断校验类型", "readonly",
                  self.cmd_checksum_infer, params={
                      "data": {"type": "string", "desc": "整帧 HEX（含校验字段）", "required": True},
                      "at": {"type": "string", "desc": "校验字段位置：last(末尾1字节) / last2(末尾2字节小端) / auto(全部尝试)", "default": "auto"},
                  }, returns="{matches:[{algo,field,ok}], best}"))
        r(Command("protocol.analyze", "分析最近捕获帧：公共帧头/帧尾、字节分布、长度字段、校验候选与协议特征；只读启发式分析", "readonly",
                  self.cmd_protocol_analyze, params={
                      "last_n": {"type": "integer", "desc": "分析最近多少帧（2~200）", "default": 100, "min": 2, "max": 200},
                  }, returns="{count, format, signatures, length_fields, checksum_candidates, byte_positions, examples}"))
        r(Command("frames.inspect", "帧结构探测：对缓冲区最近帧找公共帧头、长度字段偏移/字节序、固定尾，给出可用于 framing.set 的规则建议", "readonly",
                  self.cmd_frames_inspect, params={
                      "last_n": {"type": "integer", "desc": "分析最近多少帧", "default": 50},
                  }, returns="{count, header, tail, len_offset, len_size, len_endian, rule, confidence}"))
        # ---- 485 OTA 帧工具（通用，配合 send/query 手动跑升级协议）----
        r(Command("ota.build", "构造 485 OTA 帧 FE FE len addr cmd payload sum（sum8 校验）。"
                  "cmd: 0x11 BEGIN / 0x12 DATA / 0x13 END / 0x01 PING / 0x05 进升级", "write",
                  self.cmd_ota_build, params={
                      "addr": {"type": "integer", "desc": "设备地址，广播用 255", "default": 255},
                      "cmd": {"type": "integer", "desc": "命令字", "required": True},
                      "payload": {"type": "string", "desc": "载荷 HEX，可空", "default": ""},
                  }, returns="{hex, len, sum}"))
        r(Command("ota.parse", "解析 HEX 流里的所有 485 OTA 应答帧，返回 cmd/status/payload 与校验结果", "readonly",
                  self.cmd_ota_parse, params={
                      "hex": {"type": "string", "desc": "原始 HEX 字节流", "required": True},
                  }, returns="{frames:[{cmd,status,payload,checksum_ok}], count}"))
        r(Command("ota.packets", "把固件 bin 切成 OTA DATA 包序列（偏移4B+序号2B+数据+CRC16），输出每包的 ota.build 用 HEX", "readonly",
                  self.cmd_ota_packets, params={
                      "path": {"type": "string", "desc": "固件 bin 路径", "required": True},
                      "block": {"type": "integer", "desc": "每包数据字节数，默认 240", "default": 240},
                      "cmd": {"type": "integer", "desc": "DATA 命令字，默认 0x12", "default": 18},
                  }, returns="{total, blocks:[{seq,offset,hex,len}]}"))
        # ---- 配置分享 ----
        r(Command("profile.export", "把当前配置（连接参数/编码/断帧规则/激活脚本及源码）打包导出成单个 JSON 文件，便于分享或备份", "write",
                  self.cmd_profile_export, params={
                      "name": {"type": "string", "desc": "配置名", "default": ""},
                      "path": {"type": "string", "desc": "输出 JSON 路径，空则自动放 exports/", "default": ""},
                  }, returns="{path, bytes, profile}"))
        r(Command("profile.import", "从导出的 JSON 导入配置：安装脚本源码并注册配置（不自动连接，需 profile.apply）", "write",
                  self.cmd_profile_import, params={
                      "path": {"type": "string", "desc": "JSON 文件路径", "required": True},
                      "name": {"type": "string", "desc": "导入后配置名，空则用文件内的", "default": ""},
                  }, returns="{name, script_installed, profile}"))
        r(Command("app.status", "汇总状态：串口、TCP/UDP、缓冲、脚本、定时发送、运行时长", "readonly",
                  self.cmd_app_status, returns="综合状态字典"))
        r(Command("session.list", "列出所有会话及各自连接状态、脚本、帧数（可同时开多路）", "readonly",
                  self.cmd_session_list, returns="sessions: [{name, open, kind, codec, script, frames}]"))
        r(Command("session.create", "新建会话，用来并行开另一路连接", "write", self.cmd_session_create,
                  params={"name": {"type": "string", "desc": "会话名", "required": True}},
                  returns="{created}"))
        r(Command("session.use", "切换当前会话；之后的 port.open / send / query 都作用在它上面", "write",
                  self.cmd_session_use, params={"name": {"type": "string", "desc": "会话名", "required": True}},
                  returns="{active}"))
        r(Command("session.close", "关闭会话连接；delete=true 时释放脚本进程并删除会话（可同名重建）",
                  "dangerous", self.cmd_session_close,
                  params={"name": {"type": "string", "desc": "会话名，空则当前会话", "default": ""},
                          "delete": {"type": "bool", "desc": "是否删除会话并释放其脚本 Worker（默认只断连接）",
                                     "default": False}},
                  returns="{closed, deleted, actions, active?}"))
        r(Command("codec.list", "可用的字符编码", "readonly", self.cmd_codec_list, returns="codecs: [名称]"))
        r(Command("codec.set", "设置当前会话的收发编码（GBK 中文乱码时改它）", "write",
                  self.cmd_codec_set, params={
                      "codec": {"type": "string", "desc": "编码名", "enum": CODECS, "required": True}},
                  returns="{codec}"))
        r(Command("send.history", "最近发过的数据（最多 50 条，新的在前）", "readonly", self.cmd_send_history,
                  params={"n": {"type": "integer", "desc": "取多少条", "default": 20}},
                  returns="history: [数据字符串]"))
        r(Command("checksum.calc", "计算校验值：crc16_modbus / crc16_ccitt / crc8 / lrc / sum8 / sum16 / xor8", "readonly",
                  self.cmd_checksum_calc, params={
                      "algo": {"type": "string", "desc": "算法", "enum": CHECKSUM_ALGOS, "required": True},
                      "data": {"type": "string", "desc": "数据（HEX 或文本）", "required": True},
                      "encoding": {"type": "string", "desc": "hex 或 text", "enum": ["hex", "text"], "default": "hex"},
                  }, returns="{algo, value, hex, bytes_be, bytes_le}"))
        r(Command("frames.export", "把缓冲里的帧导出成 CSV 或 TXT（CSV 含时间/来源/HEX/解析字段）", "write",
                  self.cmd_frames_export, params={
                      "path": {"type": "string", "desc": "输出路径，空则自动放到 exports/", "default": ""},
                      "fmt": {"type": "string", "desc": "csv 或 txt", "enum": ["csv", "txt"], "default": "csv"},
                      "last_n": {"type": "integer", "desc": "导出最近多少帧，0 表示全部缓冲", "default": 0},
                  }, returns="{path, count, bytes}"))
        r(Command("frames.replay", "离线回放：从导出的 CSV/TXT 里读帧，重新过一遍当前脚本，不用连设备", "write",
                  self.cmd_frames_replay, params={
                      "path": {"type": "string", "desc": "CSV/TXT 文件路径", "required": True},
                      "limit": {"type": "integer", "desc": "最多回放多少帧", "default": 200},
                      "into_buffer": {"type": "boolean", "desc": "是否写入缓冲（界面会显示出来）", "default": True},
                  }, returns="{replayed, parsed, failed, samples}"))
        r(Command("modbus.map.get", "查看 Modbus 寄存器映射表（从站→地址→名称）", "readonly",
                  self.cmd_modbus_get, params={
                      "slave": {"type": "integer", "desc": "从站地址，0 表示全部", "default": 0}},
                  returns="映射表"))
        r(Command("modbus.map.put", "写入 Modbus 寄存器映射表；应答帧会自动附上寄存器名", "write",
                  self.cmd_modbus_put, params={
                      "slave": {"type": "integer", "desc": "从站地址", "required": True},
                      "registers": {"type": "object", "desc": "{起始地址: {name, unit, scale}} 或 {地址: 名称}",
                                    "required": True},
                  }, returns="{slave, count}"))
        r(Command("profile.list", "列出一键切换用的会话配置", "readonly", self.cmd_profile_list,
                  returns="profiles: [{name, kind, target, script, macro_set}]"))
        r(Command("profile.save", "保存当前连接参数+脚本+命令集+编码成一条配置", "write",
                  self.cmd_profile_save, params={
                      "name": {"type": "string", "desc": "配置名", "required": True}},
                  returns="{saved, profile}"))
        r(Command("profile.apply", "套用配置：自动按配置连接、激活脚本、载入命令集、设置编码", "write",
                  self.cmd_profile_apply, params={
                      "name": {"type": "string", "desc": "配置名", "required": True}},
                  returns="{applied, profile}"))
        r(Command("profile.delete", "删除一条配置", "dangerous", self.cmd_profile_delete,
                  params={"name": {"type": "string", "desc": "配置名", "required": True}},
                  returns="{deleted}"))
        r(Command("scenario.list", "列出已保存的自动化测试场景", "readonly", self.cmd_scenario_list, returns="scenarios: [{name, steps}]"))
        r(Command("scenario.get", "读取一个自动化测试场景", "readonly", self.cmd_scenario_get, params={
                      "name": {"type": "string", "required": True}}, returns="场景定义"))
        r(Command("scenario.save", "校验并保存场景定义（JSON 步骤，不执行任意代码）", "write", self.cmd_scenario_save, params={
                      "scenario": {"type": "object", "required": True}}, returns="{saved, steps, path}"))
        r(Command("scenario.validate", "执行前静态预检场景（命令存在/参数 schema/能力/结构上限），不执行不落盘", "readonly", self.cmd_scenario_validate, params={
                      "scenario": {"type": "object", "required": True}}, returns="{ok, errors, warnings, stats}"))
        r(Command("scenario.run", "执行可能向真实设备发送数据的自动化场景；必须显式授权，失败即停止", "dangerous", self.cmd_scenario_run, params={
                      "name": {"type": "string", "required": True},
                      "timeout_ms": {"type": "integer", "default": 600000, "min": 1, "max": 600000}}, returns="{ok, completed, results}"))
        r(Command("scenario.stop", "请求停止当前场景（在步骤边界或 delay 中生效）", "write", self.cmd_scenario_stop, returns="{stop_requested, running}"))
        r(Command("scenario.status", "查看 Scenario Runner 执行状态", "readonly", self.cmd_scenario_status, returns="{running, stop_requested}"))
        r(Command("scenario.delete", "删除已保存场景", "dangerous", self.cmd_scenario_delete, params={
                      "name": {"type": "string", "required": True}}, returns="{deleted}"))
        r(Command("app.audit", "最近的命令审计日志，含调用来源（gui/ai/mcp）", "readonly", self.cmd_audit,
                  params={"limit": {"type": "integer", "desc": "条数", "default": 20}},
                  returns="audit: [{ts, source, name, args, ok}]"))

    # ---------- 端口 ----------
    def cmd_port_list(self) -> list[dict]:
        return SerialManager.list_ports()

    def cmd_port_open(self, port: str, baud: int = 115200, bytesize: int = 8, parity: str = "N",
                      stopbits: float = 1, flow: str = "none", gap_ms: int = 15) -> dict:
        if self.net.is_open:
            raise RuntimeError("TCP/UDP 连接还开着，请先 link.disconnect")
        return self.serial.open(port, baud, bytesize, parity, stopbits, flow, gap_ms)

    def cmd_port_close(self) -> dict:
        self.cmd_timer_stop()
        self.cmd_macro_loop_stop()
        return self.serial.close()

    def cmd_port_status(self) -> dict:
        return self.serial.status()

    # ---------- TCP / UDP ----------
    def cmd_link_connect(self, kind: str, remote_ip: str = "", remote_port: int = 0,
                         local_ip: str = "", local_port: int = 0, gap_ms: int = 30) -> dict:
        if self.serial.is_open:
            raise RuntimeError("串口还开着，请先 port.close")
        result = self.net.open(kind, remote_ip, remote_port, local_ip, local_port, gap_ms)
        if remote_ip:
            self._remember_host(remote_ip)
        return result

    def cmd_link_disconnect(self) -> dict:
        self.cmd_timer_stop()
        self.cmd_macro_loop_stop()
        return self.net.close()

    def cmd_link_status(self) -> dict:
        return self.net.status()

    def cmd_net_hosts(self) -> dict:
        local = local_ipv4_addresses()
        recent = self._recent_hosts()
        suggestions: list[dict] = []
        seen: set[str] = set()
        for ip in local:
            suggestions.append({"ip": ip, "desc": "本机回环" if ip.startswith("127.") else "本机网卡"})
            seen.add(ip)
        for ip in recent:
            if ip not in seen:
                suggestions.append({"ip": ip, "desc": "最近使用"})
                seen.add(ip)
        return {"local": local, "recent": recent, "suggestions": suggestions}

    def _recent_hosts(self) -> list[str]:
        try:
            payload = json.loads(HOSTS_FILE.read_text(encoding="utf-8"))
            return [str(x) for x in payload.get("recent", [])][:12]
        except (OSError, json.JSONDecodeError, AttributeError):
            return []

    def _remember_host(self, ip: str) -> None:
        ip = (ip or "").strip()
        if not ip:
            return
        recent = [x for x in self._recent_hosts() if x != ip]
        recent.insert(0, ip)
        try:
            HOSTS_FILE.parent.mkdir(parents=True, exist_ok=True)
            HOSTS_FILE.write_text(json.dumps({"recent": recent[:12]}, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        except OSError:
            pass

    # ---------- 收发 ----------
    def cmd_send(self, data: str, encoding: str = "hex", eol: str = "none",
                 target: str = "") -> dict:
        payload = self._encode(data, encoding, eol)
        link = self._require_link()
        result = link.write(payload, target or None) if isinstance(link, NetManager) else link.write(payload)
        self._remember_send(data)
        self._remember_outgoing(payload)
        return result

    def cmd_timer_start(self, data: str, interval_ms: int = 1000, encoding: str = "hex") -> dict:
        self.cmd_timer_stop()
        payload = self._encode(data, encoding, "none")
        interval = max(10, int(interval_ms)) / 1000.0
        self._timer_stop.clear()
        # 捕获启动瞬间的连接对象：会话切换后 self.active 会指向新会话，
        # 但本定时器必须继续写它启动时绑定的那条连接，否则数据发到错误设备。
        link = self._require_link()

        def loop() -> None:
            while not self._timer_stop.wait(interval):
                try:
                    link.write(payload)
                except Exception as exc:  # noqa: BLE001
                    self.events.publish({"type": "error", "message": f"定时发送失败: {exc}"})
                    break

        self._timer_cfg = {"data": data, "interval_ms": interval_ms, "encoding": encoding}
        self._timer_thread = threading.Thread(target=loop, name="tx-timer", daemon=True)
        self._timer_thread.start()
        return {"started": True, "config": self._timer_cfg}

    def cmd_timer_stop(self) -> dict:
        self._timer_stop.set()
        thread, self._timer_thread = self._timer_thread, None
        if thread is not None:
            thread.join(timeout=0.5)
        cfg, self._timer_cfg = self._timer_cfg, None
        return {"stopped": True, "was": cfg}

    def cmd_frames_tail(self, n: int = 20, with_fields: bool = True) -> list[dict]:
        return self.buffer.tail(n, with_fields)

    @staticmethod
    def _frame_matches(frame: dict, matcher: dict) -> bool:
        """判断一帧是否符合 query 的应答匹配条件。

        支持（可叠加，全部满足才算匹配）：
          hex/contains —— HEX 子串（忽略空格大小写，兼容 0x 前缀）
          prefix       —— HEX 前缀
          dir          —— "rx"/"tx"
          min_len/max_len —— 帧长范围（含端点）
          fields       —— 解析字段子集，按键精确相等
        不传条件时不匹配任何帧，避免误用 matcher={} 把主动上报当应答。
        """
        if not isinstance(matcher, dict) or not matcher:
            return False
        hx = str(frame.get("hex", "")).replace(" ", "").upper()
        for key in ("hex", "contains", "prefix"):
            raw = matcher.get(key)
            if raw is None:
                continue
            needle = str(raw).replace(" ", "").replace("0X", "").replace("0x", "").upper()
            if not needle:
                continue
            if key == "prefix":
                if not hx.startswith(needle):
                    return False
            elif needle not in hx:
                return False
        want_dir = matcher.get("dir")
        if want_dir and frame.get("dir") != want_dir:
            return False
        length = int(frame.get("len", 0) or 0)
        min_len = matcher.get("min_len")
        max_len = matcher.get("max_len")
        if min_len is not None and length < int(min_len):
            return False
        if max_len is not None and length > int(max_len):
            return False
        want_fields = matcher.get("fields")
        if want_fields:
            got_fields = frame.get("fields") or {}
            for key, value in want_fields.items():
                if got_fields.get(key) != value:
                    return False
        return True

    def cmd_query(self, data: str, encoding: str = "hex", timeout_ms: int = 300,
                  idle_ms: int = 40, response_matcher: dict | None = None) -> dict:
        """发送并等待应答（单设备事务，并发安全）。

        三个契约：
        1. 发送和等待在同一调用里完成——拆成 send + capture 两次，快设备的应答
           可能在第二次调用开始前就到了，被当成历史帧漏掉。
        2. 整个"记录起点→发送→等待→读取"是临界区——多个 AI/外部调用者并发 query
           时，若各自取同一个 last_seq() 再 frames_since()，应答会互相串走。
           _query_lock 保证同时只有一个事务在跑，每个事务的起点唯一。
        3. 可选 response_matcher：设备在请求间隙主动上报数据时，只有符合 matcher
           的帧才算应答；不匹配的上报帧仍留在缓冲里供 frames.tail/capture 观察。
           matcher 为空字典视为无效条件（ValueError），避免误把上报帧当应答。
        """
        if response_matcher is not None and not response_matcher:
            raise ValueError("response_matcher 不能为空，请至少给一个匹配条件")
        with self._query_lock:
            start = self.buffer.last_seq()
            payload = self._encode(data, encoding, "none")
            t0 = time.time()
            self._require_link().write(payload)
            self._remember_send(data)
            self._remember_outgoing(payload)

            def matched() -> list[dict]:
                if not response_matcher:
                    return self.buffer.frames_since(start)
                return [f for f in self.buffer.frames_since(start)
                        if self._frame_matches(f, response_matcher)]

            deadline = t0 + max(1, timeout_ms) / 1000.0
            hits: list[dict] = []
            while time.time() < deadline:
                hits = matched()
                if hits:
                    break
                time.sleep(0.003)

            got = bool(hits) if response_matcher else self.buffer.last_seq() > start
            if got and idle_ms > 0:
                time.sleep(min(idle_ms, 500) / 1000.0)

            all_frames = self.buffer.frames_since(start)
            frames = ([f for f in all_frames if self._frame_matches(f, response_matcher)]
                      if response_matcher else all_frames)
            return {
                "sent": " ".join(f"{b:02X}" for b in payload),
                "frames": frames,
                "frame_count": len(frames),
                "unmatched_frames": len(all_frames) - len(frames) if response_matcher else 0,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "timeout": not got,
                "seq_start": start,
                "seq_end": self.buffer.last_seq(),
            }

    def cmd_frames_capture(self, ms: int = 1000, contains: str = "", limit: int = 50,
                           since_seq: int = -1) -> list[dict]:
        start_seq = self.buffer.last_seq() if since_seq < 0 else since_seq
        time.sleep(max(0, ms) / 1000.0)
        frames = self.buffer.frames_since(start_seq)
        if contains:
            needle = contains.replace(" ", "").upper()
            frames = [f for f in frames if needle in f["hex"].replace(" ", "")]
        return frames[:max(1, limit)]

    # ---------- 帧定界 ----------
    def _rules_from_args(self, template: str = "", rules: list | None = None) -> list:
        """template 与 rules 可叠加；template 用逗号分隔多个 key。"""
        out: list = []
        for key in [k.strip() for k in (template or "").split(",") if k.strip()]:
            spec = FRAMING_TEMPLATES.get(key)
            if spec is None:
                raise KeyError(f"没有内置模板 {key!r}，可选 {list(FRAMING_TEMPLATES)}")
            out.append(make_rule(spec))
        for r in (rules or []):
            out.append(make_rule(r))
        return out

    def cmd_framing_templates(self) -> dict:
        return {"templates": [{"key": k, "name": v["name"], "rule": v}
                              for k, v in FRAMING_TEMPLATES.items()]}

    def cmd_framing_get(self) -> dict:
        return self.session.framing_status()

    def cmd_framing_set(self, template: str = "", rules: list | None = None,
                        gap_ms: int = 0) -> dict:
        parsed = self._rules_from_args(template, rules)
        g = int(gap_ms) if gap_ms else None
        result = self.session.set_framing(parsed, g)
        mode = "rules" if parsed else "gap"
        self.events.publish({"type": "framing", "mode": mode, "rules": len(parsed)})
        return {"mode": mode, "rules": [r.to_dict() for r in parsed],
                "gap_ms": g, **result}

    def cmd_framing_clear(self) -> dict:
        self.session.set_framing([], None)
        status = self.session.framing_status()
        self.events.publish({"type": "framing", "mode": "gap", "rules": 0})
        return {"mode": status["mode"], "gap_ms": status["gap_ms"]}

    def cmd_framing_test(self, hex: str, rules: list | None = None, template: str = "") -> dict:
        parsed = self._rules_from_args(template, rules)
        if not parsed:
            parsed = list(getattr(self.session.serial, "_framing_rules", []) or []) or \
                     list(getattr(self.session.net, "_framing_rules", []) or [])
        cleaned = hex.replace(",", " ").replace("0x", " ").replace("0X", " ")
        try:
            stream = bytes(int(t, 16) for t in cleaned.split())
        except ValueError as exc:
            raise ValueError(f"HEX 格式错误: {exc}") from exc
        if not stream:
            raise ValueError("HEX 字节流为空")
        drops: list[dict] = []
        policy = FramingPolicy(rules=parsed,
                               on_drop=lambda reason, n: drops.append({"reason": reason, "bytes": n}))
        noise_before = len(stream)
        policy.feed(stream)
        out = []
        while policy.ready():
            raw = policy.pop()
            matched = next((r.name for r in parsed if r.matches(raw)), "")
            out.append({"hex": " ".join(f"{b:02X}" for b in raw), "len": len(raw),
                        "rule": matched})
        consumed = sum(f["len"] for f in out)
        return {"mode": "rules" if parsed else "gap", "frames": out,
                "pending": policy.pending(),
                "noise_dropped": max(0, noise_before - consumed - policy.pending()),
                "stream_bytes": len(stream), "frame_count": len(out),
                "health": policy.stats(), "drop_events": drops}

    def cmd_frames_clear(self) -> dict:
        return {"cleared": self.buffer.clear()}

    def cmd_frames_set_capacity(self, capacity: int) -> dict:
        n = max(100, min(200000, int(capacity)))
        self.buffer.resize(n)
        self.buffer_capacity = n
        self.settings["buffer_capacity"] = n
        try:
            self._save_json(SETTINGS_FILE, self.settings)
        except OSError:
            pass
        return {"capacity": n, "buffered": len(self.buffer),
                "est_mb": round(n * FRAME_KB / 1024, 1)}

    def cmd_frames_stats(self) -> dict:
        link = self.active
        return {
            "total_frames": self.buffer.total_frames,
            "total_bytes": self.buffer.total_bytes,
            "buffered": len(self.buffer),
            "rx_bytes": link.rx_bytes,
            "tx_bytes": link.tx_bytes,
        }

    # ---------- 脚本 ----------
    def cmd_script_list(self) -> list[dict]:
        return self.scripts.list()

    def cmd_script_read(self, name: str) -> dict:
        return {"name": name, "code": self.scripts.read(name)}

    def cmd_script_create(self, name: str, code: str = "") -> dict:
        result = self.scripts.create(name, code or None)
        result["warnings"] = check_loop_risk(code or self.scripts.read(name))
        return result

    def cmd_script_update(self, name: str, code: str) -> dict:
        result = self.scripts.update(name, code)
        result["warnings"] = check_loop_risk(code)
        return result

    def cmd_script_validate(self, name: str, last_n: int = 30, limit: int = 5) -> dict:
        frames = [f.raw for f in self.buffer.raw_frames(last_n)]
        if not frames:
            return {"ok": False, "error": "缓冲区还没有帧，先收数据再验证脚本"}
        return self.scripts.validate(name, frames, limit)

    def cmd_script_activate(self, name: str = "") -> dict:
        result = self.scripts.activate(name or None)
        self.events.publish({"type": "script", **result})
        return result

    def cmd_script_delete(self, name: str) -> dict:
        return self.scripts.delete(name)

    def cmd_script_state(self) -> dict:
        return self.scripts.status()

    def cmd_script_timeout(self, timeout_ms: int = 500, max_timeouts: int = 3) -> dict:
        t = max(50, min(5000, int(timeout_ms)))
        m = max(1, min(20, int(max_timeouts)))
        return self.scripts.configure_timeout(t, m)

    # ---------- 扩展命令 ----------
    def _set_name(self, name: str) -> str:
        return (name or "").strip() or DEFAULT_SET

    def cmd_macro_sets(self) -> list[str]:
        return self.macros.sets()

    def cmd_macro_get(self, set: str = "") -> list[dict]:
        return [item.to_dict() for item in self.macros.load(self._set_name(set))]

    def cmd_macro_put(self, set: str = "", items: list | None = None) -> dict:
        if items is None:
            raise ValueError("缺少 items 数组")
        parsed = [MacroItem.from_dict(x if isinstance(x, dict) else {"data": str(x)}) for x in items]
        return self.macros.save(self._set_name(set), parsed)

    def cmd_macro_add(self, set: str = "", data: str = "", encoding: str = "hex",
                      eol: str = "none", label: str = "") -> dict:
        item = MacroItem(data=data, label=label, encoding=encoding, eol=eol, enabled=True)
        return self.macros.add(self._set_name(set), item)

    def cmd_macro_remove(self, set: str = "", index: int = 0) -> dict:
        return self.macros.remove(self._set_name(set), index)

    def _macro_item(self, set: str, index: int) -> MacroItem:
        items = self.macros.load(self._set_name(set))
        if index < 0 or index >= len(items):
            raise IndexError(f"索引越界：0..{len(items) - 1}")
        return items[index]

    def cmd_macro_send_item(self, set: str = "", index: int = 0) -> dict:
        item = self._macro_item(set, index)
        payload = self._encode(item.data, item.encoding, item.eol)
        link = self._require_link()
        result = link.write(payload) if not isinstance(link, NetManager) else link.write(payload)
        return {"written": result.get("written"), "hex": result.get("hex", ""),
                "item": item.to_dict(), "index": index}

    def _throttle_info(self, interval_ms: int) -> dict:
        """循环/批量发送节流提示：真实串口间隔过小时告警（不强制拦）。"""
        gap = max(0, int(interval_ms))
        warning = ""
        if gap and gap < 20 and self.session.kind == "serial":
            port = str(self.session.serial.params.get("port", ""))
            if "://" not in port:  # loop:// 虚拟口不告警
                warning = (f"发送间隔 {gap}ms 偏小，真实串口/从机可能被压垮；"
                           "建议 ≥20ms（虚拟口不受影响）")
        return {"effective_interval_ms": gap, "warning": warning}

    def cmd_macro_run(self, set: str = "", interval_ms: int = 120,
                      reply_ms: int = 200) -> dict:
        throttle = self._throttle_info(interval_ms)
        interval_ms = throttle["effective_interval_ms"]
        name = self._set_name(set)
        items = self.macros.load(name)
        if not items:
            raise ValueError(f"命令集 {name} 是空的")
        link = self._require_link()
        results: list[dict] = []
        sent = skipped = 0
        for index, item in enumerate(items):
            if not item.enabled:
                skipped += 1
                continue
            start = self.buffer.last_seq()
            try:
                payload = self._encode(item.data, item.encoding, item.eol)
                link.write(payload)
                sent += 1
                if reply_ms > 0:
                    deadline = time.time() + reply_ms / 1000.0
                    while self.buffer.last_seq() == start and time.time() < deadline:
                        time.sleep(0.003)
                    time.sleep(min(reply_ms, 500) / 2000.0)
                frames = self.buffer.frames_since(start)
                results.append({"index": index, "label": item.label, "data": item.data,
                                "ok": True, "frames": frames})
            except Exception as exc:  # noqa: BLE001 - 单条失败不中断整批
                results.append({"index": index, "label": item.label, "data": item.data,
                                "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            if interval_ms > 0 and index < len(items) - 1:
                time.sleep(interval_ms / 1000.0)
        return {"set": name, "sent": sent, "skipped": skipped,
                "total": len(items), "results": results, "warning": throttle["warning"]}

    def cmd_macro_delete(self, set: str = "") -> dict:
        return self.macros.delete_set(self._set_name(set))

    def cmd_macro_loop_start(self, set: str = "", interval_ms: int = 120,
                             reply_ms: int = 0, rounds: int = 0) -> dict:
        throttle = self._throttle_info(interval_ms)
        interval_ms = throttle["effective_interval_ms"]
        name = self._set_name(set)
        items = [item for item in self.macros.load(name) if item.enabled]
        if not items:
            raise ValueError(f"命令集 {name} 里没有已启用的条目")
        # 捕获启动瞬间的连接与缓冲对象：会话切换后 self.active/self.buffer
        # 会指向新会话，宏循环必须继续绑定启动时的会话。
        link = self._require_link()
        buffer = self.buffer

        self.cmd_macro_loop_stop()
        self._loop_stop.clear()
        self._loop_round = 0
        self._loop_last_error = None
        self._loop_cfg = {
            "set": name, "count": len(items), "interval_ms": interval_ms,
            "reply_ms": reply_ms, "rounds": rounds,
        }
        gap = max(0, int(interval_ms)) / 1000.0
        wait_reply = max(0, int(reply_ms)) / 1000.0
        max_rounds = max(0, int(rounds))

        def worker() -> None:
            round_no = 0
            while not self._loop_stop.is_set():
                round_no += 1
                self._loop_round = round_no
                for index, item in enumerate(items):
                    if self._loop_stop.is_set():
                        break
                    start = buffer.last_seq()
                    try:
                        payload = self._encode(item.data, item.encoding, item.eol)
                        link.write(payload)
                    except Exception as exc:  # noqa: BLE001 - 断链/格式错都停止循环
                        self._loop_last_error = f"{type(exc).__name__}: {exc}"
                        self.events.publish({"type": "macro_loop", "state": "error",
                                             "round": round_no, "index": index,
                                             "error": self._loop_last_error})
                        self._loop_stop.set()
                        break
                    if wait_reply > 0:
                        deadline = time.time() + wait_reply
                        while (buffer.last_seq() == start and time.time() < deadline
                               and not self._loop_stop.is_set()):
                            time.sleep(0.003)
                    # 用 wait 而不是 sleep，保证停止指令能立刻生效
                    if gap > 0 and self._loop_stop.wait(gap):
                        break
                if self._loop_stop.is_set():
                    break
                self.events.publish({"type": "macro_loop", "state": "round",
                                     "round": round_no, "total": max_rounds or None})
                if max_rounds and round_no >= max_rounds:
                    break
            self.events.publish({"type": "macro_loop", "state": "stopped",
                                 "round": round_no, "error": self._loop_last_error})

        self._loop_thread = threading.Thread(target=worker, name="macro-loop", daemon=True)
        self._loop_thread.start()
        return {"started": True, "config": dict(self._loop_cfg), "warning": throttle["warning"]}

    def cmd_macro_loop_stop(self) -> dict:
        self._loop_stop.set()
        thread, self._loop_thread = self._loop_thread, None
        if thread is not None:
            thread.join(timeout=1.0)
        cfg, self._loop_cfg = self._loop_cfg, None
        return {"stopped": True, "was": cfg, "round": self._loop_round}

    def cmd_macro_loop_status(self) -> dict:
        thread = self._loop_thread
        return {
            "running": bool(thread is not None and thread.is_alive() and not self._loop_stop.is_set()),
            "round": self._loop_round,
            "config": self._loop_cfg,
            "last_error": self._loop_last_error,
        }

    # ---------- 会话 / 编码 ----------
    def cmd_session_list(self) -> list[dict]:
        return [self.sessions[n].status() for n in self.sessions]

    def cmd_session_create(self, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("会话名不能为空")
        if name in self.sessions:
            raise ValueError(f"会话已存在: {name}")
        if len(self.sessions) >= MAX_SESSIONS:
            raise ValueError(f"会话数已达上限 {MAX_SESSIONS}，先关闭不再用的会话")
        self.sessions[name] = self._new_session(name)
        return {"created": name, "sessions": list(self.sessions)}

    def cmd_session_use(self, name: str) -> dict:
        if name not in self.sessions:
            raise KeyError(f"没有会话 {name}，现有 {list(self.sessions)}")
        self._active_session = name
        self.events.publish({"type": "session", "active": name})
        return {"active": name}

    def cmd_session_close(self, name: str = "", delete: bool = False) -> dict:
        """关闭会话连接；delete=True 时额外释放脚本 Worker 并移除会话。

        默认 delete=False 保持原有语义（只断连接、保留会话），GUI 刷新列表
        不会因此丢配置。需要真正回收资源/重建同名会话时用 delete=True。
        """
        target = name or self._active_session
        if target not in self.sessions:
            raise KeyError(f"没有会话 {target}")
        sess = self.sessions[target]
        actions = sess.close()
        result: dict = {"closed": target, "deleted": False, "actions": actions}
        if delete:
            # 停掉本会话的脚本进程，释放 Job 句柄，避免 create/close 循环泄漏。
            sess.scripts.close()
            del self.sessions[target]
            result["deleted"] = True
            # 关闭的是当前会话 → 切到 default 或剩余第一个；全删光则重建 default。
            if self._active_session == target:
                if self.sessions:
                    self._active_session = ("default" if "default" in self.sessions
                                            else next(iter(self.sessions)))
                else:
                    self._active_session = "default"
                    self.sessions["default"] = self._new_session("default")
                self.events.publish({"type": "session", "active": self._active_session})
            result["active"] = self._active_session
        return result

    def cmd_codec_list(self) -> list[str]:
        return CODECS

    def cmd_codec_set(self, codec: str) -> dict:
        if codec not in CODECS:
            raise ValueError(f"不支持的编码 {codec}，可选 {CODECS}")
        self.session.codec = codec
        return {"codec": codec, "session": self.session.name}

    def cmd_send_history(self, n: int = 20) -> list[str]:
        return list(self.send_history)[:max(1, n)]

    def _remember_send(self, data: str) -> None:
        if not data:
            return
        if self.send_history and self.send_history[0] == data:
            return
        self.send_history.appendleft(data)
        try:
            self._save_json(HISTORY_FILE, list(self.send_history))
        except OSError:
            pass

    # ---------- 校验 ----------
    def cmd_checksum_calc(self, algo: str, data: str, encoding: str = "hex") -> dict:
        payload = self._encode(data, encoding, "none")
        value = _checksum(algo, payload)
        wide = 2 if algo in ("crc16_modbus", "crc16_ccitt", "sum16") else 1
        return {
            "algo": algo, "value": value, "hex": f"{value:0{wide * 2}X}",
            "bytes_be": " ".join(f"{b:02X}" for b in value.to_bytes(wide, "big")),
            "bytes_le": " ".join(f"{b:02X}" for b in value.to_bytes(wide, "little")),
            "input_hex": " ".join(f"{b:02X}" for b in payload), "length": len(payload),
        }

    # ---------- 校准分析 ----------
    @staticmethod
    def _calib_mod() -> object:
        """延迟导入校准分析模块（tools/ 不在默认 sys.path）。"""
        import importlib.util
        tool = ROOT / "tools" / "calib_from_csv.py"
        spec = importlib.util.spec_from_file_location("_calib_tool", tool)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载 {tool}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def cmd_calib_analyze(self, path: str, ref: float = 4930386.347, band: float = 0.1,
                          min_frames: int = 5, nomin: bool = False) -> dict:
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(str(target))
        import sys as _sys
        if str(ROOT / "tools") not in _sys.path:
            _sys.path.insert(0, str(ROOT / "tools"))
        mod = self._calib_mod()
        data = mod.analyse(target, ref, band, max(1, int(min_frames)), not bool(nomin))
        channels = []
        for c in data["channels"]:
            channels.append({"dout": c["dout"], "a1": c["a1"], "valid": c["valid"], "stable": c["stable"]})
        return {"file": data["file"], "time_from": data["time_from"], "time_to": data["time_to"],
                "frames_adc": data["frames_adc"], "frames_temp": data["frames_temp"],
                "ref": data["ref"], "band": data["band"], "channels": channels}

    def cmd_calib_export(self, path: str, out: str = "", band: float = 0.1,
                         min_frames: int = 5) -> dict:
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(str(target))
        import sys as _sys
        if str(ROOT / "tools") not in _sys.path:
            _sys.path.insert(0, str(ROOT / "tools"))
        mod = self._calib_mod()
        data = mod.analyse(target, 4930386.347, band, max(1, int(min_frames)), True)
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        dest = Path(out) if out else EXPORT_DIR / f"calib-{target.stem}.txt"
        dest.parent.mkdir(parents=True, exist_ok=True)
        spans = [c["span"] for c in data["channels"] if c["span"]]
        rows = []
        if spans:
            start_i = max(s[0] for s in spans)
            end_i = min(s[1] for s in spans)
            covered = set()
            for c in data["channels"]:
                if c["span"]:
                    covered.update(range(c["span"][0], c["span"][1] + 1))
            window = [p for p in data["packets"]
                      if start_i <= p["idx"] <= end_i and p["adc"] and p["idx"] in covered]
            all_valid = [p for p in window if all(1e5 < v < 8_000_000 for v in p["adc"])]
            rows = all_valid or window
        dest.write_text("\n".join("\t".join(str(v) for v in p["adc"]) for p in rows) + "\n",
                        encoding="utf-8")
        return {"path": str(dest), "rows": len(rows)}

    # ---------- 协议分析 ----------
    def cmd_checksum_infer(self, data: str, at: str = "auto") -> dict:
        payload = self._encode(data, "hex", "none")
        if len(payload) < 2:
            raise ValueError("帧太短，无法反推校验")
        candidates: list[dict] = []
        # 每个算法按"校验字段在末尾 N 字节"试算，比对是否吻合
        specs = [
            ("sum8", 1), ("crc16_modbus", 2), ("crc16_ccitt", 2),
            ("crc8", 1), ("lrc", 1), ("sum16", 2), ("xor8", 1),
        ]
        for algo, width in specs:
            if at == "last" and width != 1:
                continue
            if at == "last2" and width != 2:
                continue
            idx = len(payload) - width
            if idx <= 0:
                continue
            body = payload[:idx]
            stored = payload[idx:]
            calc = _checksum(algo, body)
            # 宽字节按大端/小端两种都试
            variants = [(calc.to_bytes(width, "big"), "be")]
            if width > 1:
                variants.append((calc.to_bytes(width, "little"), "le"))
            for expect, order in variants:
                if expect == stored:
                    candidates.append({"algo": algo, "field": " ".join(f"{b:02X}" for b in stored),
                                       "order": order, "ok": True, "body_len": idx})
        best = candidates[0]["algo"] if candidates else ""
        return {"data_len": len(payload), "at": at, "matches": candidates, "best": best}

    def cmd_protocol_analyze(self, last_n: int = 100) -> dict:
        """对最近捕获帧做只读启发式分析，不自动更改连接或断帧规则。"""
        frames = self.buffer.raw_frames(max(2, min(200, int(last_n))))
        return analyze_frames((frame.raw for frame in frames), limit=last_n)

    def cmd_frames_inspect(self, last_n: int = 50) -> dict:
        frames = [f.raw for f in self.buffer.raw_frames(max(2, int(last_n)))]
        if len(frames) < 2:
            return {"count": len(frames), "error": "至少需要 2 帧才能探测，先收数据"}
        n = min(len(f) for f in frames)
        # 公共前缀（帧头）
        head_len = 0
        while head_len < n and all(f[head_len] == frames[0][head_len] for f in frames):
            head_len += 1
        # 公共后缀（帧尾）
        tail_len = 0
        while tail_len < n - head_len and all(
                f[len(f) - 1 - tail_len] == frames[0][len(frames[0]) - 1 - tail_len] for f in frames):
            tail_len += 1
        result: dict = {"count": len(frames), "min_len": min(len(f) for f in frames),
                        "max_len": max(len(f) for f in frames),
                        "header": " ".join(f"{b:02X}" for b in frames[0][:head_len]),
                        "tail": " ".join(f"{b:02X}" for b in frames[0][-tail_len:]) if tail_len else "",
                        "len_offset": 0, "len_size": 0, "len_endian": "", "rule": None,
                        "confidence": "low"}
        if head_len and all(len(f) == len(frames[0]) for f in frames):
            result["rule"] = {"mode": "fixed", "header": result["header"],
                              "length": len(frames[0]), "tail": result["tail"]}
            result["confidence"] = "high"
            return result
        # 变长：在帧头之后找长度字段——其值 + 偏移应等于各帧长度
        for off in range(head_len, min(head_len + 8, n - 1)):
            for size in (1, 2):
                for endian in ("big", "little"):
                    if off + size > n:
                        continue
                    ok = True
                    for f in frames:
                        body_len = int.from_bytes(f[off:off + size], endian)
                        if body_len + off + size + tail_len != len(f):
                            ok = False
                            break
                    if ok:
                        result.update({"len_offset": off, "len_size": size,
                                       "len_endian": endian, "confidence": "high",
                                       "rule": {"mode": "header", "header": result["header"],
                                                "len_offset": off, "len_size": size,
                                                "len_endian": endian, "len_adjust": 0,
                                                "tail": result["tail"]}})
                        return result
        return result

    # ---------- 485 OTA 帧工具 ----------
    def cmd_ota_build(self, addr: int = 255, cmd: int = 0, payload: str = "") -> dict:
        extra = self._encode(payload, "hex", "none") if payload else b""
        ln = 3 + len(extra)
        if ln > 255:
            raise ValueError(f"单帧过长：载荷 {len(extra)} 字节，上限 252")
        body = bytes([0xFE, 0xFE, ln, int(addr) & 0xFF, int(cmd) & 0xFF]) + extra
        checksum = sum(body) & 0xFF
        frame = body + bytes([checksum])
        return {"hex": " ".join(f"{b:02X}" for b in frame),
                "len": len(frame), "sum": f"{checksum:02X}"}

    def cmd_ota_parse(self, hex: str) -> dict:
        cleaned = hex.replace(",", " ").replace("0x", " ").replace("0X", " ")
        try:
            buf = bytes(int(t, 16) for t in cleaned.split())
        except ValueError as exc:
            raise ValueError(f"HEX 格式错误：{exc}") from exc
        out: list[dict] = []
        i = 0
        while True:
            j = buf.find(b"\xFE\xFE", i)
            if j < 0 or len(buf) - j < 3:
                break
            total = buf[j + 2] + 3          # len 字段 = addr+cmd+payload+sum = 3+payload
            if len(buf) - j < total:
                break
            frame = bytes(buf[j:j + total])
            ck_ok = (sum(frame[:-1]) & 0xFF) == frame[-1]
            out.append({
                "cmd": frame[4] & 0x7F if total > 4 else 0,
                "status": frame[5] if total > 5 else 0,
                "payload": " ".join(f"{b:02X}" for b in frame[6:-1]) if total > 6 else "",
                "checksum_ok": ck_ok, "len": total,
            })
            i = j + total
        return {"count": len(out), "frames": out}

    def cmd_ota_packets(self, path: str, block: int = 240, cmd: int = 0x12) -> dict:
        src = Path(path)
        if not src.exists():
            raise FileNotFoundError(str(src))
        blob = src.read_bytes()
        size = max(1, min(252 - 8, int(block)))   # 8 字节头/序号/CRC 开销
        blocks: list[dict] = []
        for off in range(0, len(blob), size):
            data = blob[off:off + size]
            crc = _checksum("crc16_modbus", data)
            payload = (off.to_bytes(4, "big") + (off // size).to_bytes(2, "big")
                       + data + crc.to_bytes(2, "big"))
            built = self.cmd_ota_build(255, cmd, " ".join(f"{b:02X}" for b in payload))
            blocks.append({"seq": off // size, "offset": off,
                           "hex": built["hex"], "len": built["len"]})
        return {"total": len(blob), "block": size, "blocks": blocks}

    # ---------- 导出 / 回放 ----------
    def cmd_frames_export(self, path: str = "", fmt: str = "csv", last_n: int = 0) -> dict:
        count = last_n if last_n > 0 else (len(self.buffer) or 1)
        frames = self.buffer.raw_frames(count)
        if not frames:
            raise RuntimeError("缓冲区没有帧可导出")
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        if not path:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = str(EXPORT_DIR / f"{self.session.name}-{stamp}.{fmt}")
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "txt":
            lines = []
            for f in frames:
                ts = time.strftime("%H:%M:%S", time.localtime(f.ts)) + f".{int(f.ts * 1000) % 1000:03d}"
                lines.append(f"[{f.seq}] {ts} {f.src} ".replace("  ", " ")
                             + " ".join(f"{b:02X}" for b in f.raw))
            target.write_text("\n".join(lines), encoding="utf-8")
        else:
            with target.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                writer.writerow(["seq", "time", "session", "src", "len", "hex", "fields"])
                for f in frames:
                    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.ts)) + f".{int(f.ts * 1000) % 1000:03d}"
                    writer.writerow([f.seq, ts, self.session.name, f.src, len(f.raw),
                                     " ".join(f"{b:02X}" for b in f.raw),
                                     json.dumps(f.fields, ensure_ascii=False) if f.fields else ""])
        return {"path": str(target), "count": len(frames), "bytes": target.stat().st_size, "fmt": fmt}

    def cmd_frames_replay(self, path: str, limit: int = 200, into_buffer: bool = True) -> dict:
        """离线回放：字节拼流 + 按帧头切帧，并沿用 CSV 里的原始时间戳。

        为什么不能逐行重放：串口断帧抖动会把一包数据拆成 64B / 1B / 63B 多行，
        逐行喂会把碎片当成独立帧，界面上就出现 "AA"、半包这类脏数据。
        时间戳也必须用文件里的，否则回放全显示成"现在"，和实时数据对不上。
        """
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(path)
        records = _extract_hex_records(target)
        if not records:
            raise ValueError("文件里没找到 HEX 数据")

        # 拼流：行顺序即字节顺序；同时记下每个字节块的原始时间
        stream = bytearray()
        marks: list[tuple[int, float | None]] = []
        for ts_text, cell in records:
            try:
                chunk = bytes(int(t, 16) for t in cell.split())
            except ValueError:
                continue
            marks.append((len(stream), _parse_ts(ts_text)))
            stream.extend(chunk)
        stream = bytes(stream)
        offsets = [m[0] for m in marks]

        def ts_at(offset: int) -> float | None:
            if not offsets:
                return None
            i = bisect.bisect_right(offsets, offset) - 1
            return marks[i][1] if i >= 0 else None

        # 脚本若不返回 frames（老式单帧脚本），退回逐行回放
        probe = self.scripts.parse_frame(stream[:8192])
        if not (probe or {}).get("frames"):
            return self._replay_rows(records, limit, into_buffer, target)

        pos = 0
        count = 0
        skipped = 0
        samples: list[dict] = []
        while pos < len(stream) and count < max(1, limit):
            fields = self.scripts.parse_frame(stream[pos:])
            frames = (fields or {}).get("frames") or []
            if not frames:
                pos += 1              # 跳过噪声/填充字节
                skipped += 1
                continue
            base = pos
            first_off = int(fields.get("offset", 0))
            for frame in frames:
                if count >= max(1, limit):
                    break
                start = base + int(frame.get("offset", first_off))
                size = int(frame.get("len") or 0)
                if size <= 0 or start + size > len(stream):
                    break
                raw = stream[start:start + size]
                pos = start + size
                count += 1
                if into_buffer:
                    self._on_frame_for(self.session.name, raw, "replay", ts=ts_at(start))
                if len(samples) < 5:
                    samples.append({"hex": " ".join(f"{b:02X}" for b in raw),
                                    "fields": frame})
            if pos <= base:               # 没推进，防死循环
                pos = base + 1
                skipped += 1

        parsed = 0
        failed = 0
        if into_buffer:
            recent = self.buffer.tail(count + 5)
            parsed = sum(1 for f in recent if f.get("fields"))
            failed = max(0, len(recent) - parsed)
            samples = [{"hex": f["hex"], "fields": f.get("fields")} for f in recent[-5:]]
        else:
            parsed = count
        return {"replayed": count, "parsed": parsed, "failed": failed,
                "skipped_bytes": skipped, "stream_bytes": len(stream),
                "mode": "stream", "path": str(target), "samples": samples}

    def _replay_rows(self, records: list[tuple[str, str]], limit: int, into_buffer: bool,
                     target: Path) -> dict:
        """逐行回放：只给不返回 frames 的老脚本兜底，碎片行会各显示一条。"""
        count = parsed = failed = 0
        samples: list[dict] = []
        for ts_text, cell in records[:max(1, limit)]:
            try:
                raw = bytes(int(t, 16) for t in cell.split())
            except ValueError:
                failed += 1
                continue
            count += 1
            ts = _parse_ts(ts_text)
            if into_buffer:
                self._on_frame_for(self.session.name, raw, "replay", ts=ts)
            else:
                fields = self.scripts.parse_frame(raw)
                if fields:
                    parsed += 1
                else:
                    failed += 1
                if len(samples) < 5:
                    samples.append({"hex": cell, "fields": fields})
        if into_buffer:
            recent = self.buffer.tail(count + 5)
            parsed = sum(1 for f in recent if f.get("fields"))
            failed = max(0, len(recent) - parsed)
            samples = [{"hex": f["hex"], "fields": f.get("fields")} for f in recent[-5:]]
        return {"replayed": count, "parsed": parsed, "failed": failed,
                "mode": "rows", "path": str(target), "samples": samples}

    # ---------- Modbus 映射 ----------
    def cmd_modbus_get(self, slave: int = 0) -> dict:
        data = self._load_json(MODBUS_FILE, {}) or {}
        if slave:
            return {str(slave): data.get(str(slave), {})}
        return data

    def cmd_modbus_put(self, slave: int, registers: dict) -> dict:
        data = self._load_json(MODBUS_FILE, {}) or {}
        data[str(slave)] = registers
        self._save_json(MODBUS_FILE, data)
        return {"slave": slave, "count": len(registers)}

    def _remember_outgoing(self, payload: bytes) -> None:
        """记住最近一次读寄存器请求，应答回来时用来查映射表。"""
        if len(payload) >= 12 and payload[7] in (3, 4):
            self._last_request[payload[6]] = {
                "start": int.from_bytes(payload[8:10], "big"),
                "qty": int.from_bytes(payload[10:12], "big"),
            }

    def _annotate_modbus(self, fields: dict | None, raw: bytes) -> None:
        if not fields or len(raw) < 9:
            return
        values = fields.get("values")
        info = self._last_request.get(raw[6])
        if not values or not info:
            return
        table = (self._load_json(MODBUS_FILE, {}) or {}).get(str(raw[6])) or {}
        if not table:
            return
        rows = []
        for i, v in enumerate(values):
            addr = info["start"] + i
            meta = table.get(str(addr), table.get(str(addr + 1), {}))
            if isinstance(meta, str):
                meta = {"name": meta}
            rows.append({"addr": addr, "name": meta.get("name", ""),
                         "unit": meta.get("unit", ""), "value": v.get("value")})
        fields["_modbus"] = {"slave": raw[6], "start": info["start"],
                             "qty": len(values), "registers": rows}

    # ---------- 配置 ----------
    def _current_profile(self) -> dict:
        sess = self.session
        framing = sess.framing_status()
        cfg: dict = {"codec": sess.codec, "script": sess.scripts.active,
                     "macro_set": None, "kind": "",
                     "framing_rules": framing.get("rules", []),
                     "framing_gap_ms": framing.get("gap_ms", 15)}
        if sess.serial.is_open:
            cfg.update(sess.serial.params)
            cfg["kind"] = "serial"
        elif sess.net.is_open:
            cfg.update(sess.net.params)
        return cfg

    def cmd_profile_list(self) -> list[dict]:
        data = self._load_json(PROFILES_FILE, {}) or {}
        out = []
        for name, cfg in data.items():
            target = cfg.get("port") or (
                f"{cfg.get('remote_ip', '')}:{cfg.get('remote_port', '')}"
                if cfg.get("remote_ip") else f"port {cfg.get('local_port', '')}")
            out.append({"name": name, "kind": cfg.get("kind"), "target": target,
                        "script": cfg.get("script"), "codec": cfg.get("codec")})
        return out

    def cmd_profile_save(self, name: str) -> dict:
        cfg = self._current_profile()
        data = self._load_json(PROFILES_FILE, {}) or {}
        data[name] = cfg
        self._save_json(PROFILES_FILE, data)
        return {"saved": name, "profile": cfg}

    def cmd_profile_apply(self, name: str) -> dict:
        data = self._load_json(PROFILES_FILE, {}) or {}
        cfg = data.get(name)
        if not cfg:
            raise KeyError(f"没有配置 {name}")
        self.cmd_macro_loop_stop()
        self.session.close()
        kind = cfg.get("kind")
        if kind == "serial":
            self.cmd_port_open(cfg.get("port", ""), cfg.get("baud", 115200),
                               cfg.get("bytesize", 8), cfg.get("parity", "N"),
                               cfg.get("stopbits", 1), cfg.get("flow", "none"),
                               cfg.get("gap_ms", 15))
        elif kind in ("tcp-c", "tcp-s", "udp"):
            self.cmd_link_connect(kind, cfg.get("remote_ip", ""), cfg.get("remote_port", 0),
                                  cfg.get("local_ip", ""), cfg.get("local_port", 0),
                                  cfg.get("gap_ms", 30))
        if cfg.get("framing_rules"):
            self.cmd_framing_set(rules=cfg["framing_rules"])
        elif cfg.get("framing_gap_ms"):
            self.cmd_framing_set(gap_ms=int(cfg["framing_gap_ms"]))
        if cfg.get("codec"):
            self.cmd_codec_set(cfg["codec"])
        if cfg.get("script"):
            try:
                self.cmd_script_activate(cfg["script"])
            except Exception:  # noqa: BLE001 - 脚本没了不该阻断套用配置
                pass
        return {"applied": name, "profile": cfg}

    def cmd_profile_delete(self, name: str) -> dict:
        data = self._load_json(PROFILES_FILE, {}) or {}
        if name not in data:
            raise KeyError(name)
        data.pop(name)
        self._save_json(PROFILES_FILE, data)
        return {"deleted": name}

    def cmd_profile_export(self, name: str = "", path: str = "") -> dict:
        cfg = dict(self._current_profile())
        cfg["_name"] = name or self.session.name
        # 附带激活脚本的源码，便于分享后直接安装
        script_name = cfg.get("script")
        if script_name:
            src = safe_script_path(SCRIPT_DIR, str(script_name))
            if src.exists():
                cfg["_script_code"] = src.read_text(encoding="utf-8")
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        dest = Path(path) if path else EXPORT_DIR / f"profile-{cfg['_name']}.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"path": str(dest), "bytes": dest.stat().st_size, "profile": cfg}

    def cmd_profile_import(self, path: str, name: str = "") -> dict:
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(str(target))
        raw_cfg = target.read_text(encoding="utf-8")
        if len(raw_cfg.encode("utf-8")) > MAX_PROFILE_BYTES:
            raise ValueError(f"配置文件超过 {MAX_PROFILE_BYTES} 字节上限，拒绝导入")
        cfg = json.loads(raw_cfg)
        if not isinstance(cfg, dict):
            raise ValueError("配置文件根节点必须是对象")
        final_name = name or cfg.get("_name") or target.stem
        # 安装脚本源码
        script_code = cfg.pop("_script_code", "")
        script_name = cfg.get("script")
        installed = False
        backed_up = None
        dest: Path | None = None
        old_script: bytes | None = None
        old_profiles: bytes | None = None
        try:
            if script_code and script_name:
                if not isinstance(script_code, str):
                    raise ValueError("配置自带脚本源码必须是字符串")
                if len(script_code.encode("utf-8")) > MAX_SCRIPT_BYTES:
                    raise ValueError(f"脚本超过 {MAX_SCRIPT_BYTES} 字节上限，拒绝导入")
                # 安全1：路径穿越 / 保留名防护 —— 与脚本创建/更新共用同一套校验
                dest = safe_script_path(SCRIPT_DIR, str(script_name))
                # 安全2：语法预校验 —— 坏脚本不落盘（exec 只编译不执行，避免引入即触发副作用）
                try:
                    compile(script_code, "<imported-script>", "exec")
                except SyntaxError as exc:
                    raise ValueError(f"配置自带脚本语法错误，拒绝导入: {exc}") from exc
                # 安全3：覆盖已有脚本前留字节级备份，避免误导入冲掉线上脚本
                if dest.exists():
                    old_script = dest.read_bytes()
                    backup = SCRIPT_DIR / f"{dest.stem}.bak-{int(time.time())}.py.bak"
                    self._atomic_write_bytes(backup, old_script)
                    backed_up = backup.name
                self._atomic_write_bytes(dest, script_code.encode("utf-8"))
                installed = True
            cfg.pop("_name", None)
            data = self._load_json(PROFILES_FILE, {}) or {}
            if not isinstance(data, dict):
                data = {}
            if PROFILES_FILE.exists():
                old_profiles = PROFILES_FILE.read_bytes()
            data[final_name] = cfg
            self._save_json(PROFILES_FILE, data)
        except Exception:
            # 事务回滚：脚本和会话配置都恢复到导入前状态，避免半套配置
            if dest is not None:
                try:
                    if old_script is not None:
                        self._atomic_write_bytes(dest, old_script)
                    elif dest.exists():
                        dest.unlink()
                except OSError:
                    pass
            if old_profiles is not None:
                try:
                    self._atomic_write_bytes(PROFILES_FILE, old_profiles)
                except OSError:
                    pass
            raise
        return {"name": final_name, "script_installed": installed,
                "script_backup": backed_up, "profile": cfg}

    # ---------- 汇总 ----------
    def cmd_app_status(self) -> dict:
        return {
            "uptime_s": round(time.time() - self.started_at, 1),
            "serial": self.serial.status(),
            "net": self.net.status(),
            "link": "net" if self.net.is_open else ("serial" if self.serial.is_open else None),
            "frames": self.cmd_frames_stats(),
            "script": self.scripts.status(),
            "session": self._active_session,
            "codec": self.session.codec,
            "sessions": self.cmd_session_list(),
            "timer": self._timer_cfg,
            "macro_loop": self.cmd_macro_loop_status(),
            "macros": {"sets": self.macros.sets(), "default": DEFAULT_SET},
        }

    def cmd_audit(self, limit: int = 20) -> list[dict]:
        return self.bus.audit(limit)

    # ---------- Scenario Runner ----------
    def _scenario_command_capability(self, name: str) -> str:
        try:
            return self.bus.get(name).capability
        except KeyError:
            return ""

    def _scenario_preflight(self, scenario: dict) -> dict:
        """执行前静态预检，绝不触发真实 handler。"""
        from .scenarios import preflight
        return preflight(
            scenario,
            self.bus.has,
            lambda name, args: self.bus.check_args(name, args),
            self._scenario_command_capability,
        )

    def _scenario_call(self, command: str, args: dict) -> dict:
        if command.startswith("scenario."):
            return {"ok": False, "error": "场景内禁止递归调用 Scenario Runner"}
        spec = self.bus.get(command)
        if spec.capability in ("persistent", "destructive"):
            # background 命令允许场景启动，但要登记 owner 以便结束回收；
            # 其余 persistent/destructive 仍禁止。
            from .scenarios import BACKGROUND_CMDS
            if command not in BACKGROUND_CMDS:
                return {"ok": False,
                        "error": f"场景禁止调用 {spec.capability} 能力命令: {command}"}
        result = self.bus.call(command, args, source="scenario", allow_dangerous=False)
        owner = self._scenario_owner
        if result.get("ok") and owner and command in ("timer.start", "macro.loop_start"):
            self._scenario_owned.setdefault(owner, set()).add(command)
        return result

    def cmd_scenario_list(self) -> list[dict]:
        return self.scenarios.list()

    def cmd_scenario_get(self, name: str) -> dict:
        return self.scenarios.get(name)

    def cmd_scenario_save(self, scenario: dict) -> dict:
        return self.scenarios.save(scenario)

    def cmd_scenario_validate(self, scenario: dict) -> dict:
        """纯静态预检一份场景定义（不落盘、不执行）。"""
        return self._scenario_preflight(scenario)

    def _reclaim_scenario_tasks(self, owner: str) -> None:
        """场景结束（成功/失败/停止/超时）时只回收该 owner 启动的后台任务。"""
        owned = self._scenario_owned.pop(owner, set())
        stopped = []
        if "timer.start" in owned and self._timer_cfg is not None:
            self.cmd_timer_stop()
            stopped.append("timer")
        if "macro.loop_start" in owned and self._loop_cfg is not None:
            self.cmd_macro_loop_stop()
            stopped.append("macro_loop")
        if stopped:
            self.events.publish({"type": "scenario_reclaim", "owner": owner,
                                 "stopped": stopped})

    def cmd_scenario_run(self, name: str, timeout_ms: int = 600000) -> dict:
        spec = self.scenarios.get(name)
        report = self._scenario_preflight(spec)
        if not report["ok"]:
            return {"ok": False, "error": "场景预检未通过", "preflight": report}
        owner = f"{time.time_ns()}-{threading.get_ident()}"
        previous_owner = self._scenario_owner
        self._scenario_owner = owner
        self._scenario_owned[owner] = set()
        try:
            return self.scenario_runner.run(spec, timeout_ms)
        finally:
            # 无论成功/失败/停止/超时/异常，都按 owner 回收后台任务并恢复现场。
            self._reclaim_scenario_tasks(owner)
            self._scenario_owner = previous_owner

    def cmd_scenario_stop(self) -> dict:
        return self.scenario_runner.stop()

    def cmd_scenario_status(self) -> dict:
        return self.scenario_runner.status()

    def cmd_scenario_delete(self, name: str) -> dict:
        return self.scenarios.delete(name)

    # ---------- 内部 ----------
    def _encode(self, data: str, encoding: str, eol: str) -> bytes:
        if encoding == "hex":
            cleaned = data.replace(",", " ").replace("0x", " ").replace("0X", " ")
            try:
                payload = bytes(int(tok, 16) for tok in cleaned.split())
            except ValueError as exc:
                raise ValueError(f"HEX 数据格式错误: {data!r}") from exc
        else:
            payload = self.session.encode(data)   # 按会话编码（GBK 等）
        suffix = {"none": b"", "cr": b"\r", "lf": b"\n", "crlf": b"\r\n"}.get(eol, b"")
        return payload + suffix

    def tick(self) -> None:
        """由 UI 定时器或 CLI 循环调用：所有会话的脚本都做热重载。"""
        for sess in self.sessions.values():
            sess.scripts.reload_if_changed()

    def close(self) -> None:
        """统一退出清理（幂等）：停定时器/宏循环，断开所有会话，释放脚本 Worker。

        进程退出不能只依赖 atexit：GUI 关窗、CLI 退出、服务收到 Ctrl+C 都应
        走这里，否则多会话的 Worker 与 Job 句柄可能残留。
        """
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self._timer_stop.set()
        self._loop_stop.set()
        self.close_warnings.clear()
        for thread in (self._timer_thread, self._loop_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                try:
                    thread.join(timeout=1.0)
                except RuntimeError:     # pragma: no cover - 线程尚未启动
                    pass
                # join 超时不静默：记录未退出的线程，供 status/诊断查看
                if thread.is_alive():
                    self.close_warnings.append(thread.name)
        for sess in self.sessions.values():
            sess.close()                 # 只断连接，保持 session.close 原有语义
            sess.scripts.close()         # 显式释放 Worker + Job 句柄
        if self.close_warnings:
            self.events.publish({"type": "app", "event": "close_incomplete",
                                 "threads": list(self.close_warnings)})
        self.events.publish({"type": "app", "event": "closed",
                             "threads_left": list(self.close_warnings)})
