#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
memd - 跨工具共享记忆（SQLite + MCP stdio），零点击同步

设计要点
--------
* 写入不依赖模型：index 直接读三家会话库落盘结果，增量入库，确定性 100%
* 读取不依赖人：SessionStart 钩子打印 brief，直接进模型上下文
* MCP 只是给模型的「富接口」：可精确查历史、记决策，但漏了也不致命

子命令
------
  index  [-p 项目] [--all]     增量扫描三大会话库 → 写入 ~/.ctxmem/memory.db
  brief  [-p 项目] [--chars N] 输出交接简报（SessionStart 钩子用）
  search "关键词" [-p 项目]     检索历史会话与笔记
  commit --kind decision --text "..." [-p 项目]  记一条决策/坑/状态
  stats                        看库里有什么
  mcp                          以 MCP server(stdio) 运行
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ctxsync as C  # noqa: E402  复用三家会话解析器
import worklog  # noqa: E402  工作日志生成 + 邮件发送

DB = Path(os.path.expanduser("~/.ctxmem/memory.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, tool TEXT, project TEXT, sid TEXT,
  updated_at REAL, turns INT, starter TEXT, last_user TEXT,
  final_say TEXT, files TEXT, commands TEXT
);
CREATE INDEX IF NOT EXISTS ix_sess_proj ON sessions(project, updated_at DESC);
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT, kind TEXT, text TEXT, author TEXT, created_at REAL
);
CREATE INDEX IF NOT EXISTS ix_note_proj ON notes(project, created_at DESC);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def resolve_project(path: str) -> str:
    """把任意路径归一到项目根：向上最多找 4 层，遇到含 .ai/ 的祖先就用它。

    场景：ZCode 在项目根开会话，Claude 却在子目录里调 mem_brief。
    不归一的话两边 project key 对不上，简报会误报"没有任何会话"。"""
    try:
        p = Path(path).resolve()
    except Exception:
        return path
    cur = p
    for _ in range(4):
        if (cur / ".ai").is_dir():
            return str(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    return str(p)


def db() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=8)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=8000")
    con.executescript(SCHEMA)
    return con


def get_meta(con, k, default=None):
    r = con.execute("select v from meta where k=?", (k,)).fetchone()
    return r[0] if r else default


def set_meta(con, k, v):
    con.execute("insert into meta(k,v) values(?,?) on conflict(k) do update set v=?", (k, str(v), str(v)))


def upsert(con, s: C.Session) -> bool:
    sid = f"{s.tool}:{s.sid}"
    row = con.execute("select updated_at, turns from sessions where id=?", (sid,)).fetchone()
    if row and row[0] >= s.mtime and row[1] == s.turns:
        return False
    con.execute(
        "insert into sessions(id,tool,project,sid,updated_at,turns,starter,last_user,final_say,files,commands)"
        " values(?,?,?,?,?,?,?,?,?,?,?) on conflict(id) do update set"
        " updated_at=excluded.updated_at, turns=excluded.turns, starter=excluded.starter,"
        " last_user=excluded.last_user, final_say=excluded.final_say, files=excluded.files,"
        " commands=excluded.commands",
        (sid, s.tool, C.norm_path(s.cwd), s.sid, s.mtime, s.turns, C.short(s.starter, 400),
         C.short(s.last_user, 400), C.short(s.final_say, 800),
         json.dumps(dict(s.files.most_common(15)), ensure_ascii=False),
         json.dumps(list(dict.fromkeys(s.commands))[:12], ensure_ascii=False)))
    return True


def index(project: str | None = None, full: bool = False, quiet: bool = False) -> tuple[int, int]:
    """增量扫描。project 为 None 时扫全部（按文件 mtime 过滤，只解析新变动的）。"""
    con = db()
    want = C.norm_path(project) if project else None
    ckey = f"last_scan:{want}" if want else "last_scan"
    since = 0.0 if full else float(get_meta(con, ckey, 0) or 0) - 600
    t0 = time.time()
    seen = changed = 0

    files: list[tuple[str, Path]] = []
    enc = C._enc(project) if project else None
    if C.CLAUDE_DIR.exists():
        # Claude 的项目目录名就是 cwd 编码，直接定位；给了项目就不再全扫（否则白付解析成本）
        if enc:
            dirs = [C.CLAUDE_DIR / enc] if (C.CLAUDE_DIR / enc).is_dir() else []
        else:
            dirs = [d for d in C.CLAUDE_DIR.iterdir() if d.is_dir()]
        for d in dirs:
            for f in d.glob("*.jsonl"):
                files.append(("claude", f))
    if C.CODEX_DIR.exists():
        for f in C.CODEX_DIR.rglob("rollout-*.jsonl"):
            # 只读首行判断 cwd，避免为无关文件付全量解析成本
            if want:
                try:
                    with f.open(encoding="utf-8", errors="replace") as fh:
                        head = fh.readline()
                    cwd0 = (json.loads(head).get("payload") or {}).get("cwd", "")
                except Exception:
                    cwd0 = ""
                if C.norm_path(cwd0) != want:
                    continue
            files.append(("codex", f))
    for tool, f in files:
        try:
            if f.stat().st_mtime < since:
                continue
        except OSError:
            continue
        seen += 1
        s = C.parse_claude(f) if tool == "claude" else C.parse_codex(f)
        if not s or not s.cwd:
            continue
        if want and C.norm_path(s.cwd) != want:
            continue
        changed += 1 if upsert(con, s) else 0

    # zcode: 只查 session 表拿 sid，再按 sid 精确解析，代价与项目规模成正比
    for sid, d, mt in C.zcode_rows(project, int(since * 1000)):
        if mt * 1000 <= since * 1000:
            continue
        seen += 1
        s = C.parse_zcode_sid(sid, d, mt)
        if s:
            changed += 1 if upsert(con, s) else 0

    # 扩展工具：deepseek / kun / codebuddy 支持全量；cursor 需要具体项目（目录名即编码路径）
    ext = [("deepseek", C.find_deepseek), ("kun", C.find_kun), ("codebuddy", C.find_codebuddy)]
    if project:
        ext = [("cursor", C.find_cursor)] + ext
    for name, fn in ext:
        try:
            for s2 in fn(project if project else None, since):
                seen += 1
                if upsert(con, s2):
                    changed += 1
        except Exception as e:
            if not quiet:
                print(f"  ! {name} 跳过: {e}", file=sys.stderr)

    set_meta(con, ckey, t0)
    con.commit()
    if not quiet:
        print(f"[index] 检查 {seen} 个会话文件，更新 {changed} 条，耗时 {time.time()-t0:.1f}s → {DB}")
    con.close()
    return seen, changed


def brief(project: str, max_chars: int = 3500) -> str:
    p = C.norm_path(project)
    con = db()
    sess = con.execute(
        "select tool,updated_at,turns,starter,last_user,final_say,files from sessions"
        " where project=? order by updated_at desc limit 6", (p,)).fetchall()
    if not sess:
        # 精确 key 没有会话时按目录树兜底：同一项目树（本项目之上/之下）都算
        rows = con.execute("select distinct project from sessions").fetchall()
        related = [r[0] for r in rows
                   if r[0].startswith(p + "/") or p.startswith(r[0] + "/")]
        if related:
            marks = ",".join("?" * len(related))
            sess = con.execute(
                "select tool,updated_at,turns,starter,last_user,final_say,files from sessions"
                f" where project in ({marks}) order by updated_at desc limit 6",
                related).fetchall()
    notes = con.execute(
        "select kind,text,created_at from notes where project=? order by created_at desc limit 8",
        (p,)).fetchall()
    con.close()

    out = [f"## 跨工具记忆快照 · {Path(project).name}", ""]
    state = Path(project) / ".ai" / "STATE.md"
    if state.exists():
        txt = state.read_text(encoding="utf-8", errors="replace")
        out += ["### 重点项目状态（.ai/STATE.md）", txt.strip()[:1200], ""]
    if notes:
        out += ["### 最近记下的决策 / 坑", ""]
        for k, t, ts in notes:
            out.append(f"- `{k}` {datetime.fromtimestamp(ts):%m-%d %H:%M}　{C.short(t, 200)}")
        out.append("")
    if sess:
        out += ["### 其他工具最近在做什么", ""]
        for tool, ts, turns, st, lu, fs, files in sess:
            fl = list(json.loads(files or "{}").keys())[:4]
            out.append(f"- **{tool}** {datetime.fromtimestamp(ts):%m-%d %H:%M}（{turns} 轮）")
            out.append(f"  - 起点：{C.short(st, 120)}")
            if lu and lu != st:
                out.append(f"  - 最后要求：{C.short(lu, 120)}")
            if fs:
                out.append(f"  - 收尾自述：{C.short(fs, 260)}")
            if fl:
                out.append("  - 动过：" + "、".join(Path(x).name for x in fl))
        out.append("")
    else:
        out.append("_（这个项目还没有任何工具的会话记录）_")
        out.append("")
    out += ["### 接力须知",
            "- 以上来自别的工具，不是你的历史。接着干，别重做已完成的事。",
            "- 收工前用 `python memd.py commit --kind decision --text \"...\"` 记一条关键结论。"]
    text = "\n".join(out)
    return text[:max_chars]


# --------------------------------------------------------------------------
# MCP stdio server
# --------------------------------------------------------------------------
TOOLS = [
    {"name": "mem_brief",
     "description": "读取本项目跨工具交接简报：其他 AI 工具（Claude/Codex/ZCode）最近在做什么、"
                    "已记录的决策与踩坑。开始任何任务前先调用一次。",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "项目绝对路径，缺省用当前工作目录"}}}},
    {"name": "mem_search",
     "description": "在全部历史会话与笔记中检索关键词（项目、报错、函数名、方案名都可）。",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "project": {"type": "string"},
         "limit": {"type": "integer", "default": 8}},
         "required": ["query"]}},
    {"name": "mem_commit",
     "description": "记录一条跨工具可见的记忆。kind: decision(方案选择及理由) / gotcha(踩坑) / "
                    "state(当前进度) / note。每完成一个阶段或做了架构选择就记一条。",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["decision", "gotcha", "state", "note"]},
         "text": {"type": "string"},
         "project": {"type": "string"},
         "author": {"type": "string"}},
         "required": ["kind", "text"]}},
    {"name": "mem_log",
     "description": "生成当天工作日志 HTML 页面（汇总本项目今日各工具会话进展 + 决策/踩坑/状态），"
                    "并可发到指定邮箱。收工前调用，或用户说『生成工作日志』『发工作日志』时调用。"
                    "to 传邮箱则发邮件；不传则用配置文件默认收件人；都没配就只生成 HTML 文件。"
                    "extra 可补充模型自己总结的当日工作说明。",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "项目绝对路径，缺省用当前工作目录"},
         "date": {"type": "string", "description": "日期 YYYY-MM-DD，缺省今天"},
         "to": {"type": "string", "description": "收件邮箱，覆盖配置默认；多个用逗号分隔"},
         "extra": {"type": "string", "description": "手动补充的当日工作说明"},
         "send": {"type": "boolean", "description": "是否发邮件，默认 true；false 则只生成 HTML"},
         "title": {"type": "string", "description": "自定义邮件主题"}}}},
]


def do_search(query: str, project: str | None, limit: int = 8) -> str:
    con = db()
    like = f"%{query}%"
    rows = con.execute(
        "select tool,updated_at,starter,final_say,files from sessions where"
        " (starter like ? or last_user like ? or final_say like ? or files like ?)"
        " and (? is null or project=?) order by updated_at desc limit ?",
        (like, like, like, like, project and C.norm_path(project), project and C.norm_path(project),
         limit)).fetchall()
    notes = con.execute(
        "select kind,text,created_at from notes where text like ? and (? is null or project=?)"
        " order by created_at desc limit ?",
        (like, project and C.norm_path(project), project and C.norm_path(project), limit)).fetchall()
    con.close()
    if not rows and not notes:
        return f"没找到与「{query}」相关的记录。"
    out = [f"# 检索：{query}", ""]
    for k, t, ts in notes:
        out.append(f"- **[{k}]** {datetime.fromtimestamp(ts):%Y-%m-%d} {t[:300]}")
    for tool, ts, st, fs, files in rows:
        out.append(f"- **{tool}** {datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}　{C.short(st, 100)}"
                   f"　→ {C.short(fs, 160)}")
    return "\n".join(out)


def do_commit(kind: str, text: str, project: str, author: str) -> str:
    con = db()
    con.execute("insert into notes(project,kind,text,author,created_at) values(?,?,?,?,?)",
                (C.norm_path(project), kind, text.strip()[:4000], author, time.time()))
    con.commit()
    n = con.execute("select count(*) from notes where project=?", (C.norm_path(project),)).fetchone()[0]
    con.close()
    return f"已记录 [{kind}]，该项目累计 {n} 条记忆。"


def mcp_loop() -> int:
    """stdio MCP 服务。

    两个坑必须绕开，否则客户端表现为「能连上但拿不到工具」：
    1) 协议必须走 UTF-8 字节流。sys.stdout 的文本编码跟随控制台区域设置，
       在非 UTF-8 代码页下写中文工具描述会抛 UnicodeEncodeError，
       Codex 那边看到的现象就是 "timed out awaiting tools/list after 30s"。
    2) 任何意外的 print 都会污染协议帧，所以把 sys.stdout 指向 stderr，
       协议输出只走保留的二进制句柄。
    """
    out = sys.stdout.buffer
    inp = sys.stdin.buffer
    sys.stdout = sys.stderr

    def send(obj) -> None:
        out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        out.flush()

    cwd = os.getcwd()
    while True:
        raw = inp.readline()
        if not raw:
            break
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        mid, method = req.get("id"), req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ctxmem", "version": "0.2.0"}}})
        elif method in ("notifications/initialized", "initialized",
                        "notifications/cancelled"):
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            a = params.get("arguments") or {}
            proj = resolve_project(a.get("project") or cwd)
            try:
                if name == "mem_brief":
                    index(proj, quiet=True)
                    txt = brief(proj)
                elif name == "mem_search":
                    txt = do_search(a.get("query", ""), a.get("project"), int(a.get("limit", 8)))
                elif name == "mem_commit":
                    txt = do_commit(a.get("kind", "note"), a.get("text", ""), proj,
                                    a.get("author", "unknown"))
                elif name == "mem_log":
                    # 先增量索引，确保当天会话已进库，再生成日志
                    index(proj, quiet=True)
                    txt = worklog.make_report(
                        proj, a.get("date", ""), a.get("to", ""), a.get("extra", ""),
                        send=bool(a.get("send", True)), title=a.get("title", ""))
                else:
                    raise ValueError(f"未知工具 {name}")
                send({"jsonrpc": "2.0", "id": mid,
                      "result": {"content": [{"type": "text", "text": txt}]}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid,
                      "result": {"content": [{"type": "text", "text": f"错误: {e}"}], "isError": True}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"method not found: {method}"}})
    return 0


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="memd")
    ap.add_argument("cmd", choices=["index", "brief", "search", "commit", "stats", "mcp", "hook",
                                    "log", "mail-init", "mail-test", "mail-status"])
    ap.add_argument("phase", nargs="?", default="")
    ap.add_argument("-p", "--project", default=None)
    ap.add_argument("--full", action="store_true", help="配合 index -p：对该项目全量扫描")
    ap.add_argument("--all", action="store_true", help="全量重扫")
    ap.add_argument("--chars", type=int, default=3500)
    ap.add_argument("--kind", default="note")
    ap.add_argument("--text", default="")
    ap.add_argument("--author", default="cli")
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--date", default="", help="log 命令的日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--to", default="", help="log 命令的收件邮箱")
    ap.add_argument("--extra", default="", help="log 命令的补充说明")
    ap.add_argument("--no-send", action="store_true", help="log 命令只生成 HTML 不发邮件")
    ap.add_argument("query", nargs="?", default="")
    a = ap.parse_args()
    proj = resolve_project(str(Path(a.project).resolve()) if a.project else os.getcwd())

    if a.cmd == "mcp":
        return mcp_loop()
    if a.cmd == "hook":
        # 供 Claude Code SessionStart / SessionEnd 调用：从 stdin 的 JSON 取 cwd
        raw = ""
        if not sys.stdin.isatty():
            try:
                raw = sys.stdin.read()
            except Exception:
                raw = ""
        try:
            cwd = resolve_project((json.loads(raw or "{}").get("cwd")) or os.getcwd())
        except Exception:
            cwd = resolve_project(os.getcwd())
        if a.phase == "start":
            index(cwd, quiet=True)
            print(brief(cwd))
        else:
            index(cwd, quiet=True)
        return 0
    if a.cmd == "index":
        # 不带 -p 就是增量扫全部项目；带 -p 只扫该项目（"." 也会解析成绝对路径）
        # --full 对该项目做全量扫描（增量只看上次之后的新会话，老会话永远进不了索引）
        index(None if a.all else (proj if a.project else None), full=a.all or a.full)
        return 0
    if a.cmd == "brief":
        index(proj, quiet=True)
        print(brief(proj, a.chars))
        return 0
    if a.cmd == "search":
        q = a.query or a.phase  # 兼容 `mem search 关键词` 这种位置写法（关键词会落到 phase）
        print(do_search(q, proj if a.project else None, a.limit))
        return 0
    if a.cmd == "commit":
        print(do_commit(a.kind, a.text, proj, a.author))
        return 0
    if a.cmd == "log":
        index(proj, quiet=True)
        print(worklog.make_report(proj, a.date, a.to, a.extra,
                                  send=not a.no_send, title=a.phase))
        return 0
    if a.cmd in ("mail-init", "mail-test", "mail-status"):
        # 转发给 worklog 的 CLI：用假 argv 调，保持单一实现
        old = sys.argv
        try:
            sys.argv = [sys.argv[0], a.cmd] + (["--to", a.to] if a.to and a.cmd == "mail-test" else [])
            return worklog.cli_main()
        finally:
            sys.argv = old
    con = db()
    n1 = con.execute("select count(*) from sessions").fetchone()[0]
    n2 = con.execute("select count(*) from notes").fetchone()[0]
    projs = con.execute("select project, count(*) from sessions group by project order by 2 desc limit 12").fetchall()
    print(f"记忆库 {DB}\n会话 {n1} 条，笔记 {n2} 条")
    for p, c in projs:
        print(f"  {c:>3}  {p}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
