#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""worklog - 从共享记忆生成当日工作日志 HTML，并通过 SMTP 发邮件。

被 memd.py 作为模块调用（mem_log 工具）；也可独立运行：

  python worklog.py report [-p 项目] [--date YYYY-MM-DD] [--to 邮箱] [--no-send] [--extra "补充"]
  python worklog.py mail-init       打印 SMTP 配置模板（不覆盖已有配置）
  python worklog.py mail-test       发一封测试邮件，验证配置
  python worklog.py mail-status     看配置是否就绪（不显示密码）

设计要点
--------
* 数据来源：memory.db 当日 sessions + 当日 notes
* HTML 自包含（样式内联），邮件客户端/浏览器都能直接看
* 凭据只在 ~/.ctxmem/mail.json，不进代码、不进日志
* 收件人优先级：工具参数 to > 配置文件 to；都没有就只生成文件不发
"""
from __future__ import annotations

import argparse
import html
import json
import os
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ctxsync as C  # noqa: E402
import tokens as T  # noqa: E402  当日 Token 用量统计

CTXDIR = Path(os.path.expanduser("~/.ctxmem"))
DB = CTXDIR / "memory.db"
MAIL_CFG = CTXDIR / "mail.json"
LOG_DIR = CTXDIR / "logs"

MAIL_TEMPLATE = {
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "smtp_ssl": True,
    "sender": "you@example.com",
    "password": "邮箱授权码（不是登录密码）",
    "sender_name": "GoCtxSync 工作日志",
    "to": "recipient@example.com",
    "_说明": "QQ邮箱 smtp.qq.com:465(SSL)；163 smtp.163.com:465；Gmail smtp.gmail.com:587(SSL改false)。授权码去邮箱设置里开。",
}


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def load_mail_cfg() -> dict | None:
    if not MAIL_CFG.exists():
        return None
    try:
        return json.loads(MAIL_CFG.read_text(encoding="utf-8"))
    except Exception:
        return None


def mail_ready(cfg: dict | None) -> tuple[bool, str]:
    if not cfg:
        return False, f"缺少配置文件 {MAIL_CFG}，先运行 python worklog.py mail-init"
    for k in ("smtp_host", "sender", "password", "to"):
        v = str(cfg.get(k) or "")
        if not v or "example.com" in v or "授权码" in v:
            return False, f"配置项 {k} 还没填真实值（当前：{v[:20] or '空'}）"
    return True, "配置就绪"


# --------------------------------------------------------------------------
# 数据收集
# --------------------------------------------------------------------------
def _day_range(day: str) -> tuple[float, float]:
    d = datetime.strptime(day, "%Y-%m-%d")
    return d.timestamp(), (d + timedelta(days=1)).timestamp()


def collect(project: str, day: str) -> dict:
    """收集某项目某天的会话与笔记。"""
    p = C.norm_path(project)
    start, end = _day_range(day)
    con = sqlite3_connect_ro()
    sess = con.execute(
        "select tool,updated_at,turns,starter,last_user,final_say,files from sessions"
        " where project=? and updated_at>=? and updated_at<? order by updated_at desc",
        (p, start, end)).fetchall()
    notes = con.execute(
        "select kind,text,created_at,author from notes"
        " where project=? and created_at>=? and created_at<? order by created_at desc",
        (p, start, end)).fetchall()
    con.close()

    return {
        "project": project,
        "name": Path(project).name,
        "day": day,
        "sessions": [dict(zip(
            ("tool", "updated_at", "turns", "starter", "last_user", "final_say", "files"), r))
            for r in sess],
        "notes": [dict(zip(("kind", "text", "created_at", "author"), r)) for r in notes],
    }


def sqlite3_connect_ro():
    import sqlite3
    if not DB.exists():
        DB.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(f"file:{DB.as_posix()}?mode=rwc", uri=True, timeout=8)
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=8)


# --------------------------------------------------------------------------
# HTML 渲染（样式内联，邮件客户端友好）
# --------------------------------------------------------------------------
CSS = """
body{margin:0;padding:0;background:#f4f5f7;}
.wrap{max-width:720px;margin:0 auto;background:#ffffff;font-family:-apple-system,'Segoe UI','Microsoft YaHei',Arial,sans-serif;color:#24292f;font-size:14px;line-height:1.65;}
.hd{background:#1f6feb;color:#fff;padding:22px 28px;}
.hd h1{margin:0;font-size:21px;font-weight:600;}
.hd .sub{opacity:.85;font-size:12px;margin-top:6px;}
.sec{padding:18px 28px;border-bottom:1px solid #eaeef2;}
.sec h2{margin:0 0 12px;font-size:15px;color:#1f6feb;font-weight:600;border-left:3px solid #1f6feb;padding-left:9px;}
.stat{display:inline-block;min-width:110px;margin:0 18px 8px 0;padding:10px 14px;background:#f6f8fa;border-radius:6px;}
.stat b{display:block;font-size:20px;color:#1f6feb;}
.stat span{font-size:12px;color:#57606a;}
.tool{display:inline-block;padding:2px 9px;border-radius:10px;background:#ddf4ff;color:#0969da;font-size:12px;font-weight:600;}
.item{border:1px solid #eaeef2;border-radius:6px;padding:11px 14px;margin-bottom:10px;}
.item .meta{font-size:12px;color:#57606a;margin-bottom:5px;}
.item .q{color:#24292f;}
.item .a{color:#57606a;margin-top:4px;}
.files{font-size:12px;color:#0969da;margin-top:5px;word-break:break-all;}
.k-decision{background:#dafbe1;color:#1a7f37;}
.k-gotcha{background:#ffebe9;color:#cf222e;}
.k-state{background:#fff8c5;color:#9a6700;}
.k-note{background:#f6f8fa;color:#57606a;}
.kind{display:inline-block;padding:1px 8px;border-radius:9px;font-size:12px;font-weight:600;margin-right:6px;}
pre.ai{margin:0;padding:12px;background:#f6f8fa;border-radius:6px;font-size:12px;white-space:pre-wrap;word-break:break-word;color:#24292f;}
.empty{color:#8c959f;font-size:13px;}
.ft{padding:14px 28px;color:#8c959f;font-size:11px;background:#f6f8fa;}
"""


def _e(s) -> str:
    return html.escape(str(s or ""))


def _render_tokens(day: str) -> str:
    """渲染 Token 用量章节（单独一节）。采集失败不影响主流程。"""
    try:
        r = T.collect_day(day)
    except Exception:
        return ""
    total = r["total"]
    if total["total"] <= 0 and not any(v.get("requests") for v in r["per_tool"].values()):
        return ""
    rows = []
    for name, v in r["per_tool"].items():
        if not v.get("requests"):
            continue
        rows.append(
            f"<tr><td><b>{_e(name)}</b></td><td>{v['requests']}</td>"
            f"<td>{T.fmt(v['total'])}</td><td>{T.fmt(v['input'])}</td>"
            f"<td>{T.fmt(v['cache_read'])}</td><td>{T.fmt(v['cache_write'])}</td>"
            f"<td>{T.fmt(v['output'])}</td></tr>")
    if not rows:
        return ""
    tot = (
        f"<tr style='background:#f6f8fa;font-weight:600'><td>合计</td>"
        f"<td>{total['requests']}</td><td>{T.fmt(total['total'])}</td>"
        f"<td>{T.fmt(total['input'])}</td><td>{T.fmt(total['cache_read'])}</td>"
        f"<td>{T.fmt(total['cache_write'])}</td><td>{T.fmt(total['output'])}</td></tr>")
    note = ("<div style='font-size:12px;color:#8c959f;margin-top:9px'>"
            "口径：total = 输入 + 缓存读取 + 缓存写入 + 输出；缓存读取按命中量计。"
            "未纳入：" + _e("、".join(r["unavailable"])) + "。</div>")
    return (
        '<div class="sec"><h2>Token 用量</h2>'
        '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:13px">'
        '<thead><tr style="border-bottom:2px solid #eaeef2;color:#57606a;text-align:left">'
        '<th style="padding:6px 4px">工具</th><th style="padding:6px 4px">请求</th>'
        '<th style="padding:6px 4px">总计</th><th style="padding:6px 4px">输入</th>'
        '<th style="padding:6px 4px">缓存读</th><th style="padding:6px 4px">缓存写</th>'
        '<th style="padding:6px 4px">输出</th></tr></thead>'
        '<tbody>' + "".join(rows) + tot + '</tbody></table></div>' + note + '</div>')


def render_html(data: dict, extra: str = "") -> str:
    d = data
    name = _e(d["name"])
    day = _e(d["day"])
    proj = _e(d["project"])
    sessions = d["sessions"]
    notes = d["notes"]

    n_sess = len(sessions)
    n_turns = sum(int(s.get("turns") or 0) for s in sessions)
    n_notes = len(notes)
    tools = sorted({s["tool"] for s in sessions})
    tool_str = "、".join(tools) if tools else "无"

    out = [f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name} · 工作日志 {day}</title><style>{CSS}</style></head>
<body><div class="wrap">
<div class="hd"><h1>工作日志 · {name}</h1>
<div class="sub">{day}　|　{proj}　|　生成于 {datetime.now():%Y-%m-%d %H:%M}</div></div>
<div class="sec"><h2>今日概览</h2>
<span class="stat"><b>{n_sess}</b><span>会话数</span></span>
<span class="stat"><b>{n_turns}</b><span>对话轮次</span></span>
<span class="stat"><b>{n_notes}</b><span>记忆条目</span></span>
<span class="stat"><b style="font-size:14px;line-height:28px">{tool_str}</b><span>参与工具</span></span>
</div>"""]
    out.append(_render_tokens(day))

    # 会话
    out.append('<div class="sec"><h2>各工具今日进展</h2>')
    if sessions:
        for s in sessions:
            t = _e(s["tool"])
            tm = datetime.fromtimestamp(s["updated_at"]).strftime("%H:%M")
            turns = int(s.get("turns") or 0)
            starter = C.short(_e(s.get("starter") or ""), 150)
            final = C.short(_e(s.get("final_say") or ""), 320)
            try:
                fl = list(json.loads(s.get("files") or "{}").keys())[:8]
            except Exception:
                fl = []
            files = " · ".join(_e(Path(x).name) for x in fl)
            out.append(f"""<div class="item">
<div class="meta"><span class="tool">{t}</span>　{tm}　{turns} 轮</div>
<div class="q"><b>起点：</b>{starter or '—'}</div>
<div class="a"><b>收尾：</b>{final or '—'}</div>
{f'<div class="files">改动文件：{files}</div>' if files else ''}
</div>""")
    else:
        out.append('<div class="empty">今日暂无会话记录（可先在各工具里干活，或手动补充）。</div>')
    out.append("</div>")

    # 记忆条目
    out.append('<div class="sec"><h2>决策 / 踩坑 / 状态</h2>')
    if notes:
        label = {"decision": "决策", "gotcha": "踩坑", "state": "状态", "note": "笔记"}
        for n in notes:
            k = n["kind"]
            tm = datetime.fromtimestamp(n["created_at"]).strftime("%H:%M")
            out.append(
                f'<div class="item"><span class="kind k-{_e(k)}">{_e(label.get(k, k))}</span>'
                f'<span class="meta">{tm} · {_e(n.get("author") or "")}</span>'
                f'<div class="q">{C.short(_e(n.get("text") or ""), 600)}</div></div>')
    else:
        out.append('<div class="empty">今日未记录新的决策或踩坑。</div>')
    out.append("</div>")

    # 手动补充
    if extra and extra.strip():
        out.append(f'<div class="sec"><h2>补充说明</h2><pre class="ai">{_e(extra.strip()[:3000])}</pre></div>')

    out.append(f"""<div class="ft">由 GoCtxSync · mem_log 自动生成。数据来源：本机共享记忆库与各编程工具会话蒸馏，仅供交接参考。</div>
</div></body></html>""")
    return "\n".join(out)


# --------------------------------------------------------------------------
# 邮件
# --------------------------------------------------------------------------
def send_mail(subject: str, html_body: str, cfg: dict, to: str = "") -> str:
    ok, why = mail_ready(cfg)
    if not ok:
        raise RuntimeError(why)
    recipient = (to or cfg["to"]).strip()
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header(cfg.get("sender_name") or "GoCtxSync", "utf-8")), cfg["sender"]))
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    host, port = cfg["smtp_host"], int(cfg.get("smtp_port") or 465)
    use_ssl = bool(cfg.get("smtp_ssl", True))
    if use_ssl:
        srv = smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context())
    else:
        srv = smtplib.SMTP(host, port, timeout=20)
        srv.starttls(context=ssl.create_default_context())
    with srv:
        srv.login(cfg["sender"], cfg["password"])
        srv.sendmail(cfg["sender"], [x.strip() for x in recipient.split(",") if x.strip()], msg.as_string())
    return recipient


# --------------------------------------------------------------------------
# 主入口：生成日志 + 可选发邮件
# --------------------------------------------------------------------------
def make_report(project: str, day: str = "", to: str = "", extra: str = "",
                send: bool = True, title: str = "") -> str:
    day = day or datetime.now().strftime("%Y-%m-%d")
    data = collect(project, day)
    body = render_html(data, extra)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"工作日志-{data['name']}-{day}.html"
    out = LOG_DIR / fname
    out.write_text(body, encoding="utf-8")

    subject = title or f"工作日志 · {data['name']} · {day}"
    n_sess = len(data["sessions"])
    n_notes = len(data["notes"])
    summary = (f"已生成工作日志：{out}\n"
               f"统计：{n_sess} 条会话 / {n_notes} 条记忆条目\n"
               f"HTML 大小：{len(body)} 字符")

    if send or to:
        cfg = load_mail_cfg()
        ok, why = mail_ready(cfg)
        if not ok:
            return summary + f"\n\n邮件未发送：{why}\n（HTML 已生成，可手动打开或先配置 mail.json）"
        try:
            rcpt = send_mail(subject, body, cfg, to)
            return summary + f"\n邮件已发送至：{rcpt}"
        except Exception as e:
            return summary + f"\n邮件发送失败：{e}\n（HTML 已生成，配置见 python worklog.py mail-init）"
    return summary + "\n邮件未发送（本次只生成 HTML；要发送请传 to 或确保配置就绪）。"


def cli_main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="worklog", description="从共享记忆生成工作日志 HTML 并发邮件")
    ap.add_argument("cmd", choices=["report", "mail-init", "mail-test", "mail-status"])
    ap.add_argument("-p", "--project", default=os.getcwd())
    ap.add_argument("-d", "--date", default="")
    ap.add_argument("--to", default="", help="收件邮箱，覆盖配置")
    ap.add_argument("--extra", default="", help="手动补充的当日说明")
    ap.add_argument("--no-send", action="store_true", help="只生成 HTML 不发邮件")
    ap.add_argument("--title", default="")
    a = ap.parse_args()

    if a.cmd == "mail-init":
        if MAIL_CFG.exists():
            print(f"配置已存在：{MAIL_CFG}（不覆盖）")
        else:
            CTXDIR.mkdir(parents=True, exist_ok=True)
            MAIL_CFG.write_text(json.dumps(MAIL_TEMPLATE, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"已生成模板：{MAIL_CFG}\n请把 sender/password/to 改成真实值。")
        print("\n模板内容：\n" + json.dumps(MAIL_TEMPLATE, ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "mail-status":
        cfg = load_mail_cfg()
        ok, why = mail_ready(cfg)
        print(f"配置文件：{MAIL_CFG}")
        print(f"状态：{'就绪' if ok else '未就绪'} — {why}")
        if cfg:
            print(f"SMTP：{cfg.get('smtp_host')}:{cfg.get('smtp_port')} SSL={cfg.get('smtp_ssl')}")
            print(f"发件：{cfg.get('sender')}　收件：{cfg.get('to')}")
        return 0
    if a.cmd == "mail-test":
        cfg = load_mail_cfg()
        ok, why = mail_ready(cfg)
        if not ok:
            print(f"测试失败：{why}")
            return 1
        try:
            rcpt = send_mail("GoCtxSync 邮件配置测试",
                             "<h2 style='font-family:sans-serif;color:#1f6feb'>邮件配置成功</h2>"
                             "<p style='font-family:sans-serif'>这是 GoCtxSync 工作日志的测试邮件，收到即说明配置可用。</p>",
                             cfg, a.to)
            print(f"测试邮件已发送至：{rcpt}")
            return 0
        except Exception as e:
            print(f"测试邮件发送失败：{e}")
            return 1
    if a.cmd == "report":
        proj = str(Path(a.project).resolve())
        print(make_report(proj, a.date, a.to, a.extra, send=not a.no_send, title=a.title))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
