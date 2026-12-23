# jfox pi-plugin

面向 `pi-coding-agent` 的 JFox 扩展集合，包含两项独立扩展：

1. **`extensions/jfox-rules.ts`（#695，静态全局规则挂载）**：在扩展初始化期一次性读取全仓唯一静态规则源文件 [`packages/antigravity-plugin/rules/AGENTS.md`](../antigravity-plugin/rules/AGENTS.md) 并缓存到内存常量，在 `before_agent_start` 中优先写入 Pi 1.11+ 结构化段落 `event.systemPromptOptions.sections.jfox_rules`（旧版 Pi 或上游已设 `forceSystemPrompt` 时自动降级为幂等拼接）。规则正文完全静态、每轮零磁盘 I/O，跨轮逐字节恒等，**100% 保持 DeepSeek / Claude 前缀缓存命中率**。
2. **`extensions/jfox-prompt-capture.ts`（#462，user prompt 采集）**：把 pi 交互会话中真人输入的 prompt 记录进 jfox 记录层（#399）。

## 工作原理

### 静态全局规则（`jfox-rules.ts`）

- 与 Antigravity 插件共用 `packages/antigravity-plugin/rules/AGENTS.md` 作为单一事实源，涵盖跨库永久笔记检索（`--all-kb`）、按 `hit.kb` 执行 `jfox show --kb`、多库写入显式 `--kb` 且严禁 `jfox kb switch`、只读挂载库禁写四条规则。
- 仅在扩展加载时执行一次 `readFileSync`（经 `realpath` 解析，支持软链安装）并常驻内存；`before_agent_start` 回调内零磁盘读写。
- 检测到 `JFOX_INTERNAL_SESSION` 命中 `auto-summary`/`gem-synth`/`prompt-judge`，或 `JFOX_RULES_DISABLE=1`/`true` 时跳过注入；规则文件缺失时静默降级（fail-open），绝不阻塞 pi 会话。

### Prompt 采集（`jfox-prompt-capture.ts`）

监听 pi 的 `input` 事件，过滤程序注入（`source === "extension"` / `"print"`）、非交互单发模式（`ctx.mode` 为 `"print"` / `"json"` 或 `ctx.hasUI === false`，如 `pi -p` / `pi --mode json` 后台分类器，#557）与 JFox 内部 session，仅采集交互 TUI 与 RPC 真人会话输入。把用户输入合成为 CC 兼容事件后：先原子写本地 spool，再尽力 POST jfox daemon 的 `/api/prompt`。daemon 确认落盘（stored/duplicate/skipped）后删除 spool；daemon 不可用时 spool 保留，`jfox prompts drain` 恢复。全程不阻塞 pi。

## 前置条件

- jfox ≥ 1.14.0（记录层 `/api/prompt` 端点）；source 透传需包含 #462 改动的发布版本——旧 daemon 收到 pi 事件时按 claude-code 记录，功能不破坏，建议升级
- jfox daemon 运行中（`jfox daemon start`）；停机也能采（spool 兜底）

## 安装

### 方式一：挂载为 Pi 包（推荐，自动加载 Skills 与静态规则）

若已在 `~/.pi/agent/settings.json` 的 `packages` 中挂载本仓库，仓库根 [`package.json`](../../package.json) 的 `pi.extensions` 会自动暴露 `packages/pi-plugin/extensions/jfox-rules.ts`，执行 `git pull` 后在 Pi 中运行 `/reload` 即可生效。

### 方式二：手动软链/拷贝单文件到 `~/.pi/agent/extensions/`

`jfox-prompt-capture.ts` 默认按需手动启用（不随 `package.json` 自动挂载，避免既有拷贝安装用户触发重复采集）；`jfox-rules.ts` 也可单独软链启用（Pi 会按 `realpath` 自动去重）：

```bash
# 符号链接方式（推荐，仓库更新后 git pull + /reload 即生效）
ln -s "$(pwd)/packages/pi-plugin/extensions/jfox-prompt-capture.ts" ~/.pi/agent/extensions/
ln -s "$(pwd)/packages/pi-plugin/extensions/jfox-rules.ts" ~/.pi/agent/extensions/

# 拷贝方式（若脱离仓库单独拷贝 jfox-rules.ts，请同时通过 JFOX_RULES_FILE 指定规则文件路径）
cp packages/pi-plugin/extensions/jfox-prompt-capture.ts ~/.pi/agent/extensions/
```

## 从个人全局 `AGENTS.md` 迁移

如果你此前在 `~/.pi/agent/AGENTS.md` 中手写过「知识优先：先查 JFox 永久笔记」段落，确认 `jfox-rules.ts` 生效后建议清理 `~/.pi/agent/AGENTS.md` 中重复的 JFox 段落，避免重复注入浪费上下文。本扩展不会自动修改你的个人全局 `AGENTS.md`。

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `JFOX_DAEMON_URL` | `http://127.0.0.1:18700` | jfox daemon 地址（`jfox-prompt-capture.ts`） |
| `JFOX_PROMPT_SPOOL_DIR` | `~/.zettelkasten/prompt-spool` | 本地 spool 目录（`jfox-prompt-capture.ts`） |
| `JFOX_INTERNAL_SESSION` | （未设置） | 命中 `auto-summary`/`gem-synth`/`prompt-judge` 时跳过采集与规则注入（防反馈循环，由 jfox 内部 runner 设置） |
| `JFOX_RULES_FILE` | 仓库内 `packages/antigravity-plugin/rules/AGENTS.md` | 覆盖 `jfox-rules.ts` 启动期读取的静态规则文件路径 |
| `JFOX_RULES_DISABLE` | （未设置） | 设为 `1` 或 `true` 时禁用 `jfox-rules.ts` 的规则注入 |

## 验证

在 pi 里发一条消息，然后：

```bash
jfox prompts list --json | head -40
```

最新记录应含 `"source": "pi-coding-agent"`，`prompt` 为输入原句。

## 开发测试

无 npm 依赖，node ≥ 22.6 直跑：

```bash
node --experimental-strip-types packages/pi-plugin/test/run-tests.ts
```
