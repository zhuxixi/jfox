# Changelog

All notable changes to jfox-cli will be documented in this file.

## [1.28.2] - 2026-12-31

### Features

- **embedding**: add CUDA capability-adaptive half precision and loaded_dtype observability (#777) (#781)

[1.28.2]: https://github.com/zhuxixi/jfox/compare/v1.28.1...v1.28.2

## [1.28.1] - 2026-12-31

### Performance

- **index/daemon**: length-bucketed dynamic batching, daemon CUDA OOM backoff, and VRAM cache release (#776) (#779)

[1.28.1]: https://github.com/zhuxixi/jfox/compare/v1.28.0...v1.28.1

## [1.28.0] - 2026-12-31

### Features

- **index**: skip unchanged notes in index rebuild via content_sha256 (#693) (#774)
- **daemon**: add opt-in background auto-upgrade with safe systemd restart (#747) (#764)
- **daemon**: auto-delegate lifecycle commands to Linux systemd user service (#744) (#763)
- **eval**: add monthly radar-run orchestration, idempotent GitHub proposals, and Zima PJob templates (#721) (#760)

### Fixes

- **tests**: resolve #754 nightly test failures and harden HF cache/status test isolation (#762)
- **daemon**: eliminate dual server module split and surface mount sync semantic degradation (#755) (#761)

### Performance

- **index**: add batched encoding and ChromaDB upsert for rebuild and repair (#691) (#766)

[1.28.0]: https://github.com/zhuxixi/jfox/compare/v1.27.0...v1.28.0

## [1.27.0] - 2026-12-29

### Features

- **eval**: add model radar discovery, lightweight admission filter, and evaluation ledger (#720) (#756)
- **moc**: add jfox moc assign for local mKNN and explicit-link MOC routing (#751) (#752)
- **eval**: add jfox eval bench with isolated workers, BM25 blindspot attribution, and decision gate (#719) (#750)

### Fixes

- **moc**: preserve readonly mount config in moc assign and sync CLAUDE.md (#757) (#758)

### Changes

- **skill**: integrate mKNN + link-weight MOC algorithm tiers in jfox-split (#748) (#749)

[1.27.0]: https://github.com/zhuxixi/jfox/compare/v1.26.1...v1.27.0

## [1.26.1] - 2026-12-27

### Features

- **eval**: add retrieval quality evaluation engine, frozen corpus, and golden set (#452) (#743)

[1.26.1]: https://github.com/zhuxixi/jfox/compare/v1.26.0...v1.26.1

## [1.26.0] - 2026-12-27

### Features

- **permanent**: add 9 permanent archetypes, status axis, and deprecate CLI (#736) (#738)
- **moc**: fuse active permanent explicit links with sem_degsqrt and --link-weight (#732) (#740)
- **index**: persist model fingerprint and guard same-dimension model switches (#718) (#735)

### Changes

- **skills**: upgrade permanent note skills to 9 archetypes and status axis (#736) (#739)

[1.26.0]: https://github.com/zhuxixi/jfox/compare/v1.25.0...v1.26.0

## [1.25.0] - 2026-12-27

### Features

- **release**: add deterministic release orchestrator and release-only CI fast track (#734) (#737)
- **index**: add vector norm audit in index verify and guard legacy local SBERT cache (#731) (#733)
- **similarity**: calibrate 1024-dim bge-m3 pass_below=45, add config overrides, and refine SKILL rollback guidance (#714) (#730)
- **embedding**: add multi-model adapter layer and query/document encode split (#717) (#729)

[1.25.0]: https://github.com/zhuxixi/jfox/compare/v1.24.0...v1.25.0

## [1.24.0] - 2026-12-27

### Features

- **moc**: replace global threshold graph with mutual-kNN and tunable Louvain resolution (#710) (#713)
- **skill**: enable confidence-driven auto-write gate by default (#709) (#711)
- **skill**: add jfox-split skill for KB splitting and L0+L1 MOC refactoring (#701) (#706)

### Fixes

- **daemon**: heal ChromaDB "Error finding id" stale handle via close-before-open reopen (#724) (#727)
- **vector-store**: close ChromaDB handles on reset/teardown and capture pytest ERROR in nightly (#683) (#707)

### Performance

- **moc**: address PR #713 CR advisories on chunked kNN, CLI options, and docs (#716) (#726)

### Changes

- **skill**: address #709 CR advisories on rollback and MOC guard (#712) (#715)

[1.24.0]: https://github.com/zhuxixi/jfox/compare/v1.23.0...v1.24.0

## [1.23.0] - 2026-12-25

### Features

- **daemon**: support periodic Git auto-sync and read-only mount auto-sync (#702) (#703)
- **plugin**: mount static JFox global rules on Antigravity and Pi (#695) (#699)
- **skill**: add explicit multi-kb routing to jfox-session-to-permanent (#698)

### Changes

- **plugins**: remove obsolete cc-plugin, kimi-plugin, and kimi-cli mirrors (#697)

[1.23.0]: https://github.com/zhuxixi/jfox/compare/v1.22.0...v1.23.0

## [1.22.0] - 2026-12-22

### Features

- **mount**: support read-only Git/external KB mount with incremental sync (#536) (#684)
- **search**: support cross-KB search and multi-KB daemon pool (#534) (#681)

### Changes

- **skill**: sync read-only mount and cross-KB guidance across all 4 skill mirrors (#685) (#686)

[1.22.0]: https://github.com/zhuxixi/jfox/compare/v1.21.1...v1.22.0

## [1.21.1] - 2026-12-21

### Performance

- **cli**: lazy-import local search dependencies to eliminate CLI CPU spikes (#678) (#679)

### Changes

- **claude.md**: record #659/#660/#658/#664/#661/#594 conventions from f3a4a89..45c2d6f (#668)

[1.21.1]: https://github.com/zhuxixi/jfox/compare/v1.21.0...v1.21.1

## [1.21.0] - 2026-12-20

### Features

- **prompts**: add Antigravity prompt capture plugin and transcript adaptation (#651) (#670)
- **index**: add BM25 id-level reconciliation and incremental repair (#616) (#667)
- **links**: add read-only dangling wiki-link report and classifier via check --links (#573) (#666)

### Fixes

- **config**: preserve unknown GlobalConfig keys and write pre-save .bak backup (#294) (#671)
- **index**: add daemon startup index repair patrol and status index_health summary (#625) (#669)
- **prompts**: auto-drain spool on daemon startup, report spool_pending, and preserve captured_at (#594) (#665)
- **cli**: decode TimeoutExpired bytes and use idle timeout for jfox update (#663) (#664)
- **daemon**: preserve shared backend, heal stale Chroma handle, and wrap bad UTF-8 (#611) (#662)
- **pi-plugin**: ignore non-interactive print/json mode prompts via ExtensionContext mode and hasUI (#557) (#661)
- **cli**: unify search and suggest-links --json results/title/type schema with backward-compatible aliases (#560) (#660)
- **links**: preserve frontmatter-only links on edit and resolve duplicate titles deterministically (#470) (#659)
- **cli**: isolate jfox update version probe from cwd and PYTHONPATH (#555) (#658)

### Performance

- **note_index**: cache reverse wiki-link referrers and maintain incrementally (#287) (#672)

### Changes

- **skill**: add Step 5 pre-write lightweight dedup recheck across session-to-permanent mirrors (#528) (#673)
- **claude.md**: record #637/#638 update streaming dual-path contract (#654)

[1.21.0]: https://github.com/zhuxixi/jfox/compare/v1.20.0...v1.21.0

## [1.20.0] - 2026-12-19

### Features

- **bookshelf**: detect manifest page drift on add, add --reconcile, and add bookshelf fix command (#360) (#649)
- **candidates**: add --json shorthand to candidates subcommands and update promote skill docs (#459) (#644)
- **skills**: decouple Pi hardcoding to support Antigravity (#639) (#640)

### Fixes

- **update**: stream upgrade output live with idle heartbeat (#637) (#638)
- **index**: remove hardcoded limit=10000 in full rebuild paths (#563) (#648)
- **bm25**: auto-mark needs_rebuild on corrupted index load and reset load_status after rebuild (#385) (#646)
- **links**: reject ambiguous and too-short wiki-link substring fallbacks (#576) (#645)
- **daemon**: unify daemon address probing and reuse probe in status (#600) (#642)
- **index**: align repair/status reporting with actual work (#620, #623, #624) (#633)

### Changes

- **claude.md**: consolidate 9 incremental refresh PRs (#605,#615,#619,#631,#635,#636,#641,#650,#652) (#653)
- **skill**: highlight --type permanent filter in search skills (#270) (#647)
- **skill**: remove redundant jq in session-to-permanent and declare jq prerequisite in promote (#558) (#643)
- **skill**: make repair-first guidance consistent across skills and docs (#621) (#634)

[1.20.0]: https://github.com/zhuxixi/jfox/compare/v1.19.0...v1.20.0

## [1.19.0] - 2026-12-06

### Features

- **index**: add jfox index repair — incremental vector-diff repair with batched BM25 sync (#387) (#618)

### Fixes

- **index**: verify 读不到目录/文件/向量 id 时改为 fail-closed，不再静默通过 (#622) (#630)
- **note**: 恢复 promote 的链接目标缺失告警 (#579) (#629)

[1.19.0]: https://github.com/zhuxixi/jfox/compare/v1.18.0...v1.19.0

## [1.18.0] - 2026-11-30

### Features

- **skill**: pi codemode acceleration for session-to-permanent (#585) (#596)

### Fixes

- **similarity**: lower default S2 pass_below from 50 to 20 (#586) (#607)
- **links**: suggest-links 语义分支改用纯 semantic 模式，修复恒空缺陷（#583） (#603)
- **kb**: init 不再默认切库，修复 current-KB 指针劫持（#584） (#598)
- **status**: 从 daemon 读 backend 真实状态，消除 unknown/512 幻觉 (#363) (#593)
- **cli**: `edit --json` 补齐 `note.links` / `note.backlinks` 与顶层 `links_added` / `links_removed`（恒有，无变化时为空数组），脚本可一次调用核验链接解析结果，不必再跑 `show`；既有字段不变 (#577) (#595)

### Performance

- **daemon**: resident search engine — search/suggest-links go through the daemon (#609) (#610)

### Changes

- **init**: `jfox init --name X` 不再自动切换 current 知识库；需要切换时显式加 `--default`（#584）
- **cli**: `add`/`edit`/`candidates promote --json` 输出新增 `kb` 字段（实际写入的注册库名，string，向后兼容）（#584）
- **cli**: `add`/`edit` `--json` 新增可选 `kb_warning` 字段（未显式指定 `--kb` 且落在测试库时的告警文案）；`JFOX_KB` 显式设置与 `--kb` 一样豁免告警（#584）
- 补团队分享知识库演讲稿
- **test**: split schema contract doc tests per command (#601) (#608)
- **claude.md**: consolidate 7 incremental refresh PRs (#572,#580,#588,#589,#597,#599,#602) (#604)

[1.18.0]: https://github.com/zhuxixi/jfox/compare/v1.17.0...v1.18.0

## [1.17.0] - 2026-10-27

### Features

- **session**: session 笔记记录 agent 类型与 session 文件路径，pi 接入 auto-summary（#578） (#582)
- **similarity**: S2 dedup calibration with percentile verdicts (#586) (#587)
- **skill**: session-to-permanent 高置信度分级闸门（#575） (#581)

### Fixes

- **links**: 标题含 # 的 wiki-link 截断与静默错链修复 (#458) (#574)
- **moc**: add-member 末尾分组换行丢失/成员行粘连 (#547) (#571)

### Changes

- **claude.md**: batch refresh — fold in 5 pending auto/claude-md PRs (#570)

[1.17.0]: https://github.com/zhuxixi/jfox/compare/v1.16.3...v1.17.0

## [1.16.3] - 2026-10-10

### Fixes

- **index**: status shows only persistent real state — drop watcher counters, add bm25_indexed/last_rebuild (#539) (#567)
- **nightly**: install [embed] extra, fail-fast env guard, --ref debug mode (#559) (#565)
- **index**: rebuild --backlinks 写回改重读+分歧检测窄写，修复并发 edit 正文被静默覆盖 (#561) (#562)

[1.16.3]: https://github.com/zhuxixi/jfox/compare/v1.16.2...v1.16.3

## [1.16.2] - 2026-09-25

### Fixes

- **note**: 加载笔记钉住真实磁盘路径，update_note 规范化写——消除同 ID 双文件 (#549) (#553)

[1.16.2]: https://github.com/zhuxixi/jfox/compare/v1.16.1...v1.16.2

## [1.16.1] - 2026-09-24

### Fixes

- **note_index**: 剥离改单遍合并正则——反引号包 HTML 注释不再吞后续 wiki link (#548) (#550)

### Changes

- **claude.md**: batch refresh — fold in 6 pending auto/claude-md PRs (#520/#524/#527/#532/#540/#545) (#546)

[1.16.1]: https://github.com/zhuxixi/jfox/compare/v1.16.0...v1.16.1

## [1.16.0] - 2026-09-23

### Features

- **install**: split sentence-transformers into [embed] extra with graceful degradation (#519) (#537)

### Fixes

- **cli**: normalize --content-file input - strip leading H1 unconditionally, unify stdin (#541) (#542)

[1.16.0]: https://github.com/zhuxixi/jfox/compare/v1.15.0...v1.16.0

## [1.15.0] - 2026-09-20

### Features

- **cli**: unify --json output schema — success flag, JSON errors, schema docs (#502) (#531)
- **pi-plugin**: pi-coding-agent user prompt capture (#462) (#521)

### Breaking Changes

- **backup**: `backup list --format json` 由裸数组改为 `{success, items}`，原 `[0]` 索引改为 `.items[0]` (#502)
- **prompts**: `prompts list` 由裸数组改为 `{success, items}` (#502)
- **auto-summary**: `run` 顶层 `success`（int 计数）改名为 `succeeded`，`success` 变为布尔（命令完成即 `true`）；`status` 的 `progress.success` 同名改为 `progress.succeeded` (#502)

### Fixes

- **links**: edit 自链过滤 + 字面量剥离——三路径收敛 resolve_wiki_links (#511) (#530)
- **config**: guard from_dict against non-dict values, backup corrupt config before recovery (#481) (#526)
- **bm25**: fresh-KB metadata missing logs info instead of warning (#482) (#522)

### Changes

- **skill**: sync skill system #399 — overview cleanup + jfox-judge end-to-end skill (#529)
- nightly tests: fix 6 failures — rewrite capture-flow tests, dedupe generator, migrate dim-warning assertion (#525)

[1.15.0]: https://github.com/zhuxixi/jfox/compare/v1.14.0...v1.15.0

## [1.14.0] - 2026-09-07

### Features

- **moc**: moc add-member/remove-member + session-time MOC ownership (#484) (#505)
- **prompts**: human judgment actions and CLI (#399 part 6/8) (#508)
- **prompts**: session batch judge with candidate provenance (#399 part 5/8) (#495)
- **prompts**: transcript evidence and safe judge runner (#399 part 4/8) (#494)
- **prompts**: durable prompt capture via spool and API (#399 part 3/8) (#493)
- **prompts**: prompt recording and judgment store (#399 part 2/8) (#492)

### Fixes

- **moc**: classify archived vector rows separately from true orphans (#499) (#510)

### Changes

- retire gem synth pipeline and finalize prompt judgment cutover (#498)
- separate candidate commands from gem synth (#497)
- **claude.md**: gem_synth 退役迁移 + prompts/candidates 命令面 + moc member 管理（#497-#510） (#512)
- **readme**: remove reference to retired gem-synth dedup-backfill command (#517)

[1.14.0]: https://github.com/zhuxixi/jfox/compare/v1.13.0...v1.14.0

## [1.13.0] - 2026-09-05

### Features

- **add**: permanent 防重双通道闸门 + --force 逃生舱 + JSON 纯净输出 (#383) (#483)

### Fixes

- **embedding**: make dimension-migration check ndarray-safe for chromadb 1.5.x (#475) (#503)
- **moc**: classify archived vector rows separately from true orphans in diagnose (#499) (#510)

### Changes

- **docs**: prompt judgment redesign spec and plan (#399) (#491)
- plugin inventory and enum coverage checks (Phase 2B) (#480) (#488)
- **claude.md**: add 防重闸门 + JSON 纯净输出 + JFOX_SYNTHESIS_DB 隔离（#483/#383） (#487)
- **claude.md**: CLI 参考文档生成器 + CI drift gate 约定（#474/#476） (#479)
- **skill**: jfox-moc 补充「批量建设与成员质量审查」章节 (#485) (#490)
- **claude.md**: 测试全局配置隔离 ZK_CONFIG_PATH、英文 README baseline、cc-plugin 版本刷新（#469/#461/#466） (#473)
- ci: add generated-docs drift gate to lint job (#476) (#477) (#476)
- add deterministic English CLI reference generation (#474)

[1.13.0]: https://github.com/zhuxixi/jfox/compare/v1.12.1...v1.13.0

## [1.12.1] - 2026-08-30

### Fixes

- **test**: isolate global config path in pytest (#469)

[1.12.1]: https://github.com/zhuxixi/jfox/compare/v1.12.0...v1.12.1

## [1.12.0] - 2026-08-30

### Features

- **moc**: replace connected components with Louvain clustering (#463)

### Changes

- **readme**: establish English README baseline (#461)
- **claude.md**: 补 redirect/delete guard、embedding 迁移与默认模型切换（#449/#453） (#454)
- **claude.md**: moc 聚类换 Louvain 社区发现、默认阈值上调（#463） (#464)

[1.12.0]: https://github.com/zhuxixi/jfox/compare/v1.11.0...v1.12.0

## [1.11.0] - 2026-08-29

### Features

- **embedding**: switch CPU default model to bge-small-zh-v1.5 with smooth migration (#442) (#453)
- **redirect**: redirect 命令 + delete 入链保护（issue #435） (#449)
- **scripts**: 添加 Louvain 验证脚本用于评估 MOC 聚类改进方案 (#441)

### Fixes

- **skill**: organize 提炼流程硬删改 archive 软删除 (#436) (#440)

### Changes

- **claude.md**: batch refresh — fold in pending auto/claude-md PRs (#450)

[1.11.0]: https://github.com/zhuxixi/jfox/compare/v1.10.0...v1.11.0

## [1.10.0] - 2026-08-25

### Features

- **skill**: jfox-moc skill + organize 密度交接 (#417) (#419)
- 引入 markdownlint 统一 Markdown 风格（#411） (#418)
- **moc**: create/update 补 --json 简写 (#425) (#429)

### Fixes

- **docs**: spec update command uses --format json, align with CLI contract (#417) (#424)
- #392 CR 低危遗留项——re-read-and-merge 修复双文件与并发丢更新 (#422)
- markdownlint 尊重 .gitignore，修复 lint job 扫描 .venv 失败（#418 后续） (#420)
- **release**: changelog 生成格式符合 markdownlint MD022/MD032 (#431)

### Changes

- **bm25**: 清理存量类型债——documents 注解 List[List[str]] + batch 快照 possibly-unbound 模式（#405） (#421)
- **claude.md**: 记 moc/ 模块、vector_store 只读快照读路径与 index verify 对账语义（#407/#410） (#415)

[1.10.0]: https://github.com/zhuxixi/jfox/compare/v1.9.0...v1.10.0

## [1.9.0] - 2026-08-22

### Features

- MOC create/update 命令——从诊断簇生成与维护 structure 笔记 (#413) (#414)

[1.9.0]: https://github.com/zhuxixi/jfox/compare/v1.8.0...v1.9.0

## [1.8.0] - 2026-08-22

### Features

- add MOC density diagnose command (#410)

### Fixes

- **index**: verify 以 frontmatter 真实 ID 对账向量库，修复 legacy 文件名误报 orphan (#407) (#408)

### Changes

- 项目级 .pi-lens.json 关闭自动格式化，与 CI black 对齐 (#409)
- **claude.md**: 记 BM25 并发写乐观并发控制与引擎 stale 检查语义（#391/#396） (#400)

[1.8.0]: https://github.com/zhuxixi/jfox/compare/v1.7.2...v1.8.0

## [1.7.2] - 2026-08-21

### Fixes

- **bm25**: 孤儿 tmp 无效时覆盖分支版本撞号，clear 数据复活（#403） (#404)
- **bm25**: PR #396 cc round-4 遗留修复——clear 快照化/单边态自愈/tmp 消费闭环（#401） (#402)
- **bm25**: 索引并发写乐观并发控制，根治 daemon 旧快照覆盖回滚（#391） (#396)
- **update**: 升级期间显示进度提示，stdin 指向 DEVNULL 防挂住 (#394) (#395)

### Changes

- style(bm25): collapse multi-line condition to single line (pi-lens format)
- **claude.md**: 记 delete_note backlinks 增量清理语义 (#388) (#397)
- **claude.md**: 记 CI paths 触发限制（#382） (#384)

[1.7.2]: https://github.com/zhuxixi/jfox/compare/v1.7.1...v1.7.2

## [1.7.1] - 2026-08-16

### Fixes

- **note**: delete_note 清理目标笔记 backlinks，消除悬空 id (#386) (#388)
- **note_index**: 抬高 frontmatter 行数上限并消除静默丢弃 (#380) (#382)

### Changes

- ignore pi local session config (#381)
- **skill**: session-to-permanent 模板改三层结构（#375） (#377)

[1.7.1]: https://github.com/zhuxixi/jfox/compare/v1.7.0...v1.7.1

## [1.7.0] - 2026-08-07

### Features

- **skills**: add session-to-permanent skill for CC + Kimi (#317) (#368)
- **skill**: session-to-permanent 审阅确认改用 question 选择题 (#317) (#367)
- **pi**: add jfox-session-to-permanent skill (#366)
- **skills**: align pi skills with Claude Code version (#364)
- **nightly-test**: #263 本机定时全量测试 cronjob + 失败自动提 issue (#361)

### Changes

- **claude.md**: 记 rich Console JSON soft_wrap Windows gotcha（#336） (#345)
- **claude.md**: add daemon-scheduled loop convention (backup #339) (#343)
- **claude.md**: cc-plugin Current 版本指针 0.6.0 → 0.7.0 同步 (#351)
- **claude.md**: 补 Local nightly full-test（#263/#361）CI 文档段 (#362)

[1.7.0]: https://github.com/zhuxixi/jfox/compare/v1.6.1...v1.7.0

## [1.6.1] - 2026-07-29

### Fixes

- **bookshelf**: #349 add 对齐 scan2book 扁平 bundle 契约 (#350)

[1.6.1]: https://github.com/zhuxixi/jfox/compare/v1.6.0...v1.6.1

## [1.6.0] - 2026-07-28

### Features

- **release**: #334 /release-all 统一发版编排 + #333 CHANGELOG verify (#344)
- **bookshelf**: 好书资产管理子命令 (PDF + scan2book bundle + 元数据) (#325) (#336)
- **backup**: #338 KB 滚动备份 + 恢复（daemon 调度，#263 前置） (#339)
- **gem-synth**: dedup 命中 candidate 时增量合并补入（#309） (#335)

### Changes

- **promote**: 按 clear-reports 重写 promote/jfox-promote SKILL.md 散文层（#341） (#342)
- **claude.md**: cc-plugin 版本 0.5.1 → 0.6.0 (#337)

[1.6.0]: https://github.com/zhuxixi/jfox/compare/v1.5.0...v1.6.0

## [1.5.0] - 2026-07-25

### Features

- **promote-skill**: #319 三模式过审重写（cc+kimi） (#324)
- **release-cc-plugin**: 新增 cc-plugin 发版 skill (#316)
- **cli**: jfox show 支持 --json 输出 (#278) (#315)

### Fixes

- **gem-synth**: candidate 双 H1 标题，strip content 开头冗余 H1 (#320)

### Changes

- **gem-synth**: dedup 生命周期解耦——消除核心层反向依赖 (#310) (#322)
- **claude.md**: 补 auto_summary 模块、gem_synth dedup，修正 cc-plugin 版本 (#323)
- **claude.md**: 补 note 生命周期事件 + numpy lazy-import gotcha (#322) (#326)

[1.5.0]: https://github.com/zhuxixi/jfox/compare/v1.4.0...v1.5.0

## [1.4.0] - 2026-07-12

### Features

- **session-summary**: 去掉两步确认，生成后直接写入 session 类型 (#312)
- **gem-synth**: 合成去重 dedup（存盘前正文余弦查重） (#308)
- **kimi-plugin**: 补齐 skill 覆盖缺口——模板、自动总结、归档、check、config、gem-synth/fragments (#306)
- **kimi-plugin**: 添加 jfox-promote skill 支持 candidate 过审晋升 (#305)

### Changes

- **show**: 设计 spec for show --json (#278)

[1.4.0]: https://github.com/zhuxixi/jfox/compare/v1.3.1...v1.4.0

## [1.3.1] - 2026-07-12

### Features

- **auto-summary**: add schedule time window (closes #298) (#301)

### Fixes

- **gem-synth**: 隔离 claude -p cwd，避免 auto-summary 总结 gem-synth 内部 session (#303)

[1.3.1]: https://github.com/zhuxixi/jfox/compare/v1.3.0...v1.3.1

## [1.3.0] - 2026-07-10

### Features

- **gem-synth**: L5 候选晋升层（candidate → permanent） (#296)
- **kimi-plugin**: 为 health check 与 orphan 链接推荐引入 AgentSwarm 并行执行 (#300)

### Fixes

- **fragment**: skip internal auto-summary/gem-synth sessions to break feedback loop (#297) (#299)
- **search**: BM25 索引支持 note_type，修复 hybrid/keyword 模式 --type 过滤失效 (#285) (#292)

[1.3.0]: https://github.com/zhuxixi/jfox/compare/v1.2.3...v1.3.0

## [1.2.3] - 2026-07-07

### Fixes

- **gem-synth**: find_anchors 在 SQL 层排除已处理，修循环空转（#290） (#291)

[1.2.3]: https://github.com/zhuxixi/jfox/compare/v1.2.2...v1.2.3

## [1.2.2] - 2026-06-28

### Fixes

- **gem-synth**: 剥 claude markdown 代码围栏，修合成全失败 (#283) (#288)
- **add**: 创建目标笔记后回填引用方的正向 links (#276)

[1.2.2]: https://github.com/zhuxixi/jfox/compare/v1.2.1...v1.2.2

## [1.2.1] - 2026-06-26

### Features

- **gem-synth**: time-budget throttle + synthesis ledger + status (#283) (#284)

[1.2.1]: https://github.com/zhuxixi/jfox/compare/v1.2.0...v1.2.1

## [1.2.0] - 2026-06-24

### Features

- L3 宝石合成（碎裂→破损 candidate 笔记，#249 Layer 3） (#274)

### Fixes

- **cc-plugin**: remove redundant hooks field from plugin.json (#280)

### Changes

- fix stale cc-plugin versioning note (3 places, current 0.4.0) (#281)

[1.2.0]: https://github.com/zhuxixi/jfox/compare/v1.1.1...v1.2.0

## [1.1.1] - 2026-06-21

### Features

- Claude Code Hook 碎片采集（#261 Phase 1） (#269)

### Fixes

- **update**: 已是最新版本时显示正确提示 (#268)

### Changes

- gitignore .claude/settings.local.json and untrack it (#266)

[1.1.1]: https://github.com/zhuxixi/jfox/compare/v1.1.0...v1.1.1

## [1.1.0] - 2026-06-21

### Features

- **cli**: add self-update command (#258)
- 笔记归档/软删除功能（archive/unarchive） (#260)

### Fixes

- **cli**: jfox index rebuild --backlinks recalculates wiki links and backlinks

[1.1.0]: https://github.com/zhuxixi/jfox/compare/v1.0.0...v1.1.0

## [1.0.0] - 2026-06-18

### Features

- **auto-summary**: support Kimi Code session + 5-section summary notes (#248)
- **cli**: jfox list 增加 Out/In backlinks 计数列 (#253) (#254)
- **cc-plugin**: add using-jfox overview/routing skill (#243) (#251)
- add Kimi Code plugin packages/kimi-plugin (#239)

### Changes

- add GitHub PR and issue templates (#241)

[1.0.0]: https://github.com/zhuxixi/jfox/compare/v0.10.0...v1.0.0

## [0.10.0] - 2026-06-06

### Features

- **auto-summary**: progress visibility + remove 7-day scan limit (#235)
- **daemon**: interactive auto-summary prompt on daemon start (#233)
- add pi skills and package.json for pi-package support
- **daemon**: add restart command

### Fixes

- Issue #224 CR leftovers — atomic write + CAS + interruptible Popen + threading.Event (#236)

### Changes

- **README**: add auto-summary section with implementation details
- ignore pr-monitor state and tmp issue body files
- add superpowers plans and spec for recent work

[0.10.0]: https://github.com/zhuxixi/jfox/compare/v0.9.0...v0.10.0

## [0.9.0] - 2026-05-22

### Features

- replace hf-mirror.com with ModelScope for model download
- auto-summary daemon for Claude Code sessions

### Fixes

- Last Used 始终显示 Never，日常操作未更新 last_used (#222)
- **plugin**: remove commands field, let Claude Code auto-discover (#214)
- **plugin**: correct commands paths in plugin.json (#213)

### Changes

- ignore pr-monitor state and tmp issue body files
- add superpowers plans and spec for recent work
- document Claude Code plugin structure in CLAUDE.md (#220)
- **plugin**: rename kb skill to manage and dedup CRUD docs (#218)
- **plugin**: restructure plugin source for marketplace best practices (#217)
- add Claude Code plugin guide and design docs (#215)

[0.9.0]: https://github.com/zhuxixi/jfox/compare/v0.8.0...v0.9.0

## [0.8.0] - 2026-05-10

### Features

- add Claude Code plugin packaging for jfox skills (#209) (#210)
- 新增 session 笔记类型，专存 AI Agent 会话记录 (#202)

### Changes

- sync AGENTS.md with CLAUDE.md and current codebase (#208)

[0.8.0]: https://github.com/zhuxixi/jfox/compare/v0.7.2...v0.8.0

## [0.7.2] - 2026-05-07

### Fixes

- **note**: atomic write to prevent 0-byte note files (#201)
- strip frontmatter from --content-file input to prevent duplication (#200)

### Changes

- update CLAUDE.md to reflect current codebase state (#203)

[0.7.2]: https://github.com/zhuxixi/jfox/compare/v0.7.1...v0.7.2

## [0.7.1] - 2026-05-05

### Fixes

- dynamically detect model weight file format

[0.7.1]: https://github.com/zhuxixi/jfox/compare/v0.7.0...v0.7.1

## [0.7.0] - 2026-05-05

### Features

- **skills**: add CI monitoring with auto-polling to /ci command
- **skills**: add /ci command to trigger GitHub Actions workflows
- **cli**: add jfox check command for detecting corrupt files (#189)
- **note**: list_notes 扫描结束时汇总无效文件提示 (#188)

### Fixes

- **note**: downgrade parse failure log to warning in load_note (#187)

### Changes

- add design specs and implementation plans for recent features
- list_notes() 元数据索引，减少全量加载 (#190)
- add implementation plan for list_notes metadata index (#190)
- add spec for list_notes() metadata index (#190)
- add spec for jfox check command (#189)
- add spec for list_notes skip summary (#188)
- **spec**: add design for load_note log level fix (#186)

[0.7.0]: https://github.com/zhuxixi/jfox/compare/v0.6.0...v0.7.0

## [0.5.0] - 2026-04-29

### Features

- 支持通过标签召回笔记 (#170) (#177)
- **cli**: show tags column in list table output
- **note**: add tags parameter to list_notes() and search_notes()
- **vector_store**: add tags parameter to search() for ChromaDB filtering

### Fixes

- **test**: resolve CI test-full failures (#175)

### Changes

- add superpowers plans and specs docs, update .gitignore (#178)
- add tag filtering implementation plan for #170
- add tag filtering design spec for #170

[0.5.0]: https://github.com/zhuxixi/jfox/compare/v0.4.3...v0.5.0

## [0.4.3] - 2026-04-28

### Features

- 内网模型自动下载（3步降级重试链） (#173)

### Fixes

- **daemon**: eliminate deprecation warnings in daemon log (#171)

[0.4.3]: https://github.com/zhuxixi/jfox/compare/v0.4.2...v0.4.3

## [0.4.2] - 2026-04-22

### Features

- add Kimi CLI skill collection (#166)
- **skills**: add release skill with full workflow instructions
- **skills**: add release helper script with version bump and CHANGELOG generation

### Fixes

- **lint**: remove unused pytest import
- **skills**: improve git Chinese encoding and fix pluralization in release helper
- **skills**: address code review issues in release helper
- **cli**: list 命令 table 输出显示完整 18 位笔记 ID

### Changes

- style(lint): format test_release_helper.py with black
- Merge pull request #167 from zhuxixi/feat/kimi-cli-skills
- Merge pull request #165 from zhuxixi/fix-list-id-truncation

[0.4.2]: https://github.com/zhuxixi/jfox/compare/v0.4.1...v0.4.2

## [0.2.0] - 2026-04-13

### Features

- **edit**: add `--content-file` parameter for reading note content from a file (#106)

### Fixes

- **skill**: add `--kb` parameter support to jfox-health skill
- **cli**: add `use` as alias for `kb switch` subcommand (#105)

### Changes

- **skills**: redesign from 5 skills to 4
- **test**: fix flaky `test_update_content_preserves_id_and_created` (timing race on fast machines)

### Performance

- **startup**: lazy import optimization to eliminate startup overhead for lightweight commands (#122)
- **ci**: optimize CI coverage job to avoid rerunning tests (#119)

## [0.1.5] - 2026-04-12

### Fixes

- **index**: add `--kb` parameter to `jfox index` command (#104) (#113)
- **index**: fix `index verify` false positives (filename vs index ID format mismatch) (#111)
- **index**: fix `index rebuild` clearing ChromaDB before re-indexing (#110)
- **test**: prevent test KB residue in global config (#101)
- **ci**: resolve Windows path comparison bug and add quality gate

### Changes

- **style**: auto-fix all ruff/black lint errors (1869 fixed)

[0.2.0]: https://github.com/zhuxixi/jfox/compare/v0.1.5...v0.2.0
[0.1.5]: https://github.com/zhuxixi/jfox/compare/v0.1.4...v0.1.5
