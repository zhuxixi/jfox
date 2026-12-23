# JFox 知识库全局规则

本规则由 JFox 插件静态挂载，适用于所有使用 JFox 知识库的会话。

## 1. 知识优先：遇到未知概念先跨库查永久笔记

在任何话题或任务中，只要遇到不确定、不了解或拿不准的概念、术语、缩写、人名、项目/仓库名或历史决策，第一步不要猜测、编造或直接反问用户，而是先检索 JFox 永久笔记（permanent notes）。

### 常用检索命令

默认带 `--all-kb` 覆盖本机所有知识库与只读挂载库（不依赖本机默认范围配置）：

```bash
# 混合检索（精确 + 语义，默认首选）
jfox search "<关键词>" --all-kb --mode hybrid --type permanent --json

# 纯语义检索（概念模糊、不确定精确词时使用）
jfox search "<概念描述>" --all-kb --mode semantic --type permanent --json

# 精确关键词检索（知道确切术语或代号时使用）
jfox search "<术语>" --all-kb --mode keyword --type permanent --json

# 限定在单个指定知识库中检索
jfox search "<关键词>" --kb <kb_name> --type permanent --json
```

### 检索结果呈现

命中相关笔记后，简明列出条数、标题、所属库、分数与一句摘要：

```text
JFox 永久笔记中找到 N 条相关：
1. [标题] (kb: <kb_name>, score: 0.85) — 摘要一句话
2. [标题] (kb: <kb_name>, score: 0.72) — 摘要一句话
```

若未命中或结果不相关，直接如实说明，不要强行关联。

## 2. 按命中结果所属库读取全文

跨库检索返回的每条命中记录都会携带 `kb` 字段。读取完整笔记时，必须显式传入命中记录的所属库，不要假设笔记一定位于当前默认库：

```bash
jfox show <note_id> --kb <hit.kb>
```

## 3. 多知识库写入显式路由（严禁切换全局默认库）

执行任何笔记写入或修改操作（`jfox add`、`jfox edit`、`jfox link`、`jfox moc` 等）之前，必须先查询当前所有知识库及其状态：

```bash
jfox kb list --json
```

写入与整理必须遵守以下约束：

- **显式传 `--kb`**：根据笔记主题路由到最匹配的可写知识库，并在每条写命令中显式携带 `--kb <target_kb>`。
- **动态默认库兜底**：主题归属不明确时，落盘到 `jfox kb list --json` 中 `is_current: true` 的当前默认库，不要硬编码 `"default"`（不同机器的当前默认库可能不同）。
- **严禁切换全局 `current`**：严禁为了写入某篇笔记而调用 `jfox kb switch`，避免污染全局默认库状态或干扰并行会话。
- **同库内链接与 MOC**：`[[...]]` 双向链接补链与 MOC 成员挂载只在目标知识库内部进行，不跨库直连。

## 4. 只读挂载库禁写约束

`jfox kb list --json` 中标记 `"readonly": true` 的知识库属于外部只读挂载库（例如远端 Git 知识库）：

- **只读可查**：允许对其执行 `search`、`show`、`list` 等只读查阅命令。
- **严禁写入**：严禁对只读挂载库执行 `add`、`edit`、`delete`、`link`、`moc` 等任何修改操作。
- **同步需显式确认**：`jfox mount sync <name>` 会拉取远端更新并重建/补录索引，仅在用户明确要求时执行。
