#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ctxsync - 跨 AI 编程工具上下文同步器

从 claude / codex / zcode 各自的会话存储里抽取「可移交的上下文」，
蒸馏成项目内 .ai/ 下的可读文件，任意工具启动时读 AGENTS.md 就能接上。

用法:
  python ctxsync.py init  [--project .] [--force]      建 .ai/ 骨架 + AGENTS.md + 各工具适配文件
  python ctxsync.py scan  [--project .] [--days 14]    只列出能读到的会话，不写盘
  python ctxsync.py sync  [--project .] [--days 14] [--max 8] [--out DIR]
  python ctxsync.py hook  --tool claude|codex|zcode     供各工具钩子调用(从 stdin/argv 取 cwd)
  python ctxsync.py hooks --print                       打印各工具的钩子配置片段
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CLAUDE_DIR = HOME / ".claude" / "projects"
CODEX_DIR = HOME / ".codex" / "sessions"
ZCODE_DB = HOME / ".zcode" / "cli" / "db" / "db.sqlite"

NOISE = (
    "The TodoWrite tool hasn't been used",
    "The TodoWrite tool has not been used",
    "Tool ran without output",
    "[Request interrupted",
    "<system-reminder>",
    "Caveat: The messages below",
    "<command-name>",
)

FILE_TOOLS = {
    "Edit", "Write", "MultiEdit", "NotebookEdit", "str_replace_editor",
    "apply_patch", "edit_file", "write_file", "create_file",
    "write", "edit", "patch", "create", "replace",
}
CMD_TOOLS = {"Bash", "bash", "shell", "run_command", "exec_command"}


def _enc(p: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def norm_path(p: str | Path) -> str:
    s = str(p).replace("\\", "/").rstrip("/")
    s = re.sub(r"/+", "/", s)
    return s.lower()


def short(s: str, n: int = 240) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def valid_path(p: str) -> bool:
    p = (p or "").strip().strip("\"'`,;")
    return len(p) > 6 and ("/" in p or "\\" in p) and not p.endswith((":", "/", "\\"))


def ts_of(ms: float) -> str:
    return datetime.fromtimestamp(ms).strftime("%Y-%m-%d %H:%M")


@dataclass
class Session:
    tool: str
    sid: str
    mtime: float
    cwd: str = ""
    starter: str = ""
    last_user: str = ""
    final_say: str = ""
    files: Counter = field(default_factory=Counter)
    commands: list = field(default_factory=list)
    todos: list = field(default_factory=list)
    turns: int = 0

    def score(self) -> int:
        return self.turns * 2 + len(self.files) + len(self.commands)


# --------------------------------------------------------------------------
# claude code: ~/.claude/projects/<encoded-cwd>/<session>.jsonl
# --------------------------------------------------------------------------
def _claude_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def parse_claude(path: Path) -> Session | None:
    s = Session("claude", path.stem, path.stat().st_mtime)
    users: list[str] = []
    try:
        for line in path.open(encoding="utf-8", errors="replace"):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            s.cwd = s.cwd or d.get("cwd") or ""
            t = d.get("type")
            if t == "user" and not d.get("isMeta"):
                txt = _claude_text((d.get("message") or {}).get("content"))
                txt = txt.strip()
                if (txt and not txt.startswith("<") and "tool_result" not in txt[:30]
                        and not any(n in txt[:120] for n in NOISE)):
                    users.append(txt)
                    s.turns += 1
            elif t == "assistant":
                msg = d.get("message") or {}
                txt = _claude_text(msg.get("content")).strip()
                if txt:
                    s.final_say = txt
                for b in msg.get("content") or []:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    name, inp = b.get("name", ""), b.get("input") or {}
                    if name in FILE_TOOLS:
                        fp = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
                        if fp:
                            s.files[fp] += 1
                    elif name in CMD_TOOLS:
                        c = inp.get("command")
                        if isinstance(c, str) and c.strip():
                            s.commands.append(short(c, 120))
                    elif name in ("TodoWrite", "todo_write"):
                        s.todos = [f"[{x.get('status','?')}] {x.get('content','')}"
                                   for x in inp.get("todos") or [] if isinstance(x, dict)]
    except OSError:
        return None
    if not users:
        return None
    s.starter, s.last_user = users[0], users[-1]
    return s


def find_claude(project: str) -> list[Session]:
    if not CLAUDE_DIR.exists():
        return []
    want = norm_path(project)
    out: list[Session] = []
    dirs = [CLAUDE_DIR / _enc(project)]
    if not dirs[0].exists():
        dirs = [d for d in CLAUDE_DIR.iterdir() if d.is_dir()]
    for d in dirs:
        for f in d.glob("*.jsonl"):
            s = parse_claude(f)
            if s and (norm_path(s.cwd) == want if s.cwd else True):
                out.append(s)
    return out


# --------------------------------------------------------------------------
# codex: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
# --------------------------------------------------------------------------
def parse_codex(path: Path) -> Session | None:
    s = Session("codex", path.stem, path.stat().st_mtime)
    users: list[str] = []
    try:
        for line in path.open(encoding="utf-8", errors="replace"):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            t, pl = d.get("type"), d.get("payload") or {}
            if t == "session_meta":
                s.cwd = pl.get("cwd") or s.cwd
            elif t == "response_item" and pl.get("type") == "message":
                role = pl.get("role")
                txt = "".join(c.get("text", "") for c in pl.get("content") or []
                              if isinstance(c, dict)).strip()
                injected = (txt.startswith("<") or txt.startswith("# AGENTS.md")
                            or "<INSTRUCTIONS>" in txt[:400] or "environment_context" in txt[:100])
                if (role == "user" and txt and not injected
                        and not any(n in txt[:120] for n in NOISE)):
                    users.append(txt)
                    s.turns += 1
                elif role == "assistant" and txt:
                    s.final_say = txt
            elif t == "response_item" and pl.get("type") in (
                    "function_call", "custom_tool_call", "local_shell_call"):
                name = pl.get("name") or ""
                raw = pl.get("arguments") or pl.get("input") or ""
                if isinstance(raw, dict):
                    raw = json.dumps(raw, ensure_ascii=False)
                if not isinstance(raw, str) or not raw:
                    continue
                unesc = raw.replace("\\\\", "\\")
                for m in re.finditer(r"\*\*\* (?:Update|Add|Delete) File: ([^\n\"\\]+)", unesc):
                    if valid_path(m.group(1)):
                        s.files[m.group(1).strip()] += 1
                for m in re.finditer(r"(?:file_path|filePath|target_file)\"?\s*[:=]\s*\"([^\"]+)\"", raw):
                    if valid_path(m.group(1)):
                        s.files[m.group(1)] += 1
                if name in CMD_TOOLS or name in ("exec", "shell", "js"):
                    for pat in (r"cmd\s*:\s*[\"']([^\"'\n]{3,160})",
                                r"command\"?\s*[:=]\s*[\"']([^\"'\n]{3,160})"):
                        for m in re.finditer(pat, unesc):
                            s.commands.append(short(m.group(1), 120))
    except OSError:
        return None
    if not users:
        return None
    s.starter, s.last_user = users[0], users[-1]
    return s


def find_codex(project: str) -> list[Session]:
    if not CODEX_DIR.exists():
        return []
    want = norm_path(project)
    out: list[Session] = []
    for f in CODEX_DIR.rglob("rollout-*.jsonl"):
        if not f.is_file():
            continue
        head = ""
        try:
            with f.open(encoding="utf-8", errors="replace") as fh:
                head = fh.readline()
        except OSError:
            continue
        try:
            cwd = (json.loads(head).get("payload") or {}).get("cwd", "")
        except Exception:
            cwd = ""
        if want not in norm_path(cwd) and want not in norm_path(head):
            continue
        s = parse_codex(f)
        if s:
            out.append(s)
    return out


# --------------------------------------------------------------------------
# zcode: ~/.zcode/cli/db/db.sqlite (session / message / part / todo)
# --------------------------------------------------------------------------
def _zcode_one(con, sid: str, cwd: str, mtime: float) -> Session | None:
    s = Session("zcode", sid, mtime, cwd=cwd)
    users: list[str] = []
    for p in con.execute(
        "select pa.data as pd, m.data as md from part pa "
        "join message m on m.id = pa.message_id "
        "where pa.session_id = ? order by pa.sequence", (sid,)):
        try:
            po, mo = json.loads(p["pd"] or "{}"), json.loads(p["md"] or "{}")
        except Exception:
            continue
        role, pt = mo.get("role"), po.get("type")
        if pt == "text":
            txt = (po.get("text") or "").strip()
            if (role == "user" and txt and not txt.startswith("<")
                    and not any(n in txt[:120] for n in NOISE)):
                users.append(txt)
                s.turns += 1
            elif role == "assistant" and txt:
                s.final_say = txt
        elif pt == "tool":
            name = po.get("tool") or ""
            inp = ((po.get("state") or {}).get("input") or {})
            if name in FILE_TOOLS:
                fp = (inp.get("filePath") or inp.get("file_path")
                      or inp.get("path") or inp.get("target_file"))
                if fp:
                    s.files[fp] += 1
            elif name in CMD_TOOLS:
                c = inp.get("command")
                if isinstance(c, str):
                    s.commands.append(short(c, 120))
    for t in con.execute("select content, status from todo where session_id=?", (sid,)):
        s.todos.append(f"[{t['status']}] {t['content']}")
    if not users:
        return None
    s.starter, s.last_user = users[0], users[-1]
    return s


def zcode_rows(project: str | None = None, since_ms: int = 0) -> list[tuple[str, str, float]]:
    """只查 session 表，代价极小。返回 [(sid, directory, mtime)]。"""
    if not ZCODE_DB.exists():
        return []
    out: list[tuple[str, str, float]] = []
    try:
        con = sqlite3.connect(f"file:{ZCODE_DB.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "select id, directory, time_created, time_updated from session "
            "where parent_id is null and (time_deleted is null or time_deleted=0)"
            " and cast(time_updated as integer) > ?", (int(since_ms),)).fetchall()
        con.close()
        want = norm_path(project) if project else None
        for r in rows:
            if want:
                d = norm_path(r["directory"] or "")
                # 项目根的会话 + 子目录里开的会话（ZCode 常在子目录开）
                if d != want and not d.startswith(want + "/"):
                    continue
            out.append((r["id"], r["directory"] or "",
                        (int(r["time_updated"] or r["time_created"] or 0)) / 1000.0))
    except Exception as e:
        print(f"  ! zcode 读取失败: {e}", file=sys.stderr)
    return out


def parse_zcode_sid(sid: str, cwd: str = "", mtime: float = 0.0) -> Session | None:
    """按 sid 解析单个 zcode 会话（避免整目录重复扫描）。"""
    if not ZCODE_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{ZCODE_DB.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        r = con.execute("select directory, time_created, time_updated from session where id=?",
                        (sid,)).fetchone()
        if r:
            cwd = cwd or (r["directory"] or "")
            mtime = mtime or (int(r["time_updated"] or r["time_created"] or 0)) / 1000.0
        s = _zcode_one(con, sid, cwd, mtime)
        con.close()
        return s
    except Exception as e:
        print(f"  ! zcode 解析失败 {sid}: {e}", file=sys.stderr)
        return None


def find_zcode(project: str) -> list[Session]:
    return [s for sid, d, mt in zcode_rows(project) if (s := parse_zcode_sid(sid, d, mt))]


# --------------------------------------------------------------------------
# 蒸馏与渲染
# --------------------------------------------------------------------------
def render_session(s: Session, project: str) -> str:
    files = list(s.files.items())[:12]
    cmds = list(dict.fromkeys(s.commands))[:12]
    L = [
        f"### {ts_of(s.mtime)} · `{s.tool}` · {s.turns} 轮 · sid `{s.sid[:18]}`",
        "",
        f"- **起点意图**：{short(s.starter, 300)}",
    ]
    if s.last_user and s.last_user != s.starter:
        L.append(f"- **最后一次要求**：{short(s.last_user, 300)}")
    if s.final_say:
        L.append(f"- **工具自述收尾**：{short(s.final_say, 400)}")
    if files:
        L.append("- **动过的文件**：" + "、".join(f"`{p}`" for p, _ in files))
    if cmds:
        L.append("- **跑过的命令**：" + "；".join(f"`{c}`" for c in cmds[:8]))
    if s.todos:
        L.append("- **待办**：" + " / ".join(s.todos[:8]))
    return "\n".join(L) + "\n"


def git_info(project: Path) -> str:
    def run(*a):
        try:
            return subprocess.run(["git", *a], cwd=project, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=8).stdout.strip()
        except Exception:
            return ""
    if not run("rev-parse", "--git-dir"):
        return ""
    branch = run("rev-parse", "--abbrev-ref", "HEAD")
    dirty = run("status", "--porcelain").splitlines()
    log = run("log", "--oneline", "-5")
    L = [f"- 分支：`{branch}`　未提交改动：{len(dirty)} 个文件"]
    if dirty:
        L.append("- 改动中：" + "、".join(f"`{d[3:]}`" for d in dirty[:10]))
    if log:
        L.append("- 最近提交：\n" + "\n".join(f"  - {x}" for x in log.splitlines()))
    return "\n".join(L)


def build_brief(project: Path, sessions: list[Session]) -> str:
    sessions = sorted(sessions, key=lambda s: s.mtime, reverse=True)
    seen: set[str] = set()
    picked: list[Session] = []
    for s in sessions:  # 同一工具连续会话去重，保留最新
        if s.tool in seen and len(picked) >= 3:
            continue
        seen.add(s.tool)
        picked.append(s)
    head = [
        "# 跨工具会话简报（ctxsync 自动生成，勿手改）",
        "",
        f"> 生成于 {datetime.now():%Y-%m-%d %H:%M}　项目 `{project}`　"
        f"来源：{', '.join(sorted({s.tool for s in picked})) or '无'}",
        "",
        "## 仓库现状",
        "",
        git_info(project) or "- （非 git 仓库或 git 不可用）",
        "",
        "## 其他工具最近在做什么",
        "",
    ]
    body = [render_session(s, str(project)) for s in picked[:8]]
    tail = [
        "## 接力须知",
        "",
        "- 上面是**别的工具**的会话蒸馏，不是你的历史。开始干活前先读 "
        "`.ai/STATE.md` 与 `.ai/DECISIONS.md`。",
        "- 不要重复已经做过的事；不确定的，先用 git 看 diff 和最近提交。",
        "- 收工前更新 `.ai/STATE.md`，跨工具要交接的信息必须落盘。",
    ]
    return "\n".join(head + body + tail) + "\n"


# --------------------------------------------------------------------------
# init
# --------------------------------------------------------------------------
BLOCK_BEGIN = "<!-- ctxsync:begin"
BLOCK_END = "<!-- ctxsync:end -->"

# 受管段落：重跑 init 只更新这一段，不碰 AGENTS.md 里原有的其它内容。
# 之所以要分段管理：很多项目本来就有自己的 AGENTS.md（CodeGraph、既有规范等），
# 早先的实现遇到已存在的文件直接跳过，结果最关键的第 0 步永远进不去。
AGENTS_BLOCK = """<!-- ctxsync:begin —— 本段由 ctx init 维护，重跑只更新这里，其余内容不动 -->
## 第 0 步（每次开工第一件事）

**当用户说「读取交接简报」（或类似说法，如"看一下交接简报"、"调 mem_brief"）时，调用 MCP 工具 `mem_brief`**（服务名 `ctxmem`），参数 `{"project": "<本项目绝对路径>"}`。
它会一次返回所有工具最近做过什么、改过哪些文件、定了哪些方案——比逐个读文件更全、更新。

> 如果当前环境里没有 `mem_brief` 这个工具，说明 MCP 还没装好，那就按下面的顺序读文件。

**当用户说「生成工作日志」「把工作日志发到 <邮箱>」「发工作日志」之类的话时，调用 MCP 工具 `mem_log`**（服务名 `ctxmem`），参数 `{"project": "<本项目绝对路径>", "to": "<邮箱，用户没说就不传>"}`。这个工具会真正生成 HTML 并通过 SMTP 发邮件——不要自己手写日志文本代替它，也不要说"无法发送"。

## 开工前必读（按顺序，读完再动手）

1. `.ai/STATE.md` — 当前阶段、进行中的任务、下一步、阻塞点
2. `.ai/BRIEF.md` — 其他工具最近的会话蒸馏（自动生成，只读）
3. `.ai/DECISIONS.md` — 已定方案及理由（避免推翻既定设计）
4. `.ai/GOTCHAS.md` — 踩过的坑、环境陷阱、不能碰的东西

## 收工前必做

- 更新 `.ai/STATE.md`：做完了什么、改到哪、下一步是什么、卡在哪
- 有新方案选择 → 追加一条到 `.ai/DECISIONS.md`（格式见文件内说明）
- 踩了新坑 → 追加到 `.ai/GOTCHAS.md`
- 做了关键决策 → 调 `mem_commit`（kind 用 decision/gotcha/state）记一笔，其他工具立刻能看到
- 写完再切工具；切之前执行 `ctx sync` 让其他工具能看到这次会话

## 交接原则

- **会话里聊定的东西，不落盘就等于没发生。**
- 只写结论和理由，不要抄工具日志。
- 不确定上一轮干了什么，看 `git log` / `git diff`，别看记忆文件猜。
<!-- ctxsync:end -->"""

AGENTS_TMPL = """# 项目上下文（跨工具唯一真源）

本项目会用多个 AI 编程工具（Claude Code / Codex / ZCode / Cursor …）交替开发。
**所有工具共用下面这套上下文协议，不要依赖任何单个工具的会话历史。**

""" + AGENTS_BLOCK + """

## 工程约定

<!-- 在这里写：技术栈、目录职责、构建/测试/运行命令、代码风格、禁止事项 -->

- 构建：
- 测试：
- 运行：
- 禁止：
"""

STATE_TMPL = """# 当前状态

> 最后更新：{date}　更新者：（工具名）

## 阶段

（例如：v0.3 支付回调对接）

## 进行中

- [ ]

## 下一步

1.

## 阻塞 / 待确认

-

## 本次会话要点

-
"""

DECISIONS_TMPL = """# 决策记录

> 一条一个决策，只记「选了什么 + 为什么 + 放弃了什么」。
> 新工具接手时以此为准，不要凭偏好推翻。

## 模板

### YYYY-MM-DD 决策标题
- 背景：
- 选择：
- 放弃的方案及原因：
- 影响范围：
"""

GOTCHAS_TMPL = """# 踩坑记录

> 环境陷阱、诡异报错、不能碰的文件。每条一行，注明触发条件。

- （示例）`pnpm install` 前必须先删 `node_modules/.cache`，否则 EPERM
"""

ADAPTERS = {
    "CLAUDE.md": "<!-- ctxsync -->\n@AGENTS.md\n",
    "GEMINI.md": "<!-- ctxsync -->\n本项目的全部协作约定与上下文协议定义在 `AGENTS.md`，开工前请先完整读取该文件及其引用的 `.ai/` 目录。\n",
    "QODER.md": "<!-- ctxsync -->\n本项目的全部协作约定与上下文协议定义在 `AGENTS.md`，开工前请先完整读取该文件及其引用的 `.ai/` 目录。\n",
    ".cursor/rules/context.mdc": "---\ndescription: 项目跨工具上下文协议\nglobs:\nalwaysApply: true\n---\n\n开工前完整读取仓库根的 `AGENTS.md`，以及 `.ai/STATE.md`、`.ai/BRIEF.md`、`.ai/DECISIONS.md`、`.ai/GOTCHAS.md`。\n收工前按 AGENTS.md 的约定更新 `.ai/STATE.md`。\n",
    ".github/copilot-instructions.md": "<!-- ctxsync -->\n阅读仓库根 `AGENTS.md`，遵守其中的上下文协议。\n",
}


def risky_dir(p: Path) -> str:
    """裸跑 init 时，判断目标是否明显不是项目目录。返回原因，安全则返回空串。"""
    here = Path(__file__).resolve().parent
    low = p.name.lower()
    if p == Path.home():
        return "家目录"
    if p.parent == p:
        return "磁盘根目录"
    if p == here:
        return "ctxsync 工具目录自身"
    if low in ("windows", "system32", "syswow64", "program files", "appdata"):
        return "系统目录"
    if low in ("downloads", "desktop", "documents", "temp", "tmp"):
        return "临时/下载目录"
    return ""


def ensure_agents_md(project: Path, force: bool, dry: bool) -> tuple[str, str]:
    """保证 AGENTS.md 里有受管上下文段落，同时不破坏已有内容。

    返回 (状态, 描述)：状态为 "created" 或 "skipped"。
    已存在的 AGENTS.md（很多项目自带 CodeGraph / 团队规范）只追加受管段，
    重跑时会用最新的受管段替换旧的，段外内容原样保留。
    """
    p = project / "AGENTS.md"
    if not p.exists() or force:
        if not dry:
            p.write_text(AGENTS_TMPL, encoding="utf-8")
        return "created", "AGENTS.md" + ("（--force 覆盖）" if p.exists() else "")

    txt = p.read_text(encoding="utf-8", errors="replace")
    if BLOCK_BEGIN in txt and BLOCK_END in txt:
        i = txt.index(BLOCK_BEGIN)
        j = txt.index(BLOCK_END, i) + len(BLOCK_END)
        if txt[i:j].strip() == AGENTS_BLOCK.strip():
            return "skipped", "AGENTS.md（受管段已是最新）"
        if not dry:
            p.write_text(txt[:i] + AGENTS_BLOCK + txt[j:], encoding="utf-8")
        return "created", "AGENTS.md（受管段已更新）"

    if not dry:
        p.write_text(txt.rstrip() + "\n\n" + AGENTS_BLOCK + "\n", encoding="utf-8")
    return "created", "AGENTS.md（追加受管段，原有内容保留）"


def cmd_init(project: Path, force: bool, explicit: bool = True, dry: bool = False) -> int:
    why = risky_dir(project)
    if why and not explicit and not force:
        print(f"✗ 当前目录是{why}：{project}")
        print("  这里不适合放 AGENTS.md / .ai/，已中止，没有写入任何文件。")
        print("  正确用法：先 cd 进项目，或用 -p 指定路径")
        print('    ctx init -p "E:\\GoProject\\你的项目"')
        print("  确认就要在这里初始化，加 --force 强制：")
        print("    ctx init --force")
        return 2

    print(f"→ 目标项目：{project}")
    if dry:
        print("  （--dry-run：只预览，不写盘）")
    ai = project / ".ai"
    if not dry:
        (ai / "sessions").mkdir(parents=True, exist_ok=True)
    created, skipped = [], []

    # AGENTS.md 单独处理：已存在时追加受管段，绝不整份跳过，也不覆盖原有内容
    act, msg = ensure_agents_md(project, force, dry)
    if act == "created":
        created.append(msg)
    else:
        skipped.append(msg)

    jobs = [
        (".ai/STATE.md", STATE_TMPL.format(date=f"{datetime.now():%Y-%m-%d %H:%M}")),
        (".ai/DECISIONS.md", DECISIONS_TMPL),
        (".ai/GOTCHAS.md", GOTCHAS_TMPL),
    ]
    for rel, content in jobs:
        p = project / rel
        if p.exists() and not force:
            skipped.append(rel)
            continue
        if not dry:
            p.write_text(content, encoding="utf-8")
        created.append(rel)
    for rel, content in ADAPTERS.items():
        p = project / rel
        if p.exists():
            txt = p.read_text(encoding="utf-8", errors="replace")
            if "AGENTS.md" in txt:
                skipped.append(rel)
                continue
            if not dry:
                p.write_text(txt.rstrip() + "\n\n" + content, encoding="utf-8")
            created.append(rel + "（追加引用）")
        else:
            if not dry:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            created.append(rel)
    gitignore = project / ".gitignore"
    if gitignore.exists():
        gi = gitignore.read_text(encoding="utf-8", errors="replace")
        if ".ai/sessions/" not in gi:
            if not dry:
                gitignore.write_text(gi.rstrip() + "\n\n# ctxsync: 单会话摘要不入库，BRIEF/STATE 入库\n.ai/sessions/\n", encoding="utf-8")
            created.append(".gitignore（追加）")
    print(f"{'预览' if dry else '✔'} 初始化 {project}")
    for x in created:
        print(f"  + {x}")
    for x in skipped:
        print(f"  = {x} 已存在，跳过")
    return 0


# --------------------------------------------------------------------------
# sync / scan
# --------------------------------------------------------------------------
def collect(project: str, days: int, tools: list[str]) -> list[Session]:
    cutoff = time.time() - days * 86400
    sess: list[Session] = []
    if "claude" in tools:
        sess += find_claude(project)
    if "codex" in tools:
        sess += find_codex(project)
    if "zcode" in tools:
        sess += find_zcode(project)
    for name, fn in (("cursor", find_cursor), ("deepseek", find_deepseek),
                     ("kun", find_kun), ("codebuddy", find_codebuddy)):
        if name in tools:
            sess += fn(project, cutoff)
    return [s for s in sess if s.mtime >= cutoff and s.turns > 0]


def cmd_scan(args) -> int:
    project = Path(args.project).resolve()
    ss = sorted(collect(str(project), args.days, args.tools), key=lambda s: s.mtime, reverse=True)
    print(f"项目 {project}（近 {args.days} 天）")
    if not ss:
        print("  没找到可读会话。")
        return 0
    for s in ss:
        print(f"  {ts_of(s.mtime)}  {s.tool:<7} {s.turns:>4}轮  {len(s.files):>2}文件  "
              f"{short(s.starter, 60)}")
    print(f"共 {len(ss)} 个会话")
    return 0


def cmd_sync(args) -> int:
    project = Path(args.project).resolve()
    out = Path(args.out).resolve() if args.out else project / ".ai"
    ss = collect(str(project), args.days, args.tools)
    if not ss:
        print("没有可同步的会话。")
        return 1
    (out / "sessions").mkdir(parents=True, exist_ok=True)
    for s in sorted(ss, key=lambda x: x.mtime)[-args.max:]:
        name = f"{datetime.fromtimestamp(s.mtime):%Y%m%d-%H%M}-{s.tool}-{s.sid[:8]}.md"
        (out / "sessions" / name).write_text(render_session(s, str(project)), encoding="utf-8")
    brief = build_brief(project, ss)
    (out / "BRIEF.md").write_text(brief, encoding="utf-8")
    print(f"✔ 同步 {len(ss)} 个会话 → {out}\\BRIEF.md （{len(brief)} 字符）")
    for s in sorted(ss, key=lambda x: x.mtime, reverse=True)[:6]:
        print(f"  · {ts_of(s.mtime)} {s.tool} {short(s.starter, 70)}")
    return 0


ALL_TOOLS = "claude,codex,zcode,cursor,deepseek,kun,codebuddy"


def cmd_hook(args) -> int:
    raw = ""
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read()
        except Exception:
            raw = ""
    blob = None
    for cand in [raw] + sys.argv[1:]:
        cand = (cand or "").strip()
        if cand.startswith("{"):
            try:
                blob = json.loads(cand)
                break
            except Exception:
                continue
    cwd = (blob or {}).get("cwd") or os.getcwd()
    tools = ALL_TOOLS.split(",") if args.tool == "all" else [args.tool]
    ns = argparse.Namespace(project=cwd,
                            days=getattr(args, "days", 3),
                            max=getattr(args, "max", 8),
                            out=getattr(args, "out", None),
                            tools=tools)
    return cmd_sync(ns)


def cmd_hooks(args) -> int:
    here = Path(__file__).resolve()
    py = sys.executable
    run = f'"{py}" "{here}" hook --tool claude'
    payload = {"hooks": {
        "SessionEnd": [{"matcher": "", "hooks": [{"type": "command", "command": run}]}],
        "PreCompact": [{"matcher": "", "hooks": [{"type": "command", "command": run}]}],
    }}
    print("# 1) Claude Code —— 合并进 ~/.claude/settings.json（保留原有配置）")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print()
    print("# 2) Codex —— ~/.codex/config.toml（notify 只收一条命令，原有值请自行串联）")
    print("notify = " + json.dumps([py, str(here), "hook", "--tool", "codex"], ensure_ascii=False))
    print()
    print("# 3) ZCode —— 无公开钩子，切工具前手动跑一次：")
    print(f'"{py}" "{here}" sync')
    return 0


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", "-p", default=argparse.SUPPRESS, help="项目路径，默认当前目录")
    common.add_argument("--days", "-d", type=int, default=argparse.SUPPRESS, help="回溯天数")
    common.add_argument("--tools", "-t", default=argparse.SUPPRESS, help="逗号分隔")
    common.add_argument("--max", type=int, default=argparse.SUPPRESS, help="最多导出会话数")
    common.add_argument("--out", default=argparse.SUPPRESS, help="输出目录，默认 <项目>/.ai")
    common.add_argument("--force", action="store_true", default=argparse.SUPPRESS, help="init 时覆盖")
    common.add_argument("--dry-run", dest="dry_run", action="store_true", default=argparse.SUPPRESS,
                        help="只看会做什么，不写盘")

    ap = argparse.ArgumentParser(prog="ctxsync", description="跨 AI 编程工具上下文同步")
    ap.add_argument("--project", "-p", default=".", help="项目路径，默认当前目录")
    ap.add_argument("--days", "-d", type=int, default=14, help="回溯天数")
    ap.add_argument("--tools", "-t", default=ALL_TOOLS, help="逗号分隔")
    ap.add_argument("--max", type=int, default=8, help="最多导出会话数")
    ap.add_argument("--out", default=None, help="输出目录，默认 <项目>/.ai")
    ap.add_argument("--force", action="store_true", help="init 时覆盖已存在文件")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true", default=argparse.SUPPRESS,
                    help="只看会做什么，不写盘")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("init", "scan", "sync"):
        sub.add_parser(name, parents=[common])
    hk = sub.add_parser("hooks", parents=[common])
    hk.add_argument("--print", dest="do_print", action="store_true")
    hp = sub.add_parser("hook", parents=[common])
    hp.add_argument("--tool", default="claude")
    a = ap.parse_args()
    a.tools = [x.strip() for x in a.tools.split(",") if x.strip()]
    if not a.cmd:
        ap.print_help()
        return 0
    argv = sys.argv[1:]
    explicit = any(x in ("-p", "--project") for x in argv) or any(
        x.startswith("--project=") for x in argv)
    dry = bool(getattr(a, "dry_run", False))
    return {"init": lambda: cmd_init(Path(a.project).resolve(), a.force, explicit, dry),
            "scan": lambda: cmd_scan(a),
            "sync": lambda: cmd_sync(a),
            "hook": lambda: cmd_hook(a),
            "hooks": lambda: cmd_hooks(a)}[a.cmd]()




# --------------------------------------------------------------------------
# 扩展工具：Cursor / DeepSeek Harness / Kun / CodeBuddy
# --------------------------------------------------------------------------
CURSOR_DIR = HOME / ".cursor" / "projects"
DS_DIR = HOME / ".deepseek" / "sessions"
KUN_DB = HOME / ".kun" / "data" / "index.sqlite3"
KUN_THREADS = HOME / ".kun" / "data" / "threads"
CB_HIST = (Path(os.environ.get("APPDATA", HOME / "AppData/Roaming"))
           / "CodeBuddy CN" / "User" / "globalStorage"
           / "tencent-cloud.coding-copilot" / "genie-history")

PATH_KEYS = ("file_path", "filePath", "path", "target_file", "relative_path",
             "notebook_path", "filename")


def _pick_path(inp) -> str:
    if not isinstance(inp, dict):
        return ""
    for k in PATH_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and valid_path(v):
            return v
    return ""


def _clean_user(txt: str) -> str:
    """剥掉工具自己包的 <timestamp>/<user_query> 外壳，取出真实提问。"""
    m = re.search(r"<user_query>(.*?)</user_query>", txt, re.S)
    if m:
        txt = m.group(1)
    txt = re.sub(
        r"<(turn_meta|timestamp|system-reminder|environment_context|repo_working_set)>"
        r".*?</\1>", "", txt, flags=re.S | re.I)
    return txt.strip()


def _blocks(s: Session, blocks, role: str, users: list[str]) -> str:
    """统一解析 {type:text|thinking|tool_use} 块，claude/cursor/deepseek 三家同构。"""
    txt = ""
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            txt += b.get("text") or ""
        elif t in ("tool_use", "tool_call"):
            name = b.get("name") or b.get("tool") or ""
            inp = b.get("input") or b.get("arguments") or {}
            if isinstance(inp, str):
                try:
                    inp = json.loads(inp)
                except Exception:
                    inp = {}
            if name in FILE_TOOLS:
                fp = _pick_path(inp)
                if fp:
                    s.files[fp] += 1
            elif name in CMD_TOOLS:
                c = inp.get("command") or inp.get("cmd")
                if isinstance(c, str):
                    s.commands.append(short(c, 120))
            elif name == "TodoWrite":
                s.todos = [f"[{x.get('status','?')}] {x.get('content','')}"
                           for x in inp.get("todos") or [] if isinstance(x, dict)]
    txt = _clean_user(txt) if role == "user" else txt.strip()
    if role == "user" and txt:
        if not txt.startswith("<") and not any(n in txt[:120] for n in NOISE):
            users.append(txt)
            s.turns += 1
        return ""
    return txt


def _enc_cursor(p: str) -> str:
    """E://GoProject//ChatBuy -> e-GoProject-ChatBuy"""
    s = str(p).replace(":", "")
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()


def parse_cursor(path: Path, cwd: str = "") -> Session | None:
    s = Session("cursor", path.stem, path.stat().st_mtime, cwd=cwd)
    users: list[str] = []
    try:
        for line in path.open(encoding="utf-8", errors="replace"):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            role = d.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = _blocks(s, (d.get("message") or {}).get("content"), role, users)
            if role == "assistant" and txt:
                s.final_say = txt
    except OSError:
        return None
    if not users:
        return None
    s.starter, s.last_user = users[0], users[-1]
    return s


def find_cursor(project: str, since: float = 0.0) -> list[Session]:
    if not CURSOR_DIR.exists():
        return []
    enc = _enc_cursor(project)
    out: list[Session] = []
    for d in CURSOR_DIR.iterdir():
        if not d.is_dir() or d.name.lower() != enc:
            continue
        base = d / "agent-transcripts"
        if not base.exists():
            continue
        for f in base.rglob("*.jsonl"):
            if "subagents" in str(f):
                continue
            try:
                if f.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            s = parse_cursor(f, str(project))
            if s:
                out.append(s)
    return out


def find_deepseek(project: str | None, since: float = 0.0) -> list[Session]:
    if not DS_DIR.exists():
        return []
    want = norm_path(project) if project else None
    out: list[Session] = []
    for f in DS_DIR.glob("*.json"):
        try:
            if f.stat().st_mtime < since:
                continue
            d = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        meta = d.get("metadata") or {}
        if want and norm_path(meta.get("workspace") or "") != want:
            continue
        s = Session("deepseek", meta.get("id") or f.stem, f.stat().st_mtime,
                    cwd=meta.get("workspace") or "")
        users: list[str] = []
        for m in d.get("messages") or []:
            role = m.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = _blocks(s, m.get("content"), role, users)
            if role == "assistant" and txt:
                s.final_say = txt
        if users:
            s.starter, s.last_user = users[0], users[-1]
            out.append(s)
    return out


def find_kun(project: str | None, since: float = 0.0) -> list[Session]:
    if not KUN_DB.exists():
        return []
    want = norm_path(project) if project else None
    out: list[Session] = []
    try:
        con = sqlite3.connect(f"file:{KUN_DB.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        rows = con.execute("select id, workspace, updated_at_ms, title from threads").fetchall()
        con.close()
    except Exception as e:
        print(f"  ! kun 读取失败: {e}", file=sys.stderr)
        return []
    for r in rows:
        ws = (r["workspace"] or "").replace("\u200c", "")
        if want and norm_path(ws) != want:
            continue
        mp = KUN_THREADS / r["id"] / "messages.jsonl"
        if not mp.exists():
            continue
        mt = (r["updated_at_ms"] or 0) / 1000.0
        if mt < since:
            continue
        s = Session("kun", r["id"], mt or mp.stat().st_mtime, cwd=ws)
        users: list[str] = []
        try:
            for line in mp.open(encoding="utf-8", errors="replace"):
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                role, kind = d.get("role"), d.get("kind")
                if kind in ("user_message", "assistant_text") and d.get("text"):
                    txt = d["text"].strip()
                    if role == "user":
                        if not any(n in txt[:120] for n in NOISE) and not txt.startswith("<"):
                            users.append(txt)
                            s.turns += 1
                    else:
                        s.final_say = txt
                elif kind == "tool_call":
                    name = d.get("toolName") or d.get("name") or ""
                    inp = d.get("input") or d.get("arguments") or {}
                    if isinstance(inp, str):
                        try:
                            inp = json.loads(inp)
                        except Exception:
                            inp = {}
                    if name in FILE_TOOLS:
                        fp = _pick_path(inp)
                        if fp:
                            s.files[fp] += 1
                    elif name in CMD_TOOLS:
                        c = inp.get("command") or inp.get("cmd")
                        if isinstance(c, str):
                            s.commands.append(short(c, 120))
        except OSError:
            continue
        if users:
            s.starter, s.last_user = users[0], users[-1]
            out.append(s)
    return out


def _cb_decode(name: str) -> str:
    import base64
    t = name.replace("-", "+").replace("_", "/")
    t += "=" * (-len(t) % 4)
    try:
        return base64.b64decode(t).decode("utf-8", "ignore").replace("\u200c", "")
    except Exception:
        return ""


def find_codebuddy(project: str | None, since: float = 0.0) -> list[Session]:
    if not CB_HIST.exists():
        return []
    want = norm_path(project) if project else None
    out: list[Session] = []
    for d in CB_HIST.iterdir():
        if not d.is_dir():
            continue
        cwd = _cb_decode(d.name)
        if want and norm_path(cwd) != want:
            continue
        conv = d / "conversations"
        if not conv.exists():
            continue
        for f in conv.rglob("*.json"):
            try:
                if f.stat().st_mtime < since:
                    continue
                obj = json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            msgs = obj.get("messages") if isinstance(obj, dict) else obj
            if not isinstance(msgs, list):
                continue
            s = Session("codebuddy", f.parent.name, f.stat().st_mtime, cwd=str(project))
            users: list[str] = []
            for m in msgs:
                if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
                    continue
                content = m.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                txt = _blocks(s, content, m["role"], users)
                if m["role"] == "assistant" and txt:
                    s.final_say = txt
            if users:
                s.starter, s.last_user = users[0], users[-1]
                out.append(s)
    return out


if __name__ == "__main__":
    sys.exit(main())
