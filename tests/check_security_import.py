"""安全回归：配置导入路径穿越（P0 / RCE 链）。

覆盖 core.app.cmd_profile_import 与 core.scripts.safe_script_path：
- 合法脚本正常落盘且 script_installed=True
- ../ 路径穿越被拒（不会写到脚本目录外）
- 反斜杠 ..\\ 穿越被拒
- 绝对路径 / 盘符路径被拒
- 语法错误脚本被拒且不落盘
- 覆盖已有脚本前生成 .py.bak 备份（备份不被脚本列表当成脚本）
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    import core.app as appmod

    checks = []

    def ck(name, cond, extra=""):
        checks.append((name, bool(cond), extra))

    with tempfile.TemporaryDirectory(prefix="secimport_") as td:
        tmp = Path(td)
        script_dir = tmp / "scripts" / "receive"
        script_dir.mkdir(parents=True)
        profiles = tmp / "profiles" / "sessions.json"
        profiles.parent.mkdir(parents=True, exist_ok=True)

        # 把模块级常量指向临时目录，避免污染真实配置
        old_script, old_profiles = appmod.SCRIPT_DIR, appmod.PROFILES_FILE
        appmod.SCRIPT_DIR, appmod.PROFILES_FILE = script_dir, profiles
        try:
            app = appmod.App()

            def write_cfg(filename, script_name, code="def parse(raw):\n    return {'ok': True}\n"):
                cfg = {"_name": "share", "script": script_name,
                       "_script_code": code, "codec": "hex"}
                p = tmp / filename
                p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                return str(p)

            # 1) 合法导入
            out = app.cmd_profile_import(write_cfg("ok.json", "good_parser"))
            ck("合法脚本导入成功", out.get("script_installed") is True)
            ck("合法脚本落到脚本目录", (script_dir / "good_parser.py").exists())

            # 2) ../ 路径穿越
            evil_outside = tmp / "evil_pwned.py"
            try:
                app.cmd_profile_import(write_cfg("trav.json", "../../evil_pwned"))
                ck("../ 路径穿越被拒绝", False, "未抛异常")
            except ValueError:
                ck("../ 路径穿越被拒绝", True)
            ck("穿越目标未写到脚本目录外", not evil_outside.exists())

            # 3) 反斜杠穿越
            try:
                app.cmd_profile_import(write_cfg("trav2.json", "..\\..\\evil_win"))
                ck("反斜杠穿越被拒绝", False, "未抛异常")
            except ValueError:
                ck("反斜杠穿越被拒绝", True)

            # 4) 绝对路径 / 盘符
            for nm in ("/tmp/abs_evil", "C:/evil_abs"):
                try:
                    app.cmd_profile_import(write_cfg("abs.json", nm))
                    ck(f"绝对路径被拒绝 ({nm})", False, "未抛异常")
                except ValueError:
                    ck(f"绝对路径被拒绝 ({nm})", True)

            # 5) 语法错误不落盘
            try:
                app.cmd_profile_import(write_cfg("bad.json", "bad_syntax",
                                                 "def parse(:\n    pass\n"))
                ck("语法错误脚本被拒绝", False, "未抛异常")
            except ValueError:
                ck("语法错误脚本被拒绝", True)
            ck("语法错误脚本未落盘", not (script_dir / "bad_syntax.py").exists())

            # 6) 覆盖已有脚本生成备份，且备份不被 glob('*.py') 收集
            app.cmd_profile_import(write_cfg("overwrite.json", "good_parser",
                                             "def parse(raw):\n    return {'v': 2}\n"))
            backups = list(script_dir.glob("*.py.bak"))
            ck("覆盖已有脚本生成 .py.bak 备份", len(backups) == 1,
               str([b.name for b in backups]))
            ck("备份不被脚本列表当作 .py 脚本",
               not list(script_dir.glob("good_parser.bak-*.py")))
            ck("覆盖后新内容已写入",
               "v': 2" in (script_dir / "good_parser.py").read_text(encoding="utf-8"))

            # 7) 导出侧同样拒绝恶意 script 名，不读取脚本目录外文件
            cfg = {"_name": "x", "script": "../../secret",
                   "_script_code": "", "codec": "hex"}
            p = tmp / "export_cfg.json"
            p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            # 用保存接口把恶意 script 名写进当前配置，再导出
            app.bus.call("profile.save", {"name": "evil_export"})
            data = json.loads(profiles.read_text(encoding="utf-8"))
            data["evil_export"]["script"] = "../../secret"
            profiles.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            try:
                app.bus.call("profile.apply", {"name": "evil_export"})
                out2 = app.bus.call("profile.export", {"name": "evil_export"})
                ck("导出侧恶意脚本名被拒绝或不泄漏外部文件",
                   (not out2.get("ok")) or "_script_code" not in out2.get("result", {}).get("profile", {}),
                   str(out2)[:120])
            except ValueError:
                ck("导出侧恶意脚本名被拒绝或不泄漏外部文件", True)
        finally:
            appmod.SCRIPT_DIR, appmod.PROFILES_FILE = old_script, old_profiles

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
