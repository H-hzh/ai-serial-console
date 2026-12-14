"""压力测试：TCP 粘包/半包 + 并发 Query + RPC 非法请求 + 导入回滚（审查报告目标）。

默认规模：粘包/半包 10000 组、Query 1000 次、RPC 非法 1000 组、导入回滚 100 组。
STRESS_FULL=1 时各放大 3 倍。单独运行：python tests/stress_proto.py

不进默认 check_* 批量回归（耗时）。
"""
import concurrent.futures
import json
import os
import random
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.app import App
from core.frames import FramingPolicy
from core.framing import make_rule
import core.app as appmod
import rpc_server

FULL = os.environ.get("STRESS_FULL") == "1"
SCALE = 3 if FULL else 1
N_TCP = 10000 * SCALE
N_QUERY = 1000 * SCALE
N_RPC = 1000 * SCALE
N_IMPORT = 100 * SCALE


def ck_all(results):
    passed = sum(1 for _, ok, _ in results if ok)
    for name, ok, extra in results:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if not ok else ""))
    print(f"\n{len(results)} checks, {passed} passed, {len(results) - passed} failed")
    return 0 if passed == len(results) else 1


def stress_tcp_framing(rng):
    """随机长度帧流，随机粘包/半包切分，验证重组后帧序列完全一致。"""
    results = []
    rule = make_rule({"name": "ef", "mode": "header", "header": "EF EF",
                      "len_offset": 2, "len_size": 1})
    mismatch = 0
    for _ in range(N_TCP):
        nframes = rng.randrange(1, 4)
        frames = []
        for _ in range(nframes):
            payload_len = rng.randrange(1, 30)
            body = bytes(rng.randrange(256) for _ in range(payload_len))
            frames.append(bytes.fromhex("EF EF") + bytes([payload_len]) + body)
        stream = b"".join(frames)

        # 随机切成 1~8 片（模拟粘包：一片含多帧；半包：一帧跨多片）
        ncuts = rng.randrange(0, min(8, len(stream)))
        cuts = sorted(rng.sample(range(1, len(stream)), ncuts)) if ncuts else []
        p = FramingPolicy(rules=[rule])
        prev = 0
        for c in cuts + [len(stream)]:
            p.feed(stream[prev:c])
            prev = c
        got = []
        while p.ready():
            got.append(p.pop())
        if got != frames:
            mismatch += 1
    results.append((f"TCP 粘包/半包重组一致（{N_TCP} 组）", mismatch == 0,
                    f"不一致 {mismatch}/{N_TCP}"))
    return results


def stress_query():
    """1000 次并发 Query，验证每次只收到自身应答、无串扰、起点唯一。"""
    results = []
    app = App()

    class EchoLink:
        def write(self, payload):
            app._on_frame_for("default", payload)   # 原样回显，每个请求的 data 唯一

    app._require_link = lambda: EchoLink()
    errors = []
    starts = []

    def worker(i):
        data = f"AA {i >> 8:02X} {i & 0xFF:02X} BB"  # 4 字节，1000 次互不重复
        tag = data.replace(" ", "")                   # 回显帧的 HEX（无空格）
        try:
            r = app.cmd_query(data, encoding="hex", timeout_ms=800, idle_ms=0)
            hexes = [f["hex"].replace(" ", "") for f in r["frames"]]
            if tag not in hexes:
                errors.append(f"i={i} 缺自身应答 {tag} got={hexes[:2]}")
            starts.append(r["seq_start"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"i={i} {exc!r}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        list(ex.map(worker, range(N_QUERY)))
    results.append((f"并发 Query {N_QUERY} 次无串扰", not errors,
                    f"错误 {len(errors)}: {errors[:2]}"))
    results.append(("并发 Query 事务起点全部唯一", len(set(starts)) == N_QUERY,
                    f"{len(set(starts))}/{N_QUERY}"))
    return results


def stress_rpc():
    """1000 组畸形/合法混合请求，验证服务不崩、非法被拒、合法可达。"""
    os.environ.pop("SERIAL_RPC_TOKEN", None)
    os.environ.pop("SERIAL_RPC_ALLOW_DANGEROUS", None)
    app = App()
    srv = rpc_server.serve(app, host="127.0.0.1", port=0)
    port = srv.server_port
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    results = []

    def raw(body, headers=None):
        hdr = {"Host": f"127.0.0.1:{port}", "Connection": "close",
               "Content-Type": "application/json"}
        hdr.update(headers or {})
        lines = ["POST /call HTTP/1.1"] + [f"{k}: {v}" for k, v in hdr.items()]
        chunked = any(k.lower() == "transfer-encoding" for k in hdr)
        haslen = any(k.lower() == "content-length" for k in hdr)
        if not chunked and not haslen:
            lines.append(f"Content-Length: {len(body)}")
        packet = ("\r\n".join(lines) + "\r\n\r\n").encode() + body
        with socket.create_connection(("127.0.0.1", port), timeout=8) as s:
            s.sendall(packet)
            out = b""
            while True:
                part = s.recv(65536)
                if not part:
                    break
                out += part
        return int(out.split(b"\r\n")[0].split()[1])

    def one(i):
        m = i % 5
        try:
            if m == 0:
                req = urllib.request.Request(base + "/call",
                    data=b'{"command":"app.status"}', method="POST",
                    headers={"Content-Type": "application/json"})
                with opener.open(req, timeout=8) as resp:
                    return m, resp.status
            if m == 1:
                return m, raw(b"[]")                       # 非对象 JSON
            if m == 2:
                return m, raw(b'{"command":"app.status"}', {"Content-Length": "-1"})
            if m == 3:
                return m, raw(b'{"command":"app.status"}', {"Transfer-Encoding": "chunked"})
            return m, raw(b'{"command":"app.status","args":[]}')  # args 非对象
        except Exception as exc:  # noqa: BLE001
            return m, f"EXC:{exc!r}"

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
            res = list(ex.map(one, range(N_RPC)))
        exc = [(m, c) for m, c in res if isinstance(c, str)]
        good = [c for m, c in res if m == 0 and isinstance(c, int)]
        bad = [c for m, c in res if m != 0 and isinstance(c, int)]
        results.append((f"RPC {N_RPC} 组混合请求无连接异常", not exc, str(exc[:2])))
        results.append(("合法请求全部 200", good and all(c == 200 for c in good),
                        str(sorted(set(good)))))
        results.append(("非法请求全部按预期拒绝",
                        all(c in (400, 404, 411, 408, 413, 429) for c in bad),
                        str(sorted(set(bad)))))
        with opener.open(base + "/health", timeout=8) as resp:
            results.append(("压力后服务仍健康", resp.status == 200, str(resp.status)))
    finally:
        srv.shutdown()
        srv.server_close()
    return results


def stress_import_rollback(rng):
    """100 组：随机时刻注入保存失败，验证脚本与配置都回滚、无临时残留。"""
    results = []
    with tempfile.TemporaryDirectory(prefix="rollback_stress_") as td:
        tmp = Path(td)
        script_dir = tmp / "scripts" / "receive"
        script_dir.mkdir(parents=True)
        profiles = tmp / "profiles" / "sessions.json"
        profiles.parent.mkdir(parents=True, exist_ok=True)
        old_script, old_profiles = appmod.SCRIPT_DIR, appmod.PROFILES_FILE
        appmod.SCRIPT_DIR, appmod.PROFILES_FILE = script_dir, profiles
        try:
            app = App()
            code_a = "def parse(raw):\n    return {'v': 1}\n"
            cfg_path = tmp / "in.json"
            cfg_path.write_text(json.dumps({"_name": "base", "script": "s",
                                            "_script_code": code_a}), encoding="utf-8")
            app.cmd_profile_import(str(cfg_path))
            baseline = (script_dir / "s.py").read_text(encoding="utf-8")
            base_profiles = profiles.read_text(encoding="utf-8")

            def broken_save(path, payload):
                raise OSError("simulated")

            bad = 0
            for i in range(N_IMPORT):
                code_b = f"def parse(raw):\n    return {{'v': {i}}}\n"
                cfg_path.write_text(json.dumps({"_name": "base", "script": "s",
                                                "_script_code": code_b}), encoding="utf-8")
                app._save_json = broken_save
                try:
                    app.cmd_profile_import(str(cfg_path))
                except OSError:
                    bad += 1
                finally:
                    del app._save_json
                if ((script_dir / "s.py").read_text(encoding="utf-8") != baseline
                        or profiles.read_text(encoding="utf-8") != base_profiles):
                    results.append((f"第 {i} 组回滚失败", False, "状态被污染"))
                    break
            results.append((f"导入回滚 {N_IMPORT} 组状态一致", True,
                            f"注入失败 {bad} 次"))
            leftovers = [p for p in tmp.rglob("*.tmp")]
            results.append(("回滚后无 .tmp 残留", not leftovers, str(leftovers[:2])))
        finally:
            appmod.SCRIPT_DIR, appmod.PROFILES_FILE = old_script, old_profiles
    return results


def main():
    t0 = time.time()
    rng = random.Random(31415926)
    print(f"规模：TCP {N_TCP} 组 / Query {N_QUERY} 次 / RPC {N_RPC} 组 / 导入回滚 {N_IMPORT} 组"
          f"（{'FULL' if FULL else '默认'}）\n")
    results = []
    for label, fn in (("TCP 粘包/半包", stress_tcp_framing),
                      ("并发 Query", stress_query),
                      ("RPC 混合请求", stress_rpc),
                      ("导入回滚", lambda: stress_import_rollback(rng))):
        try:
            results += fn(rng) if label == "TCP 粘包/半包" else fn()
        except Exception as exc:  # noqa: BLE001
            results.append((f"{label} 压力脚本异常", False, repr(exc)))
    print(f"总耗时 {time.time() - t0:.1f}s")
    return ck_all(results)


if __name__ == "__main__":
    raise SystemExit(main())
