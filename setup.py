#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ctxsync 一键安装（新电脑部署入口）

用法（在本目录下执行）：
    python setup.py              完整安装：复制文件 + 加入 PATH + 注册 MCP/钩子
    python setup.py --dry-run    只看会做什么，不写任何东西
    python setup.py --target DIR 安装到指定目录（默认 ~/.ctxsync）

前置条件：本机装有 Python 3.10+（只需标准库，无需 pip install 任何东西）。
装完后：新开一个终端（让新 PATH 生效），到项目目录里跑 `ctx init`。
"""
from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

# 分发清单：缺一个功能就断一条链，装之前先验齐
FILES = [
    "ctxsync.py",    # 会话解析 + ctx init/scan/sync
    "memd.py",       # 共享记忆库 + MCP server + 钩子 + mem_log
    "worklog.py",    # 工作日志 HTML 生成 + SMTP 发邮件
    "tokens.py",     # 当日各工具 Token 用量统计
    "install_mcp.py",  # 注册进 Claude/Codex/Cursor 配置
    "ctx.bat", "ctx",      # cmd / bash 入口
    "mem.bat", "mem",      # cmd / bash 入口
    "README.md",
    "sample-BRIEF.md",
]

STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")


def check_python() -> None:
    if sys.version_info < (3, 10):
        print(f"✗ 需要 Python 3.10+，当前是 {sys.version.split()[0]}")
        print("  ctxsync.py 用了 `str | None` 这类新式类型标注，低版本解释器无法导入。")
        sys.exit(1)


def copy_files(target: Path, dry: bool) -> None:
    missing = [f for f in FILES if not (HERE / f).exists()]
    if missing:
        print(f"✗ 安装包不完整，缺少：{', '.join(missing)}")
        print("  请从原机器完整拷贝整个 ctxsync 目录后再执行。")
        sys.exit(1)
    if not dry:
        target.mkdir(parents=True, exist_ok=True)
        for f in FILES:
            shutil.copy2(HERE / f, target / f)
        # 复制完立刻验证能编译，防止 U 盘/网络传输截断
        import py_compile
        for f in ("ctxsync.py", "memd.py", "install_mcp.py"):
            try:
                py_compile.compile(str(target / f), doraise=True)
            except py_compile.PyCompileError as e:
                print(f"✗ {f} 复制后无法编译（文件可能损坏）：{e}")
                sys.exit(1)
    print(f"  + 复制 {len(FILES)} 个文件 → {target}（已通过编译校验）" if not dry
          else f"  + 将复制 {len(FILES)} 个文件 → {target}")


def add_to_path(target: Path, dry: bool) -> None:
    """写入用户级 PATH（HKCU\\Environment），并广播让新开的终端立刻生效。"""
    if os.name != "nt":
        print("  ! 非 Windows：请手动把上面目录加入 PATH（~/.bashrc 等）")
        return
    import winreg
    dir_str = str(target)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_READ | winreg.KEY_WRITE) as k:
        try:
            old, typ = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            old, typ = "", winreg.REG_EXPAND_SZ
        items = [x for x in old.split(";") if x]
        if any(x.lower() == dir_str.lower() for x in items):
            print(f"  = PATH 已包含 {dir_str}")
        else:
            new = ";".join(items + [dir_str])
            if len(new) >= 2047:
                print("  ! 用户 PATH 已接近上限，未能追加；请手动添加：")
                print(f"    {dir_str}")
                return
            if not dry:
                winreg.SetValueEx(k, "Path", 0, typ or winreg.REG_EXPAND_SZ, new)
                print(f"  + 已加入用户 PATH：{dir_str}")
            else:
                print(f"  + 将加入用户 PATH：{dir_str}")
    if not dry:
        # 广播 WM_SETTINGCHANGE，新开的资源管理器/终端不必等注销就能读到
        try:
            HWND_BROADCAST, WM_SETTINGCHANGE = 0xFFFF, 0x001A
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", 0x0002, 3000, None)
        except Exception:
            pass  # 广播失败只影响"立即生效"，注销重登后一定生效


def register_mcp(target: Path, dry: bool) -> None:
    print("\n[Claude Code / Codex]", flush=True)
    cmd = [sys.executable, str(target / "install_mcp.py")] + (["--dry-run"] if dry else [])
    r = subprocess.run(cmd)
    if r.returncode != 0:
        print("  ! install_mcp.py 执行失败，可稍后手动运行：")
        print(f'    "{sys.executable}" "{target / "install_mcp.py"}"')


def main() -> int:
    # GBK 控制台容错：✓/✗ 等符号编不了码时降级为 ?，不让安装器崩掉
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="setup", description="ctxsync 一键安装")
    ap.add_argument("--target", default=str(Path.home() / ".ctxsync"),
                    help="安装目录（默认 ~/.ctxsync）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    target = Path(a.target).expanduser().resolve()

    print("ctxsync 安装器\n")
    check_python()
    print(f"python : {sys.executable}（{sys.version.split()[0]}）")
    print(f"目标   : {target}"
          f"{'（预览，不写入）' if a.dry_run else ''}\n")

    print("[1/3] 复制文件")
    copy_files(target, a.dry_run)
    print("\n[2/3] 加入用户 PATH")
    add_to_path(target, a.dry_run)
    print("\n[3/3] 注册 MCP 与钩子（带备份，可重复执行）")
    register_mcp(target, a.dry_run)

    print(f"""
装完了。接下来：

  1. 新开一个终端（旧窗口读不到新 PATH），验证：ctx --help
  2. 到要用项目里跑一次：  ctx init
     （换电脑第一次建议全量建库：  mem index --all ）
  3. ZCode 在图形界面手动加 MCP：
       命令: {sys.executable}
       参数: {target / 'memd.py'} mcp

记忆库位置 ~/.ctxmem/memory.db 按项目路径隔离，
换电脑后项目路径一致即可无缝接上；不一致就当新项目重新 init。
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
