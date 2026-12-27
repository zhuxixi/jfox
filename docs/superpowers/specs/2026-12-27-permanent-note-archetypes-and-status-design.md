# 设计文档：永久笔记 9 套原型模板体系与正交生命周期状态轴（v2）

- **Issue**: [zhuxixi/jfox#736](https://github.com/zhuxixi/jfox/issues/736)
- **前序演进**: 承接并升级 `#375`（`2026-08-11-permanent-note-template-design.md`）与 `#259`（`2026-06-18-archive-soft-delete-design.md`）
- **日期**: 2026-12-27
- **状态**: Approved（Phase 1 实施中）

---

## 1. 背景与演进脉络

JFox 的永久笔记结构经历了两代演进，如今进入第三代结构升级：

1. **v0（固定三段式）**：`一句话 / ## Why / ## How to apply`，仅适合方法论笔记，导致约 3/4 现状类笔记标题与内容错配。
2. **v1（`#375`，单骨架 + 可选类型段）**：改为 `一句话结论 → ## 为什么（背景与依据）→ 0–1 个类型段 → ## 怎么用`，明确不改 `models.py`、仅在 Skill 散文层约束。
3. **v2（本方案，`#736`）**：基于 `default`（1,151 篇）、`jfox`（163 篇）、`vocabo`（113 篇）共 **1,427 篇活跃永久笔记** 与 **225 篇自发打破模具的野生范本** 的全量统计，发现 v1 存在四个结构性瓶颈：
   - **单一模具重新八股化**：全库 81% 的永久笔记含 `## 怎么用`（含早期 `## How to apply`），最近 15 篇更是 100% 落入完全相同的四段流水线，且正文视觉单一（仅 12.4% 含代码块、9.1% 含表格），近期单篇膨胀至 1,500–4,000 字。
   - **代码层与 Skill 层脱节**：`jfox/template.py` 仅有 `quick` / `meeting` / `literature` / `session` 四个内置模板，缺少永久笔记原型模板，专题库无法按领域覆写。
   - **跨领域知识形态覆盖不足**：原单骨架装不下「合规与架构红线」「横向调研评测」「书籍/语言迁移学习」「长期实体档案」四类高频物种。
   - **缺少正交生命周期状态轴**：`vocabo` 113 篇笔记中已有 21 篇被迫手工在标题前拼 `[已过时·xxx]`；未验证商业/产品假设缺乏显式标示，容易在检索时被误当作既定事实引用。

---

## 2. 目标与非目标

**目标**

- 在数据模型、索引检索、内置模板与 CLI 层引入 **9 套永久笔记原型（`subtype`）** 与 **正交生命周期状态轴（`status: active | hypothesis | deprecated`）**。
- 复用既有 `NoteIndex` 后过滤机制实现 `deprecated` 默认排除、`--include-deprecated` 放行与 `hypothesis` 醒目标注，**零 ChromaDB 向量重建、100% 向后兼容存量 1,427 篇笔记**。
- 提供对称于 `jfox archive` 的一键命令 `jfox deprecate <id> [--by <new_id>] [--reason "..."]`，彻底告别手改标题前缀。
- 升级 `skills-recommend/pi/` 写作规范（单一真相源），让 AI 自动沉淀与人工写作真正按形态产出视觉轮廓各异的卡片。

**非目标（范围外）**

- 不自动回填存量 1,427 篇永久笔记的 `subtype` 或改写其正文格式。
- `vocabo` 现有 21 篇手工带 `[已过时]` 标题前缀的笔记**本次不动**；待 Phase 1 落地后，另行确认是否做一次性迁移。
- 不改变 `candidate` 类型的既有生命周期字段（`pending` / `rejected`、`gem_level`、`knowledge_type`）。

---

## 3. 核心设计（Phase 1：数据底座、模板与 CLI）

### 3.1 数据模型与 Frontmatter（`jfox/models.py`）

新增两个字符串枚举（全小写英文简词，便于 CLI 输入与 YAML 阅读）：

```python
class PermanentSubtype(str, Enum):
    """永久笔记 9 套知识原型（按形态区分结构与视觉轮廓）"""

    GOTCHA = "gotcha"          # 踩坑排障卡（重型变体支持事故复盘）
    PLAYBOOK = "playbook"      # 速查操作卡（命令/SOP/配置手册）
    MECHANISM = "mechanism"    # 系统机制卡（组件原理/数据流/状态机）
    PROFILE = "profile"        # 实体档案卡（机器/服务器/项目/人物名片）
    ADR = "adr"                # 架构决策卡（选型拍板/否决项/推翻条件）
    RULE = "rule"              # 规则红线卡（合规底线/架构约束/协作纪律）
    EVAL = "eval"              # 调研评测卡（横向矩阵/实测口径/对我方含义）
    STUDY = "study"            # 迁移学习卡（读书内化/新旧对照/项目映射）
    SNAPSHOT = "snapshot"      # 进度快照卡（里程碑现状/路线图/变更日志）


class PermanentStatus(str, Enum):
    """永久笔记正交生命周期状态轴"""

    ACTIVE = "active"          # 现行有效且已证实（缺省默认态）
    HYPOTHESIS = "hypothesis"  # 待验证假设（检索时醒目标注，防误当事实）
    DEPRECATED = "deprecated"  # 已过时/已作废（默认检索排除，可追溯替代项）
```

在 `Note` 数据类中新增 4 个可选字段，并复用 `status` 字段承接 `PERMANENT` 状态轴：

| 字段 | 类型 | 适用范围 | 持久化与向后兼容规则 |
| :--- | :--- | :--- | :--- |
| `subtype` | `Optional[str]` | `permanent` | 非空时写入 frontmatter；旧笔记缺失时为 `None` |
| `status` | `Optional[str]` | `candidate` & `permanent` | 现有 `candidate` 逻辑不变（仅 `CANDIDATE` 写 `pending`/`rejected`，晋升 `permanent` 时清空）；`PERMANENT` 仅在值为 `hypothesis` 或 `deprecated` 时写入 frontmatter，`None` 或 `active` 不落盘，避免污染存量文件 |
| `superseded_by` | `Optional[str]` | `permanent` (`deprecated`) | 非空时写入（存目标笔记 ID）；当状态切回 `active` 时自动清空 |
| `deprecated_reason` | `Optional[str]` | `permanent` (`deprecated`) | 非空时写入；当状态切回 `active` 时自动清空 |
| `as_of` | `Optional[str]` | `permanent`（尤指 `snapshot`/`eval`） | `YYYY-MM-DD` 字符串；`from_markdown()` 须兼容 PyYAML 将无引号日期解析为 `datetime.date` 并自动转为 `.isoformat()` |

**三维序列化一致性约束**：严格遵守 JFox `to_markdown()` / `to_dict()` / `to_show_dict()` 字段集对齐约束——对 `PERMANENT` 笔记，上述字段均为「非空且非默认态时输出」（`status` 仅 `hypothesis`/`deprecated` 时输出；`subtype`、`superseded_by`、`deprecated_reason`、`as_of` 非空时输出），确保不破坏既有 JSON 契约单测断言。`from_markdown()` 对手工写入的非标准字符串宽容读取不抛异常，枚举校验放在 CLI 写入与编辑入口。

### 3.2 轻量索引与后过滤检索（`note_index.py` / `search_engine.py` / `search_remote.py` / `daemon` / `multi_kb_search.py`）

不修改 ChromaDB 集合 schema，也不要求重建向量库；沿用 `#259` 已验证的 `NoteIndex` 后过滤架构：

1. **`NoteMeta` 扩展（`jfox/note_index.py`）**：
   - 增加 `subtype`、`status`、`superseded_by`、`deprecated_reason`、`as_of` 五个字段，构建与增量更新（`update_note_meta`）时从 frontmatter / `Note` 对象同步。
   - 新增辅助属性 `is_deprecated -> bool`（`self.type == NoteType.PERMANENT and self.status == "deprecated"`）。
   - **同名消歧优先级**：升级 `title_priority_key`，使活跃笔记（`active` / `hypothesis`） > `deprecated` > `archived`，避免旧作废笔记抢占同名链接解析。
   - `list_meta()` 新增参数：`subtype: Optional[str] = None`、`status: Optional[str] = None`、`include_deprecated: bool = False`。
     - 当显式传入 `status="deprecated"` 时自动放行 `deprecated`（无需重复传 `include_deprecated=True`）；
     - 当传入 `status="active"` 时匹配 `type == permanent` 且 `status in (None, "active")`（若未限定 `type`，排除 `hypothesis` 与 `deprecated`）。

2. **搜索引擎后过滤与结果富化（`jfox/search_engine.py`）**：
   - `HybridSearchEngine.search()` 及其三个模式分支（`hybrid` / `semantic` / `keyword`）新增参数：`include_deprecated: bool = False`、`subtype: Optional[str] = None`、`status: Optional[str] = None`。
   - 将 `_filter_archived_results` 升级为统一元数据过滤与富化流程：默认排除 `meta.archived` 与 `meta.is_deprecated`；当存在任意过滤条件时触发既有 over-fetch 策略（`search_k = max(top_k * 5, 20)`，不足再二次全量补捞）。
   - `rebuild_bm25_index()` 重建 BM25 时传 `include_archived=True, include_deprecated=True`，保证 `--include-deprecated` 能在 keyword/hybrid 模式下命中历史作废笔记。
   - **结果富化**：对最终返回的每条结果，从 `NoteMeta`（或加载出的 `Note`）向 `metadata` 与顶层快捷字段注入非空的 `subtype`、`status`（仅 `hypothesis` / `deprecated`）、`superseded_by`、`deprecated_reason`、`as_of`。

3. **Daemon 与多库检索透传（`jfox/search_remote.py`、`jfox/daemon/server.py`、`jfox/multi_kb_search.py`）**：
   - `SearchRequest` 新增可选字段 `include_deprecated: bool = False`、`subtype: Optional[str] = None`、`status: Optional[str] = None`，完整向后兼容旧客户端；服务端响应附带 `supports_status_filters: true`（或过滤回显字段）。
   - **旧 Daemon 兼容防护**：`RemoteSearchEngine` 向 daemon 发送检索请求时，若携带了非默认过滤参数（`include_deprecated=True` 或非空 `subtype`/`status`）且旧版 daemon 未声明支持（响应未含能力标记或返回 422），自动降级走本地检索路径，防止重启 daemon 前出现静默漏过滤。
   - **常驻索引感知**：`HybridSearchEngine._lookup_note_meta` 已走 `refresh_note_if_stale` 做 O(1) mtime 校验，外部 CLI 执行 `jfox deprecate` / `jfox edit` 后，常驻 daemon 的下一次检索即可立即感知新状态。

### 3.3 CLI 命令与展示契约（`jfox/cli.py` / `jfox/note.py` / `jfox/formatters.py`）

| 命令 | 新增/变更行为 | 关键细节 |
| :--- | :--- | :--- |
| `jfox add` | 新增 `--subtype`、`--status`、`--as-of` | 使用 `--template <9套原型名>` 时自动将 `type` 设为 `permanent` 并绑定对应 `subtype`；若模板为 `snapshot`/`eval` 且未传 `--as-of`，默认填当天日期 `YYYY-MM-DD` |
| `jfox edit <id>` | 新增 `--subtype`、`--status`、`--superseded-by`、`--reason`、`--as-of` | 允许仅修改元数据而不传 `--content`；切回 `--status active` 时自动清空 `superseded_by` 与 `deprecated_reason` |
| `jfox deprecate <ref>` | **新增快捷命令**（与 `archive` 对称） | 支持 ID 或标题定位，仅限 `permanent`；支持 `--by <new_id_or_title>`（自动校验并解析为目标笔记 ID）、`--reason "<原因>"`、`--kb <kb>`、`--json`。JSON 返回：`{success, deprecated, title, status, superseded_by, deprecated_reason}` |
| `jfox list` | 新增 `--subtype`、`--status`、`--include-deprecated` | 默认隐藏 `deprecated`；表格输出增加原型与状态徽标 |
| `jfox search` | 新增 `--subtype`、`--status`、`--include-deprecated` | 默认排除 `deprecated`；表格标题旁对 `hypothesis` 醒目标注 `[hypothesis]`（黄色高亮），对放行的 `deprecated` 标注 `[deprecated]` 或 `[deprecated → <superseded_by>]`（灰暗样式）；JSON 顶层补充 `include_deprecated` 字段 |

> `jfox show <id>` 与 `jfox delete <id>` 不受 `status` 限制，始终可查看或按原入链守卫删除；`jfox check --links` 维持既有引用校验语义不变。

### 3.4 9 套内置原型模板（`jfox/template.py`）

保留现有 4 套内置模板（`quick`、`meeting`、`literature`、`session`）不动；在 `NoteTemplate` 中新增可选字段 `subtype: Optional[str] = None`，并内置以下 9 套 `permanent` 原型模板。每个知识库仍可在 `.zk/templates/<name>.yaml` 中按领域自定义覆写。

| 模板名 (`name` = `subtype`) | 建议篇幅 | 视觉微组件倾向 | 内置 Markdown 骨架 |
| :--- | :--- | :--- | :--- |
| `gotcha` | 300–600 字 | `❌/✅` 对照块（事故版加时间线） | `> **症状**：...` → `## 根因` → `## 对照修正`（`❌ / ✅`）→ `## 核验与防呆`（可选，重大事故补时间线与防呆清单） |
| `playbook` | 300–800 字 | 可复制命令块 + 参数表 | 一句话适用场景与前置条件 → `## 直接执行`（命令/步骤前置）→ `## 关键参数与注意` → `## 真源核对`（单行标注以哪个文件为准） |
| `mechanism` | 400–900 字 | 5–8 行 ASCII/Mermaid 简图 | 一句话核心机制 → `## 运作链路`（图或步骤）→ `## 关键边界与不变量` → `## 关联组件` |
| `profile` | 400–1,000 字 | Key-Value 速查表 | 一句话定位 → `## 基本信息与入口`（表：位置/地址/版本/凭据路径）→ `## 架构与核心组件` → `## 常用运维与维护` |
| `adr` | 500–1,000 字 | 方案取舍对比表 | `**结论**：...` → `## 触发背景与硬约束` → `## 方案取舍`（表：方案 / 结论 / 核心理由，含明确被放弃项）→ `## 推翻条件`（何时重议） |
| `rule` | 300–700 字 | `❌/✅` 红黑线清单 | `**铁律**：...` → `## 触发情境` → `## 红黑线`（`❌ 禁止` / `✅ 必须` 与违反后果）→ `## 合法例外与边界` |
| `eval` | 600–1,200 字 | 横向对比矩阵 | `**结论**（截至 {{date}}）：...` → `## 评测口径与对象` → `## 横向对比矩阵` → `## 核心优势与短板` → `## 对本方项目的含义` |
| `study` | 500–1,000 字 | 新旧认知对照表 | 一句话反直觉命题 → `## 新旧认知对照`（已知 → 未知对比）→ `## 底层逻辑与代价` → `## 落地映射与出处`（对项目含义 + 原书章节页码） |
| `snapshot` | 600–1,200 字 | 组件/状态速查表 + 滚动日志 | 一句话当前阶段（截至 `{{date}}`）→ `## 关键资产与状态速览`（表）→ `## 当前边界与已知缺口` → `## 变更日志`（按日期追加 1–3 行） |

> 现有 `TemplateManager._ensure_builtin_templates()` 仅在模板文件不存在时写入，因此新增的 9 个 `.yaml` 文件会自动补齐到所有存量与新建知识库，绝不覆盖用户已经自定义修改过的旧模板。

---

## 4. Phase 2：Skill 写作范式与文档升级

目前仓库的 Skill 唯一真相源为 `skills-recommend/pi/`（无旧多平台副本漂移负担）。Phase 2 重点升级以下文档：

1. **`skills-recommend/pi/jfox-session-to-permanent/SKILL.md`**：
   - **Step 1（提取与分类）**：提取每条候选时同步预判 `subtype`（9 选 1）与 `status`（`active` 或 `hypothesis`），在预告清单中一并展示。
   - **Step 3（起草规范）**：用上述 9 套原型目录替换 v1 的单一四段模板；完整保留 `clear-reports` 五条段落写作规范与「稳定核 vs 易变细节」自检思想；新增「视觉微组件优先」和「篇幅软预算」约束；将 `## 依据` 降级为文末分割线后的轻量尾注；约定 `snapshot` 后续增量追加直接写进底部 `## 变更日志`。
   - **Step 3.5（高确信度闸门）**：标记为 `status: hypothesis` 的草稿照常起草，但默认落入 Step 4 人工确认队列；`active` 高确信草稿落库时显式传 `--subtype <subtype>`（`snapshot`/`eval` 附 `--as-of YYYY-MM-DD`）。
2. **其他 Skill 与文档联动**：同步更新 `jfox-common`、`jfox-search`、`jfox-organize`、`jfox-promote`、`docs/json-schemas.md` 与 `README.md`。

---

## 5. 实施拆分与验收标准

按两个独立分支 + PR 推进：

### PR 1（Phase 1：代码层 + 本 Spec 落盘）

- 分支：`feat/permanent-archetypes-and-status`（基于 `origin/main`）
- 验收清单：
  - [ ] `Note` 序列化三维一致（`to_markdown` / `to_dict` / `to_show_dict`），且无 `subtype`/`status` 的存量测试零回归通过。
  - [ ] `from_markdown` 正确处理 PyYAML 解析出的 `datetime.date` 类型 `as_of`。
  - [ ] `jfox template list` 展示 4 旧 + 9 新内置模板；`jfox add --template adr` 自动写入 `type: permanent` 与 `subtype: adr`。
  - [ ] `jfox deprecate <id> --by <new_id> --reason "..."` 正确打标；`jfox search` / `jfox list` 默认排除 `deprecated`，加 `--include-deprecated` 或 `--status deprecated` 可查；`hypothesis` 结果在表格与 JSON 中均有明确标注；`jfox edit <id> --status active` 恢复后清空 `superseded_by` 与 `deprecated_reason`。
  - [ ] 单库、多库（`--all-kb`）及常驻 daemon 路径检索过滤一致；旧 daemon 降级防护有单测覆盖。
  - [ ] `uv run pytest tests/unit/ -m "not embedding and not slow"`、`uv run ruff check`、`uv run black --check`、`scripts/generate_docs.py` 漂移检查与 `markdownlint-cli2` 全部通过。

### PR 2（Phase 2：Skill 写作范式与文档）

- 分支：`docs/permanent-archetypes-skills`（合入 PR 1 后切出）
- 验收清单：
  - [ ] `jfox-session-to-permanent` 等 5 个 Skill 文档同步升级，无旧四段模具残留矛盾。
  - [ ] 抽取真实库中至少 3 类不同形态笔记（如 `gotcha` / `adr` / `study`）对照新原型做可读性复核。
  - [ ] `markdownlint-cli2` 全仓校验通过。

---

## 6. 风险与降级策略

| 风险 | 缓解措施 |
| :--- | :--- |
| 9 套原型在起草时仍可能发生边界犹豫（如 `mechanism` vs `study`、`profile` vs `snapshot`） | 在 Skill 的原型目录表旁配「两两易混辨析口诀」，且允许留空或选最接近项，不做刚性拦截 |
| 常驻 daemon 未重启导致新 CLI 过滤参数被旧服务端忽略 | `RemoteSearchEngine` 检测非默认过滤参数与服务端能力标记，不匹配时自动回退本地检索并在单测中锁定 |
| `docs/json-schemas.md` 或 CLI 文档漂移触发 CI `lint` 失败 | Phase 1 同步更新 `docs/json-schemas.md` 并运行 `scripts/generate_docs.py` 校验 |
