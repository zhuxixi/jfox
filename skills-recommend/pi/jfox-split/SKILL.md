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

> 复用 `/skill:jfox-common` §4.1 共享约定（`--kb` / `--json`，等价于 `--format json`）。

## 适用场景与核心铁律

**适用场景**：综合知识库增长到数千篇后需要冷热分离减重、切分公私脱敏边界、开放团队只读协作，或将专题库主写权交接给协作者。

**五条核心铁律**：

1. **零写入门禁**：阶段 0 与阶段 1 只读盘点与审计；未拿到用户对《边界确认清单》的明确确认，禁止创建目标库或移动任何笔记。
2. **全程显式 `--kb`、禁调 `jfox kb switch`**：严禁通过切换全局默认库来迁移或修索引，防止污染并行会话或劫持用户的日常写入路由。
3. **差异化修索引**：小体量新子库用 `jfox index rebuild --backlinks --kb <target>`，大体量源库走 `jfox index repair --kb <source>` 秒级修复，大变动后统一重启 daemon。
4. **推仓前脱敏归零**：任何拟推送至 Git 共享仓的子库，必须全量正则扫描凭据/隐私并复扫归零，且提交前核验 `.zk/` 暂存数为 0。
5. **共享仓收口配自动同步**：发布 Git 共享仓并建立只读挂载后，按需开启发布侧 `jfox git-sync enable <target>` 与消费侧 `jfox git-sync mount enable`（`jfox >= 1.23.0`），避免长期手工同步。

## 阶段 0｜全库盘点与拆库选型（可选）

当用户尚未决定拆出哪个主题板块或是否顺手合并历史旧库时，先执行本阶段只读盘点；若用户已明确源库、目标板块与新库名，可直接进入阶段 1。

### 0.1 采集多库现状与检索范围

```bash
# 1. 盘点全部已注册本地库与只读挂载库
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
| **历史旧库合并机会** | 检查 `jfox kb list --json` 中是否已有同领域零散旧库 | 同领域历史旧库可顺手并入新 `<target>`，旧库 `session` 迁回源库留底 |

## 阶段 1｜边界审计与确认清单（零写入门禁）

本阶段严格只读，唯一目标是把「哪些迁、哪些留、哪些合、哪些拦」逐项说清楚并拿到用户签字，绝不提前改盘。

### 1.1 默认迁移类型边界

- **默认迁入 `<target>`**：目标领域的活跃 `permanent` 笔记与领域专属 `structure`（MOC）笔记。
- **默认留在 `<source>`**：`session`、`fleeting`、`candidate`、`literature` 全部留在源库，避免把过程日志、未提炼草稿或待过审候选带入专题库。
- **合并历史旧库时的 `session` 处置**：若顺手把某个历史旧库 `<old_kb>` 合并进 `<target>`，旧库中的 `session` 笔记迁回 `<source>` 留底，不混入共享专题库。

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
- 源库 (<source>) → 目标库 (<target>)，目标路径：~/.zettelkasten/<target>/
- 检索开关：searchable = true / false（说明是否参与 --all-kb 默认跨库检索）
- 拟迁出：permanent X 篇 + structure Y 篇（含补漏 Z 篇）
- 拟合并旧库（可选）：<old_kb> 中 permanent A 篇入 <target>，session B 篇回 <source>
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

### 2.2 创建目标库且不改用户原默认库

先确认 `<target>` 不在 `jfox kb list --json` 中（若已存在则先向用户确认复用或改名），再用 `--no-default` 创建：

```bash
jfox init --name <target> --desc "<专题领域描述>" --no-default --json
jfox kb current --json   # 核验原默认库指针未被改动
```

> **红线**：创建后全程在每条命令显式传入 `--kb <target>` 或 `--kb <source>`，**严禁调用 `jfox kb switch`**。

### 2.3 先复制校验 `sha256`，再删源侧文件

按确认清单把文件复制到 `~/.zettelkasten/<target>/notes/permanent/` 与 `notes/structure/`（合并旧库的 `session` 复制到 `~/.zettelkasten/<source>/notes/session/`）：

1. 复制前检查目标目录是否存在同名文件或重复 `id`（防静默覆盖）；
2. 复制后逐篇比对源、目标文件的 `sha256sum`，全部一致并落盘写入迁移日志后，再删除源侧对应原文件；
3. 若 `<old_kb>` 合并完毕且确认不再保留，待双库校验通过并经用户确认后再执行 `jfox kb remove <old_kb>`。

### 2.4 差异化修索引

按两库体量选择不同索引命令，避免在数千篇大库上触发漫长的全量重算：

```bash
# 小体量新子库：一次性重建向量、BM25 与反向链接
jfox index rebuild --backlinks --kb <target> --json

# 大体量源库：禁止全量 rebuild，走 repair 按 verify 差集秒级清理孤儿索引并重建 BM25
jfox index repair --kb <source> --json
```

### 2.5 重启 daemon 与双库健康校验

大批文件增删和索引重建后，长驻 daemon 进程持有的 ChromaDB 句柄可能失效并报 `Error finding id`（导致 `hybrid` 检索静默退化为纯关键词）。必须先重启 daemon，再做双库校验：

```bash
jfox daemon restart --no-auto-summary
jfox index verify --kb <target> --json
jfox index verify --kb <source> --json
```

两库均返回 `"healthy": true`（`duplicate_ids`、`missing_from_index`、`orphaned_in_index` 全部为空）后，方可进入阶段 3。

## 阶段 3｜子库净身、脱敏与 `1 L0 + N L1` 知识地图重构

新子库独立后，趁体量清晰完成脱敏、断链修复、冗余去重与地图重构，避免把历史脏数据固化到新库或推送到 Git 远端。

### 3.1 推仓前敏感信息扫描与复扫归零

对 `~/.zettelkasten/<target>/notes/` 全量执行正则扫描，覆盖常见凭据与隐私泄露模式：

```bash
rg -n -i \
  '(AKIA[0-9A-Z]{16}|LTAI[0-9A-Za-z]{12,}|ghp_[0-9A-Za-z]{36}|github_pat_|sk-[0-9A-Za-z]{20,}|BEGIN [A-Z ]*PRIVATE KEY|Bearer [0-9A-Za-z._-]{20,}|password\s*[:=]|secret\s*[:=]|token\s*[:=]|/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|C:\\Users\\)' \
  ~/.zettelkasten/<target>/notes/
```

发现命中后逐条核实：凭据/AK/Token/私钥立即脱敏占位或将整篇退回私有源库；本机路径改为 `~` 或通用占位符。**处理完毕后必须重跑同一扫描命令，确认命中归零。**

### 3.2 断链修复与冗余去重

1. **悬空链接排查**：运行 `jfox check --links --suggest-fix --kb <target> --json`（只读），逐条区分两类断链：
   - **库内拼写错 / 标题含 `#` 截断**：修复为规范的 `[[ID|标题]]` 或正确目标 ID；
   - **指向留在源库笔记的跨库正文 `[[...]]`**：默认保持自然断开，不做跨库直连，也不要为凑零断链把无关笔记强行拉入子库。
2. **三类冗余扫描（列清单经用户确认后再动手）**：
   - **同名重复笔记**：按 `title` 分组统计重复项；
   - **高相似冗余对**：对子库永久笔记做两两向量余弦相似度排查（阈值 `>= 0.88`，或结合 `jfox similarity stats --kb <target> --json` 与 `jfox similarity check --kb <target>` 辅助核查）；
   - **过时临时快照**：识别已失效的阶段快照、重复草稿或误迁入的边缘笔记（退回源库时按需在关联笔记补来源/路径说明）。

### 3.3 三项关键防坑铁律

在执行重定向、退役清理或脚本批量改写前，务必遵守以下三条踩坑经验：

1. **同名重复笔记不能直接 `jfox redirect`**：当子库里存在两篇同名笔记时，直接执行 `jfox redirect <old_id> <keep_id> --kb <target>` 会因 `[[标题]]` 匹配歧义触发冲突。正确做法是**先 `jfox archive <old_id> --kb <target>`** 解除标题歧义，再将正文和 frontmatter 中直接指向 `<old_id>` 的引用改写为 `<keep_id>`。
2. **Git 发布型子库退役避免 `archive` 废稿残留**：`jfox archive` 仅在原文件 YAML frontmatter 中原地写入 `archived: true`，并不会把文件移出 `notes/permanent/`；在计划推送到 Git 的共享知识库中，归档废稿仍会被提交并被下游只读挂载反复拉取。对确认退役的废稿，在已有阶段 2 离线 `tar.gz` 备份、并完成入链重定向（确认零残留入链）后，改用 `jfox delete <old_id> --force --kb <target>` 硬删，随后补跑 `jfox index rebuild --backlinks --kb <target> --json` 与 `jfox index verify --kb <target> --json`。
3. **重写 YAML frontmatter 中 ID 必须保持字符串引号**：手工或脚本改写 `id`、`links`、`backlinks` 时，所有 ID 必须用引号包裹（如 `'202608292119359130'`）。若写入未加引号的裸数字，PyYAML 会解析为 `int`，与带连字符的 `str` ID 混排后，运行 `jfox index rebuild --backlinks` 排序合并时会直接报错 `'<' not supported between instances of 'int' and 'str'`。

### 3.4 `1 L0 + N L1` 知识地图重构（按需）

当子库旧 MOC 存在篇幅臃肿、主题混杂或夹杂「自动聚类/补录」倾倒小节时，将地图层重整为 **1 张 L0 入口总览 + N 张正交 L1 专题地图**（日常单 MOC 增删见 `/skill:jfox-moc`）：

- **层级职责**：L0 只做总览入口与 N 张 L1 地图导航（可附核心阅读路线），不堆砌全部叶子笔记；每张 L1 负责一个互斥子专题，收纳该专题下全部活跃 `permanent` 笔记。
- **ID 复用与旧 MOC 退场**：优先复用原有最核心老 MOC 的 ID 作为 L0（或对应主 L1）以保持既有引用不断；被拆并的薄旧 MOC 先重定向入链，再按 3.3 规则归档（本地私有库）或退役删除（Git 共享库）。
- **管道语法铁律**：L0 与全部 L1 的正文成员行一律使用 `[[ID|标题]]` 管道语法（ID 为解析目标，标题仅作显示，彻底防标题含 `#` 截断与同名歧义）。
- **收敛验收口径**：重构后执行 `jfox index rebuild --backlinks --kb <target> --json` 与图谱体检：

```bash
jfox graph --stats --kb <target> --json
jfox graph --orphans --kb <target> --json
```

目标收敛指标：**100% 活跃 `permanent` 覆盖、0 跨 L1 成员重叠、0 孤儿节点、单一连通分量**（`isolated_nodes == 0` 且全库活跃节点经 L0↔L1↔叶子笔记连通）。

## 阶段 4｜Git 共享仓发布、只读挂载与自动同步切换（可选）

若拆出的 `<target>` 需要跨设备同步、团队只读共享或向协作者交接主写权，按以下四步收口；纯本机私有子库跳过 4.1–4.3，直接核对 4.4 两项收尾提醒即可。

### 4.1 `.gitignore` 规则与首推门禁

在 `~/.zettelkasten/<target>/.gitignore` 中至少排除以下本机索引与非永久目录：

```gitignore
.zk/
.DS_Store
notes/session/
notes/fleeting/
notes/candidate/
```

初始化仓库并暂存后，**提交前必须执行 `.zk/` 零暂存门禁**，确认没有任何索引或数据库二进制混入提交：

```bash
cd ~/.zettelkasten/<target>
git init -b main
git add .gitignore README.md notes/permanent notes/structure

# 门禁：必须无任何输出（.zk/ 命中数为 0）
git diff --cached --name-only | grep -E '(^|/)\.zk/' || echo "OK: zero .zk files staged"
```

确认无误后再提交并推送到远端私有/共享 Git 仓库。

### 4.2 `README.md` 导览、只读挂载与主写权交接

在仓库根目录编写 `README.md`，至少包含三块内容：

- **`1 L0 + N L1` 知识地图导览**：列出 L0 总览与各 L1 专题地图的职责与对应文件路径。
- **消费端只读挂载命令**：给协作者或另一台机器的开箱指令：

```bash
# 只读挂载远端 Git 知识库（低频库可追加 --no-default-search）
jfox mount add <mount_name> <git_url> --branch main --json

# 手动即时增量同步（或按 4.3 开启定时自动同步）
jfox mount sync <mount_name> --json
```

- **主写权交接步骤**（如需将 `<target>` 交由他人主写）：原主写端推送最终提交 → 移交远端仓库写权限 → 确认本地已有阶段 2 备份后用 `jfox kb remove <target>` 注销原可写副本 → 在本机改用 `jfox mount add <target> <git_url> --branch main --json` 切回只读挂载。

### 4.3 自动同步闭环（`jfox git-sync`，需 `jfox >= 1.23.0`）

完成首推或只读挂载后，建议直接引入 `jfox git-sync` 开启常驻 daemon 定时同步，避免日后每次记完笔记或拉取更新都要手工操作：

```bash
# 1. 发布侧（主写机）：按库显式开启自动 commit/push（默认 interval=15m, debounce=300s, path=notes）
#    仅提交白名单路径（默认 notes/），绝不扫描其他私密库；根目录 README.md / .gitignore 仍手工提交
jfox git-sync enable <target> --json

# 2. 消费侧（辅机 / 协作者 / 交接后切只读挂载的本机）：开启只读挂载定时自动 mount sync
jfox git-sync mount enable --json
# 若需为单个挂载单独配置周期或 pull 策略：
# jfox git-sync mount enable --name <mount_name> --interval 15 --json

# 3. 首次开启任一侧自动同步时，必须重启 daemon 激活后台同步循环
jfox daemon restart --no-auto-summary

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

- **`/skill:jfox-common`**：单库生命周期、笔记 CRUD 权威参考、`jfox mount` 命令速查、单库健康检查与 daemon 基础运维。
- **`/skill:jfox-moc`**：单库主题簇密度诊断（Louvain）与日常 MOC 建图/维护（`moc create` / `moc update` / `moc add-member` / `moc remove-member`）。
- **`/skill:jfox-organize`**：收件箱 `fleeting -> permanent` 提炼、日常单条补链与图谱整理。
- **`/skill:jfox-split`（本技能）**：千篇级大库领域切分、零写入边界审计、跨库安全迁移与差异化修索引、推仓脱敏、`1 L0 + N L1` 专题地图重构，以及 Git 共享仓与 `jfox git-sync` 自动同步切换。
