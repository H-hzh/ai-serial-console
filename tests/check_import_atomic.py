"""回归：配置导入原子化与文件边界（P1/P2 / 事务一致性）。

覆盖：
- 临时文件 + os.replace 写入，不留 .tmp 半成品
- 配置保存失败时脚本与会话配置都回滚到导入前状态
- 新脚本回滚时删除刚写入的文件
- 超大脚本 / 超大配置被拒
- Windows 保留名（CON / COM1）被拒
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

    with tempfile.TemporaryDirectory(prefix="atomic_import_") as td:
        tmp = Path(td)
        script_dir = tmp / "scripts" / "receive"
        script_dir.mkdir(parents=True)
        profiles = tmp / "profiles" / "sessions.json"
        profiles.parent.mkdir(parents=True, exist_ok=True)

        old_script, old_profiles = appmod.SCRIPT_DIR, appmod.PROFILES_FILE
        appmod.SCRIPT_DIR, appmod.PROFILES_FILE = script_dir, profiles
        try:
            app = appmod.App()
            code_a = "def parse(raw):\n    return {'v': 1}\n"
            code_b = "def parse(raw):\n    return {'v': 2}\n"

            def write_cfg(filename, script_name, code, cfg_name="p"):
                cfg = {"_name": cfg_name, "script": script_name,
                       "_script_code": code, "codec": "hex"}
                p = tmp / filename
                p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                return str(p)

            def leftovers():
                return [p.name for p in script_dir.glob("*.tmp")] + \
                       [p.name for p in profiles.parent.glob("*.tmp")]

            # 1) 成功导入：两个文件都落盘，无临时残留
            out = app.cmd_profile_import(write_cfg("ok.json", "parser_a", code_a, "base"))
            ck("成功导入安装脚本", out.get("script_installed") is True)
            ck("成功导入写会话配置", json.loads(profiles.read_text(encoding="utf-8")).get("base") is not None)
            ck("原子写无 .tmp 残留", not leftovers(), str(leftovers()))

            # 2) 保存配置失败 → 脚本回滚
            def broken_save(path, payload):
                raise OSError("模拟磁盘写入失败")

            app._save_json = broken_save
            try:
                try:
                    app.cmd_profile_import(write_cfg("bad.json", "parser_a", code_b, "new"))
                    ck("保存失败时抛异常", False, "未抛异常")
                except OSError:
                    ck("保存失败时抛异常", True)
            finally:
                del app._save_json
            ck("保存失败时已有脚本回滚到原内容",
               (script_dir / "parser_a.py").read_text(encoding="utf-8") == code_a,
               (script_dir / "parser_a.py").read_text(encoding="utf-8")[:60])
            saved = json.loads(profiles.read_text(encoding="utf-8"))
            ck("保存失败时会话配置未被污染", "new" not in saved and "base" in saved, str(saved))
            ck("回滚后无 .tmp 残留", not leftovers(), str(leftovers()))

            # 3) 新脚本 + 保存失败 → 新脚本被删除
            app._save_json = broken_save
            try:
                try:
                    app.cmd_profile_import(write_cfg("bad2.json", "brand_new", code_b, "new2"))
                except OSError:
                    pass
            finally:
                del app._save_json
            ck("新建脚本在失败后回滚删除", not (script_dir / "brand_new.py").exists())

            # 4) Windows 保留名
            for reserved in ("CON", "com1", "LPT9", "nul.py"):
                try:
                    app.cmd_profile_import(write_cfg("res.json", reserved, code_a))
                    ck(f"保留名 {reserved} 被拒", False)
                except ValueError as exc:
                    ck(f"保留名 {reserved} 被拒", "保留" in str(exc), str(exc))

            # 5) 超大脚本 / 超大配置
            try:
                app.cmd_profile_import(write_cfg("bigscript.json", "big", "x" * (appmod.MAX_SCRIPT_BYTES + 1)))
                ck("超大脚本被拒", False)
            except ValueError as exc:
                ck("超大脚本被拒", "脚本超过" in str(exc), str(exc))
            ck("超大脚本未落盘", not (script_dir / "big.py").exists())

            big_cfg = tmp / "bigcfg.json"
            big_cfg.write_text(json.dumps({"_name": "huge", "pad": "y" * (appmod.MAX_PROFILE_BYTES + 1)}),
                               encoding="utf-8")
            try:
                app.cmd_profile_import(str(big_cfg))
                ck("超大配置被拒", False)
            except ValueError as exc:
                ck("超大配置被拒", "配置文件超过" in str(exc), str(exc))

            # 6) 中文/空格脚本名仍合法
            out = app.cmd_profile_import(write_cfg("cn.json", "解析器 测试", code_a, "cn"))
            ck("中文与空格脚本名仍可导入", out.get("script_installed") is True
               and (script_dir / "解析器 测试.py").exists())

        finally:
            appmod.SCRIPT_DIR, appmod.PROFILES_FILE = old_script, old_profiles

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, extra in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f"  {extra}" if extra and not ok else ""))
    print(f"\n{len(checks)} checks, {passed} passed, {len(checks) - passed} failed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
