# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

JFox is a local-first personal knowledge management CLI tool based on the Zettelkasten method. It supports bidirectional links (`[[note title]]`), semantic search (sentence-transformers + ChromaDB), knowledge graph analysis (NetworkX), and multi-knowledge-base management. Pure CPU, no GPU required.

- **Language**: Python >= 3.10
- **CLI entry point**: `jfox` command → `jfox.cli:app` (Typer)
- **Project docs and comments are primarily in Chinese (中文)**

## Development Commands

```bash
# Install (using uv, recommended; embed = semantic component, needed for dev)
uv sync --extra dev --extra embed

# Install (legacy pip fallback)
pip install -e ".[dev,embed]"

# Run tests
uv run pytest tests/ -v                                # All tests
uv run pytest tests/test_core_workflow.py -v           # Single file
uv run pytest tests/ -m "not slow"                     # Exclude slow tests
uv run pytest tests/ -m "not embedding and not slow"   # Fast tests (no model loading)
uv run pytest tests/ -m "integration"                  # Integration tests only
uv run pytest tests/ --keep-data                       # Keep test data for debugging
uv run pytest tests/ --cov=jfox --cov-report=html      # With coverage

# Format and lint（CI lint job 同口径，#734 起含 scripts/）
uv run black jfox/ tests/ scripts/
uv run ruff check jfox/ tests/ scripts/
npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"  # Markdown lint（配置 .markdownlint-cli2.jsonc，#418）

# Regenerate CLI reference（docs/cli-reference.md 是生成文件，勿手改）
uv run python scripts/generate_docs.py

# Build
uv build

# Verify CLI
uv run jfox --help
uv run jfox --version
```

Windows full test: `.\run_full_test.ps1` or `.\run_full_test.ps1 -KeepData`

## Architecture

### Core Data Flow

Notes are Markdown files with YAML frontmatter stored under `~/.zettelkasten/<kb-name>/notes/{type}/`. The system has three layers:

1. **Storage** (`note.py`, `models.py`) — CRUD on Markdown files with YAML frontmatter. Note IDs are timestamps (`YYYYMMDDHHMMSS`).
2. **Search Index** (`search_engine.py`) — Hybrid search combining BM25 (`bm25_index.py`) + semantic embeddings (`vector_store.py` + `embedding_backend.py`) via Reciprocal Rank Fusion.
3. **Graph** (`graph.py`) — NetworkX-based graph built from `links`/`backlinks` in frontmatter.

### Key Module Map

| Module | Role |
|--------|------|
| `cli.py` | All CLI commands (~4200 lines). Commands follow pattern: `@app.command()` → `_xxx_impl()` helper for reuse |
| `config.py` | `ZKConfig` + `use_kb()` context manager for multi-KB switching；`ZKConfig.for_entry(entry)` 统一装配本地可写库与只读挂载库（#536：源仓与 `.mounts/<name>/.zk` 缓存分离、只读标记与 `include`/`exclude` 过滤）；`current_kb_name()` 当前库名统一解析（#584：注册表按 active base_dir 反查 > `JFOX_KB` > 目录名，prompts 等处复用，勿再自写私有版本） |
| `global_config.py` | `GlobalConfigManager` managing `~/.zk_config.json`；前向兼容与覆盖保护（#294）：`GlobalConfig` 在 `from_dict`/`to_dict` 往返保留未知顶层键及各子节未知键（已知键优先），`_save()` 覆盖合法配置前原子写 `<name>.bak` 快照（绝不用损坏字节覆盖 `.bak`）；损坏恢复契约（#481/#526）：`from_dict` 各级非 dict 守卫回默认，文件级加载失败先字节级备份 `.corrupt-*` 快照再恢复默认，备份失败则不落盘覆盖原文件 |
| `kb_manager.py` | Knowledge base lifecycle (create, rename, remove) |
| `formatters.py` | Output formats: JSON, CSV, YAML, Table, Paths |
| `git_extractor.py` | Git 仓库数据提取器（ingest 功能） |
| `model_downloader.py` | Embedding 模型下载与缓存管理；#717/#731 ModelScope 下载链（默认镜像 `modelscope.cn`、`JFOX_MODEL_MIRROR` 覆写、sharded safetensors 逐 shard 补齐、HTTP 200 JSON 错误负载检测）与快照优选——`find_hf_hub_snapshot_dir` 优先完整 SBERT modules+权重的快照而非 `refs/main` 指向；#762 HF 缓存目录解析统一 `_resolve_hf_hub_cache_dir`：`HF_HUB_CACHE`>`HUGGINGFACE_HUB_CACHE`>`HF_HOME/hub`（env 显式配置的缓存位置不再被忽略） |
| `model_adapter.py` | Embedding 多模型适配层（#717）：`ModelProfile` 内置注册表 + 未知模型目录只读 auto-probe、`trust_remote_code` 默认禁（`JFOX_EMBED_TRUST_REMOTE_CODE` 或 `ZKConfig.embedding_allow_remote_code` 显式开）、query/document 编码拆分（`encode_query`/`encode_documents` 非对称 prompt 注入）与确定性 `adapter_fingerprint`（`index_state` 落盘比对，#718）；顶层严禁 import torch/transformers 守 CLI 延迟导入 |
| `note_index.py` | 笔记元数据索引（文件名↔ID 映射、同名优先级 #470）与惰性反向 wiki-link 缓存（`_title_to_referrers`，O(1) 反查、新增/编辑/删除增量维护，#287） |
| `indexer.py` | File monitoring (watchdog) + incremental indexing；`index verify`/`repair` 双索引 id 级对账与增量修复（#387/#616，`checked: "vector_store+bm25"`）：`verify_bm25_index()` / `Indexer(bm25_index=...).verify_index()` 共用一次 frontmatter 扫盘（含 archived），`plan_repair` 纯函数把差集分类成 `RepairPlan`（无 IO、不加载模型，BM25 漂移不依赖语义组件），`execute_repair` 先批量清孤儿再补缺失（BM25 聚合后仅触发一次 `_rebuild_index` + `_save`）；#731 起 `index verify` 恒带逐行向量 L2 范数审计（`audit_vector_norms` 四类异常：nonfinite_or_zero/mixed_norm_scales/non_unit_high_norm/heterogeneous_norm_spread，JSON 出 `vector_norms`，异常即 vector_healthy=False） |
| `index_state.py` | 索引状态持久层（#539/#718）：`.zk/index_state.json` 原子写；`index rebuild`/`rebuild-bm25`/`repair` 及空集合首次向量写入落盘，是 `index status` 的 `last_rebuild`/`bm25_indexed`/`last_repair` 与模型指纹（`embedding_model`/`adapter_fingerprint`/`embedding_dimension`）事实来源（watcher 内存计数器已删，status 只报持久化真实状态）；提供纯函数联合校验 `evaluate_index_compatibility()` 与 `#693` 协同入口 `requires_full_rebuild()`，#624 起另带 `last_repair_repaired`/`last_repair_removed`（上次 repair 实际计数，int 或 null）；repair JSON 的 `bm25_added`/`bm25_removed` 同为实际变更数非提交数（#623） |
| `note.py` | Markdown file CRUD with YAML frontmatter |
| `models.py` | `Note` data model with frontmatter serialization；#736 permanent 三轴扩展——`subtype` 9 知识原型（gotcha/playbook/mechanism/profile/adr/rule/eval/study/snapshot）、正交 `status` 生命周期（active/hypothesis/deprecated）与 `as_of`/`superseded_by`/`deprecated_reason`；add/edit 出 `--subtype`/`--status`/`--as-of`/`--superseded-by`，list/search/show 出同名过滤 + `--include-deprecated`（检索默认排除 deprecated 笔记），`jfox deprecate` 打标替代关系；`template.py` 内置 9 原型模板 |
| `add_dedup.py` | `jfox add` permanent 落库前双通道防重（#383）：标题通道（非 archived/deprecated 同标题、大小写不敏感、不限类型，#736）+ 正文余弦 ≥0.95 通道（复用顶层 `jfox/dedup.py`，`daemon_only=True` 绝不回退本地模型加载、仅 daemon 在跑时启用）；闸门自身故障一律放行，非路障 |
| `search_engine.py` | `HybridSearchEngine` with `SearchMode` enum, RRF fusion；#609 起 `get_search_engine()` 是多态工厂——daemon 存活返回 `RemoteSearchEngine` 代理、否则本地实例（两者皆暴露 `search()`/`last_embed_warning`/`last_dimension_warning`），检索调用方（search/query/suggest-links/grounding）一律走工厂勿直接构造 `HybridSearchEngine`，测试 mock `jfox.search_engine.get_search_engine` seam 而非类名；#534 起支持显式 `cfg: Optional[ZKConfig]` 与 `create_search_engine_for_kb(kb_path)` 脱离全局单例 |
| `multi_kb_search.py` | 跨知识库检索编排与纯函数融合（#534）：`parse_kb_spec()` 解析 `--kb a,b`/重复 `--kb`/`--all-kb`/`JFOX_KB`/`search.default_scope` 并校验互斥与存在性，`fuse_multi_kb_results()` 按 `(kb, id)` 复合键执行跨库 RRF 融合防 ID 碰撞，`execute_multi_kb_search()` 逐库过采样检索并聚合告警与单库失败容错 |
| `mount/` | 外部 / Git 只读知识库挂载子系统（#536）：`filters.py` 目录 glob 过滤（`exclude` 优先、固定排除 `.git`/`.zk`/`bookshelf`）与标准 frontmatter 严格解析（跳过无 frontmatter 杂项），`state.py` 原子持久 `mount_state.json`，`sync.py` 优先走 `git diff --name-status -M -z` 精确增量（`R100` 纯重命名免重算）并在 force-push/规则变更/非 Git 目录自动降级为 `sha256` 差量扫描，`guard.py` 统一存储层与 CLI 层 `ReadOnlyKnowledgeBaseError`（`code:"kb_readonly"`）只读护栏，`cli.py` 提供 `jfox mount add/list/info/sync/remove`；#755 语义降级可观测——`semantic_skipped`/`semantic_pending_count` 贯穿 `MountSyncReport`/mount state/git-sync status 与 run 输出，auto-sync action=`degraded`（ok 但语义跳过且有积压待补向量），提示文案区分 `dependency_missing`/`runtime_unavailable` 两类跳过原因；源仓绝对零写入、索引落 `~/.zettelkasten/.mounts/<name>/.zk/`、`backup` 排除 `.mounts/` |
| `search_remote.py` | 远程检索客户端（#609）：`should_use_daemon_search` 纯决策 + `POST /search` 协议编解码，传输/协议故障 fail-open 静默回退本地引擎；env 旋钮 `JFOX_SEARCH_LOCAL`（强制本地逃生舱）/`JFOX_SEARCH_TIMEOUT`（默认 10s）/`JFOX_SEARCH_DEBUG`（回退日志 debug→warning） |
| `bm25_index.py` | BM25 keyword search index；写路径 filelock + 原子写 + `write_version` 乐观并发控制，多进程并发写安全（#391/#396）；批量 API `add_documents_batch`/`remove_documents_batch` 返回实际变更数、失败返回 `None`（#623）——`0` 是合法无变更值，勿用真值判断成败；磁盘索引损坏加载（load_status=invalid）自动置 needs_rebuild 由下次搜索以笔记源事实重建，恢复重建垫高版本基数防其他进程旧快照覆写、持久化成功后重置 load_status（#385） |
| `embedding_backend.py` | Sentence-transformers embedding backend（支持 daemon 代理）；CPU 默认模型 `BAAI/bge-small-zh-v1.5`（512 维，#442），本地模型目录未命中时先走 ModelDownloader 下载链再兜底加载（#374）；#519 起该包拆入 `[embed]` extra 可选——`is_embedding_service_available()` 探测（本地 `find_spec` 模块级缓存 + daemon 实时检查），缺失时 `load()` 抛 `EmbedDependencyMissingError`（message 含安装提示），`reset_embed_availability_cache()` 为测试后门；#731 起 `_guard_incomplete_local_model_dir` 拦截缺完整 SBERT modules 的遗留本地目录静默退化为 Mean Pooling（优先回退 HF Hub 完整快照） |
| `daemon/` | Embedding 模型 HTTP 守护进程 (`server.py`/`client.py`/`process.py`/`systemd.py`)，`jfox daemon start/stop/status`；#744/#763 Linux systemd 用户服务自动委托——unit loaded 且 enabled/active 且 ExecStart 地址匹配时 start/stop/restart 委托 `systemctl --user <action> jfox-daemon.service`（disabled+inactive 恒回原直启；逃生舱 `JFOX_DAEMON_NO_SYSTEMD=1`、`JFOX_SYSTEMD_SERVICE` 覆写 unit 名；restart 自愈端口上非 systemd 孤儿进程拉回托管；stop 先 `/shutdown` 再按 `/proc/<pid>/cmdline` 验明 stale PID 身份才发信号，防误杀 OS 回收 PID；`status` 新增 `managed_by`=`systemd:<unit>`/`process`）；#755 `python -m jfox.daemon.server` 的 `__main__` 守卫委托规范模块 `main()` 防 `__main__`/canonical 双模块实例，嵌入就绪探测统一走 `embedding_backend.has_loaded_backend()` 只读探针；#609/#534 常驻检索栈（`search_holder.py`）：独立 LRU 多库缓存池（默认上限 8 库、`JFOX_DAEMON_MAX_KBS` 可覆写，刻意不进 `search_engine._search_engine` 防 auto-summary `use_kb()` 摧毁），主库用 `current_kb_name()` 绑定并复用全局向量/BM25 单例，其他已注册库按需加锁懒加载并绑定独立 `cfg` 直接返回 200，未注册库返回 409、引擎失败 503、Chroma 句柄失效（含 `Error finding id`）先 `reopen()` 重试一次仍失效才 500（#611/#662/#724），客户端一律静默回退本地；`/encode` 与检索引擎共享 `get_backend()` 单例（daemon 内 `_reset_singletons()` 跳过 `reset_backend`，#611/#662）；启动期共用同一异步恢复任务依次执行 prompt spool drain（#594）与双索引巡检修复（#625），遵守 `BackupCoordinator` 静默约定与 `stop_event`；`status` 支持 `--json`（payload 含 `search_engine` 诊断与 `cached_kbs`） |
| `embedding_migration.py` | 全 KB 向量维度与模型/适配指纹失配检测（#442/#718）：daemon start/restart 时扫描可写库与只读挂载库（`ZKConfig.for_entry`），联合比对 Chroma 维度与 `.zk/index_state.json` 模型指纹；发现失配则对可写库交互式提示 rebuild 并补录指纹、对只读挂载库引导 `jfox mount sync --full <name>`（仅命中只读挂载时跳过确认提示），并提醒校准相似度/防重阈值，单 KB 失败不阻断其余 |
| `fragment/` | 碎片子系统（采集已退役，#498）：detector 分类与 `ingest_event` 采集链删除，仅留 store SQLite(WAL) 与历史回溯 CLI `jfox fragments list/show`；旧 `session_fragments` 表保留供 prompts `backfill` 回填 |
| `bookshelf/` | 好书资产管理：store 文件夹 CRUD + meta jfox 自有元数据（wrap scan2book manifest，兼容 v1 扁平布局——manifest/pages/images 平铺顶层无需 `bundle/` 包裹）+ cli sub-app；add 时校验 manifest 页数与实际页文件漂移（漂移 JSON 出 `drift` 告警，`--reconcile` 入库即重算修平），事后 `jfox bookshelf fix <slug>` 从页文件重算 page_count/pages 清单并同步 manifest/meta（#360/#649）；纯文件管理不进索引 |
| `prompts/` | Prompt 记录与按需判断（#399，已合 parts 2-6）：记录层全量保存 pi / Antigravity 及兼容的 `UserPromptSubmit` 事件到 `user_prompts`（与 fragment 共用 fragments.db，`JFOX_FRAGMENTS_DB` 可覆盖；pi-plugin / antigravity-plugin 先原子写 spool `~/.zettelkasten/prompt-spool/`（带 UTC `captured_at`，`JFOX_PROMPT_SPOOL_DIR` 可覆盖）再尽力 POST daemon `/api/prompt`，失败留 spool 待 daemon 启动自动异步 drain 或手动 `jfox prompts drain` 导入，入库优先采用合法带时区 `captured_at`，#594/#651）；判断层 `judge.py` session 批量编排（claim 租约 → `transcript.py` 按 `prompt_capture.transcript_roots` 白名单读取 CC + Antigravity transcript 并生成三模式上下文 → `runner.py` 外部 runner → `grounding.py` strict grounding → 存 candidate 带 `source_prompts` 溯源），成功只写 pending 留人工 disposition；`actions.py`+`cli.py` 人工处置面 `jfox prompts list/show/status/drain/backfill/judge/promote/unresolved/resolve-unresolved/ignore/retry/config`（#508；`status` 暴露 `spool_pending` 积压计数，#594），`lifecycle.py` 订阅 candidate 直接 promote/reject 时同步 judgment；runner 安全边界：argv + shell=False、prompt 只走 stdin、reserved flags 不被 `extra_args` 覆盖；配置在 `~/.zk_config.json` 的 `prompt_capture` 与 `prompt_judge` 两节 |
| `candidates/` | 候选宝石过审 CLI（#497 从 gem_synth 原样解耦迁移）：`jfox candidates list/show/promote/reject`，命令名/输出不变，#459 起补齐 `--json` 快捷；gem_synth 自动合成与合成进度命令已整体退役（#498，daemon 只剩 auto-summary/backup loop） |
| `dedup.py` / `dedup_lifecycle.py` | 顶层 dedup 表（原 `gem_synth/dedup.py`，#498 迁移）：正文余弦查重 SQLite，`jfox add` 防重共查；`dedup_lifecycle.py` 订阅 note delete/archive/deprecate/promote/reject 同步 dedup 行（删除/归档/过时清行、promote 改类型——残留 embedding 会让 add 误拦重新添加已删内容，#383 语义） |
| `similarity.py` / `similarity_cli.py` | S2 判重校准基线（#586/#587/#714/#718）：live permanent 向量快照算最近邻相似度分位基线（p50–p99），候选按库分位判 verdict——`<pass_below` `new`、`pass_below`–`gray_below` `gray`、`>=gray_below` `covered`、基线不可用或模型指纹失配 `unavailable`（fail-closed，不得回退原始 cosine 阈值）；`resolve_policy()` 按五层优先级解析策略（CLI `--pass-below`/`--gray-below` > `~/.zk_config.json` `similarity.overrides[kb]` > `similarity.model_overrides[model]` > 全局 `similarity` 配置节 > 维度内置默认值），维度默认由 `DIMENSION_DEFAULT_PASS_BELOW` 键控（512 维及未校准维度 `DEFAULT_PASS_BELOW=20` 源自 #607，1024 维 `DEFAULT_PASS_BELOW_1024=45` 源自 #714，`DEFAULT_GRAY_BELOW=90`）；CLI 选项默认保持 `None` 运行时解析（不顶层 import `similarity`/`numpy`，由 `tests/integration/test_similarity_cli.py` 钉住常量与懒加载），JSON 额外回显 `policy_source`（含 `model_config`）；`MIN_BASELINE_NOTES=30` 不足即 unavailable；基线缓存 `.zk/similarity_stats.json`（key=model/dimension/note_count/`index_rebuilt_at`，`--refresh` 强制重算）；`classify_vector_id` ghost/archived/live 三态分类自 `moc/cluster.py` 迁入（cluster.py re-import 兼容）；CLI `jfox similarity stats/check` |
| `eval/` | 检索质量评测基建（#452 / Epic #723）：顶层零重依赖，`golden.py`（双格式 YAML 解析、0/1/2 分级强校验与 `golden_sha256`）、`metrics.py`（纯函数 `NDCG@10`/`Recall@5`/`Recall@10`/`MRR`/`unique_notes@10`/`unjudged_rate@10`/`no_answer` 距离分布与基线 delta 对比）、`snapshot.py`（只读语料清单 `corpus_sha256`、快照冻结 `freeze_kb_snapshot` 与三路候选池 `build_pooling_candidates`/`merge_pooling_into_golden`）、`runner.py`（TemporaryDirectory 隔离 BM25+Chroma 评测，按 `note.id` 排序入库保确定性，支持 `hybrid`/`semantic`/`keyword`/`all`）与 `report.py`（JSON/Markdown 分层渲染）；配套 `scripts/eval_retrieval.py`、`tests/data/eval_corpus/` 与 `tests/data/golden_set.yaml`，供 `#443`–`#447` 与 `#719`（`jfox eval bench`）共同复用；#719 bench 本体——`bench.py`/`_bench_worker.py` 隔离子进程逐模型评测（worker 显式禁连 daemon）、`bench_gate.py` BM25 盲区归因 + license 分类 + `evaluate_gate_decision` 决策门（verdict 映射 exit code）、`bench_models.py`/`bench_resources.py` 硬件档位阈值与模型缓存清理；#720/#721 模型雷达——`radar_sources.py` 可插拔发现源（HF Hub 机构白名单/公开榜单/本地手工清单，`HttpGetFn` 可注入、只拉 KB 级元数据与 `config.json` 绝不下载权重、`HF_TOKEN` 仅发 HF 同域）+ `radar_admission.py` 零权重准入过滤（复用 #719 `classify_license` 与 #717 `validate_config_compatibility`，下载权重前硬过滤）+ `radar_ledger.py` 评测历史账本（默认 `~/.jfox-eval/model_radar_ledger.json`，五维主键 `(model_id, revision_sha, snapshot_hash, hardware_profile, eval_schema_version)` 防重测 + 人工处置表，filelock+原子写）+ `radar_run.py` 月度无头编排（discover → bench 逐候选隔离实测 → 归档对比报告+原子回写账本 → `radar_proposals.py` 四路幂等 GitHub Issue 提案，`gh` 走 argv+stdin subprocess；严守人机红线：不改默认模型代码、不发 PR、不碰 `~/.zettelkasten`）；CLI `jfox eval radar-discover`/`radar-run`/`radar-ledger list/record/decide`，Zima PJob 模板 `docs/zima-pjob/model-radar/` |
| `auto_summary/` | 自动总结子系统：daemon 内扫描 Claude Code（`~/.claude/projects/`）、Kimi Code（`~/.kimi-code/sessions/`）与 pi（官方目录 + agent-board 目录）已结束的 session，经 `claude -p` 生成摘要写入 `session` 笔记；CLI `jfox auto-summary run/scan/status/enable/disable`，ledger 去重 + schedule time window；session 笔记 frontmatter 记录 `agent`/`session_file`/`agent_model` 元数据（`jfox add --agent/--session-path/--agent-model`，#578） |
| `backup/` | KB 滚动备份/恢复：`manager.py` BackupManager（tar.gz+sha256 清单+滚动轮转+可逆 restore）+ daemon `loop.py` 定时备份（镜像 auto-summary，quiesce 标志让兄弟写类 loop 跳过写 tick）+ `jfox backup run/enable/disable/status/list/verify/restore`；默认关，opt-in |
| `moc/` | MOC 结构层：`cluster.py` 密度诊断（永久笔记向量余弦相似度互为近邻图 mutual-kNN（默认 `k=15`，可选 `--min-sim-percentile` 边权下限，按行分块 `float32` 构图降峰值内存，#716）+ 可调分辨率带权 Louvain 社区发现（边权=相似度，`seed=42` 确定性，默认 `resolution=1.0`，`diagnose` 网格 `1.0–3.0` + 纯 NumPy `stability_ari`，`create --max-size` 默认 `150`，`create/update` 透传 `--resolution`/`--k`/`--min-sim-percentile`/`--link-weight`（活跃 permanent 显式链接按 `sem_degsqrt` 加权融入语义近邻图：边权 `link_weight·sim/√(deg_u·deg_v)`、`--link-weight 0` 即纯语义 mKNN，diagnose 同样接受，#732），旧阈值参数 `--threshold`/`--thresholds`/`--suggest-threshold` 隐藏保留并迁移报错，#710/#713/#716）；链接/语义孤儿检测——向量行三态分类 ghost（磁盘缺失）/archived（已归档，不计孤儿）/live（#499/#510；helper `classify_vector_id` #586 起迁 `similarity.py`，改分类逻辑去那边），N×N 稠密矩阵上限 5000）+ `assign.py` 只读单条归属推荐（局部 `k×N` mutual-kNN + `sem_degsqrt` 显式双链投票，默认过滤 L0 总览 MOC，`auto_mount`/`suggest`/`none`/`unavailable` 四态 fail-closed，兼容只读挂载库分离缓存路径，#751/#757）+ `draft.py`/`generate.py` create/update（从诊断簇生成并维护 structure 笔记，落盘带 backlinks 回填与成员磁盘存在性校验，#413）；CLI `jfox moc diagnose/create/update/add-member/remove-member/assign`（add/remove-member 单成员精确增删并维护正文/links/backlinks 一致 + session-time MOC ownership，#484/#505）；`draft.py` 成员行增删入口统一 `_normalize_lines` 宽容输入契约（文件/内存表示皆可，末行无尾换行即补、ending 跟随检测），新写成员行处理路径勿绕过自拆 `splitlines`——会复现末尾分组换行丢失/成员行粘连（#547/#571）；重依赖经 `__init__.py` 的 `__getattr__` 按需加载 |
| `vector_store.py` | ChromaDB vector store for semantic search；批量读 `get_all_embeddings()` 走复制前后清单校验一致的只读快照副本而非活库（Chroma 只读集合也会写 SQLite），失败抛 `VectorStoreReadError`（#407）；#609 起检索路径上 Chroma 句柄失效抛 `VectorStoreUnavailableError`（不再吞成空结果），daemon 侧先 `reopen()` 重试一次、仍失效才映射 500 促客户端回退本地（#611/#662）；#724 起 reopen 改 close-before-open——锁内先置空并关闭旧客户端（引用计数归零触发 system.stop()）再新建，因 ChromaDB 1.5.x `SharedSystemClient` 按持久化目录做进程级引用计数缓存、先建新客户端会复用陈旧 System 致内存 HNSW 无法从磁盘重载；`Error finding id`（HNSW/plan 层句柄脱节）与集合缺失同判 stale handle 触发 reopen |
| `graph.py` | NetworkX knowledge graph from links/backlinks |
| `redirect.py` | 笔记重定向 + delete 入链保护（#435/#449）：`jfox redirect OLD_ID KEEP_ID` 批量改写引用（frontmatter+正文，保留 alias/anchor，跳过 code fence/HTML 注释，非 dry-run 后验证无残留 OLD 引用）；`jfox delete` 默认拒绝删除被引用笔记，`--allow-dangling` 放行 |
| `link_check.py` | 只读悬空 wiki-link 体检与分型（#573）：`jfox check --links`（可选 `--suggest-fix`）复用 `_strip_wiki_link_exclusions`/`split_wiki_target`/`resolve_link_target` 统一口径，自述索引 vs 磁盘口径，按 `hash_truncation`/`ellipsis_truncation`/`slug_drift`/`typo_or_punctuation`/`missing` 五类分型并输出只读修复建议 |
| `template.py` / `template_cli.py` | Jinja2 template system for structured note creation |
| `performance.py` | Batch processing and model caching |

### Note Types

- `fleeting` — Quick capture, filename: `YYYYMMDD-HHMMSS.md`
- `literature` — Reading notes, filename: `YYYYMMDDHHMMSS-{slug}.md`
- `permanent` — Processed knowledge, filename: `YYYYMMDDHHMMSS-{slug}.md`
- `structure` — Map of Content (MOC) 导航笔记，由 `jfox moc create/update` 生成维护（#413）

### Multi-Knowledge Base

- Global config: `~/.zk_config.json`
- Default KB: `~/.zettelkasten/default/`, named KB: `~/.zettelkasten/<name>/`
- Switch at runtime with `--kb` flag or `use_kb()` context manager

## Testing Rules

- **全量/集成测试（~50min）不要自主运行**，让用户手动执行。包括：`uv run pytest tests/ -v`、`uv run pytest tests/ -m "not embedding and not slow"`、`uv run pytest tests/test_core_workflow.py` 等。改完代码后提供命令让用户跑。
- **快速单元测试（几秒内）可以自主运行**。如单个模块的纯逻辑测试，不涉及 embedding 或 ChromaDB 的。

## Conventions

- **Version bump**: 发版时必须同时修改 `pyproject.toml`、`jfox/__init__.py` 和 `uv.lock` 三处版本号。先改前两个文件，再跑 `uv lock` 更新 lock 文件（曾有 #88 遗漏 `__init__.py` 的教训）
- **Line length**: 100 chars (black + ruff configured in `pyproject.toml`)
- **Comments/docs**: Chinese (中文)
- **README**: 英文 baseline（#461 起重写），改 README 保持英文；其余项目文档/注释仍中文
- **Adding a CLI command**: Add `@app.command()` in `cli.py`, implement `_xxx_impl()` helper, add `--kb` and `--format json` support（`--json` 简写等价于 `--format json`，全 CLI 含 sub-app 统一约定，moc create/update 与 candidates 子命令都漏补过，#425/#459）；命令面有任何增删改还须补 `docs/cli-descriptions.yaml` 英文描述并跑 `uv run python scripts/generate_docs.py` 重新生成 `docs/cli-reference.md`，否则 CI lint drift gate 挂（#474/#476）
- **`--json` 输出 schema 合同**（#502/#531）: 全部命令 JSON 输出顶层必有 `success: bool`，失败必有非空 `error` + exit 1，裸数组包成 `{success, items}`（如 prompts/backup list）。权威 schema 参考 `docs/json-schemas.md`（改 JSON 字段须同步更新），合同由 `tests/test_json_schema_contract.py` 锁定；`edit --json` 的 note 载荷含 links/backlinks，顶层恒有 `links_added`/`links_removed` 边差异（空数组即无变化，一次调用可核验链接解析、免跑 show，#577/#595）；search --json 每项自 `metadata` 提升顶层 `title`/`type`，suggest-links --json 另出 `results[]`/`total` 与 search 同构别名（旧 `suggestions`/`total_suggestions` 保留），jq 遍历 `.results[]` 两命令通用（#560）
- **Wiki-link 解析收敛**: edit/add/rebuild 三路径统一走 `cli.py` 的 `resolve_wiki_links()`（剥离 code fence/inline code/HTML 注释 → `resolve_link_target` 候选序解析 → 自链过滤 → 去重，找不到的进 unresolved 记完整原文），改链接解析规则只改这一处（#511/#530）；edit 改内容时 `n.links` 不整覆——走 `merge_edit_links()` 三方合并（存量 links × 旧正文链 × 新正文链：frontmatter 独有手工链接保留、仅正文主动删链移除，#470）
- **Wiki-link `#` 候选契约**（#458/#574/#576）: 标题本身可含 `#`——`note_index.split_wiki_target()` 把链接目标拆成有序候选 `[完整原文, #前缀]`（alias 已剥、函数自身不截断），解析方（`cli.resolve_link_target`/promote_note/graph `_resolve_link`/redirect）按候选序「精确 ID→精确标题」首个命中即止，子串兜底**只对完整原文**且统一走 `note_index.match_unique_substring_target` 带守卫（去空白后长度 ≥3 且全局唯一命中才算，过短或命中 ≥2 条一律拒配进 unresolved，#576）——对 `#` 前缀做子串会把悬空链接静默错链到无关笔记且随索引序漂移；反向查引用 `find_notes_referencing_title` 例外用「任一候选命中」（`[[标题]]` 与 `[[标题#锚点]]` 都算引用）；旧截断入口 `extract_wiki_links_from_text`/`_normalize_wiki_link_title`/`cli.extract_wiki_links` 已删，新代码须消费候选列表；#470 起精确标题命中同名多条不再随扫描顺序漂移——`note_index.find_by_title`/`resolve_link_target` 按 `title_priority_key` 确定性选优（未归档 > permanent>structure>literature>fleeting>session>candidate > 较新 ID），歧义摘要进 `ambiguous_links`（add/edit/rebuild --json 条件字段，提示用 `[[ID|Title]]` 钉住）
- **Adding a search mode**: Add to `SearchMode` enum in `search_engine.py`, implement in `HybridSearchEngine.search()`, update CLI `--mode` help text
- **Adding a daemon-scheduled loop**: 镜像 `auto_summary/`（与 backup 同构）——`loop.py`（`_tick_once` + async `X_loop(stop_event)`）+ `daemon/server.py` lifespan 内 `_maybe_start/stop_X` 接线 + `GlobalConfigManager` opt-in（每 tick `reload()` 即时生效）；任何写类 loop 的 `_tick_once` 开头须 check `BackupCoordinator.is_running()` 跳过写，避免备份期间 ChromaDB 并发写
- **Modifying data models**: Update `Note` class in `models.py`, update `to_markdown()`/`from_markdown()`, consider backward compat
- **Viewing note content**: `jfox show <id_or_title>` 复用 `find_note_id_by_title_or_id` 定位笔记，默认输出完整 Markdown（`--json` / `--format json` 输出结构化字段）
- **笔记生命周期事件**: `note.py` 只广播 `post_delete`/`post_archive`/`post_deprecate`/`post_promote`/`post_reject`（`register_lifecycle_hook` + `_dispatch`），绝不 import 特性层；特性层订阅做副作用（如 `dedup_lifecycle.py` 同步 dedup 表、`prompts/lifecycle.py` 同步 judgment）。`register` 在 `jfox/__init__.py` 接线，任何 `import jfox.*` 即订阅就位，库式调用方零成本
- **源笔记清理统一 archive**: skill 整理/提炼后清理源笔记用 `jfox archive`（软删除，`jfox unarchive` 可回滚误判），不用 `delete --force` 硬删（#436）；两类明确例外（#701）：① Git 发布型共享子库退役确认废稿时（因 `archive` 原地保留文件会随仓外泄并被下游只读挂载拉取），在离线 `tar.gz` 备份与零残留入链确认后用 `jfox delete --force`；② 跨库拆分迁移时，源侧笔记已在 `sha256` 校验落位目标库且有离线 `tar.gz` 备份后，用 `jfox delete --force --allow-dangling` 走生命周期退场（同步清理反链与 `synthesis_log.db` 去重记录）
- **`jfox add` permanent 防重**（#383/#483）: 默认开启，标题或正文余弦 ≥0.95 命中即拒绝创建（exit 1，JSON 输出 `skipped: "duplicate"`），`--force` 跳过（迁移/回填用）；开关与阈值在 `~/.zk_config.json` 的 `note_add` 节（`NoteAddConfig`）；embedding 通道仅 daemon 在跑时生效，落库后回灌 dedup 表供后续 add 查重
- **`--content-file` 输入规范化**（#541/#542）: `jfox add`/`edit` 的 `--content-file`（文件路径与 stdin `-` 同一语义）统一剥 BOM/frontmatter 后**无条件剥首个 H1**（与读盘侧 `from_markdown` 对称——标题走 `--title`，内容文件里别再带 H1 行）；连续双 H1 或剥后为空会报错；要让正文以 `#` 行开头须用 `--content` 直传（不做任何剥离）

## Test Infrastructure

- **Fixtures** (`conftest.py`): `temp_kb` (temp KB path), `cli` (ZKCLI instance), `cli_fast` (ZKCLI with mocked embeddings), `generator` (NoteGenerator), `mock_embedding_backend`
- **Test utils** (`tests/utils/`): `temp_kb.py`, `jfox_cli.py` (CLI wrapper), `note_generator.py`
- **全局配置隔离**: conftest 设 `ZK_CONFIG_PATH`（配合既有 `ZK_KB_ROOT`）指向临时目录，pytest 及其拉起的 CLI 子进程不读写真实 `~/.zk_config.json`（#469，`global_config.py` 的 `DEFAULT_CONFIG_PATH` 支持该 env 覆盖）；`JFOX_SYNTHESIS_DB` 同样无条件指临时路径，防 DedupStore 单例写真实 `~/.zettelkasten/synthesis_log.db`（#483）；`JFOX_FRAGMENTS_DB`/`JFOX_BACKUP_ROOT`/`JFOX_CLAUDE_PROJECTS_DIR` 同理，防子进程合同测试读写真实 fragments.db、`~/.jfox-backup` 与 `~/.claude/projects`（#531）；`JFOX_PROMPT_SPOOL_DIR` 同理（#594，daemon 启动期自动 drain_spool，防测试进程触碰真实 `~/.zettelkasten/prompt-spool/`）；`JFOX_GIT_SYNC_DIR` 与 `JFOX_MODEL_RADAR_LEDGER` 同理（#702/#720/#721，防测试触碰开发机真实 `~/.jfox-git-sync/` 与 `~/.jfox-eval/model_radar_ledger.json`）；`JFOX_SEARCH_LOCAL=1` 同理 setdefault——测试进程与 CLI 子进程一律走本地检索引擎，防开发机真实 daemon 改变检索路径（#609，集成测试 `monkeypatch.delenv("JFOX_SEARCH_LOCAL")` 覆盖）；`JFOX_DAEMON_NO_SYSTEMD=1` 由 autouse fixture `_isolate_systemd_delegation` 无条件注入，防单测误触宿主机在线 jfox-daemon.service（#744，专测 systemd 委托的用例须显式删该 env 并全程 mock systemctl）
- **测试生成笔记标题须全局唯一**: #483 add 防重闸门会拒绝重复标题，曾致 nightly flaky（#523）；`tests/utils/note_generator.py` 已做无放回抽取 + 跨调用标题去重，自写测试生成器同理
- **Model caching**: Session-level model cache in conftest.py to avoid 30-60s reload per test
- **Test markers**: `slow`, `performance`, `integration`, `embedding`, `workflow`, `bulk`, `no_embed`（#519：需在无 sentence-transformers 环境执行的降级测试，CI Fast 天然满足）
- **无 embed 环境测试三坑**（#519 实测）：① 测 post-gate 流程（daemon start/restart、ingest、index rebuild 后半段）的单测须 monkeypatch `is_local_embed_available` 为 True，否则无 embed 环境 gate short-circuit、目标流程 0 调用；② mock VectorStore 的单测须设 `mock_vs.last_embed_warning = None`（同 #383 dim-warning 先例），否则残留告警断言失败；③ 用例/类命名避开 "search"/"semantic"/"embedding"/"vector"/"query"/"suggest" 子串——conftest collection 过滤先 nodeid lower() 再子串匹配，命中即整组 deselect（类名也算，`TestSearchModes` 因含 "search" 被整类 slow）；pin 零语义场景用 autouse fixture 设 `JFOX_DAEMON_PROCESS=1`（隔离开发机真实 daemon），勿模块级 `os.environ`（collection 阶段写入毒化同进程其他测试文件）
- **Run single-process** to avoid ChromaDB/model loading conflicts
- **Test directory reorganization mostly complete**:
  - `tests/unit/` — Pure logic unit tests (25 files)
  - `tests/integration/` — Cross-module integration tests (backlinks, tag filter, model download)
  - `tests/performance/` — Performance benchmarks
  - Root-level `test_config_unit.py` and `test_config_set_unit.py` remain (no longer duplicated, test different things)
- **pytest.ini**: `timeout=120`, `--strict-markers`, `-ra` (show all test summary)

## CI (GitHub Actions)

Four jobs in `.github/workflows/integration-test.yml`:

- **Fast** (PR/push): `not embedding and not slow`, Python 3.11, Ubuntu + Windows；另跑 pi-plugin 与 antigravity-plugin node 测试（setup-node 22，#462/#651）
- **Core** (main branch): Core workflow tests with real embeddings, Python 3.10 + 3.12
- **Full** (manual): All tests, all OS, all Python versions
- **Coverage** (after fast): Runs coverage on fast tests, uploads HTML/XML artifacts

**CI 触发受 `paths` 限制**：`integration-test.yml` 的 `paths` 含 `jfox/**`/`tests/**`/`pyproject.toml`/`**/*.md`/`scripts/**`/`docs/cli-descriptions.yaml`/`packages/**`/`.markdownlint-cli2.jsonc`/自身——#418 起 Markdown 文件改动也触发 CI（lint job 跑 markdownlint，并跑生成文档 drift gate：重跑 `scripts/generate_docs.py` 后 `git diff` 须为空且无 untracked `docs/cli-reference.md`，#476/#480/#696）；`packages/**` 改动也触发 CI。发版 bump PR 因此会跑测试；release-helper 测试仍须按当前版本动态算「下一版」（勿硬编码）——这是测试正确性要求，与 CI 触发范围无关（#382 的教训保留）。

**Release** workflow in `.github/workflows/publish.yml`: publishes to PyPI on GitHub release publication.

**Local nightly full-test**（#263/#361，非 GitHub Action）：`scripts/nightly_test.sh` 是本机 crontab 定时任务（crontab 行装本机、不进仓库），每周二 09:00 跑 CI `test-fast` 跳过的全量 pytest（performance/bulk/slow/embedding）——成功静默，失败按签名去重复用带 `nightly-test-failure` label 的 issue。前置：今日 #338 备份须成功（读 `~/.jfox-backup/state.json` 的 `last_ok`，否则 `SKIP: 今日备份未确认` 退出）。纯逻辑在 `scripts/nightly_test_helpers.py`（单测 `tests/unit/test_nightly_test_helpers.py`）；`--dry-run` 用人造失败走 issue 流程、不跑真实 pytest；`--ref <git-ref>` 调试模式测指定 ref（跳过备份检查、失败不提 issue，#565）。worktree 内 `uv sync --frozen --extra dev --extra embed` 且跑前 `check-embed-env` fail-fast——#519 拆出 `[embed]` 后漏装 extra 则 embedding 测试全降级，缺组件 exit 4 = 环境失败、不提 issue（#559）。

## Release Tooling

单一 `jfox` CLI 发版轨道（#696 已移除不再维护的 cc-plugin、kimi-plugin 与三件套编排轨道；#734 升格为确定性全链路编排脚本 `scripts/release.py`）：

| 轨道 | skill | 正式脚本 | 发版方式 |
|------|-------|----------|----------|
| jfox CLI | `jfox-release`（`skills-recommend/pi/jfox-release/`） | `scripts/release.py`（`.claude/skills/release/release_helper.py` 保留兼容包装） | 临时隔离 worktree bump `pyproject.toml` + `jfox/__init__.py` + `uv.lock` + `CHANGELOG.md` → 纯发版 PR 快速 CI（跳过 `test-fast`，仅跑 `lint` + `quality-gate`）→ squash 合并 → `mergeCommit` `verify` → `gh release create --target <merge_sha>`（触发 PyPI publish） |

- `scripts/release.py check|bump|verify|run`（#734）：`auto` 模式仅在 `last_tag..origin/main` 含 `feat`/`fix`/`perf` 提交时按 `patch` 发版，纯 `docs`/`chore`/`test` 安静跳过（exit 0）；更新 `CHANGELOG.md` 时自动清理历史残留 `## [Unreleased]` 段；`verify` 支持 `--ref <sha> --version <X.Y.Z>` 在合并提交对象树上核对无并发 PR 漏项，且创建 Release 强制锁定 `--target <merge_sha>` 杜绝孤儿 tag。
- 纯发版 PR 快速通道（`.github/workflows/integration-test.yml`）：`detect-release-only` 仅对 `base=main` 且只修改发版四文件（且 `pyproject.toml`/`jfox/__init__.py` diff 严格为单行版本号替换）的 PR 输出 `release_only=true`，跳过 27 分钟 `test-fast`，经 `lint` + `quality-gate`（`if: always()`）放行。
- CHANGELOG 条目格式受 markdownlint 约束（MD022/MD032：标题/列表前后空行）：`scripts/release.py` 的 `generate_changelog` 已合规（#431），发版后手补条目（verify 兜底，如 #432/#433）同样须守，否则 CI lint job 挂。

## Windows Notes

- `robocopy` flags get misinterpreted by bash — use `cmd.exe /c "robocopy source dest /E"`
- Set `PYTHONUTF8=1` and `chcp 65001` for encoding
- HuggingFace mirror for China: `export HF_ENDPOINT=https://hf-mirror.com`

## Agent Integrations & Skills

仓库内的 Agent 集成收敛为 **Pi 与 Antigravity 双宿主**（#696 已彻底移除 `packages/cc-plugin/`、`packages/kimi-plugin/` 与 `skills-recommend/kimi-cli/`）：

- **唯一 Skill 事实源**：`skills-recommend/pi/` 下的 14 个 SKILL.md 由 Pi 与 Antigravity 双宿主共用，须保持宿主无关：溯源与审阅交互按宿主映射（`--agent` 第四值 `antigravity`，session-path 用 Antigravity `transcript.jsonl` 绝对路径；交互 Antigravity 原生 `ask_question` 多选 / Pi `question` 单选 / 无工具纯文本兜底），取不到的参数省略不传空串（#639）；`jfox-session-to-permanent` 的「codemode 加速」节（#585/#596）由 `tests/unit/test_pi_codemode_skill_docs.py` 静态契约锁定。
- **双端零侵入静态全局规则挂载**（#695）：以 `packages/antigravity-plugin/rules/AGENTS.md` 为全仓唯一实体源文件（≤ 24,000 字节，零动态占位符，覆盖跨库 `--all-kb` 检索、`jfox show --kb <hit.kb>`、多库写入显式 `--kb` 禁 `kb switch`、`readonly: true` 禁写四条规则）；Antigravity 插件原生加载 `rules/AGENTS.md`，Pi 侧由根 `package.json` `pi.extensions` 暴露 `packages/pi-plugin/extensions/jfox-rules.ts`（初始化期经 `realpath` 一次读入内存常量，`before_agent_start` 零磁盘 I/O 优先写 Pi 1.11+ `systemPromptOptions.sections.jfox_rules` 并兼容旧版/forced-prompt 幂等降级，`JFOX_INTERNAL_SESSION` / `JFOX_RULES_DISABLE` 门控与缺失文件 fail-open），由 `packages/antigravity-plugin/test/run-tests.mjs`、`packages/pi-plugin/test/run-tests.ts` 与 `tests/unit/test_plugin_rules_contract.py` 三路锁定。
- **pi prompt 采集扩展**（#462）：`packages/pi-plugin/extensions/jfox-prompt-capture.ts`（TypeScript 单文件、零 npm 依赖、node ≥ 22.6 直跑）监听 pi input 事件→合成兼容事件→原子写 spool 再尽力 POST daemon `/api/prompt`，复用 `jfox prompts drain` 兜底（仅采集交互会话：`source` 为 extension/print、`ctx.mode` 为 print/json、`ctx.hasUI===false` 皆过滤，#557）；`user_prompts.source` 由 `prompts/service.py` 透传顶层 source（pi → `pi-coding-agent`）；本地测试 `node --experimental-strip-types packages/pi-plugin/test/run-tests.ts`。
- **Antigravity prompt 采集插件**（#651）：`packages/antigravity-plugin/`（原生布局：`plugin.json` + `hooks.json` + 零依赖 `scripts/jfox-prompt-capture.mjs`）订阅 `PreInvocation` 并严格门控 `invocationNum === 0`（含 proto3 默认 0 省略），毫秒级同步原子写 spool 后分离后台子进程 POST daemon `/api/prompt`、主进程立返 `{}` 不阻塞关键路径，`source` 标为 `antigravity`；`prompts/transcript.py` 支持 Antigravity `USER_INPUT`（剥离 `<USER_REQUEST>` 元数据）与 `PLANNER_RESPONSE`（跳过 `thinking`、保留正文与 `tool_calls`），`PromptCaptureConfig.transcript_roots` 默认纳入 `~/.gemini/antigravity{,-cli,-ide}/brain` 且由 `judge.py` 读取传给 `read_transcript_safe`；本地测试 `node packages/antigravity-plugin/test/run-tests.mjs`。
- **session-to-permanent S2 闸门已切 similarity check**（#586）：去重判定用 `jfox similarity check --title --content-file --json` 的 verdict（new/gray/covered/unavailable），不再用 `search --mode semantic` 原始 cosine 阈值；skill 文案被 `tests/unit/test_session_dedup_skill_docs.py` 静态锁定（必须含四 verdict token 与 similarity check 引用、不得残留 `--mode semantic`/`0.5–0.65`），改 S2 段落须过该测试。
- **session-summary skill 文案静态锁定**（#578/#639）：`jfox-session-summary` 与参数清单（`jfox-common`）须含 `--agent`/`--session-path`/`--agent-model` 说明，由 `tests/unit/test_session_summary_skill_docs.py` 断言；#639 加锁宿主解耦——bash 示例禁硬编码 `--agent pi-coding-agent`/`$PI_SESSION_FILE`、禁 `/skill:` 斜杠引用，`jfox-session-to-permanent` 须含 `ask_question`/`is_multi_select` 宿主自适应交互；改这些 skill 文案须过该测试。
- **skill 索引排障 repair-first 口径静态锁定**（#621）：`jfox-common`、`jfox-search` 与 `README.md`/`docs/installation.md`/`docs/troubleshooting.md` 的索引排障指引统一「verify 报漏索引/孤儿 → 首选 `jfox index repair`；`rebuild` 仅限切换 embedding 模型、repair 报 `vector_dimension_warning`、ChromaDB `Error finding id`、CLI 之外改动过多」口径，`tests/unit/test_skill_docs_repair_first.py` 双向钉死——旧「索引过时 → rebuild」措辞回潮或 repair-first 新句缺失都挂，改这些文案须过该测试。
- **skill 只读挂载与跨库边界静态锁定**（#685）：`jfox-common`、`jfox-search` 与 `jfox-overview` 同步覆盖 `jfox mount` 生命周期、本地仓零写入（`--pull` opt-in）、`kb_readonly` 只读护栏与 `jfox show <note_id> --kb <hit.kb>` 查阅契约，由 `tests/unit/test_mount_skill_docs.py` 静态锁定，改这些文案须过该测试。
- **skill 多库显式路由静态锁定**（#694）：`jfox-session-to-permanent` 在 Step 1 经 `jfox kb list --json` 识别本机动态 `current`（`<default_kb>`，不硬编码 `default`）并过滤 `readonly: true` 只读挂载库、全程禁 `jfox kb switch`、Step 2 跨库 `--all-kb` 去重与目标库内 `--kb` 补链/MOC 隔离、Step 3.5 目标库歧义 fail-closed、Step 4 审阅卡片展示目标库且改库后重跑链接/MOC 信号、Step 5 及 codemode 模板一律显式 `--kb` 落库，由 `tests/unit/test_multi_kb_routing_skill_docs.py` 静态锁定，改这些文案须过该测试。
- **skill 跨库拆分与 L0+L1 MOC 重构静态锁定**（#701）：`jfox-split` 覆盖阶段 0–4（盘点选型、零写入门禁与排除 `"readonly": true` 前置、`tar.gz`/`sha256` + `jfox delete --force --allow-dangling` 源侧生命周期退场 + 差异化修索引 + 无副作用 `jfox daemon restart`、强化脱敏复扫归零 + 同名/Git 退役/YAML 引号三防坑 + `1 L0 + N L1` 地图重构、先写 `.gitignore`/`README.md` 再 `git add` + 暂存区 blob fail-closed 门禁 + `jfox mount` + `jfox git-sync` 自动同步闭环；阶段 3.4 MOC 算法版本三档——`jfox >= 1.26.0` 用 mutual-kNN/`--link-weight`/`sem_degsqrt`、旧版回落 `resolution_sweep`/`stability_ari`，经 `jfox --version`/`jfox moc diagnose --help` 探测并透明汇报（#748）），并与 `jfox-overview`、`skills-recommend/README.md`、`CLAUDE.md` 同步登记数量，由 `tests/unit/test_split_skill_docs.py` 静态锁定，改这些文案须过该测试。
- **skill 默认置信度自动放行静态锁定**（#709/#712/#751）：`jfox-session-to-permanent` 的 Step 3.5 默认开启 + 全手动逃生口与 veto 熔断、S3 放行有据 ADR/概念结论、S4 同库末尾增量追加并保留原 tags、默认跳过逐条 MOC 弹窗并在 `jfox add` 后经 `jfox moc assign`（`decision == "auto_mount"`）自动挂载、改稿后严禁复用旧信号且以落库后 `jfox moc assign` 刷新或跳过兜底守卫、跨批连续推进与统一事后审计清单（首选可逆 `archive` 撤回与已挂 MOC 笔记先 `moc remove-member` 再 `delete --force` 指引），以及 `jfox-overview` / `skills-recommend/README.md` 同步摘要，由 `tests/unit/test_confidence_auto_gate_skill_docs.py` 静态锁定，改这些文案须过该测试。
- **permanent 9 原型与状态轴 skill 文案静态锁定**（#736/#739）：`jfox-session-to-permanent` 须文档化 9 原型与 `--subtype`/`--status hypothesis`（旧 v1 僵硬模板标题不得回潮），`jfox-common` 覆盖原型、`jfox deprecate`、`--include-deprecated`，`jfox-search` 覆盖 status 过滤与 hypothesis 守卫（不得当既成事实引用），`jfox-organize`/`jfox-promote` 覆盖原型与 deprecate，README 同步登记，由 `tests/unit/test_permanent_archetype_skill_docs.py` 锁定，改这些文案须过该测试。

## Branch Rules

- **main 是保护分支**，不能直接 commit 或 push。所有改动必须通过新分支 + PR 合入。

## Gotchas

- `pytest.ini` `addopts` includes `-v`, so `pytest tests/` already runs verbose — adding `-v` manually is redundant
- Test directory migration mostly complete; root-level `test_config_unit.py` and `test_config_set_unit.py` remain but test different things from `tests/unit/`
- 生命周期订阅模块的重依赖（numpy 等）必须 lazy import 进回调体，不能顶层 import——`jfox/__init__.py` 每次启动都 import 订阅模块，顶层会令 `--version`/`search` 等不相关命令多付 ~70-100ms eager 加载。参考 `dedup_lifecycle.py`
- `rich` Console 输出机器解析的 JSON 时须 `soft_wrap=True`：默认按 80 列硬折行，会把长字符串（如 Windows 绝对路径）在 JSON 字符串内部断行，`json.loads` 报 Invalid control character（Ubuntu 路径短不触发，只在 Windows CI 挂，#336）。参考 `bookshelf/cli.py` `_emit_json`
- JSON 模式（`cli.py` `_json_mode_requested` 兼容 `--json`/`-f json`/`-fjson`/`--format=json`，重复 flag 取后者）下 CLI 入口统一 `logging.disable(CRITICAL)` + `TQDM_DISABLE=1`，保证 `--json 2>&1 | jq` 合流后仍是纯 JSON（#383 根因 A：INFO/tqdm 噪声曾令调用方解析失败、误判后重跑产生重复笔记）；命令内告警并入 JSON 字段而非 stderr print——stderr 在 2>&1 管道同样污染解析流；写路径命令统一经 `cli._write_path_warnings()` 出 `vector_dimension_warning`/`semantic_index_warning`（add/repair 共用，#620，新写路径命令勿另起字段）
- `jfox update` 升级输出双路径（#637/#638）：table 模式经 reader 线程流式透传子进程输出（`read1` + 增量 UTF-8 解码入队，`_pump_upgrade_output` 切行转发、空闲 ≥10s 心跳仅 TTY 打、超时 kill；queue/proc 皆可注入替身，单测不启真实子进程），json 模式必须保持缓冲——流式会破坏 stdout 单一合法 JSON，勿为消重把两路合一；#663 起超时为空闲语义——流式默认 300s（真实输出续命、心跳不重置计时）+ 1800s 硬总上限（缓冲模式默认总超时同 1800s，覆盖 embed 大依赖重下载），`--timeout` 可调、非法值 --json 下 exit 1；版本探测 `_get_installed_version` 隔离 cwd（临时目录）+ 剔 `PYTHONPATH` + `PYTHONSAFEPATH=1`，防仓库内源码包遮蔽已装版本误判（#555）
- `jfox init` 不再默认切 current 指针（#584）：未显式 `--default/--no-default` 时仅规范库 `default` 切换（`kb_manager.should_switch_default`），防临时库创建即劫持路由；删除当前库回退优先 `default`、其次首个非测试库（`global_config.pick_fallback_default`）；测试工具 `tests/utils/jfox_cli.py` 的 `init()` 依赖 current 指向测试库，必须显式传 `--default`
- 写入类命令 JSON 暴露实际库名（#584）：add/edit 成功与 duplicate-skip、candidates promote 的 JSON 均带 `kb` 字段；未显式 `--kb`/`JFOX_KB` 却落在 `test_`/`zk_test_` 前缀库（`global_config.TEST_KB_PREFIXES`）时命中条件字段 `kb_warning`——自动化消费方据此核对没写错库
- `delete_note`/`promote_note` 增量同步各 target 的 backlinks（#388 起对称）：写盘前按真实磁盘路径 re-read-and-merge——重读 fresh 再合并写回，文件名发散不产生同 id 双文件、与常驻 daemon 并发写不丢更新（#392/#422）；单 target 写盘失败仅 warning 不中断，悬空/不对称残留用 `jfox index rebuild --backlinks` 全量重算兜底
- `promote_note` 链接/`grounded_by` 目标不存在只发聚合 warning 不阻塞（#579/#629，spec 约定勿改成硬失败）：未命中原文按出现顺序去重渲染 `[[a]]、[[b]]`，在字段变更与落盘前入日志
- 笔记双写路径契约（#549）：`from_markdown` 加载时钉住真实磁盘路径——加载笔记的 `note.filepath` 即真实路径（legacy 发散名不误算），按当前字段现算的规则路径用 `expected_filepath`；`save_note` 就地写（写回 pin 路径、不随字段改名），`update_note` 规范化写（目标 `expected_filepath`，路径变化删旧文件并重钉 pin，发散名笔记被触碰即自愈为规则名）——改 title/type 必须走 `update_note`，写盘目标误用 `note.filepath` 会让改名判据恒假、edit --title 不再移动文件
- backlinks 批量写回统一走 `note.apply_backlinks()` 窄写原语（#561/#562）：定位（快照钉住路径优先）→ 重读 fresh → 与快照序列化比对，发现并发分歧即本轮跳过（返回 `"skipped"` 属正常竞态非故障，下轮 rebuild 自愈）→ 零写入守卫 → 原子写；`index rebuild --backlinks` 不得用 `save_note` 从陈旧快照整条覆盖（曾静默吞并发 edit 的正文），调用方也别原地改快照的 `links`/`backlinks`（分歧检测以快照为比对基准）；rebuild JSON 统计含 `backlinks_skipped`
- `HybridSearchEngine` 构造时仅对自取的 BM25 单例做一次 stale 检查并 reload（磁盘被其他进程写过则刷新快照）；显式传入的 `bm25_index` 实例归调用方所有、不隐式 reload——长驻进程须自行周期重建引擎或调 `check_stale_and_reload`（#391）
- `jfox index verify` 以 frontmatter 真实 `id` 对账向量库，文件名格式无关——legacy `14位时间戳-6位微秒-slug` 文件名不再误报 orphan；frontmatter 缺 id/解析失败的文件计入 `unreadable_files` 不参与对账，同 id 多文件报 `duplicate_ids`（#407/#408）
- `jfox index repair` 增量修复（#387）：吃 `verify` 差集做 plan/execute 两段——先批量清孤儿（`VectorStore.delete_notes_batch` 一次 collection.delete；`BM25Index.remove_documents_batch` 去重 id 后一次重建+落盘，失败锁内回滚），再逐条重嵌 missing；逐条失败不中断，BM25 同步失败不回滚向量侧已成功修复（report `success:false` 必带 error）；无语义组件时 missing 全进 `skipped_no_embedding` 不判 noop（orphan-only 可修，#519 降级语义）
- `index verify`/`repair` 读失败 fail-closed（#622）：目录枚举、单文件读（`_parse_frontmatter_only(strict=True)`）、向量 ID 读（`get_all_ids(strict=True)`）任一 OSError 即让 verify 返回 `error` 不出差集，`plan_repair` 见 `error` 抛 ValueError、CLI exit 1 零写入——防把「读不到」当「没有」把整棵子树误判孤儿清掉；须检测读失败的枚举勿用 `Path.rglob`（遇不可读子目录静默跳过，Python 3.13 实测），用 `indexer._list_note_files` 的 `os.walk(onerror=...)`
- CPU 默认 embedding 模型已从 `all-MiniLM-L6-v2`（384 维）切到 `BAAI/bge-small-zh-v1.5`（512 维，#442）：旧 KB 向量库维度不匹配时 search/add 显式告警不静默失败（`vector_store.last_dimension_warning`），按提示 `jfox index rebuild` 重建该 KB；CI 模型缓存 key 也随模型名（#453）
- 检索维度告警从 engine 上读（`engine.last_dimension_warning`，#609）：CLI 热路径勿为读告警触碰 `get_vector_store()`——远端路径会冷启动本地 Chroma 实例，吃掉常驻引擎收益
- 语义组件缺失降级（#519）：无本地 sentence-transformers 且无 daemon 时，写路径降级继续——`save_note`/`update_note` typed catch `EmbedDependencyMissingError`（文件+BM25 照写、跳过向量索引），`update_note` 改走 `add_or_update_note` 守卫原语（服务不可用不删既有行），`index rebuild` 降级 BM25-only 不重置向量库，add/edit JSON 出 `semantic_index_warning`；读路径显式拒绝——search/query/suggest-links 的 semantic/hybrid 模式 exit 1 + 安装提示；`jfox status` JSON 含 `embedding` 探测节（local_package/daemon_running/service_available）
- `jfox status` 的 `backend` 块 daemon 真相优先（#363/#593）：daemon 在跑即用 `/health` 自报值覆盖本地快照，新增 `backend.source`（`daemon`/`local`/`unloaded`）；`unloaded` 时 `dimension` 为 `null`（`get_daemon_status()` 不再缺省伪造 512），消费方勿假定 dimension 恒为 int；探测统一走 `daemon/process.py` `_probe_daemon`（先 PID 文件地址再回落默认地址，#600），回落命中的 daemon 无 PID 元数据，`started_at` 为 `null` 勿假定恒有值
- Wiki-link 排除区剥离（`note_index.py` `_strip_wiki_link_exclusions`，`resolve_wiki_links()` 链路第一步）必须保持单遍合并正则 `_EXCLUSION_RE`（alternation 顺序即优先级：fenced > HTML 注释 > inline code），勿拆回多次顺序 `re.sub`——顺序剔除会让已删区域拼出新结构再被后续 pass 跨界吞掉（#548：反引号包 HTML 注释，注释先删留空反引号对，inline 分支吞相邻 wiki link，#550 修复）；回归测试 `tests/unit/test_wiki_link_resolution.py`
- 搜索 score 量纲随 mode 变化（#583/#603）：`search_notes` 默认 `mode="hybrid"` 返回 RRF 融合分（≈0.016–0.033），不是 0–1 cosine——只有 `mode="semantic"` 才返回 cosine；拿默认模式分数与 cosine 尺度阈值（如 ≥0.6）比较会静默恒空，`suggest_links` 语义分支曾因此恒空（修复即显式传 `mode="semantic"`，回归测试 `tests/unit/test_link_assist_score_scale.py`）。suggest-links 返回项另分双量纲：semantic 项 cosine（threshold 生效）、keyword 项关键词重合率合成分 0.3–0.6（准入线 threshold×0.5），两量纲不可直接比较，消费方按 `match_type` 区分、按排序取 top-N（cosine 在本库普遍偏高，0.6 只是噪声地板非强相关）
