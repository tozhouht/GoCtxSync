# GoCtxSync · 跨 AI 编程工具上下文同步

Claude Code / Codex / Cursor / ZCode 各用各的会话库，切换工具就丢上下文——
在 Claude 里聊到一半的方案，到 Cursor 里要从头讲一遍。

GoCtxSync 解决这个问题，分两层：

| 层 | 机制 | 点击次数 |
|---|---|---|
| **文件交接**（`ctxsync.py`） | 把各家会话蒸馏进项目内 `.ai/` 目录，任何工具开工前读 `AGENTS.md` 接上 | 收工跑一次 `ctx sync` |
| **共享记忆库**（`memd.py`） | SQLite + MCP：写入靠会话库自动索引，读取靠 Claude 钩子注入 / 其他工具一句「读取交接简报」 | **零点击** |

纯 Python 标准库，无任何第三方依赖，支持 Windows / macOS / Linux。

## 为什么不直接同步会话原文

| 做法 | 问题 |
|---|---|
| 把 A 工具的 transcript 塞给 B 工具 | 前缀缓存 / thinking 签名 / 工具调用 ID 全不兼容，模型当成"别人的聊天记录"，还烧掉几万 token |
| 靠单个大文件当记忆 | 越写越长，重要信息被日志噪音稀释，最终没人读 |
| 靠模型自己"记得" | 换工具即失忆，不可控 |

真正能跨工具传递的只有三样：**当前状态、已定决策、踩过的坑**。
会话原文里 90% 是工具调用日志，蒸馏掉才有人读。示例见 [sample-BRIEF.md](sample-BRIEF.md)。

## 支持的会话库（8 家）

| 工具 | 位置 | 状态 |
|---|---|---|
| Claude Code | `~/.claude/projects/<编码cwd>/*.jsonl` | ✅ |
| Codex | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | ✅ |
| ZCode | `~/.zcode/cli/db/db.sqlite` | ✅ |
| Cursor | `~/.cursor/projects/<编码cwd>/agent-transcripts/` | ✅ 需按项目索引 |
| DeepSeek | `~/.deepseek/sessions/<sid>.json` | ✅ |
| Kun | `~/.kun/data/index.sqlite3` + `threads/*/messages.jsonl` | ✅ |
| CodeBuddy | `%APPDATA%/CodeBuddy CN/.../genie-history/` | ✅ 结构已适配 |
| Reasonix | `~/.reasonix/` | ❌ 无会话数据可读 |

只读会话库，不修改、不删除任何原始记录。各家格式升级导致解析失败时会跳过并提示，不会中断。

## 快速开始

前置：Python ≥ 3.10（只用标准库）。

```bat
git clone https://github.com/tozhouht/GoCtxSync.git
cd GoCtxSync
python setup.py
```

`setup.py` 依次完成（全部可重复执行，带备份）：

1. 校验 Python 版本，复制 12 个文件到 `~/.ctxsync/`，复制后立即编译校验
2. 把 `~/.ctxsync` 写入用户级 PATH（Windows 写注册表并广播，新开终端生效）
3. 调 `install_mcp.py` 注册 Claude Code / Codex / Cursor / ZCode 的 MCP 与钩子

然后：

```bat
:: 新开一个终端，到你的项目里
cd D:\work\your-project
ctx init          :: 落地 AGENTS.md 协议 + .ai/ 目录
mem index --all   :: 首次全量建库（约 10s）
```

各工具里的使用方式：

- **Claude Code**：打开即用（SessionStart 钩子自动注入简报）
- **Codex / Cursor / ZCode**：说一句「读取交接简报」即可触发 `mem_brief`
- **ZCode**：安装器会自动写入 `~/.zcode/cli/config.json` 的 `mcp.servers`，无需手动配置

## 项目内生成什么

`ctx init` 之后，项目里多出（不覆盖你已有的内容，受管段用标记维护）：

```
<项目>/
├── AGENTS.md              # 唯一真源：上下文协议 + 受管段（重跑 init 只更新受管段）
├── CLAUDE.md / GEMINI.md / QODER.md   # adapter：指向 AGENTS.md
├── .cursor/rules/context.mdc
├── .github/copilot-instructions.md
└── .ai/
    ├── STATE.md           # 当前阶段 / 进行中 / 下一步 / 阻塞（收工前人工更新）
    ├── DECISIONS.md       # 决策 + 理由（防止新工具推翻旧方案）
    ├── GOTCHAS.md         # 环境陷阱
    ├── BRIEF.md           # 【自动生成】其他工具最近会话蒸馏
    └── sessions/          # 【自动生成】单会话明细
```

## 共享记忆库（memd.py）

```
        Claude Code ─┐                      ┌─ SessionStart 钩子 → 注入简报
        Codex ───────┼── MCP stdio ──┐      │
        Cursor ──────┘               ├─ ~/.ctxmem/memory.db（WAL）
                                     │      │
        各家会话库 ──增量 index───────┘      └─ mem_commit → 笔记表
```

关键设计：**MCP 不是自动化来源**，它只是共享存储 + 给模型的接口。
零点击来自两条钩子——一条写（会话结束自动索引）、一条读（会话开始自动注入）。
不需要常驻进程、不需要后台服务。

### MCP 工具

| 工具 | 作用 |
|---|---|
| `mem_brief` | 读本项目交接简报（其他工具在做什么、已定决策、踩过的坑） |
| `mem_search` | 全库检索（项目名、报错、函数名都能搜） |
| `mem_commit` | 记一条 `decision` / `gotcha` / `state` / `note`，其他工具立刻可见 |
| `mem_log` | 生成当天工作日志 HTML（Token 用量 + 各工具进展 + 决策/踩坑/状态），可发邮件 |

### 常用命令

```bat
ctx init / ctx sync / ctx scan       :: 文件交接层
mem brief                            :: 当前目录的交接简报（先自动增量索引）
mem search "关键词"                  :: 全库检索
mem commit -p . --kind decision --text "..."
mem index -p .                       :: 增量索引当前项目
mem index -p "项目路径" --full       :: 单项目全量补录（老会话救急）
mem index --all                      :: 全量重建
```

## 工作日志与邮件（mem_log）

在任何编程工具里说一句「**生成工作日志**」或「**把工作日志发到 xxx@xx.com**」，
`mem_log` 从记忆库汇总本项目当天内容，生成一份自包含 HTML 页面（浏览器/邮箱直接看），
并可通过 SMTP 发到指定邮箱。页面含：今日概览、Token 用量、各工具进展、决策/踩坑/状态、补充说明。

```bat
mem log --to "boss@example.com"      :: 生成并发邮件
mem log --to "a@x.com,b@x.com" --extra "今天完成了支付模块重构"
mem log --no-send                    :: 只生成 HTML
```

页面落在 `~/.ctxmem/logs/工作日志-<项目>-<日期>.html`，长期留档。
MCP 工具 `mem_log` 参数：`project` / `date` / `to` / `extra` / `send` / `title`。

**Token 用量统计**：页面含独立章节，统计当天 Claude Code / Codex / ZCode 的 Token 用量
（分输入 / 缓存读 / 缓存写 / 输出），数据直读各工具原始会话库，不折算金额。
Cursor / Kun / CodeBuddy 本地不存 token、DeepSeek 只有会话累计值无法按天拆，标注为「未纳入」。
单独查看：`python tokens.py day [YYYY-MM-DD]`。

**首次配置邮件（一次性，凭据只存本机）**：

```bat
mem mail-init        :: 生成 ~/.ctxmem/mail.json 模板
mem mail-status      :: 检查配置是否就绪（不显示密码）
mem mail-test        :: 发测试邮件验证
```

编辑 `~/.ctxmem/mail.json`：填发件邮箱、`password`（邮箱 **SMTP 授权码**，不是登录密码）、收件人 `to`。
QQ `smtp.qq.com:465`、163 `smtp.163.com:465`（SSL）；Gmail `smtp.gmail.com:587`（`smtp_ssl` 改 `false`）。
没有收件人时只生成 HTML、不发送。授权码只存本地，不进代码、不进日志、不回传。

## 自动触发配置

`install_mcp.py` 自动写入（带备份，可 `--dry-run` 预览）：

- Claude Code：`~/.claude.json`（mcpServers）+ `~/.claude/settings.json`（SessionStart / SessionEnd 钩子）
- Codex：`~/.codex/config.toml`（`[mcp_servers.ctxmem]`）
- Cursor：`~/.cursor/mcp.json`（保留已有的其它服务）

## 已知边界

- Codex / Cursor / ZCode 没有 SessionStart 钩子，第一次读靠 AGENTS.md 里那句
  「开工先调 mem_brief」，多花一次工具调用；Claude Code 是硬注入，零损耗。
- `mem_commit` 是模型自觉，不保证每次都记。**决策类信息最好同时写进 `.ai/DECISIONS.md`**，双写才稳。
- 索引按项目路径隔离：路径改名 / 搬盘符等于新项目，重新 `ctx init` 即可。
- 一个工具在项目根开、另一个在子目录开：`mem_brief` 会自动向上找 `.ai/` 归一到项目根，
  精确匹配落空时按目录树兜底。

## 排错

**简报说"没有任何会话记录"**：多半是老会话没进索引（默认增量扫），补一次全量：
`mem index -p "项目路径" --full`。

**客户端说"没有 mem_brief 这个工具"**：九成是 MCP 服务启动失败。Codex 查
`~/.codex/logs_2.sqlite` 里 `ctxmem` 相关记录；根因常见于 stdout 编码——
`memd.py` 已直接写 `sys.stdout.buffer` 的 UTF-8 字节规避。自检：

```bat
python ~/.ctxsync/memd.py mcp
:: 手动粘贴 {"jsonrpc":"2.0","id":2,"method":"tools/list"} 回车，
:: 应立刻返回三个工具名。
```

**钩子不生效**：Claude Code 的钩子必须写在 `~/.claude/settings.json`，
写在 `~/.claude.json` 里的 hooks 是无效的（旧版安装器的坑，现已自动清理）。

## License

[MIT](LICENSE)
