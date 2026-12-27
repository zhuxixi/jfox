---
name: jfox-common
description: |
  Manage and maintain Zettelkasten knowledge bases through jfox CLI.
  Use when user wants to create a knowledge base, switch between knowledge bases,
  check knowledge base status, run health checks, diagnose problems, perform CRUD
  operations on notes, or manage the embedding daemon.
  Triggers on: "创建知识库", "初始化", "知识库管理", "切换知识库", "重命名知识库",
  "删除知识库", "检查知识库", "知识库健康", "知识库体检", "知识库诊断", "守护进程",
  "启动 daemon", "停止 daemon", "kb status", "create knowledge base", "init",
  "kb management", "health check", "knowledge base decay", "jfox 命令参考",
  "jfox CRUD", "embedding daemon", "switch kb", "list kb", "remove kb",
  "add note", "edit note", "delete note", "list notes",
  "挂载知识库", "只读挂载", "同步挂载", "卸载知识库", "mount kb", "jfox mount".
---

# JFox 知识库管理、命令参考与健康检查

管理知识库的完整生命周期；作为 jfox 笔记命令（add/edit/delete/list/show/refs/daily）的权威参考；提供定期健康检查与衰减信号检测。

## 1. 前置条件

确认 jfox 已安装：

```bash
jfox --version
```

未安装时：`uv tool install jfox-cli`

## 2. 知识库路径约定

所有知识库存储在 `~/.zettelkasten/` 下：

| 命令 | 知识库名称 | 路径 |
|------|-----------|------|
| `jfox init` | default | `~/.zettelkasten/default/` |
| `jfox init --name work` | work | `~/.zettelkasten/work/` |
| `jfox init --name research` | research | `~/.zettelkasten/research/` |

自定义路径须在 `~/.zettelkasten/` 下（CLI 强制限制）。

> **只读挂载知识库（`jfox mount`，#536）**：外部本地目录或 Git 仓库通过 `jfox mount add` 只读接入，源目录保持在原路径（绝不写入源仓），本机缓存与索引隔离存放在 `~/.zettelkasten/.mounts/<name>/.zk/`（远端 Git URL 克隆副本位于 `~/.zettelkasten/.mounts/<name>/repo/`）。

## 3. 知识库生命周期

### 3.1 检查现有知识库

```bash
jfox kb list --json
```

如果已有知识库，告知用户并询问是使用现有知识库还是创建新知识库。

### 3.2 创建知识库

**默认知识库（首次使用）：**

```bash
jfox init
```

**命名知识库：**

```bash
jfox init --name <name> --desc "<description>"
```

示例：

```bash
jfox init --name work --desc "工作笔记"
jfox init --name research --desc "研究笔记"
jfox init --name personal --desc "个人知识库"
```

**自定义路径（必须在 ~/.zettelkasten/ 下）：**

```bash
jfox init --name <name> --path ~/.zettelkasten/<custom-path>
```

### 3.3 创建后验证

```bash
jfox kb current --json
jfox status --json
```

确认知识库已注册、目录结构已创建、状态显示 0 条笔记。

### 3.4 切换与重命名

```bash
jfox kb switch <name>               # 切换知识库
jfox kb info <name> --json          # 查看详情
jfox kb current --json              # 当前知识库
jfox kb rename <old> <new>          # 重命名
```

### 3.5 删除知识库

```bash
jfox kb remove <name>               # 仅注销，保留笔记文件
jfox kb remove <name> --force       # 删除知识库（含笔记文件，不可恢复）
```

### 3.6 查看状态

```bash
jfox status --json                  # 当前知识库状态
```

### 3.7 只读挂载外部 / Git 知识库（`jfox mount`）

适用于多机协作（如笔记本与台式机互挂）或接入他人/团队只读 Git 知识库。挂载库保持独立知识网络与只读边界，参与 `jfox search --all-kb` / `--kb` 跨库检索，且对外部源仓**绝对零写入**。

```bash
# 挂载本地目录、本地 Git 仓库或远端 Git URL（--type auto 自动识别 git / dir）
jfox mount add <name> <source> --json
jfox mount add laptop git@github.com:me/laptop-kb.git --branch main --owner laptop --json
jfox mount add peer /path/to/repo --include "shared/**" --exclude "hosts/desktop/**" --json

# 可选参数：--no-sync（仅注册不首次同步）、--no-default-search（设 searchable=false，不进 --all-kb）
jfox mount list --json              # 列出所有只读挂载库（含 indexed_notes / last_commit）
jfox mount info <name> --json       # 查看挂载详情、过滤规则与缓存路径

# 增量同步（优先 git diff，R100 纯重命名零重嵌；非 Git/规则变更/force-push 自动降级 sha256 差量）
jfox mount sync <name> --json       # 远端托管克隆默认 pull；本地外部 Git 仓默认零写入不 pull
jfox mount sync <name> --pull --json      # 显式允许对本地 Git 源仓执行 git pull --ff-only
jfox mount sync <name> --no-pull --json   # 跳过 pull（含远端克隆），仅按磁盘现状增量索引
jfox mount sync <name> --full --json      # 强制全量重建本机缓存索引
jfox mount sync --all --json              # 同步全部已注册挂载库

# 卸载挂载库（仅清理 ~/.zettelkasten/.mounts/<name>/，绝不删除外部本地源目录）
jfox mount remove <name> --json
```

**只读边界与同步注意事项：**

- **严禁写入与切换**：对只读挂载库执行 `add` / `edit` / `delete` / `archive` / `unarchive` / `index repair` / `index rebuild` / `ingest-log` / `bulk-import` / `redirect` 等写操作会返回 `code: "kb_readonly"`（exit 1）；`kb switch` 与 `moc create/update/add-member/remove-member` 同样被拒绝（exit 1，`error` 含 `"mounted read-only"`，无 `code` 字段）。
- **跨库只读查阅**：查看挂载库笔记使用 `jfox show <id_or_title> --kb <mount>`；不要从本地笔记用 `[[...]]` 跨库链接挂载库笔记。
- **索引补建与刷新**：挂载库不走 `jfox index repair`；在无 embed 环境跳过语义索引或部分向量写入失败后，待补装语义组件/恢复 daemon，重新运行 `jfox mount sync <name>` 会自动补建 `semantic_pending` 条目（必要时用 `--full`）。
- **过滤与解析**：`--exclude` 黑名单优先级高于 `--include` 白名单，`.git` / `.zk` / `bookshelf` 固定排除；仅索引带合法 jfox YAML frontmatter（含非空 `id`）的 `.md` 文件，普通 `README.md` 自动跳过。

## 4. Canonical 笔记 CRUD 参考

> **本节是 jfox 笔记命令的权威参考；ingest、organize、session-summary 技能直接引用此处，仅在文档中记录自身工作流相关的差异（如标签命名、特殊参数）。**

### 4.1 共享约定

- 所有命令均支持 `--kb <name>` 指定目标知识库，省略时使用当前默认知识库
- 大部分命令支持 `--format json` 输出 JSON，也可使用快捷方式 `--json`（两者等价）。下文示例统一使用 `--json`。`jfox show` 默认输出原始 Markdown，加 `--json` 输出结构化字段（content/content_body/tags/links/backlinks 等）
- **JSON 解析与 `jq` 约定（#502 / #560）**：所有 `--json` 顶层都是含布尔字段 `"success": true/false` 的 JSON 对象，**禁止对顶层直接用 `.[]`**（会命中 `success` 报 `Cannot index boolean`）。`jfox search --json` 与 `jfox suggest-links --json` 均支持同构的 `.results[]`（及条目顶层 `.id` / `.title` / `.type` / `.score`）。注意 `suggest-links` 的 `semantic`（cosine）与 `keyword`（0.3–0.6 合成分）量纲不同，勿用统一 `select(.score >= 0.6)` 过滤，应直接依赖命令自带的 `--threshold` 或按 `match_type` 分流：

```bash
# search 与 suggest-links 共用同一套 jq（suggest-links 也保留 .suggestions[] 兼容）
jfox search "关键词" --type permanent --json | jq -r '.results[] | "\(.id)\t\(.title)\t\(.score)"'
jfox suggest-links "内容摘要" --json | jq -r '.results[] | "\(.id)\t\(.title)\t\(.match_type)\t\(.score)"'
```

- 长内容或含特殊字符时，使用 `--content-file <path>` 从文件读取；`--content-file -` 表示从 stdin 读取，可避免 shell 转义问题

### 4.2 添加笔记

```bash
# 快速添加（内容直接作为参数）
jfox add "笔记内容，支持 [[其他笔记标题]] 链接" --title "笔记标题"

# 指定类型、原型（9 套之一）和标签
jfox add "内容" --title "标题" --type permanent --subtype adr --tag design --tag backend

# 创建待验证假设或带截至日期的快照
jfox add "假设内容" --title "标题" --type permanent --subtype eval --status hypothesis --as-of 2026-12-27

# 从文件读取内容（v0.2.1+，适合长文本）
jfox add --content-file notes/draft.md --title "标题" --type literature

# 从 stdin 读取
cat notes.txt | jfox add --content-file - --title "标题"

# 使用内置模板（含 9 套 permanent 原型模板：gotcha/playbook/mechanism/profile/adr/rule/eval/study/snapshot）
jfox add "核心结论" --template adr --title "某选型决策"
jfox add "阶段摘要" --template snapshot --title "M4 里程碑现状"   # 自动写入 subtype=snapshot 与当天 as_of
```

笔记类型：

- `fleeting`（默认）— 快速捕获，稍后提炼
- `literature` — 阅读笔记
- `permanent` — 已提炼的知识；支持 9 套原型 `--subtype`（`gotcha` / `playbook` / `mechanism` / `profile` / `adr` / `rule` / `eval` / `study` / `snapshot`）与正交状态轴 `--status`（`active` 缺省 / `hypothesis` 待验证假设 / `deprecated` 已过时）及 `--as-of YYYY-MM-DD`
- `session` — AI Agent 会话记录（用法及 `--topic` 必填参数详见 `/skill:jfox-session-summary`）

**session agent 溯源（#578 / #639）**：

```bash
jfox add "<content>" --type session --topic <topic> \
  --agent <agent> \
  --session-path "<session-path>" \
  --agent-model "provider/model"
```

- `--agent` — 产生会话的 coding agent（`claude-code` / `kimi-code` / `pi-coding-agent` / `antigravity`）
- `--session-path` — agent 原始 session 文件绝对路径（`~` 会展开；不校验文件是否存在；Pi 为 `$PI_SESSION_FILE`，Antigravity 为当前会话的 `transcript.jsonl` 绝对路径）
- `--agent-model` — 会话使用的模型，`provider/modelId` 形式（取不到时省略）

### 4.3 编辑笔记

```bash
# 编辑内容和标题
jfox edit <note_id> --content "新内容" --title "新标题"

# 从文件读取内容（v0.2.1+，适合长文本）
jfox edit <note_id> --content-file updated.md

# 修改标签和类型
jfox edit <note_id> --tag new-tag1 --tag new-tag2 --type permanent

# 修改永久笔记原型、状态与截至日期（切回 --status active 自动清空 superseded_by 与 deprecated_reason）
jfox edit <note_id> --subtype rule --as-of 2026-12-27
jfox edit <note_id> --status active

# 在指定知识库中编辑
jfox edit <note_id> --kb work --content "新内容"
```

编辑会保留原始笔记 ID 和创建时间。

### 4.4 删除、归档与过时标记

```bash
jfox delete <note_id>               # 需确认
jfox delete <note_id> --force       # 跳过确认（硬删，不可恢复）
jfox archive <note_id>              # 归档（软删除）：文件保留，默认列表和搜索中隐藏
jfox unarchive <note_id>            # 恢复归档笔记
jfox deprecate <id_or_title> --by <新ID或标题> --reason "<原因>" --json  # 标记永久笔记为已过时（默认列表与搜索隐藏，不改标题）
jfox edit <note_id> --status active # 恢复过时永久笔记为激活态（自动清空过时元信息）
jfox list --archived --json         # 仅列出已归档笔记（配合 unarchive 找回）
jfox list --status deprecated --json  # 仅列出已过时永久笔记
```

> 清理已提炼的源笔记优先用 `archive`（软删除可恢复）；永久笔记因方案演进而过时优先用 `deprecate`（保留历史与替代链，避免手改标题前缀）；`delete --force` 仅用于确认要永久删除的场景。

### 4.5 查看笔记

```bash
jfox show <id_or_title>                         # 查看笔记完整内容（默认 Markdown；--json 输出结构化字段）
jfox list --json --limit 50                     # 列出笔记（默认隐藏 archived 与 deprecated）
jfox list --type permanent --json               # 按类型筛选
jfox list --subtype adr --json                  # 按永久笔记原型筛选
jfox list --status hypothesis --json            # 查看待验证假设笔记
jfox list --include-deprecated --json           # 包含已过时永久笔记
jfox daily --json                               # 今天的笔记
jfox daily --date 2026-04-01 --json             # 指定日期
jfox refs --search "<标题>" --json              # 查看反向链接
```

## 5. 健康检查

通过组合多个 jfox 命令采集指标，综合评估知识库健康状况。没有单独的 "health" 命令，需要从多个数据源收集并综合分析。

> 如果用户指定了目标知识库名称，在以下所有命令中追加 `--kb <name>` 参数。未指定时省略，使用当前默认知识库。

### 5.1 6 项指标采集

```bash
# 1. 知识库总体状态
jfox status --json [--kb <name>]

# 2. 图谱指标（--stats 和 --orphans 互斥，分开运行）
jfox graph --stats --json [--kb <name>]

# 3. 孤立笔记列表
jfox graph --orphans --json [--kb <name>]

# 4. 索引完整性
jfox index verify [--kb <name>]

# 5. 笔记清单（用于类型分布和日期分析）
jfox list --json --limit 500 [--kb <name>]

# 6. 未处理收件箱（fleeting + session 笔记）
jfox inbox --json --limit 100 [--kb <name>]
```

> **并行采集**：以上 6 条命令互相独立、只读，可用 pi 的 subagent 并行模式（`subagent` 的 `tasks` 并发派发）并行执行加速；任一失败不阻塞其余，最后汇总结果即可。

### 5.2 健康指标表

从采集数据中计算以下指标：

| 指标 | 数据来源 | 健康 | 警告 | 危险 |
|------|---------|------|------|------|
| **孤立比例** | `isolated_nodes / total_nodes` | < 20% | 20-40% | > 40% |
| **平均连接度** | `avg_degree` (图谱统计) | > 2.0 | 1.0-2.0 | < 1.0 |
| **收件箱积压** | `jfox inbox` 返回的 fleeting + session 笔记数 | < 10 | 10-30 | > 30 |
| **索引完整性** | `jfox index verify` 结果 | 全部通过 | -- | 任何异常 |
| **连通率** | `(total_nodes - isolated_nodes) / total_nodes` | > 0.8 | 0.6-0.8 | < 0.6 |
| **类型平衡** | fleeting 占 total 比例 | fleeting < 30% | 30-50% | > 50% |

### 5.3 衰减信号检测

分析指标，检测以下 5 种衰减模式：

#### 1. 知识孤岛（孤立比例过高）

- **信号**：> 40% 的笔记没有任何链接
- **原因**：笔记已记录但未与现有知识建立关联
- **修复**：调用 organize 技能（`/skill:jfox-organize`）查找并为孤立笔记添加链接

#### 2. Inbox 积压（未处理笔记过多）

- **信号**：> 30 条未处理的 fleeting 笔记
- **原因**：持续捕获想法，但未进行反思和提炼
- **修复**：调用 organize 技能（`/skill:jfox-organize`）处理收件箱

#### 3. 低连接度（平均连接度不足）

- **信号**：笔记平均链接数 < 1.0
- **原因**：添加笔记时未使用 `[[links]]` 语法
- **修复**：使用 `jfox suggest-links` 为现有笔记查找连接

#### 4. 索引失效（索引不同步）

- **信号**：`jfox index verify` 报告漏索引 / 孤儿
- **原因**：文件在 jfox CLI 之外被添加或删除
- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿（日常首选）。repair 修不了的三种情况：`jfox index verify` 本身执行报错——repair 不会运行，先按报错修好文件 / 目录 / 锁等读取问题；verify 通过但检索结果陈旧——verify 看不到原因（只对账 ID、不比对内容）：若内容在 CLI 之外被改过而 ID 未变，用 `jfox edit <id> --content-file <笔记路径>` 重新保存该笔记，批量则 `jfox index rebuild`；仅 BM25 关键词索引漂移——`jfox index bm25-status` 查看，`jfox index rebuild-bm25` 重建。`jfox index rebuild` 另用于：切换 embedding 模型；repair 报 `vector_dimension_warning`（先确认 embedding 模型一致）；ChromaDB 报 `Error finding id`。

#### 5. Hub 依赖（图谱结构脆弱）

- **信号**：Top 3 中心节点拥有 > 50% 的所有边
- **原因**：过度依赖少数"枢纽"笔记
- **修复**：创建中间笔记以分散连接

### 5.4 评分系统

计算总体评分（0-100）：

```
Score = 100
- min(orphan_ratio * 100, 40)                        # 最多扣 40 分
- min(max(0, 2.0 - avg_degree) * 10, 20)             # 最多扣 20 分
- min(max(0, inbox_count - 10), 20)                   # 最多扣 20 分
- (0 if verify_result["healthy"] else 20)             # 索引异常扣 20 分
```

评分对应等级：

| 分数 | 等级 | 状态 |
|------|------|------|
| 90-100 | A | 优秀 -- 健康，连接良好 |
| 75-89 | B | 良好 -- 存在少量问题 |
| 60-74 | C | 一般 -- 检测到衰减迹象 |
| 40-59 | D | 较差 -- 明显衰减 |
| 0-39 | F | 危险 -- 需要立即处理 |

### 5.5 报告格式

按以下格式呈现健康报告：

```
📊 知识库健康报告[KB: {kb_name}]

总体评分: {grade} ({score}/100)

✅ 索引完整性: {通过/未通过}
✅ 笔记总数: {N} (permanent: {X}, fleeting: {Y})
⚠️ 孤立笔记: {orphans}/{total} ({ratio}%) -- {建议}
⚠️ 平均连接度: {degree} -- {建议}
⚠️ 收件箱: {inbox_count} 条未处理 -- {建议}

详细指标:
- 集群数: {clusters}
- Top hubs: {hub_list}
- 连通率: {connectivity_ratio}

建议操作:
1. {最优先的操作}
2. {次要操作}
3. {可选优化}
```

使用默认知识库时显示 `[KB: default]`。

使用 emoji 指示器：

- ✅ 健康 / 通过
- ⚠️ 警告 / 需关注
- ❌ 危险 / 异常

### 5.6 运行时机建议

- **每周一次**：作为定期知识管理流程的快速健康检查
- **批量导入后**：验证索引和连接是否健康
- **整理前**：识别需要优先关注的区域
- **感觉知识库停滞时**：检测具体的衰减模式以对症下药

## 6. Daemon

```bash
jfox daemon start                               # 启动 embedding 守护进程
jfox daemon stop                                # 停止守护进程
jfox daemon status                              # 查看 PID、端口、模型信息
```

注意：daemon 依赖（fastapi、uvicorn）已作为必选依赖安装，`jfox daemon start` 可直接使用。批量整理 / 导入前启动 daemon 可加速 embedding 计算。

## 7. 命令参考速查

> 完整语法详见 §3–§6；本节按主题分组提供速查。

### 知识库生命周期

```bash
jfox init --name <name> --desc "<desc>"     # 创建知识库
jfox kb list --json                         # 列出所有知识库（含只读挂载库）
jfox kb switch <name>                       # 切换知识库
jfox kb info <name> --json                  # 查看知识库详情
jfox kb current --json                      # 当前知识库
jfox kb rename <old> <new>                  # 重命名
jfox kb remove <name>                       # 注销（保留文件）
jfox kb remove <name> --force               # 删除（含文件，不可恢复）
jfox status --json                          # 知识库状态
```

### 只读挂载（mount）

```bash
jfox mount add <name> <source> [--include ...] [--exclude ...] --json  # 只读挂载外部目录或 Git 仓
jfox mount list --json                                                 # 列出全部挂载库
jfox mount info <name> --json                                          # 查看挂载详情与过滤规则
jfox mount sync <name> [--pull|--no-pull] [--full] --json              # 增量同步单个挂载库
jfox mount sync --all --json                                           # 增量同步全部挂载库
jfox mount remove <name> --json                                        # 卸载并清理本机缓存（保留源目录）
```

### 笔记 CRUD

```bash
jfox add "<content>" --title "<title>" --type <type> --tag <tags>  # 添加笔记
jfox add --content-file <path> --title "<title>"                   # 从文件添加
jfox edit <id> --content "<new>" --title "<title>"                 # 编辑笔记
jfox edit <id> --content-file <path>                               # 从文件编辑
jfox delete <id> --force                                           # 删除笔记
jfox archive <id>                                                  # 归档（软删除，可 unarchive 恢复）
jfox unarchive <id>                                                # 恢复归档笔记
jfox deprecate <id_or_title> [--by <new_id>] [--reason "<原因>"]   # 标记永久笔记为已过时（默认隐藏）
jfox show <id_or_title>                                            # 查看笔记完整内容（--json 输出结构化字段）
jfox list [--subtype <原型>] [--status <状态>] [--include-deprecated] --json --limit <N>  # 列出笔记
jfox daily --json                                                  # 今天的笔记
jfox daily --date YYYY-MM-DD --json                                # 指定日期
jfox refs --search "<title>" --json                                # 反向链接
```

### 健康检查

```bash
jfox graph --stats --json                    # 图谱指标（与 --orphans 互斥，分开运行）
jfox graph --orphans --json                  # 孤立笔记列表
jfox index verify                            # 索引完整性验证
jfox index repair                            # 按 verify 差集只修漏索引/孤儿（日常首选）
jfox index rebuild                           # 全量重建（日常不用；切换 embedding 模型 / repair 报 vector_dimension_warning / ChromaDB 报 Error finding id 损坏 / CLI 之外改动过多时）
jfox inbox --json --limit <N>                # 未处理笔记
```

- `jfox similarity stats --json` — 查看本库最近邻相似度分位（p50/p75/p90/p95/p99）。
- `jfox similarity check --title "<标题>" --content-file <草稿> --json` — 候选去重判定：`new` / `gray` / `covered` / `unavailable`。

### Daemon

```bash
jfox daemon start                            # 启动 embedding 守护进程
jfox daemon stop                             # 停止守护进程
jfox daemon status                           # 查看状态
```

> 搜索（search）、导入（ingest）、整理（organize）、会话总结（session-summary）等高频操作命令见对应技能文档。

## 8. 错误处理

| 场景 | 处理方式 |
|------|---------|
| "Knowledge base already exists" | 使用 `jfox kb switch <name>` 切换到已有知识库，或使用不同名称创建 |
| "Knowledge base not found" | 调用本技能（`/skill:jfox-common`）创建知识库 |
| "Path is outside managed directory" | 所有知识库必须在 `~/.zettelkasten/` 下 |
| `jfox: command not found` | 安装：`uv tool install jfox-cli` |
| `jfox index verify` 报告漏索引 / 孤儿 | 运行 `jfox index repair`（只修 verify 报出的漏索引/孤儿；日常首选） |
| `jfox index verify` 本身执行报错 | repair 不会运行：先按报错修复文件 / 目录 / 锁等读取问题，再 verify → repair |
| verify 通过但检索结果陈旧 | verify 看不到原因（只对账 ID、不比对内容）：若内容在 CLI 之外被改过而 ID 未变，`jfox edit <id> --content-file <笔记路径>` 重新保存该笔记，批量则 `jfox index rebuild`；若只有关键词结果陈旧，见下一行 |
| 仅 BM25 关键词索引漂移 | `jfox index bm25-status` 查看，`jfox index rebuild-bm25` 重建 |
| 需要 `jfox index rebuild` 的场景 | 切换 embedding 模型；repair 报 `vector_dimension_warning`（先确认 embedding 模型一致）；ChromaDB 报 `Error finding id` |
| `code: "kb_readonly"` 或 `error` 含 `"mounted read-only"` | 目标知识库为只读挂载库，禁止写入、切换或运行 `index repair/rebuild`；阅读用 `jfox show <id> --kb <mount>`，刷新或补建索引用 `jfox mount sync <name>`（或 `--full`） |
| `ingest-log` 报 "Not a git repository" | 提供正确的 Git 仓库路径（详见 `/skill:jfox-ingest`） |
