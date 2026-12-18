"""审计落盘验证：JSONL 追加、字段完整、敏感脱敏、失败旁路、超限轮转。

    python tests/check_audit_log.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import bus as bus_mod  # noqa: E402
from core.bus import Command, CommandBus  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ck(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, bool(ok), detail))


def read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        log = tmp / "logs" / "audit.log"
        cb = CommandBus(audit_log=log)

        # 注册一条 echo 命令，成功/失败都能测
        cb.register(Command("audit.echo", "测试用回显", "readonly",
                            lambda value=None: {"value": value},
                            params={"value": {"type": "string"}}))

        # 1) 落盘追加，字段完整
        cb.call("audit.echo", {"value": "a"}, source="gui")
        cb.call("audit.echo", {"value": "b"}, source="ai")
        rows = read_lines(log)
        ck("自动创建 logs 目录并写文件", log.exists() and len(rows) == 2, str(len(rows)))
        ck("逐行追加不覆盖", [r["args"]["value"] for r in rows] == ["a", "b"])
        ck("字段完整（ts/source/name/args/ok）",
           all({"ts", "source", "name", "args", "ok"} <= set(r) for r in rows), str(rows[0]))
        ck("来源来源如实记录", [r["source"] for r in rows] == ["gui", "ai"])
        ck("耗时不写进审计行", all("elapsed_ms" not in r for r in rows))
        ck("ts 为数值", all(isinstance(r["ts"], (int, float)) for r in rows))

        # 2) 失败也落盘，且带 error
        cb.call("audit.no_such_command", {}, source="agent")
        rows = read_lines(log)
        ck("失败命令同样落盘", len(rows) == 3 and rows[-1]["ok"] is False)
        ck("失败记录带 error", "error" in rows[-1], str(rows[-1]))

        # 3) 危险命令被拒也落盘（在 call 层拦截，不依赖具体命令）
        cb.register(Command("audit.danger", "危险测试", "dangerous", lambda: None))
        cb.call("audit.danger", {}, source="mcp")
        rows = read_lines(log)
        ck("危险操作拒绝也留痕", rows[-1]["name"] == "audit.danger" and rows[-1]["ok"] is False)

        # 4) 敏感参数脱敏（嵌套 + 多关键字）
        cb.register(Command("audit.cred", "敏感测试", "readonly", lambda x=None: None,
                            params={"x": {"type": "string"}}))
        cb.call("audit.cred", {"api_token": "SECRET-1", "Password": "SECRET-2",
                               "X-API-KEY": "SECRET-3", "normal": 7}, source="gui")
        row = read_lines(log)[-1]
        args = row["args"]
        ck("敏感键打码", all(args[k] == "***" for k in ("api_token", "Password", "X-API-KEY")),
           str(args))
        ck("普通字段保留", args["normal"] == 7 and "SECRET" not in json.dumps(row))

        # 内存审计也脱敏：磁盘/内存/HTTP 三个出口看到的是同一份脱敏记录
        mem = cb.audit(1)[0]
        ck("内存审计同样脱敏", mem["args"].get("api_token") == "***"
           and mem["args"].get("X-API-KEY") == "***", str(mem["args"]))
        ck("内存与磁盘记录一致", mem["args"] == row["args"],
           f"mem={mem['args']} disk={row['args']}")
        ck("审计出口无凭据明文", "SECRET" not in json.dumps(cb.audit(10)))

        # 4b) 值级兜底：凭据塞进普通键也要打码；正常 HEX 帧不能误伤
        cb.call("audit.echo", {
            "data": "EF EF 00 04 FF 00 01 E2",                 # 正常 HEX 帧
            "msg": "调用失败 sk-abcdefghijklmnopqrstuvwxyz",      # LLM key 藏在文本里
            "raw": "Authorization: Bearer abcdef1234567890",
            "payload": 'connect api_key=supersecretvalue done',
        }, source="gui")
        row2 = read_lines(log)[-1]["args"]
        ck("HEX 帧不被误伤", row2["data"] == "EF EF 00 04 FF 00 01 E2", str(row2["data"]))
        ck("文本内 sk- 密钥打码", "sk-abcdefghijklmnopqrstuvwxyz" not in str(row2)
           and "***" in row2["msg"], str(row2["msg"]))
        ck("Bearer 令牌打码", "abcdef1234567890" not in str(row2), str(row2["raw"]))
        ck("内联 api_key 打码", "supersecretvalue" not in str(row2), str(row2["payload"]))

        # 5) 写盘失败不影响命令调用
        bad = CommandBus(audit_log=tmp / "nope" / "audit.log")
        # 用一个注定失败的路径：父目录是文件
        blocker = tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        bad._audit_log = blocker / "child" / "audit.log"
        bad.register(Command("audit.ok", "正常命令", "readonly", lambda: {"v": 42}))
        out = bad.call("audit.ok", {}, source="gui")
        ck("落盘失败不影响命令成功", out["ok"] is True and out["result"] == {"v": 42}, str(out))

        # 6) 超限轮转：把上限调到极小，再写一行应保留 .1
        orig_max = bus_mod.AUDIT_MAX_BYTES
        try:
            bus_mod.AUDIT_MAX_BYTES = 40
            cb.call("audit.echo", {"value": "rotate-me-long-value-xxxxxxxx"}, source="gui")
            ck("超限时轮转为 .1", log.with_suffix(".log.1").exists())
            ck("轮转后新文件仍写入新行", len(read_lines(log)) >= 1)
        finally:
            bus_mod.AUDIT_MAX_BYTES = orig_max

        # 7) 未配置路径时完全不落盘（兼容旧调用）
        plain = CommandBus()
        plain.register(Command("plain.echo", "无落盘", "readonly", lambda: True))
        before = log.read_bytes()
        plain.call("plain.echo", {}, source="gui")
        ck("未配置 audit_log 不写文件", log.read_bytes() == before)

    passed = sum(1 for _, ok, _ in checks if ok)
    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f" :: {detail}" if detail else ""))
    print(f"{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
