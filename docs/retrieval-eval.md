# JFox 检索质量评测指南（`#452` / Epic `#723`）

本指南说明如何使用 `jfox/eval/` 与 `scripts/eval_retrieval.py` 在冻结语料快照上量化评测检索排序质量，用于为检索算法演进（`#443`–`#447`）与多模型横向实测（`#719`）提供可复现的数字尺子。

## 核心架构与双层语料模式

评测基建把指标计算、Golden Set 校验、冻结快照清单与候选池生成沉淀在零重依赖的 `jfox/eval/` 包中，通过临时目录隔离构建 BM25 与 ChromaDB 索引，全程绝不写入源语料目录或生产 `~/.zettelkasten` 知识库。

在语料来源上分为两层，兼顾公开仓库回归与个人真实笔记实测：

| 语料层级 | 目录位置 | 适用场景 | 隐私边界 |
| :--- | :--- | :--- | :--- |
| 公开冻结基准语料 | `tests/data/eval_corpus/` + `tests/data/golden_set.yaml` | 仓库内可复现回归、`#443`–`#447` 算法对比与 CI 验证 | 50 篇合成中文/双语技术笔记，零私人数据 |
| 用户私有冻结快照 | 本机仓库外目录（如 `~/jfox-eval/snapshot-v1`） | 基于个人真实知识库评估嵌入模型切换与检索收益（`#719`） | 仅留存本地，严禁提交到公开 Git 仓库 |

## 指标口径

所有指标均由 `jfox/eval/metrics.py` 纯函数计算，输出同时提供整体（`overall`）与 5 类查询分层（`by_type`）拆解，防止某一类查询变好、另一类查询变差被平均值掩盖：

| 指标 | 定义与计算口径 | 主要观测目标 |
| :--- | :--- | :--- |
| `NDCG@10` | 标准指数增益 $(2^{rel}-1)/\log_2(i+2)$ 归一化到前 10 位；重复 `note_id` 仅首次计分 | 排序位序质量（`#442`/`#443`/`#446`/`#447`/`#719`） |
| `Recall@5` / `Recall@10` | 前 5 / 前 10 去重命中已知相关笔记（`rel >= 1`）的比例 | 召回覆盖面（`#442`/`#446`/`#719`） |
| `MRR` | 首个相关结果（`rel >= 1`）的倒数排名 | 首命中位置（`#443`/`#445`） |
| `唯一笔记@10` | Top-10 结果中的去重唯一笔记篇数 | 文档内去重与多样性（`#445`） |
| `未标注率@10`（`unjudged_rate@10`） | Top-10 中未出现在 `judgments` 键集合里的文档占比（标为 `0` 属于已标注） | 防 pooling 偏置冤枉更强新模型（`#719`） |
| 无答案最小距离分布 | 对 `no_answer` 查询统计最小向量距离的 `min`/`median`/`p90`/`max` 与低于阈值的误报率 | 低置信度拒识门槛（`#444`/`#719`） |

`no_answer` 分层不含正例标注，不会混入 `NDCG@10`、`Recall` 或 `MRR` 均值，而是单独统计向量距离分布与误报率。

## 快速开始：在公开冻结语料上跑基线与对比

运行当前默认混合检索评测，输出整体与 5 分层 Markdown 报告：

```bash
uv run python scripts/eval_retrieval.py --golden tests/data/golden_set.yaml
```

同时评测 `hybrid`、`semantic` 与 `keyword` 三种模式并保存基线 JSON（精简无 `[embed]` 环境可传 `--mode keyword` 单独评测 BM25）：

```bash
uv run python scripts/eval_retrieval.py \
  --golden tests/data/golden_set.yaml \
  --mode all \
  --output /tmp/eval_baseline.json
```

修改检索算法或配置后，传入 `--baseline` 自动输出整体与各分层 delta；若语料或 Golden Set 发生漂移，报告会自动输出警告：

```bash
uv run python scripts/eval_retrieval.py \
  --golden tests/data/golden_set.yaml \
  --mode all \
  --baseline /tmp/eval_baseline.json
```

## 在个人真实知识库上冻结快照与候选池标注

为避免知识库持续增长干扰评测结果，真实笔记评测必须先显式冻结一份本地快照，再通过候选池（pooling）法做分层标注：

### 1. 冻结知识库快照（对源库只读）

```bash
uv run python scripts/eval_retrieval.py freeze \
  --kb default \
  --output ~/jfox-eval/snapshot-v1
```

该命令仅复制有效笔记 Markdown 文件并生成确定性 `snapshot_manifest.json`（含 `corpus_sha256`），绝不修改源知识库或 `.zk/` 索引。

### 2. 准备分层查询列表并生成候选池草稿

按 5 个规范分层准备查询列表 `queries.yaml`（目标 20–30 条，建议从真实会话搜索记录、技能常用查询与检索痛点中采样）：

- `rare_term`：稀有专有名词（约 8 条）
- `common_query`：常见口语或高频泛词（约 6 条）
- `long_chinese`：中文长自然语言提问（约 4 条）
- `mixed_lang`：中英混合技术查询（约 4 条）
- `no_answer`：确认库内无答案的主题（约 4 条）

执行候选池采集（自动合并向量路、关键词路与混合路 top-10 去重，输出带标题注释的 `null` 占位草稿）：

```bash
uv run python scripts/eval_retrieval.py pool \
  --corpus ~/jfox-eval/snapshot-v1 \
  --queries ~/jfox-eval/queries.yaml \
  --output ~/jfox-eval/golden_draft.yaml \
  --mode hybrid \
  --top-k 10
```

### 3. 人工三级标注与强校验

打开 `golden_draft.yaml`，将每个 `null` 替换为整数相关性等级：

- `2`：高度相关，直接回答查询
- `1`：部分相关，提及关键机制或提供重要支撑
- `0`：不相关（`no_answer` 查询仅允许 `0`）

标注完成后运行校验，确认无残留 `null`、非法分级、缺失 `note_id` 或语料漂移：

```bash
uv run python scripts/eval_retrieval.py validate \
  --golden ~/jfox-eval/golden_set.yaml \
  --strict-types
```

## 新增查询与未标注候选增量补标

当新算法或更强的新嵌入模型在评测报告中出现较高的 `未标注率@10`（报告会列出具体 `unjudged_by_query` ID），或在更新快照后需要新增查询时，使用 `--merge-into` 做增量合并：

```bash
uv run python scripts/eval_retrieval.py pool \
  --corpus ~/jfox-eval/snapshot-v1 \
  --merge-into ~/jfox-eval/golden_set.yaml \
  --output ~/jfox-eval/golden_updated_draft.yaml
```

`--merge-into` 会严格保留全部既有 `0/1/2` 人工标注，仅把新召回的池外笔记以 `null` 占位追加到对应查询下；只需补标新增条目并重新通过 `validate`，即可消除 pooling 偏置并继续横向对比。

## 多模型隔离实测与切换决策闸门（`jfox eval bench`，`#719`）

在拥有冻结语料快照与 Golden Set 之后，可以使用一等 CLI 命令 `jfox eval bench` 在同一份共享 BM25 索引上，为每个候选嵌入模型拉起独立子进程与隔离 ChromaDB 临时目录，输出四维量化成绩单与确定性切换判定，全程零写入线上 `~/.zettelkasten` 与常驻 `jfox daemon`。

### 1. 快速示例

单模型离线基线体检（仅使用已缓存本地权重，绝不发起网络请求）：

```bash
uv run jfox eval bench \
  --golden tests/data/golden_set.yaml \
  --models BAAI/bge-m3 \
  --offline \
  --format markdown
```

多模型横向实测（默认首项作为同跑基线，开启未入选新下载权重自动清理并输出 JSON）：

```bash
uv run jfox eval bench \
  --golden ~/jfox-eval/golden_set.yaml \
  --models BAAI/bge-m3,Qwen/Qwen3-Embedding-0.6B \
  --hardware-profile gpu \
  --cleanup-unselected-cache \
  --json \
  --output ~/jfox-eval/bench_result.json
```

### 2. 四维输出与 BM25 盲区归因

每次 `jfox eval bench` 自动包含四维观测与 BM25 归因：

- **检索质量 + BM25 盲区归因**：在主进程共享构建 BM25 时顺手跑出 `keyword` 基准，自动提取 BM25 表现不佳的盲区切片 `bm25_blindspot`（默认 `keyword NDCG@10 < 0.75` 或 `Recall@5 < 0.60`），同时输出各候选模型的 `semantic` / `hybrid` 指标、BM25 托底占比、Embedding 净增益与盲区挽回增量。
- **硬件与耗时三维度**：冷启动加载秒数、短查询 `P50 / P95` 延迟、建索引吞吐与线性折算到 4,000 篇规模的预计重建耗时、单模型独立子进程峰值 RSS 与 GPU 峰值 VRAM。
- **余弦相似度分位快照（联动 `#714`）**：按 `note_id` 确定性采样输出 `p50 / p75 / p90 / p95 / p99`，若维度缺少内置校准或相对基线偏移 `>= 0.05`，自动提示重校 `jfox similarity stats` 与 `dedup_threshold`。
- **协议与架构合规元信息**：协议（`license`，支持 `--model-meta` 透传供 `#720` 使用）、实测加载 `dtype`、上下文长度、是否启用 Auto-Probe、适配指纹与 revision SHA。

### 3. 决策闸门判定与巡检退出码

闸门按 `gpu` / `cpu_8c` / `cpu_4c` 三档预算（支持 `--gate-config` 与 `--max-ram-mb`/`--max-vram-mb` 覆写）执行 6 步确定性裁决，采用巡检常态退出码约定：

| Verdict | 退出码 | 含义 |
| :--- | ---: | :--- |
| `keep_current` | `0` | 维持当前模型（常态巡检无变更、单模型基线采集、质量增益不足或超资源预算） |
| `recommend_switch` | `10` | 满足全部硬/软门槛（混合相对 ≥ +5%、或混合绝对 ≥ +0.02 且残差压缩 ≥ 20%、或 BM25 盲区提升 ≥ +0.05 且整体不降；同时纯向量与核心分层不倒退、未标注率与延迟性价比达标），建议切换 |
| `needs_manual_review` | `20` | 需人工介入（`unjudged_rate@10 > 20%` 防 pooling 偏置、相对基线延迟 `> 2.5×`、未知/非标准协议、Auto-Probe 或外部基线漂移） |
| `incompatible` | `30` | 协议不合规、门控受限、需要 `trust_remote_code`、离线未缓存、超时、OOM 或运行失败 |

> `--cleanup-unselected-cache` 具备 4 重防误删护栏：仅删除**本轮新下载**且最终判定为 `keep_current` / `incompatible` 的精确单模型缓存目录，永久保留运行前既有缓存、基线模型、当前库配置/默认生产模型以及 `recommend_switch` / `needs_manual_review` 候选。

## 模型雷达发现与评测历史账本（`jfox eval radar-discover` / `radar-ledger`，`#720`）

为支持月度自动发现社区新开源嵌入模型、在下载权重前过滤不合规或硬件超限候选，并防止跨月重复评测与重复提醒人工否决（`wontfix`）模型，`jfox eval` 提供了 `radar-discover` 与 `radar-ledger` 子命令组。

### 1. 候选发现与零权重准入过滤

`jfox eval radar-discover` 支持三类可插拔候选源：HuggingFace Hub 机构白名单源（原生支持 `HF_ENDPOINT` 国内镜像）、公开榜单/社区源（远程 JSON URL 或本地快照文件）以及本地手工候选清单（`--manual` / `--manual-file` / 配置 `manual_models`）。任一外部源超时或报错时自动记录 `source_errors` 并降级继续，不中断本地手工清单处理。

在进入 `eval bench` 下载数 GB 权重前，仅通过 KB 级元数据与 `config.json` 执行硬规则准入过滤：

- **协议白名单**：复用 `#719` 商用开源白名单（默认放行 `mit` / `apache-2.0` / `bsd-*` / `isc` / `mpl-2.0` / `unlicense`），自动过滤 `cc-by-nc-*` 等受限协议与无协议声明仓库（可配置 `allow_unlisted_license: true` 将非标准许可转交 `#719` 人工复核）。
- **门控与三档硬件上限**：自动剔除 `gated` 或返回 `401`/`403` 的仓库；按 `gpu`（≤ 1.5B / 6.0GB）、`cpu_8c`（≤ 0.6B / 2.5GB）、`cpu_4c`（≤ 0.4B / 1.6GB）过滤参数量与主权重体积，且优先仅累算 `.safetensors` 防止多格式并存重复计重。
- **架构兼容性预检**：复用 `#717` `model_adapter.validate_config_compatibility`，提前拦截含 `auto_map` 且需 `trust_remote_code` 或当前 `transformers` 不支持的 `model_type`。

```bash
# 联网发现新候选、导出 --model-meta 供 eval bench 消费并输出 JSON
uv run jfox eval radar-discover \
  --hardware-profile gpu \
  --golden tests/data/golden_set.yaml \
  --export-model-meta /tmp/radar_model_meta.json \
  --json

# 严格离线模式：仅检查本地手工清单与本机已有缓存 config.json
uv run jfox eval radar-discover \
  --offline \
  --manual BAAI/bge-m3 \
  --golden tests/data/golden_set.yaml \
  --json
```

### 2. 持久化评测历史账本与人工否决

评测历史账本默认存于 `~/.jfox-eval/model_radar_ledger.json`（可通过 `JFOX_MODEL_RADAR_LEDGER` 或 `--ledger` 覆盖，绝不写入 `~/.zettelkasten`），采用 `FileLock` 与原子替换持久化。五维评测主键为 `(model_id, revision_sha, snapshot_hash, hardware_profile, eval_schema_version)`，同一主键终态已测时自动跳过；模型发布新 `revision_sha`、语料快照变化、切换硬件档位或评测协议升级时自动重新入队。

```bash
# 将一次 jfox eval bench --json 报告原子回写至历史账本
uv run jfox eval radar-ledger record \
  --bench-report ~/jfox-eval/bench_result.json \
  --issue-number 755 \
  --json

# 标记某模型特定 revision 为人工否决（同 revision 不再重复入队，新 revision 自动重触发）
uv run jfox eval radar-ledger decide \
  --model Qwen/Qwen3-Embedding-0.6B \
  --revision abc123456789 \
  --decision wontfix \
  --reason "实测延迟超预期，暂维持 BGE-M3" \
  --json

# 查看账本中的历史评测与人工处置记录
uv run jfox eval radar-ledger list --json
```

## 月度自动巡检编排与升级提案（`jfox eval radar-run`，`#721`）

`jfox eval radar-run` 将「发现新候选 → 逐模型隔离实测与清理未入选权重 → 归档对比报告并回写账本 → 幂等去重并向 GitHub 提交带完整证据包的升级提案 Issue」串联为单条无头命令，可直接交由 **Zima PJob** 或系统 `crontab`/`systemd timer` 按月定时触发。

```bash
# 本地干跑预演：完整走通发现、隔离实测与提案正文生成，绝不向 GitHub 创建 Issue
uv run jfox eval radar-run \
  --golden ~/jfox-eval/golden_set.yaml \
  --hardware-profile gpu \
  --archive-dir ~/jfox-eval/reports/dry-run \
  --dry-run \
  --json
```

- **幂等防刷屏**：提案正文末尾写入隐藏标记 `<!-- jfox-model-radar-meta: {...} -->`，提交前自动查仓跳过已有 Open 提案、同 revision 已关闭或已贴 `wontfix` 的提案（并同步回写本地账本）；上游发布新 revision 时自动重新触发。
- **人机边界红线**：自动巡检只负责实测、归档证据与提提案 Issue，绝不自动修改默认模型代码、不发 PR、不改动线上 `~/.zettelkasten`。
- **Zima PJob 调度模板与运维手册**：见 `docs/zima-pjob/model-radar/README.md`（含 `pjob.yaml`、`workflow.yaml`、`agent.yaml` 与 `monthly-cron.example`）。
