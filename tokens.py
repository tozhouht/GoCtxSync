#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tokens - 统计当天各 AI 编程工具的 Token 用量（只读各工具原始会话库）。

被 worklog.py 调用，把结果渲染进工作日志的「Token 用量」章节。也可独立运行：

  python tokens.py day [YYYY-MM-DD]     统计某天（默认今天）
  python tokens.py probe                探测本机各工具数据可用性

口径（统一归一，避免重复计数）
----------------------------
* input       : 纯输入 token（不含缓存）
* cache_read  : 缓存命中 token
* cache_write : 缓存写入 token
* output      : 输出 token
* total       : input + cache_read + cache_write + output

各工具的原始字段口径不同，采集时归一：
* Claude Code  : message.usage，input_tokens 不含缓存，三类缓存独立字段 → 直接相加
* Codex        : payload.usage 是「单次增量」，input_tokens 已含 cached，
                  故 input = input_tokens - cached - cache_write；用 total_tokens 校验。
                  注意【不要】用 turn_token_usage / thread_token_usage（累计值会重复）。
* ZCode        : turn_usage 表逐轮，input_tokens 已含缓存，按同样方式拆；
                  用 computed_total_tokens 校验。
* DeepSeek     : 只有会话级 total_tokens（累计），无法按天拆 → 不计入当天统计。
* Cursor/Kun/CodeBuddy : 本地不存 token 数据 → 无法统计。
"""
from __future__ import annotations

import glob
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

# 统一字段
FIELDS = ("requests", "input", "cache_read", "cache_write", "output", "total")


def _blank() -> dict:
    return {k: 0 for k in FIELDS}


def _merge(dst: dict, src: dict) -> None:
    for k in FIELDS:
        dst[k] += src.get(k, 0)


def _day_range(day: str) -> tuple[float, float]:
    d = datetime.strptime(day, "%Y-%m-%d")
    return d.timestamp(), (d + timedelta(days=1)).timestamp()


def _iso_to_ts(s: str) -> float | None:
    """把 2026-11-21T09:06:18.127Z / 带纳秒的 ISO 字符串转成本地 epoch。"""
    if not s:
        return None
    try:
        s2 = s.replace("Z", "+00:00")
        # Python 只支持微秒，截掉多余小数位
        if "." in s2:
            head, tail = s2.split(".", 1)
            frac = ""
            for ch in tail:
                if ch.isdigit():
                    frac += ch
                else:
                    s2 = head + "." + (frac + "000000")[:6] + tail[len(frac):]
                    break
            else:
                s2 = head + "." + (frac + "000000")[:6]
        return datetime.fromisoformat(s2).timestamp()
    except Exception:
        return None


def _num(x) -> int:
    return int(x or 0)


# --------------------------------------------------------------------------
# 各工具采集
# --------------------------------------------------------------------------
def collect_claude(start: float, end: float) -> dict:
    r = _blank()
    root = Path(os.path.expanduser("~/.claude/projects"))
    if not root.exists():
        return r
    for f in root.rglob("*.jsonl"):
        try:
            fh = open(f, encoding="utf-8", errors="replace")
        except Exception:
            continue
        with fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                msg = o.get("message") if isinstance(o, dict) else None
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                ts = _iso_to_ts(o.get("timestamp"))
                if ts is None or not (start <= ts < end):
                    continue
                inp = _num(u.get("input_tokens"))
                cr = _num(u.get("cache_read_input_tokens"))
                cw = _num(u.get("cache_creation_input_tokens"))
                out = _num(u.get("output_tokens"))
                _merge(r, {"requests": 1, "input": inp, "cache_read": cr,
                           "cache_write": cw, "output": out, "total": inp + cr + cw + out})
    return r


def collect_codex(start: float, end: float) -> dict:
    r = _blank()
    root = Path(os.path.expanduser("~/.codex/sessions"))
    if not root.exists():
        return r
    for f in root.rglob("*.jsonl"):
        try:
            fh = open(f, encoding="utf-8", errors="replace")
        except Exception:
            continue
        with fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                pl = o.get("payload") if isinstance(o, dict) else None
                if not isinstance(pl, dict):
                    continue
                u = pl.get("usage")
                if not isinstance(u, dict):
                    continue
                ts = _iso_to_ts(o.get("timestamp"))
                if ts is None or not (start <= ts < end):
                    continue
                inp_all = _num(u.get("input_tokens"))
                cr = _num(u.get("cached_input_tokens"))
                cw = _num(u.get("cache_write_input_tokens"))
                out = _num(u.get("output_tokens"))
                inp = max(0, inp_all - cr - cw)  # Codex 的 input_tokens 已含缓存
                declared = _num(u.get("total_tokens"))
                total = declared if declared else inp + cr + cw + out
                _merge(r, {"requests": 1, "input": inp, "cache_read": cr,
                           "cache_write": cw, "output": out, "total": total})
    return r


def collect_zcode(start: float, end: float) -> dict:
    r = _blank()
    db = Path(os.path.expanduser("~/.zcode/cli/db/db.sqlite"))
    if not db.exists():
        return r
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=8)
    except Exception:
        return r
    with con:
        try:
            rows = con.execute(
                "select input_tokens,cache_read_input_tokens,cache_creation_input_tokens,"
                "output_tokens,computed_total_tokens,started_at from turn_usage"
                " where started_at>=? and started_at<?",
                (int(start * 1000), int(end * 1000))).fetchall()
        except Exception:
            return r
    for inp_all, cr, cw, out, declared, _ts in rows:
        inp_all, cr, cw, out = _num(inp_all), _num(cr), _num(cw), _num(out)
        inp = max(0, inp_all - cr - cw)
        total = _num(declared) or inp + cr + cw + out
        _merge(r, {"requests": 1, "input": inp, "cache_read": cr,
                   "cache_write": cw, "output": out, "total": total})
    return r


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------
COLLECTORS = [
    ("Claude Code", collect_claude),
    ("Codex", collect_codex),
    ("ZCode", collect_zcode),
]

UNAVAILABLE = ("Cursor（本地不存 token）", "Kun（本地不存 token）",
               "CodeBuddy（本地不存 token）", "DeepSeek（仅会话累计，无法按天拆）")


def collect_day(day: str) -> dict:
    start, end = _day_range(day)
    per_tool = {}
    for name, fn in COLLECTORS:
        try:
            per_tool[name] = fn(start, end)
        except Exception as e:
            per_tool[name] = _blank()
            per_tool[name]["_error"] = str(e)[:80]
    total = _blank()
    for v in per_tool.values():
        _merge(total, v)
    return {"day": day, "per_tool": per_tool, "total": total, "unavailable": UNAVAILABLE}


def fmt(n: int) -> str:
    if n >= 1_000_000:
        return f"{n/1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)


def cli_main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    args = sys.argv[1:]
    cmd = args[0] if args else "day"
    day = args[1] if len(args) > 1 else datetime.now().strftime("%Y-%m-%d")
    if cmd == "probe":
        roots = {
            "Claude": os.path.expanduser("~/.claude/projects"),
            "Codex": os.path.expanduser("~/.codex/sessions"),
            "ZCode": os.path.expanduser("~/.zcode/cli/db/db.sqlite"),
            "DeepSeek": os.path.expanduser("~/.deepseek/sessions"),
        }
        for k, v in roots.items():
            print(f"{k}: {'存在' if os.path.exists(v) else '无数据'}")
        return 0
    r = collect_day(day)
    print(f"=== {day} Token 用量 ===")
    for name, v in r["per_tool"].items():
        err = v.get("_error")
        print(f"{name:12s} 请求 {v['requests']:4d}  total {fmt(v['total']):>9s} "
              f"(in {fmt(v['input'])} / cacheR {fmt(v['cache_read'])} / "
              f"cacheW {fmt(v['cache_write'])} / out {fmt(v['output'])})"
              + (f"  [错误:{err}]" if err else ""))
    t = r["total"]
    print(f"{'合计':12s} 请求 {t['requests']:4d}  total {fmt(t['total']):>9s} "
          f"(in {fmt(t['input'])} / cacheR {fmt(t['cache_read'])} / "
          f"cacheW {fmt(t['cache_write'])} / out {fmt(t['output'])})")
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
