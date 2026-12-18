"""从命令表自动生成文档，避免手写文档与代码漂移。

    python tools/gen_docs.py            生成 docs/COMMANDS.md
    python tools/gen_docs.py --check    只校验是否与现有文档一致（CI 用）
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.app import App  # noqa: E402

TARGET = ROOT / "docs" / "COMMANDS.md"

RISK_LABEL = {"readonly": "只读", "write": "写入", "dangerous": "危险"}
CAPABILITY_LABEL = {
    "read": "只读查询", "analyze": "分析推断", "draft": "草稿/本地配置",
    "write_once": "一次性写设备", "persistent": "持续后台任务", "destructive": "破坏性",
}
# AI 来源下禁止直接调用的能力（与 core/bus.py 保持一致，仅用于文档标注）
AI_FORBIDDEN = ("persistent", "destructive")


def render(app: App) -> str:
    specs = app.bus.specs()
    lines = [
        "# 命令参考（自动生成，勿手改）",
        "",
        f"共 **{len(specs)}** 条命令。本文件由 `python tools/gen_docs.py` 从 `core/app.py` 的命令表生成，",
        "改动命令后请重新生成本文件。",
        "",
        "调用方式（任选其一，能力完全一致）：",
        "",
        "```bash",
        'python tools/rpc.py call <命令> \'{"参数":"值"}\'        # 命令行客户端',
        'curl -s -X POST http://127.0.0.1:8766/call -H "Content-Type: application/json" \\',
        '     -d \'{"command":"<命令>","args":{}}\'                # 直接 HTTP',
        "```",
        "",
        "危险命令必须带 `allow_dangerous: true`（客户端用 `--danger`），否则总线直接拒绝。",
        "",
        "## 操作能力与 AI 权限",
        "",
        "每条命令另标「操作能力」，与上面的 risk 三级叠加，用于约束 AI 代理：",
        "- `read` / `analyze` / `draft`：AI 可直接调用。",
        "- `write_once`：AI 调用需本轮用户明确授权（发送/查询/打开/设置等指令），在命令总线强制。",
        "- `persistent` / `destructive`：AI 不可调用，工具列表不暴露，界面手动执行。",
        "非 AI 来源（GUI / CLI / MCP / 场景执行）不受能力闸门影响，行为与从前一致。",
        "",
        "---",
        "",
    ]

    by_risk = {"readonly": [], "write": [], "dangerous": []}
    for spec in specs:
        by_risk[spec["risk"]].append(spec)

    for risk in ("readonly", "write", "dangerous"):
        group = by_risk[risk]
        if not group:
            continue
        lines += [f"## {RISK_LABEL[risk]}命令（{len(group)} 条）", ""]
        for spec in group:
            cap = spec.get("capability", "")
            ai_tag = ""
            if cap in AI_FORBIDDEN:
                ai_tag = "（AI 不可调用）"
            elif cap == "write_once":
                ai_tag = "（AI 调用需本轮明确授权）"
            lines.append(f"### `{spec['name']}`")
            lines.append("")
            lines.append(spec["summary"])
            lines.append("")
            if cap:
                lines.append(f"- 操作能力：{CAPABILITY_LABEL.get(cap, cap)}{ai_tag}")
                lines.append("")
            params = spec["params"]
            if params:
                lines.append("| 参数 | 类型 | 必填 | 默认 | 说明 |")
                lines.append("|---|---|---|---|---|")
                for pname, pspec in params.items():
                    required = "是" if pspec.get("required") else ""
                    default = pspec.get("default", "")
                    if isinstance(default, str) and default == "":
                        default = '`""`'
                    elif default == "":
                        default = ""
                    else:
                        default = f"`{default}`"
                    desc = pspec.get("desc", "")
                    if "enum" in pspec:
                        desc += "（可选值：" + " / ".join(f"`{v}`" for v in pspec["enum"]) + "）"
                    lines.append(f"| `{pname}` | {pspec.get('type', 'string')} | {required} "
                                 f"| {default} | {desc} |")
                lines.append("")
            else:
                lines.append("_无参数_")
                lines.append("")
            if spec.get("returns"):
                lines.append(f"返回：{spec['returns']}")
                lines.append("")

    lines += [
        "---",
        "",
        "## 返回结构约定",
        "",
        "成功：",
        "",
        "```json",
        '{"ok": true, "command": "frames.tail", "result": [...], "elapsed_ms": 1.2}',
        "```",
        "",
        "失败（不会抛异常给调用方，永远是结构化结果）：",
        "",
        "```json",
        '{"ok": false, "command": "port.open", "error": "RuntimeError: 串口未打开", "elapsed_ms": 0.4}',
        "```",
        "",
        "## 帧结构",
        "",
        "```json",
        '{',
        '  "seq": 12,',
        '  "ts": "17:10:39.555",',
        '  "dir": "rx",',
        '  "len": 10,',
        '  "hex": "EF EF 06 01 1B 58 00 64 00 C8",',
        '  "fields": {"cmd": 1, "ch1": 7000},',
        '  "note": "脚本解析异常"',
        '}',
        "```",
        "",
        "`fields` 为 `null` 表示没有激活解析脚本，或该帧被脚本判定为不解析。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    app = App()
    content = render(app)
    check_only = "--check" in argv
    if check_only:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != content:
            print("docs/COMMANDS.md 与命令表不一致，请运行 python tools/gen_docs.py")
            return 1
        print("docs/COMMANDS.md 与命令表一致")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(content, encoding="utf-8")
    print(f"已生成 {TARGET}（{len(app.bus.specs())} 条命令）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
