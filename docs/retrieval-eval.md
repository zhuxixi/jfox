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
