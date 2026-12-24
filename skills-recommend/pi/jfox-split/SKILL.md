---
name: jfox-split
description: |
  Split a domain out of a large Zettelkasten knowledge base into a standalone
  (or Git-shared read-only mounted) jfox knowledge base. Covers candidate
  discovery & cohesion ranking, zero-write boundary audit, backup & sha256
  safe migration, incremental index repair, secret/duplicate cleanup, L0+L1 MOC
  reconstruction, and optional Git sharing with read-only mount handoff.
  Triggers on: "拆分知识库", "拆知识库", "拆库", "下一个拆哪个", "知识库拆分",
  "拆出独立知识库", "分库", "知识库减重", "把某主题拆成独立库", "split kb",
  "split knowledge base", "extract kb", "separate knowledge base".
---

# JFox 知识库拆分与域重构工作流

把大型综合知识库中的特定主题域拆分为独立专题知识库（并可选发布为 Git 共享仓或切换为 `jfox mount` 只读挂载）。

**核心原则**：先只读盘点与人工确认边界、再备份迁库；默认仅迁 `permanent` + `structure`，保持子库纯净可共享；全程显式传 `--kb`，绝不篡改用户当前默认知识库。

> 复用 `/skill:jfox-common` §4.1 共享约定（`--kb` / `--json`）与 `/skill:jfox-moc` 管道铁律（`[[ID|标题]]`）。

## 阶段 0：全库盘点与拆库选型（可选）

当用户问「盘点当前知识库」「下一个拆哪个」或尚未锁定目标域时，先做只读诊断，不直接动手：

1. 运行 `jfox kb list --json` 查看现有库列表、默认库与各库规模，检查 `~/.zk_config.json` 中 `search.default_scope` 与各库 `searchable` 配置。
2. 扫描源库全部活跃 `structure`（MOC）及未挂 MOC 的活跃 `permanent` 笔记，按主题板块汇总 4 项指标：
   - **体量**：挂 MOC 活跃永久笔记数 + 按关键词/图谱邻居估算的未挂存量。
   - **冷热活跃度**：近 30 / 60 天新增篇数（识别已停滞的冷业务或高速增长的新主线）。
   - **图谱内聚度**：板块内 `permanent↔permanent` 边占该板块总边（内边 + 跨其他 MOC 外边）比例；内聚度 > 60% 切口干净，< 40% 通常为横向公共工具底座，**不建议单拆**。
   - **合并机会**：检查是否存在已弃用或散落的同主题小库可顺手合并归正。
3. 按 4 类典型拆库动机输出排序建议，请用户拍板目标域、目标库名与 `searchable` 开关：
   - **公私 / 脱敏边界**：个人通用技术与工作站环境 vs 公司/项目内部知识。
   - **冷热分离 / 业务交接**：已移交他人或低频查阅的大块高内聚历史域。
   - **团队共享**：需要发布为私有 Git 仓供他人 `jfox mount` 只读挂载的专题域。
   - **多端主写隔离**：主写端在远端开发机/服务器、本机只需只读挂载查阅的域。

## 阶段 1：边界审计与人工确认清单（零写入门禁）

锁定目标域后，**严禁移动或修改任何文件**，先完成全量只读审计并产出清单供用户确认：

1. **收录类型红线**：子库默认只收活跃 `permanent` + `structure`；`session`、`fleeting`、`candidate`、`literature` 全部留在源库（若顺手合并旧历史库，其 `session` 笔记迁回源库留底后再退役旧库）。
2. **四类必审边界**：
   - **顶层总览 MOC**：检查候选 MOC 中是否混有跨领域总览图（如同时挂着无关基础运维或通用文档）——总览图留源库，仅抽出属于目标域的原子笔记。
   - **跨 MOC 重叠笔记**：列出同时挂在目标域 MOC 与源库其他 MOC 下的所有笔记，逐条裁决归属（通用 CLI/方法论/跨项目底座留源库，领域专属迁新库）。
   - **未挂 MOC 存量补漏**：按领域关键词 + 与核心 MOC 的邻接边占比扫描未覆盖 `permanent` 笔记，防止漏迁近期未挂图的核心资产。
   - **隐私 / 敏感拦截（强制）**：专项排查个人 OKR、绩效评价、差旅报销、人员私密账号/联系方式、本机个人目录残留等条目，明确列入「排除并留在源库」清单，防止未来推仓泄密。
3. **合并旧库去重**（如涉及）：比对旧库与源库的 ID、精确标题及正文摘要，确认无 ID 冲突后再纳入清单。
4. **交付确认清单**：向用户清晰呈现迁入分桶计数、明确排除项及仅剩 1–2 个边缘取舍点（目标库名、`searchable` 开关、是否建 Git 仓），取得明确确认后再进入阶段 2。

## 阶段 2：备份、安全迁移与快速索引同步

1. **迁前全量备份**：对 `~/.zk_config.json`、源库及待合并旧库打包 `tar.gz` 备份（如 `~/.jfox-backup/daily/jfox-pre-<target>-<ts>.tar.gz`）。
2. **初始化新库且保住默认库**：
   - 执行 `jfox init --name <target> --desc "<desc>"`；
   - 检查 `jfox kb current --json` 与 `~/.zk_config.json`，确保 `default` 仍指向原默认库（绝不把后续日常笔记悄悄写进新库），并按用户决定设置 `knowledge_bases.<target>.searchable`。
3. **带校验原子迁移**：
   - 逐文件复制目标笔记至 `~/.zettelkasten/<target>/notes/{permanent,structure}/`，校验 `sha256` 一致后再删源文件，并将 `{id, src, dst, sha256}` 写入回滚日志；
   - 若合并旧库，将旧库 `session` 留底迁回源库后，再执行 `jfox kb remove <old_kb> --force`。
4. **双库差异化索引同步（防耗时踩坑）**：
   - **新库（体量小）**：运行 `jfox index rebuild --backlinks --kb <target>`，一次性建向量/BM25 索引并对称重算库内反向链接。
   - **源库（体量大，数千篇级）**：**禁止全量 `index rebuild`**（重嵌耗时可达数十分钟），直接跑 `jfox index repair --kb <source>` 按 ID 差集秒级删孤儿、补漏项。
   - **重启 daemon**：索引大变动后务必执行 `jfox daemon restart --no-auto-summary`，避免 daemon 进程持有旧 Chroma 集合句柄导致后续检索报 `Error finding id`。
5. **完整性验真**：对双库分别执行 `jfox index verify --kb <name> --json`，确认 `healthy: true`、`vector_healthy: true`、`bm25_healthy: true`。

## 阶段 3：子库净身、脱敏与 L0 + L1 知识地图重构

迁库完成后，在新库上完成内容审查与地图重整（所有正文修改、归档或退回操作须先列清单获用户确认）：

1. **密钥与敏感信息全量扫描（推仓前必过）**：正则扫描新库全部 `.md` 文件（常见云厂商 AK/SK、GitHub/API Token、私钥块、硬编码 password/secret）；发现命中必须脱敏为占位符并复扫归零。
2. **同名重复、高相似冗余与矛盾审计**：
   - 跑 `jfox check --links --kb <target> --json` 定位库内拼写/截断断链，区分「可修复的库内断链」与「有意保留自然断开的跨库正文 `[[...]]` 链接」。
   - 检查同名笔记与基于向量余弦相似度（如 `≥ 0.88`）的高相似笔记对、明显失效的历史临时快照、路径/口径矛盾，以及残留的非目标域通用笔记；整理精简清单请用户确认处置（退回源库 / 软归档 `jfox archive` / 顶部补路径更新标注）。
   - **同名去重与 YAML ID 防坑**：若两篇笔记标题完全相同，`jfox redirect` 会因标题歧义拒绝执行——先 `jfox archive <old_id> --kb <target>` 消歧，再替换活跃笔记中的直接 ID 引用；**替换 YAML frontmatter 中的 ID 时必须保持字符串引号**，避免裸数字被解析成 `int` 与带连字符的 `str` ID 混排导致 `rebuild --backlinks` 报 `'<' not supported between instances of 'int' and 'str'`。
3. **重构 `1 张 L0 总览 + N 张正交 L1` 知识地图**：
   - 当旧 MOC 存在单图臃肿（> 100 篇）、含「自动聚类 / tag 补录 / 孤儿补录」机械倾倒小节、或薄子图大面积重叠时，建议按读者/Agent 查找心智重整为 **1 张 L0 入口总图 + N 张正交 L1 专题地图**（每张 L1 理想规模 35–80 篇，历史阶段快照单列「演进档案」小节，不与常青 SOP 混淆）。
   - **引用保活**：优先复用老核心 MOC 的 ID（升级标题与分节），软归档被吸收的薄旧 MOC，并将活跃永久笔记中的旧 MOC ID 及旧裸标题链接重定向到新 L1。
   - **质量门禁**：所有 MOC 成员严格采用 `[[ID|标题]]` 管道语法；清除指向源库的失效 MOC 条目；最终验真 **L1 覆盖率 100%、跨 L1 重叠 0、死链 0、孤儿 0、单一连通分量**。
4. **二次索引同步**：若本阶段有退回源库、归档或重写地图操作，再次执行新库 `jfox index rebuild --backlinks --kb <target>` + 源库 `jfox index repair --kb <source>` + `jfox daemon restart --no-auto-summary` + 双库 `index verify`。

## 阶段 4：Git 共享仓发布与只读挂载切换（可选）

当新库需要团队共享、交接协作者或多机只读挂载时执行：

1. **仓库标准文件**：
   - `.gitignore` 必须排除本机索引与非永久目录：

     ```gitignore
     .zk/
     .DS_Store
     notes/session/
     notes/fleeting/
     notes/candidate/
     ```

   - `README.md` 写明 1+N 知识地图导览、`jfox mount add/sync` 只读挂载命令（标注要求 `jfox >= 1.22.0`）以及后续主写权交接步骤。
   - 若托管至企业内部 Git 平台，严格遵循对应平台 skill 规范执行前置动作（如法律声明生成、安全等级与可见性设置、本机凭证协议选择 HTTPS 或 SSH）。
2. **首次提交与防污染门禁**：`git add -A` 后必须验证 `git diff --cached --name-only` 中 `.zk/` 命中数为 `0`，确认无误再 commit & push。
3. **主写权移交与只读挂载切换**（若由远端主机或协作者担任唯一主写端）：
   - 远端/协作者克隆仓库至 `~/.zettelkasten/<target>`，运行 `jfox init --name <target> --path ~/.zettelkasten/<target>` 并 `jfox index rebuild --backlinks --kb <target>`，确认其默认库不被误改。
   - 原机移除本地可写副本（`jfox kb remove <target> --force`），改用 `jfox mount add <target> <repo-url> --branch main --owner <owner>` 接入只读挂载，并验证 `jfox mount sync <target>` 与跨库检索。
4. **收尾两项运维提醒**：
   - **跨库 RRF 稀释提醒**：在 `"search": {"default_scope": "all"}` 下，每多一个 `"searchable": true` 的库都会参与 Top N 的 RRF 排名融合；低频或已交接的冷库可随时设 `"searchable": false`（需要时显式 `--kb <target>` 查），避免稀释日常检索。
   - **既有备份任务提醒**：若源库配置了定时同步/备份脚本（如带 `rsync --delete` 删除护栏），提醒用户下次运行将因源库篇数大幅下降而触发确认。

## 与其他 jfox skill 的边界

- **`jfox-common`**：负责单库初始化、CRUD、健康检查与 `jfox mount` 命令权威参考。
- **`jfox-moc`**：负责单库内日常 MOC 诊断、生成与增量维护。
- **`jfox-organize`**：负责单库收件箱提炼（fleeting → permanent）与单条补链。
- **`jfox-split`（本 skill）**：负责跨库切分编排——选型盘点、零写入边界审计、安全迁移与快速修索引、净身脱敏、1+N 地图重构及可选 Git 共享发布。
