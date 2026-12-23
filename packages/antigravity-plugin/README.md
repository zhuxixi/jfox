# JFox Antigravity Plugin

Google Antigravity（App 2.0 与 `agy` CLI 共用 `~/.gemini/config/plugins/`）的原生插件，提供两项能力：

- **Prompt 采集 Hook（#651）**：通过 `PreInvocation` 生命周期 Hook 记录每次用户输入到 JFox prompt 记录层（`POST /api/prompt` + `user_prompts` 表，标记 `source: "antigravity"`）。
- **静态全局规则（#695）**：通过 `rules/AGENTS.md` 自动向活跃规则集注入 JFox 知识优先检索（`--all-kb`）、按命中库查看（`jfox show --kb <hit.kb>`）、显式 `--kb` 写入路由（禁止 `jfox kb switch`）与只读挂载库禁写约束；启用插件即生效、禁用即卸载，完全不触碰用户个人 `~/.gemini/config/AGENTS.md`。该文件同时是 Pi 侧 `packages/pi-plugin/extensions/jfox-rules.ts` 的唯一静态规则源文件。

## 设计要点

- **零第三方依赖**：仅依赖 Node.js 内置模块（`scripts/jfox-prompt-capture.mjs`）。
- **每轮只采一次**：`PreInvocation` 在单轮多步工具调用的每次模型请求前都会触发，脚本仅在 `invocationNum === 0`（或 proto3 省略默认 0 的 `PreInvocation`）时采集，避免重复入库。
- **不阻塞关键路径**：主进程毫秒级原子写本地 spool（`~/.zettelkasten/prompt-spool/<uuid>.json`），随后分离后台子进程（fire-and-forget）向 daemon 发起 `POST /api/prompt`，主进程立即向 `stdout` 输出 `{}` 并以 `0` 退出。
- **停机兜底**：仅当 daemon 明确返回 `stored` / `duplicate` / `skipped` 时删除 spool；daemon 停机或超时时保留 spool 文件，待 daemon 启动自动补送（#594）或 `jfox prompts drain` 恢复，并保留原始 UTC `captured_at` 时间戳。
- **防反馈循环与子代理过滤**：检测到 `JFOX_INTERNAL_SESSION` 为 `auto-summary` / `gem-synth` / `prompt-judge`，或 `rootConversationId` 存在且不同于当前 `conversationId`（subagent 调用）时静默跳过。

## 安装

将本目录复制或符号链接到 `~/.gemini/config/plugins/jfox`（同时覆盖 Antigravity App 2.0 与 `agy` CLI）：

```bash
# 方式一：符号链接（跟随仓库更新）
mkdir -p ~/.gemini/config/plugins
ln -s "$(pwd)/packages/antigravity-plugin" ~/.gemini/config/plugins/jfox

# 方式二：复制安装
mkdir -p ~/.gemini/config/plugins/jfox
cp -r packages/antigravity-plugin/. ~/.gemini/config/plugins/jfox/
```

安装并启用后，可执行 `agy plugin list` 确认 `jfox` 插件包含 `1 hook, 1 rule`。

## 从个人全局 `AGENTS.md` 迁移

如果你此前在 `~/.gemini/config/AGENTS.md` 中手写过「知识优先：先查 JFox 永久笔记」段落，启用本插件后建议删除个人 `AGENTS.md` 中的重复 JFox 段落，保留你的其他个人规则，避免同一会话内重复注入。本插件不会自动修改你的个人全局 `AGENTS.md`。

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `JFOX_DAEMON_URL` | `http://127.0.0.1:18700` | JFox daemon HTTP 地址 |
| `JFOX_PROMPT_SPOOL_DIR` | `~/.zettelkasten/prompt-spool` | 本地原子 spool 目录 |
| `JFOX_INTERNAL_SESSION` | （空） | 内部会话哨兵（`auto-summary` / `gem-synth` / `prompt-judge` 时跳过） |

## 配合 `jfox prompts judge` 读取 transcript

新版本默认将以下目录纳入 `prompt_capture.transcript_roots` 白名单：

- `~/.claude/projects`
- `~/.gemini/antigravity/brain`
- `~/.gemini/antigravity-cli/brain`
- `~/.gemini/antigravity-ide/brain`

旧版本 `~/.zk_config.json` 若持久化了旧默认 `["~/.claude/projects"]`，升级后加载配置时会自动补入上述三个 Antigravity brain 目录；若曾自定义过 `prompt_capture.transcript_roots`，请按需手动追加对应路径。

## 运行测试

```bash
node packages/antigravity-plugin/test/run-tests.mjs
```
