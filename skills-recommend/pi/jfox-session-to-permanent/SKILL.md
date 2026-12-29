---
name: jfox-session-to-permanent
description: |
  Capture CURRENT STATE as permanent notes — project facts, file/script locations,
  architecture decisions (ADR), design rationale, how things stand now — plus
  reusable knowledge (tool usage, gotchas, debug patterns). Unlike session-summary
  (a log of actions: what you did) and organize (refine notes already piled in the
  inbox), this skill distills current-state facts from the live conversation into
  permanent notes, dedups against existing ones, and defaults to confidence-gated
  auto-write with post-hoc audit while pausing for user review on low-confidence
  or ambiguous items.
  默认开启置信度驱动分级闸门（高确信度自动落库并输出事后审计清单；低确信度、冲突或显式要求时人工确认）。
  Triggers on: "session to permanent", "提炼到永久笔记", "会话沉淀永久笔记",
  "把这次对话沉淀成永久笔记", "提炼会话知识", "distill session to permanent",
  "会话提炼", "沉淀永久笔记", "提炼永久笔记".
---

# JFox 会话沉淀永久笔记（session → permanent）

从当前会话里提炼**当前现状**，比对已有 permanent 笔记去重，固化成新的 permanent 笔记。核心目的只有一个——让 jfox 知识库**充分描述关于你当前的所有事实和现状**，这样你随时能审视全局、发现潜在的待办、为后续调整和优化提供方向。

permanent 和 session 的本质要分清：**session 记「行为历史」**（我最近在做什么、动作序列，是过去式）；**permanent 记「当前现状」**（事实、设计决策、ADR、文件位置现状，是现在式）。会话里能挖出的「现状」就沉淀为 permanent——即便「后续怎么做」还不清楚，把「当前现状和已做的决策」记下来，后续才有据可依。

## 和现有 skill 的区别

这三个 skill 容易混淆，先对齐定位：输入和产出不同，适用场景就不同。

| skill | 输入 | 产出 | 区别 |
|-------|------|------|------|
| `jfox-session-summary` | 当前会话 | session 笔记 | **行为历史**：记录「最近在做什么」的动作序列 |
| `jfox-organize` | inbox / fleeting 笔记 | permanent | 整理**已堆积**在收件箱的笔记 |
| `jfox-session-to-permanent`（本技能） | 当前会话 | permanent | **当前现状**：事实、设计决策、ADR、现状快照 |

一句话：session-summary 记「我最近做了哪些动作」（历史），本技能沉淀「事情当前是什么状态」（现状），organize 整理「早就堆在收件箱的笔记」。

## 前置条件

- 知识库已初始化（`jfox init`）。未初始化时，提示用户先调用 `jfox-common` 技能创建。
- **多知识库显式路由原则（#694）**：
  - **不硬编码 `"default"`，也不在写作流程中调用 `jfox kb switch`**（多终端并发会话下切换全局 `current` 会互相劫持；且不同机器的 `current` 未必叫 `default`，如公司电脑可能指向工作库）。
  - Step 1 先跑 `jfox kb list --json` 获取本机 `current`（非只读、非测试库时作为默认兜底库 `<default_kb>`）与全部本地可写库（过滤 `readonly: true` 的只读挂载库）。
  - **单库环境**（仅 1 个可写库）：沿用精简展示，仍可显式传 `--kb <default_kb>` 防止外部劫持 `current`。
  - **多库环境**（可写库 ≥ 2）：为每条候选独立预判 `<target_kb>`，在 Step 4 审阅卡片中展示目标库，所有落库、库内去重/补链与 MOC 挂载命令**一律显式传递 `--kb <target_kb>`**；只读挂载库永不作为写入、编辑或 MOC 挂载目标。

> 本技能复用 `jfox-common` §4.1 的共享约定（`--kb` / `--json` / `--content-file`），下文示例统一使用 `--json` 简写；涉及目标库的参数用 `<target_kb>` 占位，单库环境下即本机 `<default_kb>`。

## 五步流程

按顺序走：提取 → 去重 → 起草 → 分级闸门（Step 3.5，默认开启）→ 审阅（仅低确信度汇总或显式全手动模式）→ 落库与事后审计。其中**去重**和**闸门/审阅检查点**是两条硬约束，跳过任何一条都算违规。

### Step 1: 会话知识提取

回顾当前会话，挑出能构成**当前现状**的事实和决策。判断标准是「它是不是描述了当前的某个真实状态或已落定的决策」——只要是的，就值得记，哪怕看起来是项目特定的小事。

**值得提炼的**（构成当前现状，都要记）：

- 项目事实与现状：脚本/文件/配置的位置、端口号、路径、特定 issue 编号及其当前状态（即便后续会变动，当前这个位置就是现状，值得留底）
- 设计思路与架构决策（ADR）：为什么这么设计、当前决策现状、可能的后续方向（即便后续未定，先把「当前已做的决策」记下来）
- 业务逻辑现状：系统当前如何运作、各组件之间的关系
- 概念理解与原理：工具/机制的工作原理、术语解释
- 工具用法：命令、参数、配置的用法
- 配置坑 / 踩坑教训：为什么会出错、怎么修
- 调试思路 / 最佳实践：排查某类问题的通用路径

**要排除的**（确实不记）：

- 众所周知的常识（没有信息量）
- 不承载任何现状信息的纯确认（光一句「跑起来了」，若它本身不带现状信息；但「X 方案已验证可行」这种确认了现状的，仍要记）

> 为什么连项目特定事实都要记：充足且准确的现状描述，是你审视全局、挖掘潜在待办的基础。比如「这里加了个脚本，后续可能挪走」——当前脚本在这个位置就是一条有价值的现状，日后审视时能据此判断是否该整理。permanent 笔记越能完整描述你的所有事实和现状，jfox 就越能帮你发现「该做但还没做的事」。

**发现可写库与目标库预判（多库路由，#694）**：

提取候选后，先执行一次 `jfox kb list --json` 获取本机全部知识库与当前指针 `current`：

```bash
jfox kb list --json
```

- **过滤只读挂载库**：凡是条目包含 `"readonly": true` 的均为只读挂载库，只参与 Step 2 的跨库检索参考，**绝不纳入可写目标库清单**。
- **校验本机兜底库 `<default_kb>`**：取 `current` 作为本机默认兜底库（不硬编码 `"default"`，兼容公司电脑将 `current` 设为非 `default` 主力库的场景）。若 `current` 不在可写库清单中，或名称以测试库前缀 `test_`/`zk_test_` 开头，**不得当作兜底库**，应立即停止并向用户报告异常。
- **单库快速路径**：可写库仅有 1 个时，所有候选直接绑定 `<default_kb>`，后续审阅保持精简展示。
- **多库按条预判（可写库 ≥ 2）**：允许同一批 5 条候选分流到不同目标库，按以下优先级为每条候选独立预判 `<target_kb>`：
  1. **显式规则优先**：用户本会话指定，或当前仓库 / 全局 `AGENTS.md` 中的知识库路由约定；
  2. **语义与上下文匹配**：对照各可写库的 `description` 与当前仓库/主题上下文匹配（如纯 JFox 研发架构笔记路由到 `jfox`，其余通用/本机运维路由到 `<default_kb>`）；
  3. **保守兜底**：拿不准归属时回退本机 `<default_kb>`，并在 Step 4 审阅卡片中注明备选库供用户改判（同时禁止该条进入 Step 3.5 自动档）。

把筛选结果列成候选清单给用户看一眼（这一步只是预告，草稿还没生成；候选多于 5 条时分批，规则见 Step 4；每条同步预判原型 `subtype`、状态 `status` 及多库环境下的目标库）：

```
候选知识点（N 条，N>5 时本次将分 ⌈N/5⌉ 批过）：
1. [snapshot → jfox] scripts/foo.sh 当前位于 X，用途是 Y，后续可能挪到 Z
2. [adr → <default_kb>] 某模块为何采用方案 A 而非 B，当前决策已落定
3. [gotcha → jfox] jfox suggest-links 的阈值含义与误命中坑
4. [eval/hypothesis → vocabo] 某假设待实测验证（需人工确认）
```

### Step 2: 强制去重（硬约束）

对每条候选知识点，**先查知识库里有没有**，没记录过的才进入起草。这一步防止重复造笔记——已有的就跳过或标记为「补充」。

每条候选跑两个命令，**跨库防重、库内补链**：

```bash
# 1. 跨库搜已有 permanent（--all-kb 防跨库重复造笔记；单库环境等价查本库）
jfox search "<知识点关键词>" --type permanent --all-kb --json

# 2. 在目标库内语义找关联笔记与 MOC 信号（严限 --kb <target_kb>，禁止跨库 [[...]] 与跨库挂 MOC）
jfox suggest-links "<知识点一句话摘要>" --kb <target_kb> --json   # 阈值默认 ≥ 0.6
```

> `suggest-links` 返回两类分数（`match_type` 字段区分）：`semantic` 是 cosine 语义相似度，`keyword` 是关键词重合率合成分（0.3–0.6）。**两个量纲不可直接比较**，`score` 仅在同类型内可比；cosine 在本库中普遍偏高（无关笔记也可达 0.55–0.68），`0.6` 只能当噪声地板、不等于强相关——应按排序取 top-N 并看 `match_type`，不要只看绝对分。关键词分支的准入线是 `threshold × 0.5`；语义分支的阈值就是 `threshold`。

按搜出来的结果给每条候选分三类（多库命中时结合 `hit.kb` 与 `hit.readonly` 处置）：

| 查询结果 | 判定 | 处置 |
|---------|------|------|
| 同目标库已有 permanent 完整覆盖该知识点 | **已覆盖** | 跳过，不重复造 |
| 同目标库已有 permanent 讲了相关主题，但这条是新增量 | **可补充** | 标记，起草时准备用 `jfox edit --kb <target_kb>` 追加到那条已有笔记 |
| 其他**可写库**已有同类/重叠 permanent（`hit.kb != target_kb` 且非只读） | **跨库已存在** | 在审阅卡片标出 `hit.kb` 与标题，由用户决定跳过、切换目标库为 `hit.kb` 做补充，还是确认独立记录（不得静默跨库 edit 或写跨库 `[[...]]`） |
| 仅**只读挂载库**命中（`hit.readonly: true`） | **只读参考** | 只读库不可编辑且不可建立跨库 `[[...]]`；若本机需独立沉淀则按「未记录」起草并注明仅参考远端 |
| 没找到对应 permanent | **未记录** | 进入 Step 3 起草新笔记 |

**记录本步基线快照（#528）**：在本步开始时顺手记录本地时间戳（`date +%Y-%m-%dT%H:%M:%S`，与 frontmatter 中 `created`/`updated` 的本地时间口径一致），并对本批涉及的每个 `<target_kb>` 分别快照一份最近创建的 permanent 列表 ID（`jfox list --type permanent --limit 10 --kb <target_kb> --json`，单库只跑 1 次），供 Step 5 落库前与同命令结果做 ID diff——Step 2 到 Step 5 之间隔着起草与等用户回复（分钟级窗口），并发运行的其他会话可能在此期间新建同类或主题相邻的 permanent 笔记。

**MOC 候选信号（仅显式全手动模式预采集；默认模式改由 Step 5 `jfox moc assign` 判定）**：`suggest-links --kb <target_kb>` 结果里的 `type: structure` 条目仅作全手动模式参考信号（或补查草稿阶段归属时直接运行 `jfox moc assign --title "<标题>" --content-file <草稿.md> --kb <target_kb> --json`）；默认模式的自动挂载统一在 Step 5 落库后调用 `jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json`（局部 mutual-kNN + `sem_degsqrt` 显式双链投票，自动排除 L0 总览地图），不再依赖 `suggest-links` 的 `0.75` 硬阈值。**绝不把其他库的 MOC 当作本条候选的挂载信号**。本步不自动挂载，也不改变上面的去重判定。

> **别只信 `suggest-links`**：它既会按关键词误命中，也会漏掉语义相近的笔记（语义分支 #583 已修，关键词误命中仍需人工复核；参见 `jfox-promote` §6 的已知坑）。关键词搜（`jfox search`）和语义搜（`suggest-links`）要一起看，拿不准时手动按概念补查一次。
>
> 支持 `codemode` 工具的宿主（如 Pi）可用 §codemode 加速 的模板一把全部候选的查询合并为一次调用；无此工具时直接跳过，按上述 bash 命令执行。

### Step 3: 提炼 permanent 草稿（9 套原型 + 正交状态轴，#736）

对「未记录」的候选起草新笔记，对「可补充」的候选准备追加内容。**不再把所有知识塞进同一套四段模具**——起草前先判定该笔记属于哪一套原型（`subtype`，9 选 1）以及生命周期状态（`status`：`active` 或 `hypothesis`），让形式服从内容、不同类别的卡片第一眼就具备鲜明视觉轮廓。

**一事实一笔记 & 篇幅软预算**：一条 permanent 笔记只讲一个知识点；单个原型正文原则上控制在 **300–1,200 字**（若超 1,500 字，先审视是否揉进了多个子主题，应拆分为多卡或「1 概览 + N 子卡」）。

#### 9 套原型模板目录（`subtype`）

选择与知识形态最匹配的一套原型（内置模板已同步提供于 `jfox template list`，各专题库可在 `.zk/templates/` 下按领域覆写）；拿不准时选最接近项，不硬凑不合身的段落：

| 分组 | 原型 (`subtype`) | 适用场景 | 推荐视觉微组件 | 核心骨架（省略无内容段落） | 篇幅参考 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **研发实操** | `gotcha` | 报错排查、工具陷阱、事故复盘 | `❌/✅` 对照块（重大事故加时间线与防呆清单） | `> **症状**：...` → `## 根因` → `## 对照修正` → `## 核验与防呆`（可选） | 300–600 字 |
| **研发实操** | `playbook` | CLI 命令、运维步骤、配置手册 | 可复制代码块 + 参数表 | 一句话场景与前提 → `## 直接执行`（命令前置）→ `## 关键参数与注意` → `## 真源核对` | 300–800 字 |
| **研发实操** | `mechanism` | 系统/模块内部工作原理与链路 | 5–8 行 ASCII/Mermaid 简图 | 一句话机制结论 → `## 运作链路` → `## 关键边界与不变量` → `## 关联组件` | 400–900 字 |
| **研发实操** | `profile` | 机器、服务器、项目、个人长期档案 | Key-Value 速查表 | 一句话定位 → `## 基本信息与入口`（位置/环境/凭据路径）→ `## 架构与核心组件` → `## 常用运维与维护` | 400–1,000 字 |
| **决策认知** | `adr` | 架构选型、流程拍板、方案取舍 | 方案取舍对比表 | `**结论**：...` → `## 触发背景与硬约束` → `## 方案取舍`（**必含被放弃选项及理由**）→ `## 推翻条件` | 500–1,000 字 |
| **决策认知** | `rule` | 版权合规、架构约束、协作纪律、红线 | `❌/✅` 红黑线清单 | `**铁律**：...` → `## 触发情境` → `## 红黑线`（禁止/必须与后果）→ `## 合法例外与边界` | 300–700 字 |
| **决策认知** | `eval` | 模型/框架/竞品/方案横向调研实测 | 横向对比矩阵 | `**结论**（截至 YYYY-MM-DD）：...` → `## 评测口径与对象` → `## 横向对比矩阵` → `## 对本方项目的含义` | 600–1,200 字 |
| **决策认知** | `study` | 读书蒸馏、新语言/跨领域迁移学习 | 新旧认知对照表 | 一句话反直觉命题 → `## 新旧认知对照` → `## 底层逻辑与代价` → `## 落地映射与出处`（含书名/页码） | 500–1,000 字 |
| **时效进度** | `snapshot` | 里程碑现状、路线图、阶段规划 | 组件/状态速查表 + 滚动日志 | 一句话当前阶段（截至 `YYYY-MM-DD`）→ `## 关键资产与状态速览` → `## 当前边界与已知缺口` → `## 变更日志` | 600–1,200 字 |

**两两易混原型辨析口诀**：

- **长期名片用 `profile`，阶段进度用 `snapshot`**（服务器/项目长期入口看 `profile`，M3/M4 里程碑或路线图截面看 `snapshot` 并标 `--as-of YYYY-MM-DD`）。
- **系统内部怎么跑用 `mechanism`，读书/跨领域迁移用 `study`**（自家组件数据流用 `mechanism`，读《Rust 程序设计》或行研书的新旧对照用 `study`）。
- **横向客观情报用 `eval`，拍板取舍用 `adr`，反复触发的禁令底线用 `rule`**（评测结果 ≠ 选型决策 ≠ 长期红线）。
- **踩坑小陷阱与重大事故复盘共用 `gotcha`**（普通坑只写「症状 + 根因 + ❌/✅ 对照」；造成中断或损失的事故在末尾补「时间线 + 漏掉的信号 + 防呆清单」）。

> **链路类的提醒**：一条 `mechanism` 笔记若在画多个组件的关系，本质是「迷你 structure note」——组件多了应考虑拆成一个 MOC（见 #376）+ 各组件独立笔记，而不是把所有组件塞进一条 fat note。
>
> **正交生命周期状态轴（`status`）**：
>
> - `active`（默认，落盘时省略不写）：已证实的事实、规则、决策或现状。
> - `hypothesis`（传 `--status hypothesis`）：尚未实测证实的假设，正文须显式写出「验证方式 + 通过/枪毙线」，避免日后误当既定事实引用（且自动降入 Step 4 人工确认）。
> - `deprecated`：旧结论被新笔记替代时，用 `jfox deprecate <旧ID> --by <新ID> --reason "<原因>" --kb <target_kb>` 打标，不再手工改旧标题加 `[已过时]` 前缀。

**稳定核与易变细节分层 + 轻量依据尾注**：

- 易变值（具体路径、版本号、端口、日期进度）归到操作/入口/速查区块，顶部结论与原理/取舍保持常青；只在确实出现易变值时附一句具体核对提醒（如「端口以 `docker-compose.yml` 为准」），不贴千篇一律的模板套话。
- **依据锚点降级为轻量尾注**：不再把 `## 依据` 写成与正文平级的二级标题，统一放在正文末尾分割线之下：

```markdown
---

> 依据：<PR / commit / 实测文件路径 / 书名与页码>
```

- **自检**：把具体路径/命令区块遮住，剩下的「核心结论 + 依据/取舍/边界」是否还独立成立？且打开笔记第一屏，是否 3 秒内就能凭视觉结构认出它属于 9 套原型中的哪一类？

**选标题的原则**：标题要写实、具体、简洁——写这条笔记实际在讲的单一主题，不套抽象类别名，不用「A、B 与 C 现状」把三个独立知识点硬揉进同一标题。

**写作规范（遵循 clear-reports 段落写作法）**：草稿正文要按下面五条规则写，目的是让读者用最少的力气看懂——permanent 笔记是写给未来的自己看的，清晰比简短更重要。

1. **先给结论，再展开**：第一句话就是核心事实，不要先铺背景。读者可能随时不读完，最重要的信息放最前面。
2. **每段一个主题，段首一句概要**：一段只讲一件事，第一句点明本段主题。理想效果是只扫每段第一句就能串起整篇逻辑。段落 4–8 句为宜，别两句一段也别一页一段。
3. **术语第一次出现，顺手解释一句**：你刚泡在某个概念里半小时（slug、grounding、cosine、MECE……），对未来的读者是生词。第一次出现带半句解释，第二次起可省。
4. **句子要完整，别过度缩写**：别丢主语丢动词丢助词（「阈值放宽到 0.4」「全良性」）。写完整句子，宁可多两个字。精简是删掉不重要的信息，不是把句子压成电报。
5. **表格是对比工具，不是结论的替代品**：表格适合放同类项横向对比，表上方必须有一句话总结你看完表想让读者记住的结论。逻辑主线永远用文字承载。

**嵌入 wiki links**：把 Step 2 在**同一目标库 `<target_kb>`** 内查到的关联笔记用 `[[精确标题]]` 嵌进正文（wiki link 必须精确匹配目标库内笔记标题，严禁跨库引用其他库或只读挂载库的笔记，短链或跨库链会悬空——见 `jfox-promote` §6）。

### Step 3.5: 高确信度闸门（默认开启，支持显式全手动逃生口）

**默认开启与逃生口（#709）**：本步骤**默认开启**——不再要求用户每次会话先口头授权，也不再对高确信度条目逐条弹窗打断；仅当用户在本会话明确要求全手动模式（如「逐条审阅」「全部手动确认」「关闭自动档」）时，本步骤整节跳过，所有草稿直接走 Step 4 人工确认。上游编排技能（如 `session-finalize`）默认沿用本步的高确信度自动放行口径。

对本批每条草稿逐一评估五个机械信号；**全部通过 = 高确信度**，直接进入 Step 5 自动档落库；任一不通过按表中规则降入人工档汇总队列。判定只用可核验的机械信号，**不采信任何模型自评置信度**（自评值至多作报告字段，不参与分档）。

| 信号 | 判定标准 | 失败时 |
|------|----------|--------|
| S1 证据锚点 | 每条核心事实或决策有明确出处：文件路径类事实用 `test -e <path>` 实测存在；命令类须本会话实际执行过；issue/PR 号真实可查；ADR/概念结论须有本会话用户明确确认或已落盘/提交的实证 | 降人工档 |
| S2 去重余量 | ① `jfox search --type permanent --all-kb` 无「已覆盖」或跨库重叠命中（仅 `可补充` 走下方 S4 校验）；② 新笔记追加 `jfox similarity check --kb <target_kb> --title "<草稿标题>" --content-file <草稿正文文件> --json`：`verdict=new` 通过；`gray` 灰色区降人工；`covered` 降人工并按「可补充/已覆盖」走原流程；`unavailable` / 命令不存在 / 无 verdict 字段 / 非零退出 = 信号缺失 → 降人工（fail-closed，不得退回 0.5/0.65）；分位阈值由 `jfox similarity stats --kb <target_kb>` 暴露，内置按维度校准默认值（512 维 `20/90` 源自 #586，1024 维 `bge-m3` `45/90` 源自 #714），并支持 `~/.zk_config.json` 的 `similarity` 全局/按库配置覆写及 CLI `--pass-below`/`--gray-below` 临时覆写；③ 补查 `jfox search --type candidate --kb <target_kb>` 无同主题 pending；④ 落库前重跑一次 `jfox similarity check`（带 `--kb <target_kb>`，防并行会话窗口，基线有缓存） | 灰色区/异常降人工 |
| S3 类型白名单 | 放行：① 现状快照（`snapshot`/`profile`，文件/脚本/配置位置）、工具/命令用法（`playbook`/`gotcha`）、已发生且可验证的事实与规则（`rule`/`eval`）；② **会话内已落定且有明确依据的 ADR / 设计决策**（`adr`，满足 S1 证据锚点，无待定措辞）；③ **清晰的概念/机制结论**（`mechanism`/`study`，基于本会话代码、文档或实测得出，与已有 permanent 无矛盾）。排除：未验证推测（含 `status: hypothesis` 待验证假设）、未决待办（含「待定 / 建议 / 后续再定 / 假设」等未落定信号）、个人临时偏好、与已有笔记冲突或矛盾的信息——**S3 排除 ≠ 不沉淀**，这些照常提炼并汇总到 Step 4 人工确认，只是不进自动档 | 降人工档 |
| S4 安全变更边界 | 放行两类：① `jfox add` 新增笔记（按需带 `--subtype` / `--as-of`）；② **同库末尾增量追加的 `jfox edit`**——必须已在 Step 2 精确命中同目标库 `<target_kb>` 已有 permanent ID，仅在正文末尾追加带日期的增量段落（`snapshot` 优先追加到 `## 变更日志` 行，其余追加 `## 更新（YYYY-MM-DD）` + 尾注依据），不修改或删除原有正文结构，且写入前必须先经 `jfox show <id> --kb <target_kb> --json` 核对 `updated` 未晚于 Step 2 基线并全量读取原 `tags`（`jfox edit --tag` 会替换全部标签，严禁只传 `--tag auto-distilled` 导致原标签丢失）。涉及重写、改标题、结构大改或跨库补充的一律走人工确认 | 重写/冲突走人工 |
| S5 fail-closed | 任一通道退化/异常/拿不准 → 降人工。检测动作：跑 `jfox daemon status` 确认 embedding daemon 在跑；抽查 `jfox search --json` 结果的 `search_mode` 是否全为 `keyword`（健康态为 `hybrid`）；自动追加前 `jfox show` 失败或无法解析原 `tags` → 降人工；**多库模式下若 `<target_kb>` 存在路由歧义（无法由显式规则或唯一匹配的库描述确定）或命中测试库/只读库，必须降回 Step 4 人工确认**。注意：`--json` 的 `warnings` 仅在组件缺失时写入，「成功且无 warnings」≠ 通道健康 | 降人工档 |

三级分流：

| 档位 | 条件 | 处置 |
|------|------|------|
| 高确信 | S1–S5 全过（含安全新增与同库末尾增量追加） | 直接落库（见 Step 5「自动档落库」），不弹确认 |
| 中确信 | S1/S3/S4 过，S2 灰色区或证据偏弱 | 加入人工档汇总队列，末尾统一走 Step 4 确认 |
| 低/排除 | S3 排除类、S1/S2/S4 失败、S5 触发 | 加入人工档汇总队列，末尾统一走 Step 4 确认 |

审计与熔断：自动新增与自动追加的笔记均须带 `--tag auto-distilled`（自动追加须先全量保留原 `tags` 再去重合并，严禁覆盖清空原标签），并在全部批次结束后统一输出事后审计清单（每条一行：`动作 | 标题 | ID | 目标库 | MOC 挂载 | 放行依据摘要`，按「新增」行与「追加」行分别给出撤回命令）。用户 veto 或要求修改任一自动放行条 → **本会话剩余候选全部降回人工确认**。veto 路径须区分行别：① **「新增」行**：首选可逆软删除 `jfox archive`（可用 `jfox unarchive` 恢复），彻底删除已挂 MOC 的新增笔记须先 `jfox moc remove-member` 再 `jfox delete --force`；② **「追加」行**（ID 指向用户既有 permanent 笔记，**切勿对其执行 `archive` 或 `delete`**）：仅用 `jfox edit` 回撤本次末尾增量段（并按需重传原 `tags` 移除 `auto-distilled`）。随时回查：`jfox list --tag auto-distilled`。

> 支持 `codemode` 工具的宿主（如 Pi）可用 §codemode 加速 的模板二把自动新增的去重检查与写入合并为一次调用（S1 的 `test -e`、S5 的 `daemon status` 与自动追加的 `jfox show` 核对仍按本节要求执行）；无此工具时直接跳过。

### Step 4: 用户审阅（低确信度汇总与全手动路径）

**严禁跳过闸门评估直接 `jfox add`。** 默认模式下，经 Step 3.5 判定为高确信度的草稿免弹窗直接进入 Step 5 自动落库（带 `auto-distilled` 标签并记入事后审计清单）；**仅当草稿被 Step 3.5 降级到中/低确信度，或用户在当前会话显式要求全手动模式（「逐条审阅 / 全部手动确认」）时**，才进入本步完整展示草稿并等待用户确认。这是本技能与 `jfox-session-summary`（纯存档直写）的核心区别——permanent 落库始终保留机械闸门或人工审阅检查点。确认环节按当前宿主能力自适应调用原生选择题工具（见下方「审阅交互」），无选择题工具时退化为纯文本确认。

**跨批连续推进与分批审阅规则（#709）**：提取、去重与起草在内部仍按**每批最多 5 条**推进，以控制工具并发与上下文体积。

- **默认置信度驱动模式**：候选超过 5 条时，**跨批自动连续推进，不在批次之间中途弹窗问「继续下一批」**；每批的高确信度草稿立即落库，被降级到人工档的草稿暂存进人工档汇总队列；全部批次跑完后，仅在人工档汇总队列非空时进入本步**合并集中确认**（若汇总队列为空，则全程 0 次审阅弹窗、直接输出 Step 5 事后审计清单；若汇总队列本身超过 5 条，再按每批 ≤5 条分批确认）。
- **显式全手动模式**：沿用逐批确认——每批最多 5 条走完 Step 2–5 后，再通过下方选择题确认是否继续下一批，避免一次甩出十几条草稿把用户淹没。

展示格式（每批最多 5 条，让用户一眼看到去重结论、目标库与草稿内容；**多库环境下必须逐条展示 `目标库` 行与预判依据**，单库环境可省略）：

```
本次拟沉淀 2 条 permanent：

【1】新笔记：jfox suggest-links 的阈值含义与误命中坑
原型 / 状态：gotcha | active
目标库：jfox（依据：JFox 检索机制，匹配库描述「JFox 项目研发与架构知识库」）
去重：未记录（--all-kb 无覆盖；jfox 库内关联 [[ChromaDB 索引重建]]）
草稿：
---
<完整草稿正文>
---

【2】补充到已有笔记：ChromaDB "Error finding id" 排查
目标库：<default_kb>（依据：通用排查经验，匹配已有笔记所在库）
去重：可补充（<default_kb> 已有 [[ChromaDB 索引重建]]，本条补「多进程并发触发」这个新增量）
追加内容：
---
<要追加的段落>
---

（展示完毕后调用宿主交互工具确认，见下方「审阅交互」）
```

**审阅交互：宿主自适应选择题（#639）**

展示完草稿后，按当前外层 coding agent 宿主提供的交互工具发起确认，不要在不支持某工具的宿主上误调用：

| 宿主能力 | 交互方式 | 参数要点 |
| --- | --- | --- |
| **Antigravity**（原生 `ask_question`） | 调用 `ask_question(questions=[...])` | 每项含 `question`、`options`（纯字符串数组）、可选 `is_multi_select`；UI 会自动加编号和「其他」自由输入项，因此 **`options` 中不要重复写「其他」**；推荐项放首位并可加 `(Recommended)` 前缀 |
| **Pi**（扩展 `question`） | 调用 `question(question=..., options=[{"label": ..., "description": ...}])` | 仅单选；需要自由说明路径时在 `options` 中保留 `{"label": "其他", ...}` |
| **无选择题工具的宿主** | 纯文本列出编号选项，等待用户文字回复确认 | 收到明确回复前不得写入 |

以本批 2 条草稿为例，两种典型宿主的调用形式如下：

```python
# Antigravity（原生 ask_question；UI 自动附带编号与「其他」自由说明）
ask_question(
    questions=[
        {
            "question": "请确认如何处置本批 2 条草稿？",
            "options": [
                "(Recommended) 全部写入 — 本批 2 条全部落库（新笔记 jfox add / 补充 jfox edit）",
                "跳过某条 — 先指定要跳过的草稿，其余写入",
                "改某条 — 先修改某条草稿内容，改完重新展示后重新确认",
            ],
        }
    ]
)
```

```python
# Pi（本地扩展 question）
question(
    question="请确认如何处置本批 2 条草稿？",
    options=[
        {"label": "全部写入", "description": "本批 2 条全部落库（新笔记 jfox add / 补充 jfox edit）"},
        {"label": "跳过某条", "description": "先指定要跳过的草稿，其余写入"},
        {"label": "改某条", "description": "先修改某条草稿内容，改完重新展示后回到本选择题"},
        {"label": "其他", "description": "以上都不合适，需要自由说明（混合处置、调标题/标签、临时改主意等）"},
    ],
)
```

按用户选择走分支：

- **全部写入** → 直接进 Step 5 落库。
- **跳过某条** → 列出本批每条草稿（「编号 + 标题」）让用户选要跳过的条目：支持多选的宿主（如 Antigravity 的 `ask_question`，设 `is_multi_select: true`）一次勾选全部要跳过的条目；仅支持单选的宿主（如 Pi 的 `question`）则重复追问直到用户选「不再跳过」。其余照常写入。
- **改某条** → 列出草稿让用户选要改的编号（支持修改正文、标题、标签或**改目标库**），按反馈改完、重新展示该条草稿，再回到本选择题。
  - **改目标库联动硬约束**：用户把某条草稿从库 A 改为可写库 B（严禁改为 `readonly: true` 只读挂载库）后，**必须以新目标库 B 重跑 `jfox suggest-links "<摘要>" --kb B --json` 与基线快照**，移除正文里只属于库 A 的 `[[...]]` 并按库 B 重新补链与采集 MOC 信号，重新展示草稿后再次确认，不得直接沿用旧草稿落库。
- **其他**（含 Antigravity UI 自带的「其他」输入） → 选项覆盖不了的场景（混合处置、批量改目标库、想调整标题/标签、临时改主意等），按用户自由说明处置，处置完再回到本选择题收尾。
- 用户对某条明确说「不要了」→ 等同跳过，不写入；若本批全部被跳过/否决 → 不写入任何内容，按「错误处理」结束。

**MOC 归属确认（仅「新笔记」候选，默认零弹窗）**

- **默认模式（高/低确信度均适用，#709 / #751）**：**默认跳过每条新笔记的逐条 MOC 归属弹窗**，不在 Pi 单选或 Antigravity 多选交互中逐条打断用户。落库后由 Step 5 对每条新笔记执行 `jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json`——仅当返回 `decision == "auto_mount"` 且 `recommended_moc.moc_id` 非空时直接调用 `jfox moc add-member`，其余情况（`suggest` / `none` / `unavailable`）跳过并在末尾审计清单提示建议或用 `jfox moc update --kb <target_kb>` 批量兜底。「补充已有笔记」的候选不做归属——存量笔记的 MOC 归属归 `moc update` 批量兜底或手动 `jfox moc add-member` 管理。
- **改稿后 MOC 信号刷新守卫（默认模式与全手动模式通用，#712 / #751）**：用户经「改某条」改过新笔记草稿（正文或标题）或改过目标库的，**不得复用修改前的 Step 2 信号**——默认模式因在 Step 5 落库后对最终 `<NEW_NOTE_ID>` 执行 `jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json` 天然基于终稿与终库判定；全手动模式必须在落库前以最终草稿与最终目标库重新跑 `jfox moc assign --title "<最终标题>" --content-file <最终草稿.md> --kb <target_kb> --json`（旧版 CLI 缺少 `moc assign` 时退回跳过挂载，交由 `jfox moc update --kb <target_kb>` 批量兜底）。
- **显式全手动模式（或用户显式要求「逐条确认 MOC」）**：草稿处置确认后，对本批每条新笔记逐条确认 MOC 归属：
  - Step 2 采集的信号里没有活跃 structure → 不问，直接进 Step 5，不打扰用户。
  - 一条笔记可挂 0 个、1 个或多个 MOC（MOC 成员天然多对多），按宿主交互工具是否支持多选采取不同问法：
    - **支持多选的宿主（如 Antigravity 的 `ask_question`，设 `is_multi_select: true`）**：对每条新笔记一次列出所有信号 MOC（含标题、ID 和 score）以及「不挂」，用户一次勾选全部目标 MOC，无需循环追问；选择「不挂」或未勾选任何 MOC 时不挂载。
    - **仅支持单选的宿主（如 Pi 的 `question`）**：追问「挂到哪个 MOC？」（`label` 用标题，`description` 带 ID 和 score，附「不挂」）；选了 MOC 就再追问「继续挂到其他 MOC 吗？」，直到用户选完。
    - **无选择题工具的宿主**：用纯文本列出候选 MOC（标题 + ID + score）并请用户回复编号或「不挂」。
  - 手动指定路径保留：用户通过「其他」输入 MOC ID 后，先用 `jfox show <MOC_ID> --kb <target_kb> --json` 核对是**该笔记同一目标库内**未归档的 structure，无效或跨库就重新询问或选「不挂」。
  - 每条新笔记独立确认，允许不同笔记挂不同 MOC；不要把一次选择套用到整批。

**显式全手动模式（或人工档汇总超 5 条）下的续批确认**：默认自动模式下跨批自动连续推进，不弹此问；仅在显式全手动模式（或人工档汇总队列超过 5 条）中，一批落库后若仍有剩余待审草稿，按当前宿主交互工具确认（Antigravity 用 `ask_question`，Pi 用 `question`，无工具则纯文本询问）：

```python
# Antigravity
ask_question(
    questions=[
        {
            "question": "本批 5 条已写入，还剩 3 条候选，继续下一批吗？",
            "options": [
                "(Recommended) 继续下一批 — 回到 Step 1–2 处理剩余候选",
                "就此结束 — 剩余候选本次不处理",
            ],
        }
    ]
)

# Pi
question(
    question="本批 5 条已写入，还剩 3 条候选，继续下一批吗？",
    options=[
        {"label": "继续下一批", "description": "回到 Step 1–2 处理剩余候选"},
        {"label": "就此结束", "description": "剩余候选本次不处理"},
    ],
)
```

选「继续下一批」则回到 Step 1–2 启动下一批；选「就此结束」则本次流程结束。

### Step 5: 落库

**落库前核对目标库可写性与显式路由（#584 / #694）**：

- 确认每条待写入笔记的 `<target_kb>` 在 Step 1 得到的本地可写库清单内（非 `readonly: true` 只读挂载库），且不以测试库前缀 `test_`/`zk_test_` 开头；若任一条件不符，**停止写入并报告**。
- **严禁调用 `jfox kb switch`**：所有写入、复核与 MOC 挂载命令一律显式传递 `--kb <target_kb>`，从而完全不受其他并发会话改动全局 `current` 指针的影响。
- 每次 `jfox add` / `jfox edit` 返回 JSON 后，核对响应的 `kb` 字段等于预期 `<target_kb>`，且无 `kb_warning` 或 `code: "kb_readonly"`；若异常立即停止并向用户报告。

**落库前二次轻复核（人工确认路径，防并发去重过期，#528）**：用户确认后、执行每条 `jfox add` / `jfox edit` 之前，把 Step 2→5 的竞态窗口压缩到单次查询耗时：

```bash
# 1. 对本条待写入笔记重跑一次跨库关键词+混合搜索（覆盖并发新建与并发 edit 改写）
jfox search "<标题或核心关键词>" --type permanent --all-kb --json

# 2. 复查目标库最近创建的 permanent（按 ID 倒序取最新 10 条），与 Step 2 同库基线快照做 ID diff
#    补抓主题相邻但相似度 < 0.6 的并发新建笔记（created/updated 仅作辅助核对）
jfox list --type permanent --limit 10 --kb <target_kb> --json
```

- **排除本会话自身写入**：记下本会话在 Step 5 每次 `jfox add` 返回的新 ID（含所属库）与 `jfox edit` 过的目标 ID（及最近一次自身修改该笔记的时刻）；做 ID diff 或核对 `updated` 时排除本会话自身写入，避免同批第 2 条起误拦自己刚落库的笔记（单批最多 5 条，切下一批会回 Step 2 重拍基线）。
- 排除本会话自身写入后，若 ID diff 发现**非本会话新建**且与本条草稿**同主题/部分重叠**的 permanent，或 `jfox search` 命中 Step 2 之后非本会话新增/改写的同主题/部分重叠 permanent → **暂停写入该条**，向用户报告新出现的笔记 ID、所属库、标题与重叠点，由用户决定跳过、`jfox edit` 合并，还是收窄范围并用 `[[精确标题]]` 互联；**不得静默重复落库**。
- 新笔记 `jfox add` **默认不传 `--force`**（保留 #383 服务端防重闸门）；若返回 `skipped: duplicate`，停止该条并向用户报告命中的既有笔记 ID。
- 补充已有笔记（`jfox edit`）前，用 `jfox show <已有笔记_id> --kb <target_kb> --json` 核对 `updated` 是否晚于 Step 2 基线本地时间（或本会话最近一次修改该笔记的时刻；`jfox list` 按 ID 倒序，不会把并发 edit 的旧笔记顶到前 10，因此并发追加由第 1 步 `search` 与本步 `show` 兜底）——排除本会话自身写入后若仍有其他会话写入的变更，先向用户说明再决定是否继续追加。

用户确认并复核通过后再执行写入。**新笔记**用 `jfox add --kb <target_kb>`，**补充已有笔记**用 `jfox edit --kb <target_kb>` 追加。

```bash
# 新笔记：内容含目标库内 [[wiki links]]，类型 permanent，显式传 --kb 与 --subtype（snapshot/eval 补 --as-of，假设补 --status hypothesis）
jfox add "<包含 [[links]] 的草稿>" --title "<标题>" --type permanent \
  --subtype <subtype> [--status hypothesis] [--as-of YYYY-MM-DD] \
  --kb <target_kb> --tag <tag1> --tag <tag2> --json

# 长内容或含特殊字符，用 --content-file
cat > /tmp/note-draft.md << 'EOF'
<草稿正文>
EOF
jfox add --content-file /tmp/note-draft.md --title "<标题>" --type permanent \
  --subtype <subtype> [--as-of YYYY-MM-DD] \
  --kb <target_kb> --tag <tag1> --json

# 若新笔记正式替代某条同库旧 permanent，落库后顺手打过时标记（不手改旧标题）
jfox deprecate <旧笔记_id> --by <新笔记_id> --reason "<替代原因>" --kb <target_kb> --json

# 补充已有笔记：把追加段落拼到原内容后，整体写回同一目标库
# jfox show 默认输出原始 Markdown；--content-file 回灌时会剥 frontmatter 与 H1
jfox show <已有笔记_id> --kb <target_kb> > /tmp/existing.md
cat >> /tmp/existing.md << 'EOF'

<追加段落>
EOF
jfox edit <已有笔记_id> --kb <target_kb> --content-file /tmp/existing.md
```

**自动档落库（Step 3.5 判定为高确信且目标库无歧义的笔记）**

**方式一：自动新增（`jfox add`）**

```bash
# 落库前重跑一次 similarity check 复核去重结论（S2④，显式带 --kb 防并行会话窗口）
jfox similarity check --kb <target_kb> --title "<标题>" --content-file /tmp/note-draft.md --json

# 写入 permanent：带审计 tag、原型 --subtype（snapshot/eval 附 --as-of）与显式 --kb；正文末尾含依据尾注（> 依据：...）
jfox add --content-file /tmp/note-draft.md --title "<标题>" --type permanent \
  --subtype <subtype> [--as-of YYYY-MM-DD] \
  --kb <target_kb> --tag auto-distilled --tag <主题tag> --json
```

**方式二：自动末尾增量追加（`jfox edit`，仅限同库精确命中已有 permanent ID）**

```bash
# 1. 先读取原笔记元数据（校验 updated 未晚于 Step 2 基线，并提取全部原 tags）
jfox show <已有笔记_id> --kb <target_kb> --json

# 2. 导出原正文并在末尾拼接带日期的增量段落（snapshot 优先追加进 ## 变更日志，其余附尾注依据）
jfox show <已有笔记_id> --kb <target_kb> > /tmp/existing-auto.md
cat >> /tmp/existing-auto.md << 'EOF'

## 更新（YYYY-MM-DD）

<增量内容>

---

> 依据：<出处锚点>
EOF

# 3. 回写时必须传入全部原 tags + 去重追加 --tag auto-distilled
# 注意：jfox edit --tag 语义为「替换全部标签」，严禁只传 --tag auto-distilled 导致原标签丢失
jfox edit <已有笔记_id> --kb <target_kb> --content-file /tmp/existing-auto.md \
  --tag <原tag1> --tag <原tag2> --tag auto-distilled --json
```

- **不传 `--force`**：自动新增若返回 `skipped: duplicate`（#383 防重闸门命中），该条降级进人工档汇总队列，其余候选不受影响。自动新增的并发窗口由上方落库前重跑的 `jfox similarity check`（S2④）与 `#383` 服务端防重闸门共同覆盖，无需重复执行人工路径的二次轻复核。
- **自动追加的并发与标签守卫**：`jfox show <id> --kb <target_kb> --json` 失败、无法解析 `tags`，或 `updated` 晚于 Step 2 基线（排除本会话自身写入）时，立即触发 S5 `fail-closed`，将该条降回 Step 4 人工档汇总队列，不得静默写入；回写时必须全量传入原有标签再去重追加 `--tag auto-distilled`，严禁只传 `--tag auto-distilled` 导致原标签丢失。
- **自动档正文锚点**：自动新增与自动追加的正文末尾均须含依据锚点（采用轻量尾注 `---\n\n> 依据：...`，记录核心事实或决策出处，与 S1 对应）。
- **局部 mKNN + 显式双链 MOC 自动挂载（免弹窗，#709 / #751）**：对每条自动落库（或默认模式人工确认落库）的新笔记，在 `jfox add` 成功拿到 `<NEW_NOTE_ID>` 后，直接以最终落盘的笔记 ID 与最终目标库执行 `jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json`（严禁复用改稿前的旧信号；内置局部 mutual-kNN `k=15` + 活跃 `P↔P` 显式双链 `sem_degsqrt` 融合 `link_weight=0.5` 并默认排除 L0 总览地图）——仅当返回 `decision == "auto_mount"`（满足 `score >= 0.60`、`margin >= 0.25`、`support_count >= 3`）且 `recommended_moc.moc_id` 非空时，直接执行 `jfox moc add-member <MOC_ID> <NEW_NOTE_ID> --kb <target_kb> --json` 并记入审计清单（附 `score` 与支撑邻居数）；挂载失败不回滚已写入的笔记，照实报告失败 note ID、MOC ID、目标库与重试命令。其余情况（`decision` 为 `suggest` / `none` / `unavailable`，或旧版 CLI 不支持 `moc assign` 报错）按 `fail-closed` 直接跳过自动挂载：`suggest` 在审计清单标出候选 MOC 标题与得分供参考，末尾统一提示用户可用 `jfox moc update --kb <target_kb>` 批量兜底。
- **统一事后审计清单**：全部批次结束且自动落库条目数 ≥ 1 时，必须输出一张汇总审计清单（含自动新增与自动追加），格式为：

```markdown
#### 本次自动沉淀审计清单（共 N 条）

| 动作 | 标题 | ID | 目标库 | MOC 挂载 | 放行依据摘要 |
|------|------|----|--------|----------|--------------|
| 新增 | <标题> | <ID> | <target_kb> | <MOC 标题或「跳过，可 moc update 兜底」> | S1 路径/命令实测 + S2 verdict=new |
| 追加 | <已有标题> | <ID> | <target_kb> | — | S1 依据 + S4 同库末尾追加（保留原 tags） |

> 如需撤回或微调，请按「动作」列区分行别：
> - **「新增」行**：首选编辑或可逆软删除 `jfox archive <ID> --kb <target_kb>`（可用 `jfox unarchive <ID> --kb <target_kb>` 恢复）；如需彻底删除已挂 MOC 的新增笔记，先执行 `jfox moc remove-member <MOC_ID> <ID> --kb <target_kb>` 解除入链，再执行 `jfox delete <ID> --kb <target_kb> --force`。
> - **「追加」行**（ID 指向既有笔记，**切勿执行 `archive` 或 `delete`**）：仅用 `jfox edit <ID> --kb <target_kb>` 回撤本次末尾增量段（如需顺带移除 `auto-distilled` 标签，须全量回传原有 `tags`）。
> - 随时回查所有自动沉淀：`jfox list --tag auto-distilled --kb <target_kb>`。
```

- 判断不了档位或目标库有歧义时按中/低档处理（fail-closed）。

> 支持 `codemode` 工具的宿主（如 Pi）可用 §codemode 加速 的模板二把自动新增的「重查 → 写入」压进同一脚本；自动末尾追加走上方 bash 流程；无 `codemode` 工具时直接跳过。

**MOC 归属判定与挂载（`moc assign` 自动命中或显式全手动模式确认的新笔记）**

`jfox add` 成功拿到新笔记 ID 后，默认模式先运行单条归属判定，命中 `auto_mount` 时（或显式全手动模式已确认目标 MOC 时）执行挂载：

```bash
# 1. 默认模式：基于局部 mKNN + 显式双链投票计算归属（只读）
jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json

# 2. 仅 decision == "auto_mount"（或全手动确认）时执行挂载
jfox moc add-member <MOC_ID> <NEW_NOTE_ID> --kb <target_kb> --json
```

- 多个 MOC 就逐个调用；一律与 `jfox add` 传同一个 `--kb <target_kb>`，严禁跨库挂载。
- `jfox add` 失败就不调用挂载；挂载失败不回滚已落库的笔记——报告失败的 note ID、MOC ID、目标库和重试命令，继续处理其余笔记和 MOC。
- 挂载返回 `partial: true` 表示已挂上但仍有未收敛状态（如 MOC 正文里保留了同名旧标题行），照实转告用户。
- 无 MOC 信号的批次正常落库结束，收尾时可提示用户后续用 `jfox moc add-member --kb <target_kb>` 手动补挂。

> 写入后的验证（`jfox show --kb <target_kb>` / `jfox refs --kb <target_kb>`）详见 `jfox-common` §4.5。落库后可以顺手 `jfox graph --stats --kb <target_kb> --json` 看 avg_degree、isolated_nodes 是否健康（目标见 `jfox-organize` Step 3）。

## codemode 加速（宿主可选加速能力，Pi 支持）

本节只提供**宿主可选的执行加速机制**，规则仍以五步流程为准；当前宿主不提供 `codemode` 工具（默认状态，如 Antigravity）或工具不可用时整段跳过，按上文 bash 流程执行，语义完全不变。

模板按 pi `docs/codemode.md` 的语义编写：`tools.bash` 返回 `{output, exit_code}`（非零退出也 resolve）、`tools.write` 逐文件写盘、多调用用 `Promise.allSettled` 收集、`timeout_ms` 是整脚本硬期限。两段默认 Linux/macOS：Windows 上 `tools.write` 与 Git Bash 对 `/tmp` 的解析不同，需把临时路径改到 `$HOME` 下。

### 封装点映射

| 步骤 | 能否封装 | 收益 |
|------|----------|------|
| Step 2 去重查询 | 能 | 每批 10 次串行搜索压成一次并行，且只回传结论字段（基线快照仍按 Step 2 正文先行执行） |
| Step 3.5 S2（去重余量） | 能 | 一次跑完；模板一额外回传 `all_keyword` 供 S5 抽查 |
| Step 5 自动档落库 | 能 | 「重查 → 写入」进入同一脚本，收窄并发窗口 |
| Step 1 提取 / Step 3 起草 / Step 4 审阅 | 不能 | 需要模型理解与用户交互 |

### 模板一：批量去重查询（Step 2）

把候选列表（每条含预判好的可写 `kb`）内联进脚本，一次拿到每条候选的跨库 permanent 命中、`similarity check` 判定、目标库 pending candidate 与目标库内 MOC 信号（`metadata.type == "structure"` 且归属同 `kb` 的命中）；不输出 `document`、`baseline`、`matches` 全量，分档仍由模型按 Step 2 判定表完成。Step 2 的基线快照（本地时间戳与按目标库分拍的最近创建 permanent ID 列表）仍按 Step 2 正文先行执行，供 Step 5 人工确认路径二次轻复核做 ID diff。

```js
// @options: {"max_output_tokens": 6000, "timeout_ms": 180000}
const candidates = [
  { title: "候选标题", summary: "一句话摘要", kb: "目标库名" },
];

// 统一兜底：bash 非零退出也会 resolve，解析失败不能把整批带崩
const run = async (cmd) => {
  try {
    const r = await tools.bash({ command: cmd, timeout: 150 });
    return JSON.parse(r.output);
  } catch (e) {
    return { error: String(e).slice(0, 200) };
  }
};

// 摘要/标题/库名均须走单引号包裹，否则 $() 与反引号会被 shell 展开
const shq = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";

const settled = await Promise.allSettled(candidates.map(async (c) => {
  const kbArg = `--kb ${shq(c.kb)}`;
  const [hits, sim, pending] = await Promise.all([
    // --all-kb 跨库防重；不加类型过滤以同步捕捉目标库内 structure 信号
    // 窗口取 25 而不是 10：混合窗口里 structure/candidate 会挤掉 permanent 坑位
    run(`jfox search ${shq(c.summary)} --all-kb --top 25 --json`),
    run(
      `jfox similarity check ${kbArg} --title ${shq(c.title)} ` +
        `--content ${shq(c.summary)} --json`,
    ),
    run(`jfox search ${shq(c.summary)} ${kbArg} --type candidate --json`),
  ]);
  const results = hits.results || [];
  return {
    title: c.title,
    kb: c.kb,
    permanent_hits: results
      .filter((r) => r.metadata.type === "permanent")
      .map((r) => ({ id: r.id, kb: r.kb, readonly: Boolean(r.readonly), title: r.metadata.title })),
    // MOC 信号仅限同目标库，禁止跨库挂载
    moc_signals: results
      .filter((r) => r.metadata.type === "structure" && (!r.kb || r.kb === c.kb))
      .map((r) => ({ id: r.id, title: r.metadata.title, score: r.score })),
    // S5 抽查用：全为 keyword 表示语义通道退化
    all_keyword: results.length > 0 && results.every((r) => r.search_mode === "keyword"),
    verdict: sim.verdict,
    top1: sim.top1,
    pending_candidates: (pending.results || []).map((r) => r.metadata.title),
    error: hits.error || sim.error || pending.error || null,
  };
}));
return settled.map((s, i) =>
  s.status === "fulfilled"
    ? s.value
    : { title: candidates[i].title, kb: candidates[i].kb, error: String(s.reason).slice(0, 200) },
);
```

### 模板二：自动档原子落库（Step 5，高确信自动新增且目标库无歧义）

每条候选内部严格按「写盘 → `similarity check --kb` → 读 `verdict` → `add --kb`」执行，候选之间并行；脚本只消费 `verdict`，不内嵌任何判定阈值或分档规则。

```js
// @options: {"max_output_tokens": 6000, "timeout_ms": 180000}
// 防重闸门：不追加任何强制覆盖参数；add 返回 duplicate 即降级人工
const drafts = [
  {
    title: "笔记标题",
    body: "正文（含 [[链接]] 与末尾 > 依据：...）",
    subtype: "adr", // 9 套原型之一：gotcha/playbook/mechanism/profile/adr/rule/eval/study/snapshot
    asOf: null, // snapshot/eval 填 "YYYY-MM-DD"，其余 null
    topicTag: "主题标签",
    kb: "目标库名",
  },
];

// 统一兜底：bash 非零退出也会 resolve，解析失败不能把整批带崩
const run = async (cmd) => {
  try {
    const r = await tools.bash({ command: cmd, timeout: 150 });
    return JSON.parse(r.output);
  } catch (e) {
    return { error: String(e).slice(0, 200) };
  }
};

// 标题/标签/库名均须走单引号包裹，否则 $() 与反引号会被 shell 展开
const shq = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";

// 临时名带随机后缀：避免多会话/连续两批互相串写
const runId = Math.random().toString(36).slice(2, 8);

const settled = await Promise.allSettled(drafts.map(async (d, i) => {
  const path = `/tmp/codemode-draft-${runId}-${i}.md`;
  const kbArg = `--kb ${shq(d.kb)}`;
  // 顺序固定：先落盘，similarity check 才有文件可读
  await tools.write({ path, content: d.body });

  const sim = await run(
    `jfox similarity check ${kbArg} --title ${shq(d.title)} --content-file ${path} --json`,
  );
  const verdict = sim.verdict;
  if (verdict === "gray" || verdict === "covered") {
    return { title: d.title, kb: d.kb, outcome: "needs_manual", verdict };
  }
  if (verdict !== "new") {
    return {
      title: d.title,
      kb: d.kb,
      outcome: "signal_missing",
      verdict: verdict || null,
      reason: sim.unavailable_reason || sim.error || "no verdict",
    };
  }

  const subtypeArg = d.subtype ? ` --subtype ${shq(d.subtype)}` : "";
  const asOfArg = d.asOf ? ` --as-of ${shq(d.asOf)}` : "";
  const added = await run(
    `jfox add ${kbArg} --content-file ${path} --title ${shq(d.title)} --type permanent` +
      `${subtypeArg}${asOfArg} --tag auto-distilled --tag ${shq(d.topicTag)} --json`,
  );
  if (added.success) {
    return { title: d.title, kb: added.kb || d.kb, outcome: "added", note_id: added.id, verdict };
  }
  if (added.skipped === "duplicate") {
    return {
      title: d.title,
      kb: d.kb,
      outcome: "duplicate",
      matched_id: added.duplicate?.matched_id,
      verdict,
    };
  }
  return { title: d.title, kb: d.kb, outcome: "error", reason: added.error || "unknown", verdict };
}));
// 一条失败不影响其余条：失败项保留标题与目标库，避免审计清单漏条
const items = settled.map((s, i) =>
  s.status === "fulfilled"
    ? s.value
    : { title: drafts[i].title, kb: drafts[i].kb, outcome: "error", reason: String(s.reason).slice(0, 200) },
);
const count = (name) => items.filter((o) => o.outcome === name).length;
return {
  items,
  counts: {
    added: count("added"),
    duplicate: count("duplicate"),
    needs_manual: count("needs_manual"),
    signal_missing: count("signal_missing"),
    error: count("error"),
  },
};
```

### verdict 到结局的映射

| `similarity check` 返回 | 模板二动作 | 结局 |
|------|------|------|
| `verdict=new` | 继续 `jfox add`（无 `--force`） | `added` 或 `duplicate` |
| `verdict=gray` / `verdict=covered` | 不写入 | `needs_manual` |
| `verdict=unavailable` / 无 `verdict` 字段 / 非零退出 | 不写入（fail-closed） | `signal_missing` |
| `jfox add` 返 `skipped: duplicate` | 不重试 | `duplicate`（带 `matched_id`） |

## 命令参考

本技能专属命令（通用命令见 `jfox-common` §4）：

```bash
jfox kb list --json                                              # 发现本机 current 兜底库与全部可写库（过滤 readonly: true）
jfox search "<query>" --type permanent --all-kb --json           # 跨库搜已有 permanent（防跨库重复）
jfox suggest-links "<摘要>" --kb <target_kb> --json              # 目标库内语义找关联笔记与 MOC（阈值 ≥ 0.6；semantic/cosine 项按 ≥0.6；keyword 项按 threshold×0.5 准入，勿把 keyword 分当语义分过滤）
jfox add ... --type permanent --subtype <原型> --kb <target_kb>  # 显式指定目标库与原型写入新 permanent 笔记（snapshot/eval 加 --as-of；假设加 --status hypothesis）
jfox edit <id> --kb <target_kb> --content-file <path>            # 追加内容到目标库内已有 permanent 笔记
jfox deprecate <旧id> --by <新id> --reason "<原因>" --kb <target_kb> --json  # 标记旧 permanent 过时并关联替代笔记
jfox graph --stats --kb <target_kb> --json                       # 落库后看目标库图谱健康度
```

## 错误处理

- **会话里没有可沉淀的现状**（没有事实/决策/现状可记，或只剩众所周知的常识）→ 告知用户「本次会话无可沉淀的现状」，不强行造笔记。
- **`jfox search` / `suggest-links` 因 daemon 未启动而失败** → 提示用户启动 daemon（见 `jfox-common` §6），或先用 `jfox search` 关键词模式（不依赖 embedding）。
- **草稿被用户全部否决** → 不写入任何内容，记录用户反馈后结束。
- **`suggest-links` 返回低匹配度**（score < 0.6）→ 不强制补链（semantic/cosine 项按 ≥0.6；keyword 项按 threshold×0.5 准入，勿把 keyword 分当语义分过滤），但 `jfox search` 命中或手动判断相关的仍可嵌入。

## 关键约束

- **去重是硬约束**：起草前必须先 `jfox search --type permanent` 查已有，已覆盖的跳过、可补充的标记；人工确认路径落库前必须执行二次轻复核（`jfox search --type permanent` + `jfox list --type permanent --limit 10 --json` 与 Step 2 基线做 ID diff，补充已有笔记另以 `jfox show --json` 核对 `updated`），命中新增重叠时暂停并报告用户；自动档由落库前重跑 `jfox similarity check`（S2④）覆盖并发窗口；两条路径均默认不传 `--force` 绕过 #383 防重闸门。不查就写等于重复造笔记。
- **分级闸门与审阅检查点（#709）**：Step 3.5 默认开启——通过 S1–S5 的高确信度条目（含安全新增与同库末尾增量追加）可免确认自动落库（须带 `auto-distilled`、自动追加须全量保留原 `tags`，并在会话末输出含撤回指引的统一事后审计清单）；任一信号不通过、路由歧义、通道退化或用户显式要求全手动模式时，一律完整展示并汇总交人工确认，严禁绕过闸门直接 `jfox add`。
- **一事实一笔记**：一条 permanent 只讲一个知识点，多个知识点分多条写。
- **wiki link 精确标题与同库隔离**：`[[xxx]]` 必须精确匹配**同一目标库内**笔记标题，严禁跨库引用或跨库挂载 MOC。
- **多知识库显式路由（#694）**：Step 1 先跑 `jfox kb list --json` 识别本机 `current`（作 `<default_kb>` 兜底，不硬编码 `"default"`）并排除 `readonly: true` 只读挂载库；全程严禁 `jfox kb switch`，多库审阅卡片逐条展示 `目标库`，落库、复核与 MOC 挂载一律显式传 `--kb <target_kb>`。
