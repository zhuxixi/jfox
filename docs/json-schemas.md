# jfox --json 输出 schema

本文档是全部 `--json` 输出的权威 schema 参考（issue #502，随下一 minor 版本发布）。调用方（脚本 / AI agent）只需读本文即可正确解析任意命令的 JSON 输出，无需逐命令猜测字段路径。

## 分流规则

所有 `--json` 输出顶层必有布尔 `success` 字段：

- `success: true` —— 命令执行成功，业务字段位置见下表
- `success: false` —— 执行失败，必有非空 `error` 字符串，进程退出码 1

调用方只需 `data["success"]` 即可分流，无需先读退出码；退出码与 `success` 保持一致（`check` 等报告型命令例外，见「特殊语义说明」）。

```bash
jfox add "内容" --title "标题" --json | python3 -c "
import json, sys
d = json.load(sys.stdin)
if d['success']:
    print(d['id'])        # add 顶层冗余快捷字段
else:
    print(d['error'])
"
```

## 顶层字段约定

| 字段 | 类型 | 出现条件 |
|------|------|----------|
| `success` | bool | 恒有 |
| `error` | string | 仅失败时（非空）；个别命令成功时也存在但为空串，见特殊语义 |
| `id` / `title` | string | 仅 `add` 成功时（冗余快捷字段，与 `note.id` / `note.title` 同值） |
| 其余 | 按命令 | 见下表 |

## 主 CLI 命令 schema

命令均支持 `--json` 或 `--format json`；`--kb <name>` 选择目标知识库。

其中 #519 新增的降级警告 `warnings[]` 元素统一形状：`{"code": "embedding_unavailable", "message": "<安装提示>", "fallback": "keyword" | "bm25_only"}`；缺语义组件的拒绝错误统一携带 `code: "embed_dependency_missing"`（`error` 含 GPU/CPU/pip 三路安装指引）。

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `init` | `success, message, name` | 平铺 | `{success, error}` |
| `add` | `success, id, title, kb, note{id,title,type,filepath,links}`（`kb` 为实际写入的注册库名，string，#584）+ 可选 `agent,session_file,agent_model`（#578）+ 可选 permanent 原型/状态字段 `subtype,status,superseded_by,deprecated_reason,as_of`（#736，仅非空/非默认 active 时输出）+ 可选 `warnings, ambiguous_links[], backfill_failures, rollback_failures, backfill_note_save_failed, vector_dimension_warning, semantic_index_warning`（#470 正文命中同名标题时 `ambiguous_links[]` 与 `warnings` 一并给出；#519 无语义组件时降级提示）+ 可选 `kb_warning`（#584：未显式指定 `--kb`/`JFOX_KB` 而落在测试库时的告警文案，string；`--json` 下 logger 被静默，仅此字段可见） | 嵌套 `note`；顶层冗余 `id`/`title` | 重复：`{success, skipped:"duplicate", duplicate{matched_id,matched_title,matched_by,score}, kb}`（`kb` 为实际目标注册库名，#584）；其余 `{success, error}` |
| `search` | `success, query, mode, include_archived, include_deprecated, kbs[], total, results[]`（每项含 `id, title, type, document, metadata{title,type,tags,...}, score, kb` 及可选 permanent 顶层与 metadata 提升字段 `subtype,status,superseded_by,deprecated_reason,as_of` #736，挂载只读库条目另含 `readonly:true` #536，多库 RRF 融合另含 `kb_score, kb_rank`；`kbs` 为参与检索的库名列表；#560 顶层 `title`/`type` 为 `metadata` 快捷提升；#534 新增 `kbs`/`kb`）+ 可选 `kb_errors{}`（部分库失败时）+ 可选 `warnings[]`（#519 单库降级或 #534 多库 `embed_unavailable`/`dimension_mismatch`/`kb_search_error`） | 列表 `results` | `{success, error}`；`--mode semantic` 且无语义服务时拒绝：`{success, code:"embed_dependency_missing", error}`（#519） |
| `status` | `success, knowledge_base{path,exists}, stats, backend{type,model,dimension,source,loaded_dtype}, embedding{local_package,daemon_running,service_available}, index_health{checked,healthy,vector_missing,vector_orphaned,bm25_missing,bm25_orphaned[,error]}`（#519 可用性块；#363 `backend.source` 取 `daemon`/`local`/`unloaded`，`unloaded` 时 `dimension` 为 `null`；#777 `backend.loaded_dtype` 为实际加载权重精度如 `"float16"`/`"bfloat16"`/`"float32"`，未加载或旧版 daemon 缺字段时为 `null`；#625 `index_health` 纯只读聚合双索引差集计数，读取降级时 `checked:"unavailable"` 且 `healthy:null`） | 嵌套四段 | `{success, error}` |
| `list` | `success, total, notes[]`（项含 `outgoing,incoming`） | 列表 `notes` | `{success, error}` |
| `show` | `success` + `id,title,type,created,updated,tags,links,backlinks,topic,filepath,content,content_body` + 可选 `source,archived,agent,session_file,agent_model`、permanent 原型/状态字段（`subtype,status,superseded_by,deprecated_reason,as_of` #736）、candidate 字段（`gem_level` 等）、溯源字段（`source_fragments` 等） | 顶层平铺 | `{success, error}` |
| `refs` | 默认：`success, notes[]`；`--search`：`success, query, matches[]`；`--note`：`success, note{id,title,type}, forward_links[], backward_links[]`（悬空项带 `dangling:true`） | 分支各异 | `{success, error}` |
| `delete` | `success, deleted, title` | 平铺 | 入链守卫：`{success, error, references{frontmatter[],body[],total}}`；其余 `{success, error}` |
| `archive` / `unarchive` | `success, archived`/`unarchived`, `title` | 平铺 | `{success, error}` |
| `deprecate` | `success, deprecated, title, status, superseded_by, deprecated_reason`（#736，仅限 permanent） | 平铺 | `{success, error}` |
| `edit` | `success, kb, note{id,title,type,filepath,links,backlinks}`（`kb` 为实际写入的注册库名，string，#584；permanent 笔记另按需附加可选 `subtype,status,superseded_by,deprecated_reason,as_of` #736）+ `links_added[], links_removed[]`（恒有，可为空数组）+ 可选 `title_changed{old,new}, warnings, ambiguous_links[], vector_dimension_warning, semantic_index_warning`（#470 正文命中同名标题时 `ambiguous_links[]` 与 `warnings` 一并给出；#519 无语义组件时；#718 向量模型/指纹失配时）+ 可选 `kb_warning`（#584：未显式指定 `--kb`/`JFOX_KB` 而落在测试库时的告警文案，string） | 嵌套 `note` | `{success, error}` |
| `query` | `success, query, semantic_results, effective_mode, results[]` + 可选 `warnings[]`（#519 降级时 `effective_mode:"keyword"`） | 列表 `results` | `{success, error}` |
| `graph` | `--stats`：`success, total_nodes, total_edges, avg_degree, isolated_nodes, clusters, top_hubs[]`；`--orphans`：`success, orphans[]`；`--note`：`success, note_id, title, related[]` | 分支各异 | `{success, error}` |
| `daily` | `success, date, total, notes[]` | 列表 `notes` | `{success, error}` |
| `inbox` | `success, total, notes[]` | 列表 `notes` | `{success, error}` |
| `suggest-links` | `success, content, total, total_suggestions, threshold, results[], suggestions[]`（#560 `results[]`/`total` 为与 `search` 同构的别名，项含 `id, title, type, score, match_type`；`jq` 请遍历 `.results[]` 或 `.suggestions[]`，勿对顶层对象用 `.[]`）+ 可选 `warnings[]`（#519 降级为关键词匹配时） | 列表 `results` / `suggestions` | `{success, error}` |
| `index <action>` | `rebuild`：`success, mode, fallback_reasons[], indexed, reused, removed, semantic_skipped, bm25_rebuilt, bm25_indexed[, backlinks_*, unresolved_links[], ambiguous_links[]]`（#693 新增 `mode` 取 `"incremental"`/`"full"`/`"skipped"`、`fallback_reasons[]` 为回退全量原因码、`reused` 为 `content_sha256` 跳过复用数、`removed` 为清理孤儿数，支持 `--force` 强制全量重置；`--backlinks` 时透传跨笔记去重后的悬空链接与同名歧义摘要，#470）+ 可选 `warnings[]`（#519 无语义服务时 `semantic_skipped:true`、`mode:"skipped"`、仅重建 BM25）；`rebuild-bm25`：`success, indexed`；`status`：`success, vector_store, bm25_indexed, last_rebuild, last_repair, last_repair_repaired, last_repair_removed, model_fingerprint{indexed_model,indexed_fingerprint,indexed_dimension,current_model,current_fingerprint,current_dimension,current_source,status,consistent,mismatch_reasons[]}`（`last_repair_repaired`/`last_repair_removed` 为上次 repair 的计数，int 或 null；#718 新增 `model_fingerprint` 展示落盘索引指纹与当前运行模型一致性）；`bm25-status`：`success, bm25_index{...}`；`verify`：`success`（语义见特殊语义说明）+ 透传字段（#616 起默认 `checked: "vector_store+bm25"`，含 `vector_healthy, bm25_total_indexed, bm25_missing_from_index[], bm25_orphaned_in_index[], bm25_healthy`，#731 起默认附带逐行向量范数体检 `vector_norms{checked, healthy, abnormal_count, nonfinite_or_zero_count, abnormal_ids[], reasons[], min_norm, median_norm, max_norm}` 并计入 `vector_healthy`，`healthy` 为双索引并集判定）；`repair`：`success, checked, noop, repaired[], removed[], failed[]{id,stage,error}, skipped_no_embedding[], duplicate_ids[], unreadable_files[], bm25_added, bm25_removed, bm25_saved`（#616 起默认 `checked: "vector_store+bm25"` 并修复纯 BM25 漂移；`bm25_added`/`bm25_removed` 为实际变更数（非提交数））+ 可选 `vector_dimension_warning, semantic_index_warning` + 失败时 `error` | 平铺 | `{success, error}`（错误分支需显式 `--json` 开启，见特殊语义说明；**例外**：`repair` 的 verify-error 与 execute-abort 分支在 `--format json` 下也输出 JSON） |
| `kb <action>` | `list`：`success, current, knowledge_bases[]`；`create/switch/use/remove/delete/rename`：`success, message`；`current/info`：`success, name, path, total_notes, by_type, created, last_used, description, is_current` | 平铺实体 | `{success, error}`（错误分支需显式 `--json` 开启，见特殊语义说明） |
| `ingest-log` | `success, repo_path, commits_extracted, imported, failed, total`（空仓库带 `message`） | 平铺计数 | `{success, error}`；缺语义组件拒绝：`{success, code:"embed_dependency_missing", error}`（#519） |
| `bulk-import` | `success, imported, failed, total`（`--json` 默认开启） | 平铺计数 | `{success, error}`；缺语义组件拒绝：`{success, code:"embed_dependency_missing", error}`（#519） |
| `check` | `success, total, issues[{file,issue,size}]`（`--links` 报告模式：`success, scope{note_source,notes_scanned,disk_notes_total,exclusions,resolution_rules,self_links_filtered}, total_references, resolved_references, dangling_targets_count, dangling_references_count, by_category, dangling_targets[{target,count,referencing_ids,category,suggested_target,suggested_target_id}]`，加 `--suggest-fix` 另附 `suggestions[]`；发现问题时退出码 1，见特殊语义说明） | 列表 `issues` / `dangling_targets` | `{success, error}` |
| `update` | `success, method, previous_version, current_version, already_latest, command, output, stderr, error`（成功时 `error` 为空串）+ dev 分支 `message` | 平铺 | 同形状 `success:false` |
| `redirect` | `success, old_id, keep_id, files_changed, frontmatter_links_updated, body_links_updated, backlinks_updated, conflicts[], unreadable_files[], errors[], verification_passed[, dry_run]` | 平铺计数 + 列表 | `{success, error, errors[], conflicts[], unreadable_files[], verification_passed}`（`error` 为首条错误 / 冲突或不可读文件计数摘要 / 验证未通过提示） |
| `config` | 无 JSON 输出（console） | — | — |
| `perf` | 无 JSON 输出（console） | — | — |
| `daemon <action>` | `status`（`--json` / `--format json`，#609 / #702 / #718 / #744 / #747 / #777）：`success, running, daemon{pid,host,port,model,dimension,device,loaded_dtype,adapter_fingerprint,started_at,managed_by,search_engine,git_sync,auto_upgrade,index_consistency}, search_engine{ready,kb,cached_kbs[],bm25_docs,chroma_count,model,dimension,requests_served}, git_sync{enabled,mount_sync_enabled,include_local_mounts,mount_interval_minutes,tick_seconds,task_running,repos{},mounts{}}, auto_upgrade{enabled,interval_hours,tick_seconds,auto_restart,allow_prerelease,failure_cooldown_hours,max_consecutive_failures,task_running,current_version,last_check_at,last_remote_version,last_action,last_ok,last_error,last_upgraded_from,last_upgraded_to,last_upgraded_at,pending_restart_version,pending_verify_version,consecutive_failures,blocked_versions{}}, index_consistency{kb,indexed_model,indexed_fingerprint,indexed_dimension,status,consistent,mismatch_reasons[][,config_drift]}`（`loaded_dtype` 为 daemon 实际加载精度，旧版 daemon 缺字段时为 `null`，#777；`managed_by` 为只读托管标识，取值 `"systemd:<unit>"` 或 `"process"`，#744；`cached_kbs` 为多库常驻池当前已加载库列表，#534；`search_engine`、`git_sync`、`auto_upgrade` 与 `index_consistency` 顶层与 `daemon` 内同值；daemon 未运行时 `running:false`、`daemon`/`search_engine`/`git_sync`/`auto_upgrade`/`index_consistency` 均为 `null`；旧版 daemon 无对应路由或字段时亦降级为 `null`）；`start`/`stop`/`restart`：无 JSON 输出（console） | 嵌套两层 | 意外异常为 console 文本 + 退出码 1（无 JSON error 分支） |
| `model download` | `model, success, cache_dir, instructions` | 平铺 | `{success:false, error}`（意外异常也保证 JSON） |

## 子应用命令 schema

### mount（#536）

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `mount add <name> <source> --json` | `success, mount{name,path,readonly,mount_type,mount_source,mount_branch,mount_include[],mount_exclude[],searchable,owner,last_synced,last_commit,indexed_notes,cache_dir}` + 可选 `sync{name,strategy,pulled,commit,added,updated,removed,relocated,unchanged,skipped_non_notes,semantic_skipped,semantic_pending_count,warnings[],errors[],synced_at}` | 嵌套 `mount` / `sync` | `{success, error[, code]}` |
| `mount list --json` | `success, total, mounts[]` | 列表 `mounts` | `{success, error}` |
| `mount info <name> --json` | `success, mount{...}` | 嵌套 `mount` | `{success, error}` |
| `mount sync [name\|--all] --json` | `success, synced[]` + 可选 `errors{}` | 列表 `synced` | `{success, error}` / `{success:false, error, synced[], errors{}}` |
| `mount remove <name> --json` | `success, removed, cache_removed, source_preserved` | 平铺 | `{success, error}` |

### git-sync（#702）

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `git-sync status --json` | `success, enabled, mount_sync_enabled, include_local_mounts, mount_interval_minutes, tick_seconds, task_running, repos{<kb>{enabled,interval_minutes,debounce_seconds,remote,branch,allowed_paths[],max_file_size_mb,last_sync_at,last_attempt_at,last_ok,last_error,error_code,last_commit,last_action,consecutive_failures}}, mounts{<name>{enabled,override,interval_minutes,pull,last_sync_at,last_attempt_at,last_ok,last_error,last_commit,last_action,strategy,added,updated,removed,semantic_skipped,semantic_pending_count,warnings[],consecutive_failures}}`（`mounts.<name>.last_action` 在跳过语义索引且 `semantic_pending_count > 0` 时为 `"degraded"`，#755） | 嵌套 `repos` / `mounts` | `{success, error}` |
| `git-sync enable <kb> --json` | `success, kb, enabled, repo{...}, restart_hint` | 嵌套 `repo` | `{success, error[, code]}` |
| `git-sync disable [kb\|--all] --json` | 单库：`success, kb, enabled`；全局：`success, enabled, scope` | 平铺 | `{success, error}` |
| `git-sync run [--kb <kb>\|--mounts\|--all] --json` | `success, publish[], mounts[]`（`mounts[]` 含 `semantic_skipped, semantic_pending_count` 及 `action: synced\|degraded\|skipped_locked\|error`，#755） | 列表 `publish` / `mounts` | `{success:false, error, publish[], mounts[]}` / `{success:false, error[, code]}` |
| `git-sync mount enable/disable --json` | `success, mount_sync{enabled,interval_minutes,include_local_mounts,overrides{}}`（enable 另含 `restart_hint`） | 嵌套 `mount_sync` | `{success, error}` |

### template

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `template list --format json` | `success, builtin[], custom[]`（项含 `name,description,note_type[,subtype]`） | 列表 | `{success, error}` |
| `template show <name>` | `success, name, description, note_type, title_format, content, tags, is_builtin[, subtype]` | 顶层平铺 | `{success, error}` |
| `template create ...` | `success, template{name,description,note_type[,subtype]}` | 嵌套 `template` | `{success, error}` |
| `template remove <name>` | `success, deleted` | 平铺 | `{success, error}` |
| `template edit` | 无 JSON 输出（console） | — | — |

### fragments

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `fragments list --format json` | `success, fragments[], total`（行含 `fragment_id,session_id,fragment_type,source_event,timestamp,content,metadata_json`） | 列表 `fragments` | `{success, error}` |
| `fragments show <id>` | `success` + 上述 7 键平铺 | 顶层平铺 | `{success, error}` |

### prompts

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `prompts list` | `success, items[]` | 列表 `items` | `{success, error}` |
| `prompts show <id>` | `success` + 行平铺 + `judgment` | 顶层平铺 | `{success, error}` |
| `prompts status` | `success, total_prompts, unjudged, processing, failed, succeeded, pending_disposition, active_unresolved, spool_pending` | 平铺统计 | — |
| `prompts drain` | `success, imported, duplicates, remaining, ...` | 平铺 | spool 溢出：`{success:false, error, ...}` + 退出码 1 |
| `prompts backfill` | `success, found, imported, skipped` | 平铺计数 | 失败为未捕获异常：非零退出码 + traceback，无 JSON 输出（已知例外，后续收敛） |
| `prompts judge` | `success, total, succeeded, failed, batches, items[]` | 平铺 + 列表 | 失败为未捕获异常：非零退出码 + traceback，无 JSON 输出（已知例外，后续收敛） |
| `prompts config` | `success, capture{...}, judge{...}`（`--set` 成功输出为 console，见特殊语义说明） | 嵌套两段 | `{success, error}` |
| `prompts promote/unresolved/resolve-unresolved/ignore/retry <id>` | 成功无 JSON 输出（console 确认文本） | — | `{success, error}` |

### candidates

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `candidates list --format json` | `success, candidates[], total` | 列表 `candidates` | `{success, error}` |
| `candidates show <id>` | `success` + `Note.to_dict()` 平铺（`content` 为全文） | 顶层平铺 | `{success, error}` |
| `candidates promote/reject <id>` | `{promoted`/`rejected`, `success}`（`success` 为操作结果布尔，见特殊语义说明）；promote 另带 `kb`（实际写入的注册库名，string，#584），reject 不带 | 平铺 | 正常失败无 `error` 键（已知例外）；异常失败 `{success:false, error}`（promote 分支另带 `kb`） |

### bookshelf

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `bookshelf add ...` | `success, slug, title, page_count, path`（`--reconcile` 时另带 `reconciled:true`；检测到漂移或校验告警时另带 `warning`，漂移时含 `drift`） | 平铺 | `{success, error}` |
| `bookshelf list` | `success, books[], total` | 列表 `books` | `{success, error}` |
| `bookshelf show <slug>` | `success` + `BookMeta.to_dict()` 平铺 + `path, pages[]` | 顶层平铺 | `{success, error}` |
| `bookshelf show <slug> --page N` | `success, slug, page, content` | 平铺 | `{success, error}` |
| `bookshelf fix <slug>` | `success, slug, old_page_count, new_page_count, old_manifest_page_count, old_manifest_pages_len, changed` | 平铺 | `{success, error}` |
| `bookshelf remove <slug>` | `success, slug, removed`（用户取消时 `removed:false`，仍 `success:true`） | 平铺 | `{success, error}` |

### auto-summary

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `auto-summary status` | `success, config, ledger_file, ledger_stats, progress{total_scannable, succeeded, skipped, pending, failed, retryable, percentage, in_schedule_window}` | 嵌套多段 | — |
| `auto-summary enable/disable` | `success, message` | 平铺 | `{success, error}` |
| `auto-summary scan` | `success, pending[{session_id,project,size_bytes,mtime,age_minutes}]` | 列表 `pending` | — |
| `auto-summary run` | `success, succeeded, scanned, processed, skipped, failed, items[]`（`succeeded` 为 int 计数，见特殊语义说明） | 平铺 + 列表 | — |
| `auto-summary forget <id>` | `success, removed` | 平铺 | 多命中：`{success:false, error, matches[]}` |
| `auto-summary prune` | `success, pruned, older_than_days` | 平铺 | `{success, error}` |

### backup

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `backup status` | `success, enabled, schedule_time, retain, backup_root, last_run, last_ok` | 平铺 | — |
| `backup list` | `success, items[]`（项含 `archive,size,ok`） | 列表 `items` | — |
| `backup verify <snapshot>` | `success, snapshot, ok`（`success` 与 `ok` 同值，`ok` 为兼容保留） | 平铺 | `{success:false, snapshot, ok:false, error}` + 退出码 1 |
| `backup enable/disable/run/restore` | 无 JSON 输出（console） | — | — |

### moc

`moc` 全部命令（`diagnose / create / update / assign / add-member / remove-member`）均带顶层 `success`：成功均为 `success` + 各自业务字段（`diagnose` 含 `coverage{...}, resolution_sweep[](resolution, cluster_count, max_cluster_size, orphan_count, stability_ari), suggest{resolution, k, min_sim_percentile, link_weight, clusters[]}, orphans{...}`；`create` 含 `resolution, k, min_sim_percentile, link_weight, cluster{...}, draft{...}, created`；`update` 含 `updates[], applied`；`assign` 含 `kb, mode, target{...}, decision, unavailable_reason, recommended_moc{...}|null, margin, candidates[], params{...}, stats{...}, warnings[]`；`add-member/remove-member` 平铺操作结果），失败（含传入已移除的 `--threshold` / `--thresholds` / `--suggest-threshold` 迁移报错）为 `{success: false, error}` + 退出码 1。其中 `moc assign` 的 `decision` 取值 `auto_mount` / `suggest` / `none` / `unavailable`；信号缺失（向量库为空、daemon 不可用、维度或模型指纹失配）时返回 `success:true, decision:"unavailable"` 与非空 `unavailable_reason` 且退出码 0（与 `similarity check` 一致，调用方按 fail-closed 跳过自动挂载）；仅参数非法、文件不可读、目标笔记不存在/已归档/非 permanent 或向量损坏时输出 `{success:false, error}` 并退出码 1。

### similarity

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `similarity stats --json` | `success, kb, model, dimension, note_count, sampled, baseline{...}\|null, policy{pass_below,gray_below}, policy_source, cached, computed_at, unavailable_reason` | 平铺 + `baseline` 嵌套 | `{success, error}` + 退出码 1 |
| `similarity check --json` | `success, kb, candidate{title,chars}, top1{...}\|null, matches[], baseline{...}, policy{pass_below,gray_below}, policy_source, verdict, unavailable_reason, warnings[]` | 平铺 + `top1`/`matches` | 输入错误 `{success, error}` + 退出码 1 |

`similarity stats` 的 `baseline` 在空库（permanent < 30 或无向量库）时为 `null`，`unavailable_reason` 给出原因；命令本身仍 `success:true`。`similarity check` 的 `verdict` 取值 `new` / `gray` / `covered` / `unavailable`；`unavailable` 表示信号缺失（空库、daemon 不可用、维度或模型指纹不匹配等），命令本身仍 `success:true` 且退出码 0，调用方按 fail-closed 降人工。`baseline` 字段含 `p50,p75,p90,p95,p99,note_count,sampled`；`top1`/`matches` 项含 `id,title,score,percentile`。`policy` 默认按向量维度解析（512 维及未校准维度 `20/90`、1024 维 `bge-m3` `45/90`），并支持 `~/.zk_config.json` `similarity` 全局/按模型（`model_overrides`）/按库（`overrides`）覆写与 CLI `--pass-below`/`--gray-below` 临时覆写；`policy_source` 标记生效来源（`default` / `dimension_default` / `global_config` / `model_config` / `kb_config` / `cli`）。

### eval（#719 / #720 / #721）

| 命令 | 成功顶层字段 | 实体位置 | 失败形状 |
|------|--------------|----------|----------|
| `eval bench --json` | `success, schema_version, eval_schema_version, generated_at, hardware_profile, device_requested, cpu_threads, top_k, rrf_k, distance_threshold, corpus{id,sha256,note_count}, golden{sha256,query_count}, baseline_source, baseline_model, shared_bm25_seconds, shared_bm25{...}, bm25_blindspot_query_ids[], thresholds{...}, overall_verdict, exit_code, recommended_model, candidates[], warnings[], cleanup_summary{...}` | 列表 `candidates` | `{success, error}` + 退出码 1 |
| `eval radar-discover --json` | `success, schema_version, eval_schema_version, generated_at, hardware_profile, limits{hardware_profile,max_params_b,max_weight_gb}, snapshot_hash, ledger_path, ledger_saved, offline, summary{discovered_total,candidates_count,skipped_count,filtered_count,source_errors_count}, candidates[], skipped[], filtered[], model_meta{models}, source_errors[], warnings[]` | 列表 `candidates` / `skipped` / `filtered` | `{success, error}` + 退出码 1 |
| `eval radar-ledger list --json` | `success, schema_version, ledger_path, updated_at, entries_count, human_decisions_count, entries[], human_decisions[]` | 列表 `entries` / `human_decisions` | `{success, error}` + 退出码 1 |
| `eval radar-ledger record --json` | `success, ledger_path, recorded_count, recorded[]` | 列表 `recorded` | `{success, error}` + 退出码 1 |
| `eval radar-ledger decide --json` | `success, ledger_path, action, decision\|null` | 对象 `decision` | `{success, error}` + 退出码 1 |
| `eval radar-run --json` | `success, schema_version, eval_schema_version, generated_at, status, exit_code, partial_failure, hardware_profile, baseline_model, snapshot_hash, repo, dry_run, ledger_path, archive_dir, discover_summary{...}, evaluated[], proposals[], errors[], warnings[]` | 列表 `evaluated` / `proposals` | `{success, error}` + 退出码 1 |

`eval bench` 的 `overall_verdict` 取值 `keep_current`（退出码 `0`）/ `recommend_switch`（退出码 `10`）/ `needs_manual_review`（退出码 `20`）/ `incompatible`（退出码 `30`），上述四种业务判定下命令均产出完整报告且顶层 `success:true`；仅参数错误、缺失文件或致命异常时输出 `{success:false, error}` 并退出码 `1`（详见特殊语义说明第 11 条）。每条候选记录含 `quality{semantic,hybrid}`、`performance{cold_start_seconds,query_latency_p50_ms,query_latency_p95_ms,index_build_seconds,index_notes_per_second,est_rebuild_current_seconds,est_rebuild_4000_seconds,peak_rss_mb,peak_vram_mb}`、`similarity{p50,p75,p90,p95,p99,note_count,sampled,note_type_scope,dimension,default_pass_below,calibration_note}`、`compliance{license,license_source,gated,requires_trust_remote_code,dtype,max_seq_length,profile_source,used_auto_probe,adapter_fingerprint,dimension,device,revision_sha}`、`bm25_attribution{...}`、`bm25_blindspot{...}` 与 `decision{verdict,exit_code,reasons[],checks{},deltas{}}`。

`eval radar-discover` 输出新增待测候选 `candidates[]`、账本去重/人工否决跳过项 `skipped[]`、准入预检拦截项 `filtered[]`、可直接喂给 `jfox eval bench --model-meta` 的 `model_meta{models}` 以及单源降级错误 `source_errors[]`。外部网络源超时或异常时自动降级继续处理其余源与本地手工清单，顶层保持 `success:true`；仅配置/参数非法或账本文件损坏时返回 `{success:false, error}` 并退出码 `1`。

`eval radar-run` 串联月度发现、逐候选隔离实测、归档回写与幂等提案提交：`status` 取值 `no_new_candidates` / `completed` / `completed_with_errors` / `failed`。无新候选时静默返回 `success:true` 且退出码 `0`；单模型失败隔离不中断后续候选（若指定 `--fail-on-partial-error` 则在存在错误时以 `success:false` + 退出码 `1` 告警）；`--dry-run` 完整输出归档与提案正文预览而不调用 `gh issue create`。

## 特殊语义说明

以下行为是**有意设计**，调用方按此理解：

1. **`check` 报告语义**：`check --json`（含 `check --links --json`）发现问题时输出 `success:true`（命令本身执行成功、报告有效）+ 非空 `issues[]` / `dangling_targets[]`，同时退出码 1。分流以 `success` 为准；列表非空表示「检查发现了待处理问题」。
2. **`auto-summary run` 计数语义**：顶层 `success:true` 表示本轮调度执行完成并产出报告；单条会话的处理结果看 `succeeded`（int 计数）、`failed`、`items[]`。`success:true` 不代表所有条目都成功。
3. **`index verify` 的 `success`**：表示「校验过程本身无执行错误」（如目录不可读）；索引数据是否健康看透传的 `healthy` 字段。`success:true, healthy:false` = 命令成功执行且发现数据不一致。
4. **`backup verify` 的 `success` 与 `ok`**：同值。`ok` 是本轮统一前的原始字段，为兼容保留；新代码请读 `success`。
5. **`kb` 错误分支的触发条件**：`kb` 的错误 JSON 由 `--json` 标志（`json_output`）触发；仅 `--format json` 不带 `--json` 时错误走 console 文本。这是全库 `json_output` 快捷方式约定的一部分。
6. **`index repair` 的错误分支例外**：其余 `index` 动作的错误 JSON 由 `--json` 标志触发；`repair` 的 verify-error（目录不可读等）与 execute-abort（`repair aborted: …`）分支在 `--format json` 不带 `--json` 时同样输出 `{success:false, error}` 并 exit 1。`repair` 内部部分失败（`failed[]` 非空或 `bm25_saved:false`）走正常 JSON 输出，顶层 `success:false` 且 `error` 非空，退出码 1。
7. **`prompts config --set` 成功输出**：仅 console 确认文本，无 JSON 成功形状（失败时有 `{success, error}`）。
8. **`prompts` 动作命令成功无 JSON**：`promote` 等五个动作命令成功时只输出 console 确认文本（历史行为，未纳入本轮统一范围）。
9. **`candidates promote/reject` 正常失败无 `error` 键**：service 层拒绝（如校验不通过）返回 `{promoted:false, success:false, kb}`（promote，#584 起；reject 为 `{rejected:false, success:false}` 无 `kb`）而无 `error`；仅异常失败带 `error`。已知例外，后续版本收敛。
10. **`update` 成功时的 `error` 键**：恒存在但成功时为空字符串 `""`——判断成败请以 `success` 布尔为准，勿以 `error` 是否为 `null` 判断。
11. **`eval bench` 的巡检退出码与 `success` 语义（#719）**：`eval bench --json` 只要评测流程本身正常完成并产出完整报告，顶层恒为 `success:true`，同时通过非碰撞退出码区分 4 种业务判定：`0` = `keep_current`（常态维持当前模型）、`10` = `recommend_switch`（建议切换模型）、`20` = `needs_manual_review`（未标注率过高、延迟超 `2.5×` 性价比待权衡、Auto-Probe、未知许可或外部基线漂移）、`30` = `incompatible`（协议不合规、门控、超时、OOM 或运行失败）；仅命令级致命错误返回 `{success:false, error}` + 退出码 `1`。

## 统一引入的破坏性变更

本轮统一引入的破坏性变更（#502 批次为低频管理命令，已随 1.15.0 发布并在 CHANGELOG 登记；#363 的 `status` 是常用只读命令，破坏性变更随下一 minor 发布时在 CHANGELOG 登记）：

| 命令 | 变更前 | 变更后 |
|------|--------|--------|
| `backup list` | 裸 JSON 数组 `[...]` | `{success, items:[...]}`（原 `[0]` 索引改为 `.items[0]`） |
| `prompts list` | 裸 JSON 数组 `[...]` | `{success, items:[...]}` |
| `auto-summary run` | 顶层 `success` 为 int 计数 | `success` 变布尔（命令完成即 `true`）；计数改名 `succeeded` |
| `auto-summary status` | `progress.success` 为 int 计数 | 改名 `progress.succeeded` |
| `status` | `backend.dimension` 恒为 int（未加载时伪造默认 512） | `backend.dimension` 可为 `null`（当 `backend.source="unloaded"`）；新增 `backend.source` 字段 |

其余全部变更为纯增量（新增 `success` 字段或错误分支补 JSON 输出），不影响既有解析。
