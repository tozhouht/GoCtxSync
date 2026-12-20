#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
install_mcp - 一键把 ctxmem 注册进 Claude Code / Codex（带备份，可 --dry-run 预览）

  python install_mcp.py --dry-run   只看会改什么
  python install_mcp.py             实际写入

会做这些事：
  1. ~/.claude.json          → mcpServers.ctxmem + SessionStart/SessionEnd 钩子
  2. ~/.codex/config.toml    → [mcp_servers.ctxmem] 块（不动 notify）
  3. ~/.cursor/mcp.json      → mcpServers.ctxmem（Cursor 全局 MCP）
  4. ~/.zcode/cli/config.json → mcp.servers.ctxmem（ZCode 用户级 MCP）
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
MEMD = HERE / "memd.py"
PY = sys.executable
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")

CLAUDE_JSON = HOME / ".claude.json"
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
CODEX_TOML = HOME / ".codex" / "config.toml"

# 备选解释器：按顺序尝试（路径稳定、启动快者优先）
FALLBACK_PY = [
    r"D:\anaconda3\python.exe",
    r"C:\ProgramData\anaconda3\python.exe",
    r"C:\Python313\python.exe",
]


def healthy(p: str) -> tuple[bool, str]:
    """真要跑一下：能 import sqlite3 且 stderr 干净才算健康。"""
    if not p or not Path(p).exists():
        return False, "文件不存在"
    try:
        r = subprocess.run([p, "-c", "import sqlite3, json"], capture_output=True, timeout=15)
    except Exception as e:
        return False, f"启动失败: {e}"
    if r.returncode != 0:
        return False, "退出码非 0"
    if r.stderr.strip():
        return False, "启动时有 stderr 噪音（环境损坏）"
    return True, "ok"


def existing_python() -> str | None:
    try:
        d = json.loads(CLAUDE_JSON.read_text(encoding="utf-8"))
        return (d.get("mcpServers", {}).get("ctxmem") or {}).get("command")
    except Exception:
        return None


def is_embedded(p: str) -> bool:
    """装在别的工具内部环境里的解释器：能用，但随时可能被那个工具升级/清理掉。"""
    s = str(p).lower()
    return any(k in s for k in ("\\venv\\", "\\env\\", "hermes-agent", "\\.workbuddy\\binaries\\"))


def pick_python(verbose: bool = True) -> str:
    """优先用独立安装的 python：现有配置可用就沿用，否则自动降级，避免把路径写坏。"""
    cands: list[tuple[str, str]] = []
    ex = existing_python()
    if ex:
        cands.append((ex, "现有配置"))
    cands.append((sys.executable, "当前解释器"))
    cands += [(p, "备选") for p in FALLBACK_PY]

    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []
    for p, why in cands:
        if not p or p.lower() in seen:
            continue
        seen.add(p.lower())
        ordered.append((p, why))
    # 稳定排序：独立安装的 python 排前面，venv / 工具内嵌的排后面
    ordered.sort(key=lambda x: is_embedded(x[0]))

    for p, why in ordered:
        ok, msg = healthy(p)
        if verbose:
            tag = "（内嵌环境）" if is_embedded(p) else ""
            print(f"  检查 {p} {tag or '（' + why + '）'} → {'可用' if ok else msg}")
        if ok:
            return str(Path(p))
    return sys.executable


def backup(p: Path) -> None:
    if p.exists():
        shutil.copy2(p, p.with_suffix(p.suffix + f".bak-{STAMP}"))


def install_claude(dry: bool) -> list[str]:
    log: list[str] = []
    if not CLAUDE_JSON.exists():
        log.append(f"! 找不到 {CLAUDE_JSON}，跳过（先跑一次 claude 生成配置）")
        return log
    data = json.loads(CLAUDE_JSON.read_text(encoding="utf-8"))

    servers = data.setdefault("mcpServers", {})
    want = {"type": "stdio", "command": PY, "args": [str(MEMD), "mcp"]}
    old = servers.get("ctxmem")
    if old != want:
        servers["ctxmem"] = want
        log.append("  ~ mcpServers.ctxmem 已更新 python 路径" if old
                   else "  + mcpServers.ctxmem")
    else:
        log.append("  = mcpServers.ctxmem 已存在且一致")

    # 兼容旧版本：早先我们把 hooks 写进了 ~/.claude.json，Claude Code 并不读这里，
    # 现在移到 ~/.claude/settings.json（见 install_claude_hooks），这里清理掉。
    if "hooks" in data:
        cleaned = {k: v for k, v in data["hooks"].items()
                   if not any("memd.py" in (h.get("command") or "")
                              for g in v for h in g.get("hooks", []))}
        if cleaned != data["hooks"]:
            if cleaned:
                data["hooks"] = cleaned
            else:
                data.pop("hooks")
            log.append("  - 移除误放在此处的 hooks（已迁到 settings.json）")

    if dry:
        return log
    backup(CLAUDE_JSON)
    CLAUDE_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.append(f"  ✔ 已写入（备份 .bak-{STAMP}）")
    return log


def install_claude_hooks(dry: bool) -> list[str]:
    """钩子必须写在 ~/.claude/settings.json，写在 ~/.claude.json 不会被执行。"""
    log: list[str] = []
    if not CLAUDE_SETTINGS.exists():
        log.append(f"! 找不到 {CLAUDE_SETTINGS}，跳过")
        return log
    data = json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8"))
    hooks = data.setdefault("hooks", {})
    for ev, cmd in (("SessionStart", f'"{PY}" "{MEMD}" hook start'),
                    ("SessionEnd", f'"{PY}" "{MEMD}" hook end')):
        groups = hooks.setdefault(ev, [])
        hit = next((h for g in groups for h in g.get("hooks", [])
                    if "memd.py" in (h.get("command") or "")), None)
        if hit:
            if hit.get("command") != cmd:
                hit["command"] = cmd
                log.append(f"  ~ hooks.{ev} 已更新 python 路径")
            else:
                log.append(f"  = hooks.{ev} 已存在且一致")
            continue
        # 不写 matcher 键 = 匹配该事件的全部触发原因
        groups.append({"hooks": [{"type": "command", "command": cmd}]})
        log.append(f"  + hooks.{ev}")
    if dry:
        return log
    backup(CLAUDE_SETTINGS)
    CLAUDE_SETTINGS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.append(f"  ✔ 已写入（备份 .bak-{STAMP}）")
    return log


def _swap_block(txt: str, header: str, block: list[str]) -> tuple[str, str]:
    """按行替换 TOML 表：找到 header，吃掉它后面的键值行，直到下一个表头。
    返回 (新文本, 动作) —— 动作为 '+' 追加 / '~' 替换 / '=' 一致。"""
    lines = txt.splitlines()
    out: list[str] = []
    i, n = 0, len(lines)
    found = False
    old_block: list[str] = []
    while i < n:
        if lines[i].strip() == header:
            found = True
            old_block = [lines[i]]
            i += 1
            while i < n and not lines[i].lstrip().startswith("["):
                old_block.append(lines[i])
                i += 1
            out.extend(block)
            continue
        out.append(lines[i])
        i += 1
    if not found:
        body = out[:]
        while body and not body[-1].strip():
            body.pop()
        return "\n".join(body + [""] + block) + "\n", "+"
    new = "\n".join(out) + "\n"
    act = "=" if [x.strip() for x in old_block] == [x.strip() for x in block] else "~"
    return new, act


def install_codex(dry: bool) -> list[str]:
    log: list[str] = []
    if not CODEX_TOML.exists():
        log.append(f"! 找不到 {CODEX_TOML}，跳过")
        return log
    txt = CODEX_TOML.read_text(encoding="utf-8", errors="replace")
    # 注意：不要写 type = "stdio"。Codex 0.166 不认识这个键，会在日志里报
    # "unrecognized configuration setting ... is ignored"，直接省略即可。
    block = ["[mcp_servers.ctxmem]",
             f"command = {json.dumps(PY)}",
             f"args = [{json.dumps(str(MEMD))}, \"mcp\"]"]
    new, act = _swap_block(txt, "[mcp_servers.ctxmem]", block)
    log.append({"+" : "  + 追加 [mcp_servers.ctxmem]",
                "~" : "  ~ [mcp_servers.ctxmem] 已更新",
                "=" : "  = [mcp_servers.ctxmem] 已存在且一致"}[act])
    if act == "=" or dry:
        return log
    backup(CODEX_TOML)
    CODEX_TOML.write_text(new, encoding="utf-8")
    log.append(f"  ✔ 已写入（备份 .bak-{STAMP}）")
    return log


def install_cursor(dry: bool) -> list[str]:
    """Cursor 的全局 MCP 配置在 ~/.cursor/mcp.json（不是项目里的 .cursor/rules）。
    格式与 Claude 相同，但 Cursor 不认 type 字段，只留 command/args。"""
    log: list[str] = []
    cfg = HOME / ".cursor" / "mcp.json"
    data: dict = {}
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8") or "{}")
        except Exception as e:
            log.append(f"  ! {cfg} 不是合法 JSON（{e}），跳过，请手动添加")
            return log
    servers = data.setdefault("mcpServers", {})
    want = {"command": PY, "args": [str(MEMD), "mcp"]}
    old = servers.get("ctxmem")
    if old != want:
        servers["ctxmem"] = want
        log.append("  ~ mcpServers.ctxmem 已更新" if old else "  + mcpServers.ctxmem")
    else:
        log.append("  = mcpServers.ctxmem 已存在且一致")
        return log
    if dry:
        return log
    if cfg.exists():
        backup(cfg)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.append(f"  ✔ 已写入 {cfg}（改完重启 Cursor）")
    return log


def install_zcode(dry: bool) -> list[str]:
    """ZCode 用户级 MCP 配置在 ~/.zcode/cli/config.json 的 mcp.servers。
    这是从 ZCode 安装包内的 mcp-sync 实现确认的路径（不是 ~/.zcode/v2/config.json）。
    server 条目用标准 stdio 格式：{command, args}。"""
    log: list[str] = []
    cfg = HOME / ".zcode" / "cli" / "config.json"
    data: dict = {}
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8") or "{}")
        except Exception as e:
            log.append(f"  ! {cfg} 不是合法 JSON（{e}），跳过，请手动添加")
            return log
    servers = data.setdefault("mcp", {}).setdefault("servers", {})
    want = {"command": PY, "args": [str(MEMD), "mcp"]}
    old = servers.get("ctxmem")
    if old != want:
        servers["ctxmem"] = want
        log.append("  ~ mcp.servers.ctxmem 已更新" if old else "  + mcp.servers.ctxmem")
    else:
        log.append("  = mcp.servers.ctxmem 已存在且一致")
        return log
    if dry:
        return log
    if cfg.exists():
        backup(cfg)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.append(f"  ✔ 已写入 {cfg}（改完重启 ZCode）")
    return log


def main() -> int:
    global PY
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--python", default=None,
                    help="指定写进配置的 python.exe 路径（默认用当前解释器）")
    a = ap.parse_args()
    if a.python:
        PY = str(Path(a.python))  # 统一成 Windows 反斜杠形式
    else:
        PY = pick_python(verbose=not a.dry_run or True)
    print(f"python : {PY}\nmemd   : {MEMD}\n模式   : {'预览' if a.dry_run else '写入'}\n")
    print("[Claude Code]")
    for x in install_claude(a.dry_run):
        print(x)
    print("  · hooks: ~/.claude/settings.json")
    for x in install_claude_hooks(a.dry_run):
        print(x)
    print("\n[Codex]")
    for x in install_codex(a.dry_run):
        print(x)
    print("\n[Cursor]")
    for x in install_cursor(a.dry_run):
        print(x)
    print("\n[ZCode]")
    for x in install_zcode(a.dry_run):
        print(x)
    print("\n装完重启对应工具生效。Codex/ZCode 没有 SessionStart 钩子，"
          "建议在 AGENTS.md 里加一句：开工先用 mem_brief 读交接简报。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
