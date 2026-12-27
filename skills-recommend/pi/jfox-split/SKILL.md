---
name: jfox-split
description: |
  Split a large multi-domain Zettelkasten knowledge base into focused topic KBs
  with zero-write boundary audits, sha256-verified migration, differentiated index
  repair, pre-push secret sanitization, 1 L0 + N L1 MOC refactoring, and optional
  Git shared-repo publishing with read-only mount and jfox git-sync auto-sync.
  Triggers on: "拆库", "拆分知识库", "知识库拆分", "迁移知识库", "拆出专题库",
  "split kb", "split knowledge base", "L0 L1 MOC", "知识地图重构", "jfox-split".
---

# JFox 知识库拆分与 L0+L1 MOC 重构

将数千篇规模的综合知识库按领域安全拆分为独立专题知识库，覆盖全库盘点选型、零写入边界审计、备份与 `sha256` 校验迁移、差异化修索引、推仓前脱敏净身、`1 L0 + N L1` 知识地图重构，以及可选的 Git 共享仓发布、`jfox mount` 只读挂载与 `jfox git-sync` 自动同步闭环。

> 复用 `jfox-common` §4.1 共享约定（`--kb` / `--json`，等价于 `--format json`）。

## 适用场景与核心铁律

**适用场景**：综合知识库增长到数千篇后需要冷热分离减重、切分公私脱敏边界、开放团队只读协作，或将专题库主写权交接给协作者。

**五条核心铁律**：

1. **零写入门禁与只读挂载禁写**：阶段 0 与阶段 1 只读盘点与审计；未拿到用户对《边界确认清单》的明确确认，且未核验 `<source>` / `<old_kb>` / `<target>` 在 `jfox kb list --json` 中均不含 `"readonly": true` 前，禁止创建目标库或改动任何笔记文件。
2. **全程显式 `--kb`、禁调 `jfox kb switch`**：严禁通过切换全局默认库来迁移或修索引，防止污染并行会话或劫持用户的日常写入路由。
3. **安全退场与差异化修索引**：源库移出经 `jfox delete --force --allow-dangling --kb <source> --json` 走完整生命周期（同步清理反链与 `synthesis_log.db` 去重记录），小体量新子库用 `jfox index rebuild --backlinks --kb <target>`，大体量源库走 `jfox index repair --kb <source>` 秒级兜底，大变动后统一 `jfox daemon restart`。
4. **推仓前脱敏归零**：任何拟推送至 Git 共享仓的子库，必须对实际待提交文件集合（含 `notes/` 与 `README.md`）全量正则扫描凭据/隐私并复扫归零，且提交前执行非空与零 `.zk/` 暂存门禁。
5. **共享仓收口配自动同步**：发布 Git 共享仓并建立只读挂载后，按需开启发布侧 `jfox git-sync enable <target>` 与消费侧 `jfox git-sync mount enable`（`jfox >= 1.23.0`），避免长期手工同步。

## 阶段 0｜全库盘点与拆库选型（可选）

当用户尚未决定拆出哪个主题板块或是否顺手合并历史旧库时，先执行本阶段只读盘点；若用户已明确源库、目标板块与新库名，可直接进入阶段 1。

### 0.1 采集多库现状与检索范围

```bash
# 1. 盘点全部已注册本地库与只读挂载库（重点确认每个库的 readonly 字段）
jfox kb list --json

# 2. 查看 ~/.zk_config.json 中的 search.default_scope 与各库 searchable 开关（只读查看）
cat ~/.zk_config.json

# 3. 盘点源库全部存量 MOC（默认 limit=10 会截断，至少 --limit 50）
jfox list --type structure --limit 50 --kb <source> --json
```

### 0.2 按主题板块评估拆库可行性

围绕候选主题板块统计以下四项指标，输出《拆库选型建议表》供用户拍板：

| 评估维度 | 采集口径 | 选型判断标准 |
| :--- | :--- | :--- |
| **板块体量** | 已挂该板块 MOC 的 `permanent` 数 + 关键词检索估算未挂存量 | 活跃 `permanent` 建议 ≥ 30 篇再单独拆库，避免过碎 |
| **近期活跃度** | 近 30 / 60 天内 `created` 或 `updated` 笔记占比 | 高活跃或明确独立演进的板块优先拆出，冷数据可归档降噪 |
| **跨板块图谱内聚度** | 板块内部边 /（板块内部边 + 指向板块外的跨边） | **`> 60%` 适合独立拆库**；**`< 40%` 属于公共底座，不建议单拆** |
| **历史旧库合并机会** | 检查 `jfox kb list --json` 中是否已有同领域可写旧库（须排除 `readonly: true`） | 同领域历史可写旧库可顺手并入新 `<target>`，旧库 `session` 迁回源库留底 |

## 阶段 1｜边界审计与确认清单（零写入门禁）

本阶段严格只读，唯一目标是把「哪些迁、哪些留、哪些合、哪些拦」逐项说清楚并拿到用户签字，绝不提前改盘。

### 1.1 默认迁移类型边界与可写性前置

- **可写库硬性前置**：核对 `jfox kb list --json`（可写库条目**无 `readonly` 字段**，仅只读挂载库会输出 `"readonly": true`），确认 `<source>`、待合并旧库 `<old_kb>`（如有）以及 `<target>`（若复用已有库）条目均**不含 `"readonly": true`**。**严禁对 `"readonly": true` 的只读挂载库执行拆分、删除或同名复用**（若目标名与现有挂载库冲突，必须另起新名）。
- **默认迁入 `<target>`**：目标领域的活跃 `permanent` 笔记与领域专属 `structure`（MOC）笔记。
- **默认留在 `<source>`**：`session`、`fleeting`、`candidate`、`literature` 全部留在源库，避免把过程日志、未提炼草稿、待过审候选或外部摘录带入专题库。
- **合并历史旧库时的 `session` 处置**：若顺手把某个可写历史旧库 `<old_kb>` 合并进 `<target>`，旧库中的 `session` 笔记迁回 `<source>` 留底，不混入共享专题库。

### 1.2 四类必审项

完成基础清单收集后，逐项核查以下四类边界，并把每条边缘笔记放入裁决表：

1. **跨领域顶层总览 MOC**：同时串联多个无关板块的顶层总览 MOC 必须留在 `<source>`，只迁领域专属 MOC；若留在源库的顶层 MOC 原先引用了迁出条目，记录待后续按需更新。
2. **跨 MOC 重叠笔记**：同时挂在目标板块 MOC 与其他板块 MOC 的笔记逐条裁决——核心内容属于目标领域则迁入 `<target>`，属于通用方法论/跨领域公共底座则留在 `<source>`。
3. **未挂图存量补漏**：不要只靠现有 MOC 成员列表搬家。用多组领域关键词与核心 tag 在源库执行 `jfox search "<关键词>" --mode hybrid --type permanent --top 50 --kb <source> --json` 与 `jfox list --type permanent --tag <tag> --limit 500 --kb <source> --json`，与已收集 ID 做差集，人工复核漏挂存量。
4. **隐私与敏感项强制拦截排除**：凡涉及个人 OKR、绩效评语、个人账号/密码、内网地址/凭据、本机绝对路径与主机名、未脱敏内部业务指标的笔记，一律强制拦截留在私有源库，不进入可共享子库。

### 1.3 确认清单模板（必须停下等用户确认）

向用户呈现如下清单并暂停等待明确确认后，才允许进入阶段 2：

```text
📋 拆库边界确认清单
- 源库 (<source>，可写库/不含 readonly: true) → 目标库 (<target>，新建或可写库)，目标路径：~/.zettelkasten/<target>/
- 检索开关：searchable = true / false（说明是否参与 --all-kb 默认跨库检索）
- 拟迁出：permanent X 篇 + structure Y 篇（含补漏 Z 篇）
- 拟合并旧库（可选）：<old_kb>（可写库/不含 readonly: true）中 permanent A 篇入 <target>，session B 篇回 <source>
- 强制留源库 / 拦截排除：跨领域 MOC M 篇、跨板块重叠留源 N 篇、隐私敏感拦截 K 篇
- 边缘裁决明细：<逐条列出重叠/疑难条目 ID、标题与建议归属>
```

## 阶段 2｜备份、sha256 安全迁移与差异化修索引

获得用户确认后，按顺序执行以下五步，任何一步校验失败立即停止并用备份回滚。

### 2.1 迁前全量备份与 `sha256` 迁移日志

```bash
# 1. 创建备份目录并打包全局配置 + 源库 + 待合并旧库（如有）
mkdir -p ~/.jfox-backup
TS=$(date +%Y%m%d-%H%M%S)
tar -czf ~/.jfox-backup/pre-split-${TS}.tar.gz \
  ~/.zk_config.json \
  ~/.zettelkasten/<source> \
  ~/.zettelkasten/<old_kb>   # 无待合并旧库时省略此行

# 2. 校验备份归档可读且非空
tar -tzf ~/.jfox-backup/pre-split-${TS}.tar.gz | head -n 20
```

同时准备一份迁移日志文件（如 `~/.jfox-backup/split-<target>-${TS}.tsv`），记录每篇迁移文件的 `sha256`、`源路径`、`目标路径` 与 `迁移时间`，用于搬运后逐篇核对与事后审计。

### 2.2 核验可写边界并初始化目标库（不改默认库）

先对照 `jfox kb list --json` 再次确认三项前提（可写库条目无 `readonly` 字段，仅只读挂载库含 `"readonly": true`）：

- `<source>` 与 `<old_kb>`（如有）均存在且条目不含 `"readonly": true`；
- `<target>` 若尚未注册，使用 `--no-default` 创建；若已注册，必须确认其条目不含 `"readonly": true` 且经用户同意复用，**绝不复用任何 `"readonly": true` 挂载库名（挂载库一律另起新名）**。

```bash
jfox init --name <target> --desc "<专题领域描述>" --no-default --json
jfox kb current --json   # 核验原默认库指针未被改动
```

> **红线**：创建后全程在每条命令显式传入 `--kb <target>` 或 `--kb <source>`，**严禁调用 `jfox kb switch`**。

### 2.3 建目录、校验 `sha256` 并走 CLI 生命周期移除源侧笔记

`jfox init` 仅默认创建 `fleeting`/`literature`/`permanent`/`session` 四个子目录，不会预先创建 `notes/structure/`。复制前先建齐目录：

```bash
mkdir -p ~/.zettelkasten/<target>/notes/{permanent,structure}
```

然后按确认清单执行搬运：

1. **先复制并防覆写**：检查目标目录无同名文件与重复 `id` 后，将迁出文件复制到 `~/.zettelkasten/<target>/notes/{permanent,structure}/`（若有合并旧库的 `session`，先复制到 `~/.zettelkasten/<source>/notes/session/`）；
2. **逐篇核验 `sha256sum` 并落日志**：比对源、目标文件 `sha256sum` 完全一致并写入迁移日志后，再移除源侧原文件；
3. **源侧通过 `jfox delete` 移除而非直接 `rm`**：逐条执行 `jfox delete <id> --force --allow-dangling --kb <source> --json`（合并旧库同理传入 `--kb <old_kb>`）。走 `jfox delete` 会触发完整 `delete_note` 生命周期——自动清理源库留存笔记的 `backlinks`、删向量/BM25/NoteIndex，并广播 `post_delete` 清除 `synthesis_log.db` 中的 `dedup_embeddings` 残留（防止日后 `jfox add --type permanent` 被已迁走笔记误判重复）；
4. **旧库注销/清理（非交互写法）**：待阶段 2.5 双库校验通过并经用户确认后，若仅注销注册表并保留磁盘目录，运行 `jfox kb remove <old_kb> --json`；若确认连同数据目录永久删除（不可恢复，前提已验证 2.1 `tar.gz` 备份），运行 `jfox kb remove <old_kb> --force --json`（不要裸跑 `jfox kb remove <old_kb>`，无 `--json`/`--force` 时会触发交互 `input()` 阻塞或报 EOF）。

### 2.4 清理子库跨库 `links` 与差异化修索引

`jfox index rebuild --backlinks` 对 frontmatter `links` 采用合并保留策略（不会自动删去已存在的旧 ID）。因此在新子库重建反链前，先清理迁入笔记 frontmatter `links` 中指向仍留在 `<source>` 的跨库 ID（只保留目标存在或库内有效的 ID，与 §3.2「不做跨库直连」保持一致；注意同时遵守 §3.3 引号规范）。

随后按两库体量差异化修索引，避免在数千篇大库上触发漫长的全量重算：

```bash
# 小体量新子库：一次性重建向量、BM25 与反向链接
jfox index rebuild --backlinks --kb <target> --json

# 大体量源库：禁止全量 rebuild，走 repair 按 verify 差集秒级兜底补录新增/清理残留并重建 BM25
jfox index repair --kb <source> --json
```

> 源库留存笔记中若存在正文 `[[...]]` 指向已迁出 ID，属预期跨库断开，后续可按需通过 `jfox check --links --kb <source> --json` 审阅，无需对大体量源库跑全量 `rebuild --backlinks`。

### 2.5 重启 daemon 与双库健康校验

大批文件增删和索引重建后，长驻 daemon 进程持有的 ChromaDB 句柄可能失效并报 `Error finding id`（导致 `hybrid` 检索静默退化为纯关键词）。必须先重启 daemon，再做双库校验：

```bash
jfox daemon restart
jfox index verify --kb <target> --json
jfox index verify --kb <source> --json
```

> **注意**：`jfox daemon restart` 本身无交互询问，**不要顺手附加 `--no-auto-summary`**——该参数会在重启成功后把 `auto_summary.enabled=false` 持久化写入 `~/.zk_config.json`，静默关闭已启用该功能的全局设置（如确实要临时关闭，事后需用 `jfox auto-summary enable` 恢复）。

两库均返回 `"healthy": true`（`duplicate_ids`、`missing_from_index`、`orphaned_in_index` 全部为空）后，方可进入阶段 3。

## 阶段 3｜子库净身、脱敏与 `1 L0 + N L1` 知识地图重构

新子库独立后，趁体量清晰完成脱敏、断链修复、冗余去重与地图重构，避免把历史脏数据固化到新库或推送到 Git 远端。

### 3.1 推仓前敏感信息扫描与复扫归零

对 `~/.zettelkasten/<target>/notes/`（以及阶段 4 编写 `README.md` 后对实际待提交文件集合）执行全量正则扫描，启用 `--no-ignore --hidden` 防止隐藏文件或规则忽略项漏检，同时覆盖引号包裹的 JSON/YAML 键、中文键与全角冒号、常见凭据前缀、连接串、私网段/内网域名及跨平台本机用户路径：

```bash
rg --no-ignore --hidden -n -i \
  '(["'\'']?(password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|密码|口令|密钥|秘钥|私钥|令牌)["'\'']?\s*[:=：]|AKIA[0-9A-Z]{16}|AKID[0-9A-Za-z]{16,}|LTAI[0-9A-Za-z]{12,}|AIza[0-9A-Za-z_-]{35}|gh[pousr]_[0-9A-Za-z]{36}|github_pat_[0-9A-Za-z_]+|xox[baprs]-[0-9A-Za-z-]+|sk-[0-9A-Za-z]{20,}|sk_(live|test)_[0-9A-Za-z]{16,}|eyJ[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}|BEGIN [A-Z ]*PRIVATE KEY|Bearer [0-9A-Za-z._-]{20,}|[?&](key|token|secret|api_key)=|[a-z][a-z0-9+.-]*://[^/\s:@]*:[^\s@]+@|(^|[^0-9.])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3})([^0-9.]|\.[^0-9]|\.$|$)|(^|[^A-Za-z0-9-])[a-z0-9-]+\.(internal|local|corp|lan)([^A-Za-z0-9-]|$)|/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:[/\\]Users[/\\])' \
  ~/.zettelkasten/<target>/notes/
```

发现命中后逐条核实：凭据/AK/Token/私钥/连接串/内网地址立即脱敏占位或将整篇退回私有源库；本机路径改为 `~` 或通用占位符；同时结合人工抽检 §1.2 中无固定正则特征的隐私内容（个人 OKR、绩效评语等）。**处理完毕后必须重跑同一扫描命令，确认命中归零。**

### 3.2 断链修复与冗余去重

1. **悬空链接排查**：运行 `jfox check --links --suggest-fix --kb <target> --json`（只读），逐条区分两类断链：
   - **库内拼写错 / 标题含 `#` 截断**：修复为规范的 `[[ID|标题]]` 或正确目标 ID；
   - **指向留在源库笔记的跨库正文 `[[...]]`**：默认保持自然断开，不做跨库直连，也不要为凑零断链把无关笔记强行拉入子库。
2. **三类冗余扫描（列清单经用户确认后再动手）**：
   - **同名重复笔记**：按 `title` 分组统计重复项；
   - **高相似冗余对**：基于子库永久笔记向量做两两余弦相似度排查（阈值 `>= 0.88`）；可辅以 `jfox similarity stats --kb <target> --json` 查看全库最近邻分位基线，或对单篇库内疑似重复笔记运行 `jfox similarity check --title "<标题>" --content-file <笔记路径> --exclude-id <该笔记ID> --kb <target> --json` 核查其与其余笔记的最近邻（必须同时传入 `--content-file`/`--content` 之一与 `--exclude-id <该笔记ID>`，否则会命中自身导致结果恒为 `covered`）；
   - **过时临时快照**：识别已失效的阶段快照、重复草稿或误迁入的边缘笔记（退回源库时按需在关联笔记补来源/路径说明）。

### 3.3 三项关键防坑铁律

在执行重定向、退役清理或脚本批量改写前，务必遵守以下三条踩坑经验：

1. **同名重复笔记不能直接 `jfox redirect`**：当子库里存在两篇同名笔记时，直接执行 `jfox redirect <old_id> <keep_id> --kb <target>` 会因 `[[标题]]` 匹配歧义触发冲突。正确做法是**先 `jfox archive <old_id> --kb <target>`** 解除标题歧义，再将正文和 frontmatter 中直接指向 `<old_id>` 的引用改写为 `<keep_id>`。
2. **Git 发布型子库退役避免 `archive` 废稿残留**：`jfox archive` 仅在原文件 YAML frontmatter 中原地写入 `archived: true`，并不会把文件移出 `notes/permanent/`；在计划推送到 Git 的共享知识库中，归档废稿仍会被提交并被下游只读挂载反复拉取。对确认退役的废稿，在已有阶段 2 离线 `tar.gz` 备份、并完成入链重定向（确认零残留入链）后，改用 `jfox delete <old_id> --force --kb <target>` 硬删，随后补跑 `jfox index rebuild --backlinks --kb <target> --json` 与 `jfox index verify --kb <target> --json`。
3. **重写 YAML frontmatter 中 ID 必须保持字符串引号**：手工或脚本改写 `id`、`links`、`backlinks` 时，所有 ID 必须用引号包裹（如 `'202608292119359130'`）。若写入未加引号的裸数字，PyYAML 会解析为 `int`，与带连字符的 `str` ID 混排后，运行 `jfox index rebuild --backlinks` 排序合并时会直接报错 `'<' not supported between instances of 'int' and 'str'`。

### 3.4 `1 L0 + N L1` 知识地图重构（按需）

当子库旧 MOC 存在篇幅臃肿、主题混杂或夹杂「自动聚类/补录」倾倒小节时，将地图层重整为 **1 张 L0 入口总览 + N 张正交 L1 专题地图**（日常单 MOC 增删见 `jfox-moc` 技能）。重构前先做索引前置检查与版本/能力探测，优先复用新版聚类算法生成客观社区骨架，再交由人工确认收口：

**步骤 1（索引前置检查与规模护栏）**：

- 先确认阶段 2.5 已通过 `jfox index verify --kb <target> --json`；若后续 `diagnose` 返回的 `coverage.warnings` 非空或 `filesystem`/`vector`/`bm25` 三口径不一致，必须先执行 `jfox index rebuild --backlinks --kb <target> --json`（或 `jfox index repair --kb <target> --json`）修复，禁止在过期索引上重构地图。
- 若子库活跃 `permanent` 超过 `5,000` 篇（dense 聚类上限），停止一次性全库 `diagnose`，改按子领域二次切分或人工分治。

**步骤 2（版本与能力探测，以 `--help` 为主、`--version` 对照为辅）**：

```bash
jfox --version
jfox moc diagnose --help
```

**步骤 3（按能力分三档产出最新 MOC 重构建议）**：

- **`jfox >= 1.26.0`（`diagnose --help` 含 `--link-weight`）**：采用 `#710/#732` 互为近邻图（`mutual-kNN`，默认 `k=15`）+ 活跃 `permanent ↔ permanent` 显式链接融合（`sem_degsqrt`，默认 `--link-weight 0.5`，严格剔除 `structure`/`session`/`archived` 防自循环）。先跑默认融合诊断读取 `resolution_sweep`，综合 `stability_ari`（跨随机种子划分吻合度）、`max_cluster_size` 与 `orphan_count` 挑选甜点 `--resolution`（通常为 `1.0` 或 `1.5`），若甜点非默认 `1.0` 则以选定分辨率重跑获取最终簇清单（冷启动无显式链接时自动等价退化为纯 mKNN）：

```bash
# 1. 默认融合诊断（--link-weight 0.5），查看 resolution_sweep 各档稳定性与簇规模
jfox moc diagnose --kb <target> --json --top 15

# 2. 选定甜点分辨率后重跑（示例 --resolution 1.5），获取各簇 Hub 与成员列表
jfox moc diagnose --kb <target> --resolution 1.5 --link-weight 0.5 --json --top 15

# 可选对照：传 --link-weight 0 退回纯语义 mKNN 对比 stability_ari 与孤儿数
jfox moc diagnose --kb <target> --link-weight 0 --json --top 15
```

- **`v1.24.0 <= jfox < 1.26.0`（`diagnose --help` 含 `--resolutions` 但无 `--link-weight`）**：运行纯 mKNN 诊断 `jfox moc diagnose --kb <target> --json --top 15`，同样根据 `resolution_sweep` 的 `stability_ari` 与簇体量挑选甜点 `--resolution` 重跑，同时提示用户升级至 `jfox >= 1.26.0` 可获得显式双链融合增益。
- **`jfox < 1.24.0`（无 `--resolutions` 与 `--link-weight`）**：显式提示当前版本未包含新版 mKNN/Louvain 分辨率扫描能力，回退至既有 MOC、标签与图谱连通分量的人工归纳路径（不要使用已移除的旧版全局阈值参数）。

**步骤 4（透明提案与确认门禁，落盘前必须获用户确认）**：

- 基于上述簇清单起草 `1 L0 + N L1` 方案并停下等待用户拍板；汇报时须明确区分两部分——**① 算法自动聚类产出**（原始簇号、篇数、枢纽 Hub 笔记与 `stability_ari`）；**② 人工收口建议**（相邻小簇合并、中文专题命名、旧 MOC ID 复用，以及将 `orphans` 未入簇稀疏节点逐条归位到最匹配的 L1）。

确认方案后按以下四条纪律落盘与验收：

- **层级职责**：L0 只做总览入口与 N 张 L1 地图导航（可附核心阅读路线），不堆砌全部叶子笔记；每张 L1 负责一个互斥子专题，收纳该专题下全部活跃 `permanent` 笔记。
- **ID 复用与旧 MOC 退场**：优先复用原有最核心老 MOC 的 ID 作为 L0（或对应主 L1）以保持既有引用不断；被拆并的薄旧 MOC 先重定向入链，再按 3.3 规则归档（本地私有库）或退役删除（Git 共享库）。
- **管道语法铁律**：L0 与全部 L1 的正文成员行一律使用 `[[ID|标题]]` 管道语法（ID 为解析目标，标题仅作显示，彻底防标题含 `#` 截断与同名歧义）。
- **收敛验收口径**：重构后执行 `jfox index rebuild --backlinks --kb <target> --json` 与图谱体检：

```bash
jfox graph --stats --kb <target> --json
jfox graph --orphans --kb <target> --json
```

目标收敛指标：**100% 活跃 `permanent` 覆盖、0 跨 L1 成员重叠、0 孤儿节点、单一连通分量**。

> **验收口径提示**：`jfox graph` 扫描 `notes/` 下全部 `*.md` 文件且**不过滤 `archived: true` 笔记**。在 Git 发布型子库中（废稿已按 3.3 硬删），`jfox graph --stats --kb <target> --json` 须同时验收 `isolated_nodes == 0` 与 `clusters == 1`（单一连通分量，确保全库活跃节点经 L0↔L1↔叶子连通而非分裂成多簇）；在保留原地 `archived: true` 笔记的本地私有子库中，应排除已归档节点后按活跃非归档集合核算覆盖度、孤儿数与单一连通分量（或备份后将归档废稿移出 `notes/`）。

## 阶段 4｜Git 共享仓发布、只读挂载与自动同步切换（可选）

若拆出的 `<target>` 需要跨设备同步、团队只读共享或向协作者交接主写权，按以下四步收口；纯本机私有子库跳过 4.1–4.3，直接核对 4.4 两项收尾提醒即可。

### 4.1 先写 `.gitignore` 与 `README.md` 导览

在执行 `git init` 与 `git add` 之前，先在 `~/.zettelkasten/<target>/` 根目录备好 `.gitignore` 与 `README.md`：

**`.gitignore` 规则**：至少排除本机索引与阶段 1.1 约定不入共享专题库的全部非永久目录（若某共享库确需跟踪 `literature`，可显式删去 `notes/literature/` 行，并同时把 `notes/literature` 加入 4.2 的 `git add` 路径列表，使其自动进入门禁 2 暂存扫描）：

```gitignore
.zk/
.DS_Store
notes/session/
notes/fleeting/
notes/candidate/
notes/literature/
```

**`README.md` 导览**：至少包含三块内容：

- **`1 L0 + N L1` 知识地图导览**：列出 L0 总览与各 L1 专题地图的职责与对应文件路径。
- **消费端只读挂载命令**：给协作者或另一台机器的开箱指令：

```bash
# 只读挂载远端 Git 知识库（低频库可追加 --no-default-search）
jfox mount add <mount_name> <git_url> --branch main --json

# 手动即时增量同步（或按 4.3 开启定时自动同步）
jfox mount sync <mount_name> --json
```

- **主写权交接步骤（可选）**：如需将 `<target>` 交由他人主写，按以下 4 步顺序收口：

**步骤 1（冲刷并停发布同步、盘点忽略文件、过门禁推最终提交并以退出码核验零残留）**：

1. 若本机曾按 4.3 开启发布侧自动同步，先执行 `jfox git-sync run --kb <target> --json` 冲刷防抖窗口内的待推改动，再执行 `jfox git-sync disable <target> --json` 关闭循环（避免后续同名只读挂载持续报 `kb_readonly`，也防止核验期间后台并发改动；注意 `jfox git-sync run` 仅做路径白名单冲刷，**不替代**下方内容脱敏门禁）。
2. 执行 `git -C ~/.zettelkasten/<target> status --porcelain --ignored=matching` 盘点 `notes/` 下被 `.gitignore` 忽略的非空目录，经用户逐项确认仅留本地归档或取消忽略后按需提交。
3. 任何拟纳入最终提交的改动（含取消忽略后的文件），必须先 `git add`、按 §3.1 复扫脱敏并跑通 §4.2 的 `check_staged_gates`（退出码为 0），再执行 `git commit`（禁加 `-a`）与推送至远端（默认远端为 `origin`、分支为 `main`，不同时替换为实际 `<remote>/<branch>`）。随后以**退出码为 0** 核验远端引用存在、`HEAD` 与 `origin/main` 一致且工作区无未提交或未跟踪文件（任一步返回非 0 立即中止，切勿仅凭空输出判定通过）：

```bash
head_sha=$(git -C ~/.zettelkasten/<target> rev-parse --verify HEAD) \
  && remote_sha=$(git -C ~/.zettelkasten/<target> rev-parse --verify origin/main) \
  && [ "$head_sha" = "$remote_sha" ] \
  && status_out=$(git -C ~/.zettelkasten/<target> status --porcelain --untracked-files=all) \
  && [ -z "$status_out" ]
```

确认退出码为 0 后再移交远端仓库写权限。

**步骤 2（记录原库元数据、停 daemon 释句柄并备份 `<target>`）**：先从 `~/.zk_config.json` 的 `knowledge_bases.<target>.searchable` 读取并记录原开关（键缺省视为 `true`，因 `jfox kb list --json` 不输出该字段），并从 `jfox kb list --json` 记录 `description`；若本机正在运行 daemon，执行 `jfox daemon stop` 释放 `<target>` 的 ChromaDB/SQLite 句柄；随后为当前 `<target>` 生成独立备份并校验归档完整（阶段 2 备份不含 `<target>` 后期改动；校验勿用 `| head` 掩盖 `tar` 失败退出码，命令返回非 0 立即中止）：

```bash
mkdir -p ~/.jfox-backup \
  && B=~/.jfox-backup/post-split-<target>-$(date +%Y%m%d-%H%M%S).tar.gz \
  && tar -czf "$B" -C ~/.zettelkasten <target> \
  && tar -tzf "$B" >/dev/null
```

**步骤 3（注销并清离旧目录，核验 `test ! -e`）**：优先走可逆退场——用 `&&` 串联，确认 `jfox kb remove <target> --json` 退出码为 0 后再移走旧目录（失败立即中止，不得移目录或进入步骤 4）：`jfox kb remove <target> --json && mv ~/.zettelkasten/<target> ~/.jfox-backup/retired-<target>-$(date +%Y%m%d-%H%M%S)`；仅在经用户明确确认且步骤 2 备份退出码为 0 后，才改用 `jfox kb remove <target> --force --json` 注销并删除。无论选哪种方式，均须执行 `test ! -e ~/.zettelkasten/<target>` 确认原目录已清离；若 `test ! -e` 失败，确认已执行 `jfox daemon stop` 后手动移走该目录并复核通过，禁止带残留目录进入步骤 4。

**步骤 4（按原状态恢复 daemon 并切回只读挂载）**：若步骤 2 停过 daemon，先执行 `jfox daemon restart` 恢复干净的常驻服务（避免缓存旧可写路径引擎）；再按步骤 2 记录的元数据切回只读挂载：`jfox mount add <target> <git_url> --branch main --desc "<原描述>" --json`（若原 `searchable` 为 `false`，同步追加 `--no-default-search`）。

### 4.2 初始化 Git、非空与零 `.zk/` 暂存门禁及首推

确认 `.gitignore` 与 `README.md` 已就位后初始化仓库、暂存，并**串行通过两道 fail-closed 暂存门禁**（① 暂存区非空且零 `.zk/`，失败即终止；② 直接读取暂存区 blob `git show ":$p"` 复扫敏感信息，防止改完工作区却忘重新 `git add` 导致旧暂存对象漏网，且屏蔽 `rg` stdout 避免敏感原文回显进终端或 Agent transcript）：

```bash
cd ~/.zettelkasten/<target>
git init -b main
git add .gitignore README.md notes/permanent notes/structure

SECRET_PATTERN='(["'\'']?(password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|密码|口令|密钥|秘钥|私钥|令牌)["'\'']?\s*[:=：]|AKIA[0-9A-Z]{16}|AKID[0-9A-Za-z]{16,}|LTAI[0-9A-Za-z]{12,}|AIza[0-9A-Za-z_-]{35}|gh[pousr]_[0-9A-Za-z]{36}|github_pat_[0-9A-Za-z_]+|xox[baprs]-[0-9A-Za-z-]+|sk-[0-9A-Za-z]{20,}|sk_(live|test)_[0-9A-Za-z]{16,}|eyJ[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}|BEGIN [A-Z ]*PRIVATE KEY|Bearer [0-9A-Za-z._-]{20,}|[?&](key|token|secret|api_key)=|[a-z][a-z0-9+.-]*://[^/\s:@]*:[^\s@]+@|(^|[^0-9.])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3})([^0-9.]|\.[^0-9]|\.$|$)|(^|[^A-Za-z0-9-])[a-z0-9-]+\.(internal|local|corp|lan)([^A-Za-z0-9-]|$)|/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:[/\\]Users[/\\])'

# 门禁 1 + 门禁 2（须在 bash 中执行，任一失败返回非 0 并中止）
check_staged_gates() {
  [ -n "${BASH_VERSION:-}" ] || { echo "FAIL: check_staged_gates 须在 bash 中执行" >&2; return 1; }
  local staged hit=0 scanned=0 p git_rc rg_rc
  local -a ps
  staged=$(git -c core.quotepath=false diff --cached --name-only)
  if [ -z "$staged" ] || printf '%s\n' "$staged" | grep -qE '(^|/)\.zk/'; then
    echo "FAIL: 门禁 1 未通过（暂存区为空或包含 .zk/ 文件）" >&2
    return 1
  fi
  echo "OK: 门禁 1 通过（暂存区非空且零 .zk/）"

  while IFS= read -r -d '' p; do
    scanned=$((scanned + 1))
    # 重定向 stdout 至 /dev/null 避免敏感原文进入终端/transcript；勿用 -q 防 git show 收 SIGPIPE(141)
    git show ":$p" | rg -n -i "$SECRET_PATTERN" > /dev/null
    ps=("${PIPESTATUS[@]}")
    git_rc=${ps[0]:-}
    rg_rc=${ps[1]:-}
    if [ -z "$git_rc" ] || [ -z "$rg_rc" ] || [ "$git_rc" -ne 0 ]; then
      echo "FAIL: 读取暂存对象失败 (git=${git_rc:-empty}, rg=${rg_rc:-empty}) -> $p" >&2; hit=1
    elif [ "$rg_rc" -eq 0 ]; then
      echo "FAIL: 暂存区 blob 命中敏感内容（不回显原文，请按 §3.1 定位脱敏）-> $p" >&2; hit=1
    elif [ "$rg_rc" -ge 2 ]; then
      echo "FAIL: rg 扫描出错 ($rg_rc) -> $p" >&2; hit=1
    fi
  done < <(git -c core.quotepath=false diff --cached --name-only --diff-filter=ACMRT -z)

  if [ "$scanned" -eq 0 ] || [ "$hit" -ne 0 ]; then
    echo "FAIL: 门禁 2 未通过（脱敏改写后须重新 git add 再重跑门禁）" >&2
    return 1
  fi
  echo "OK: 门禁 2 通过（已扫描 ${scanned} 个暂存区 blob，零敏感命中）"
}

check_staged_gates
```

两道门禁均通过（`check_staged_gates` 退出码为 0）后再执行 `git commit`（**禁止加 `-a`**，避免把未审工作区变动带入提交），配置远端 `git remote add origin <git_url>` 并首次 `git push -u origin main` 推送到远端 Git 仓库；若门禁 2 命中敏感内容，脱敏修改工作区文件后**必须重新 `git add` 刷新暂存区**并再次跑通 `check_staged_gates` 后再提交。

### 4.3 自动同步闭环（`jfox git-sync`，需 `jfox >= 1.23.0`）

完成首推或只读挂载后，建议直接引入 `jfox git-sync` 开启常驻 daemon 定时同步，避免日后每次记完笔记或拉取更新都要手工操作：

```bash
# 1. 发布侧（主写机）：按库显式开启自动 commit/push（默认 interval=15m, debounce=300s, path=notes）
#    仅提交白名单路径（默认 notes/），绝不扫描其他私密库；根目录 README.md / .gitignore 仍手工提交
jfox git-sync enable <target> --json

# 2. 消费侧（辅机 / 协作者 / 交接后切只读挂载的本机）：开启只读挂载定时自动 mount sync（保留现有全局周期）
jfox git-sync mount enable --json
#    按需调整全部挂载共享的全局周期（会覆盖全局 mount_sync.interval_minutes，须经用户确认）：
# jfox git-sync mount enable --interval 15 --json
#    单挂载覆盖（--name）仅支持覆写开关与 --pull/--no-pull（不带 --pull/--no-pull 会重置该挂载的 pull 覆盖为默认）：
# jfox git-sync mount enable --name <mount_name> --pull --json

# 3. 首次开启任一侧自动同步时，必须重启 daemon 激活后台同步循环（勿加 --no-auto-summary）
jfox daemon restart

# 4. 验收同步循环状态并可选跑一次即时同步验证
jfox git-sync status --json
jfox git-sync run --kb <target> --json      # 发布侧即时验证（按需）
jfox git-sync run --mounts --json           # 消费侧即时验证（按需）
```

> **旧版回退（`jfox < 1.23.0`）**：若所在机器尚未升级至 `v1.23.0` 而无 `jfox git-sync` 子命令，发布侧回退为手工 `git add notes/ && git commit && git push`，消费侧回退为手工 `jfox mount sync <mount_name> --json`。

### 4.4 收尾提醒（两项必核）

1. **`default_scope: "all"` 下的跨库 RRF 排名稀释**：当 `~/.zk_config.json` 设置了 `search.default_scope: "all"` 时，过多低频专题库参与默认跨库检索会稀释倒数排名融合（RRF）前排信噪比。对低频本地库，可在 `~/.zk_config.json` 中将其 `knowledge_bases.<target>.searchable` 设为 `false`；对低频只读挂载库，在 `jfox mount add` 时传入 `--no-default-search`。之后仍可随时通过 `--kb <target>` 显式检索。
2. **既有定时同步/备份任务的删除数量护栏**：本次拆分会从 `<source>` 批量移除数十至数百篇迁出笔记。若源库此前配置了外部定时备份脚本或自定义 Git 同步任务，大批量删除可能触发对方的「单次删除文件数超阈值熔断」护栏。拆库收尾时务必核查相关定时任务并在下次调度前确认或更新基线。

## 与其他 JFox 技能的分工

- **`jfox-common`**：单库生命周期、笔记 CRUD 权威参考、`jfox mount` 命令速查、单库健康检查与 daemon 基础运维。
- **`jfox-moc`**：单库主题簇密度诊断（`jfox moc diagnose`）与日常 MOC 建图/维护（`moc create` / `moc update` / `moc add-member` / `moc remove-member`）。
- **`jfox-organize`**：收件箱 `fleeting -> permanent` 提炼、日常单条补链与图谱整理。
- **`jfox-split`（本技能）**：千篇级大库领域切分、零写入边界审计、跨库安全迁移与差异化修索引、推仓脱敏、在阶段 3.4 复用 `jfox moc diagnose`（`#710/#732` mKNN + 显式链接融合算法）驱动 `1 L0 + N L1` 专题地图重构，以及 Git 共享仓与 `jfox git-sync` 自动同步切换。
