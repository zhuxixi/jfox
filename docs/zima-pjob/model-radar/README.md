# JFox 月度模型巡检 Zima PJob 运维指南（`#721` / Epic `#723`）

本目录提供一套与普通用户 `jfox-cli` 安装包解耦的 **Zima PJob 月度模型巡检配置模板**，用于在独立测试服务器上按月自动发现社区新开源嵌入模型、在冻结真实笔记快照上隔离实测，并仅在达标或高潜待补标时向 `zhuxixi/jfox` 幂等提交升级提案 Issue。

## 文件清单

下表列出本目录的模板文件与用途：

| 文件 | 用途 |
| :--- | :--- |
| `pjob.yaml` | `zima.io/v1` `PJob` 配置模板（含 `workDir`、`timeout`、`CUDA_VISIBLE_DEVICES`、`HF_ENDPOINT` 与独立账本路径） |
| `workflow.yaml` | `zima.io/v1` `Workflow` Jinja2 模板（封装 `jfox eval radar-run` 调用与人机红线约束） |
| `agent.yaml` | `zima.io/v1` `Agent` 最小配置模板（默认 `pi`，可按本机环境替换为 `claude` / `agy` / `kimi`） |
| `monthly-cron.example` | OS `crontab`、直接无头 CLI 与 `systemd timer` 三种月度定时触发样例（含 `flock` 防重入） |

## 1. 部署前置要求

1. **硬件与服务隔离**：强烈建议部署在独立测试服务器（或独立非生产 GPU 卡，通过 `CUDA_VISIBLE_DEVICES` 指定），避免与日常生产 `jfox daemon` 争抢显存与磁盘 I/O。
2. **冻结快照与 Golden Set**：按 `docs/retrieval-eval.md` 在测试机本地准备只读冻结语料快照与通过 `validate` 的 `golden_set.yaml`（私有笔记严禁提交到公开仓库）。
3. **GitHub CLI 鉴权与标签准备**：确保运行账号已执行 `gh auth login`（或配置具备 `issues:write` 权限的 `GH_TOKEN`），以支持查询历史提案与创建新提案 Issue。建议预先在目标仓库创建 `model-radar` 标签（`gh label create model-radar --repo zhuxixi/jfox --color 0E8A16 --description "Automated monthly model radar proposal"`）；若仓库尚未建该标签，`GhCliIssueClient` 会预检并自动跳过缺失标签完成 Issue 创建，同时在 `warnings` 中提示。
4. **目录准备**：创建专用运行目录（如 `/var/lib/jfox-eval/{reports,logs}`），切勿把账本或归档目录指向 `~/.zettelkasten`。

## 2. 导入 Zima PJob 并执行 `--dry-run` 预演

将模板按实际路径调整后导入 Zima（或复制到 `$ZIMA_HOME` 对应配置目录）：

```bash
# 首次务必使用 dry_run=true 完整预演（不向 GitHub 创建 Issue、默认不改写账本）
zima pjob run jfox-model-radar-monthly --set-var=dry_run=true

# 查看运行态与历史执行日志
zima pjob ps
zima pjob history jfox-model-radar-monthly
```

也可在测试机直接运行无头 CLI 做离线或联网预演：

```bash
uv run jfox eval radar-run \
  --golden /var/lib/jfox-eval/golden_set.yaml \
  --hardware-profile gpu \
  --archive-dir /var/lib/jfox-eval/reports/dry-run-preview \
  --dry-run \
  --check-github-in-dry-run \
  --json
```

## 3. 核心运维策略

### 3.1 无新模型静默退出

当 `radar-discover` 经过准入过滤与五维历史账本防重测后没有待测新候选时，`jfox eval radar-run` 会跳过 `eval bench` 与 GitHub 查询，仅归档一条 `status="no_new_candidates"` 摘要并以退出码 `0` 静默退出，不产生任何噪音 Issue 或告警。

### 3.2 单模型失败不中断与告警策略

巡检对本月候选**逐个**拉起隔离 `jfox eval bench` 子进程：

- 单个候选遇到下载超时、OOM、崩溃或架构不兼容时，仅记入 `errors[]` 与对应归档记录，立即继续评测剩余候选；
- 每个候选实测完成后立刻原子写回 `model_radar_ledger.json` 并落盘报告，中途断电重跑可天然跳过已完成模型；
- 模板默认开启 `--fail-on-partial-error`：只要存在单模型异常或 GitHub 提案接口失败，全部流程跑完后返回退出码 `1`，便于 Zima PJob / Cron 触发失败告警；若仅希望全失败才告警，移除该标志即可。

### 3.3 缓存清理策略

模板默认开启 `--cleanup-unselected-cache`，沿用 `#719` 的 4 重防误删护栏：

- 每测完一个候选，仅清理**本轮新下载**且最终判定为 `keep_current` / `incompatible` 的精确单模型缓存目录；
- 运行前已存在的缓存、对照基线模型、当前库生产配置模型以及 `recommend_switch` / `needs_manual_review` 候选的权重缓存均永久保留。

### 3.4 幂等去重与 `wontfix` 闭环处置

每条自动提交的提案 Issue 正文末尾均附带隐藏标记 `<!-- jfox-model-radar-meta: {...} -->`：

- 同一 `(model_id, hardware_profile)` 已有 Open 提案时自动跳过；
- 若人工评估后决定**不切换**当前版本，请给该提案贴上 `wontfix` 标签并关闭：下月巡检若再次遇到同一 revision，会自动识别远端 `wontfix`、跳过创建，并将该否决同步回写本地 `model_radar_ledger.json`；
- 当上游模型发布**新 `revision_sha`** 时，旧 revision 的 `wontfix` 不阻断新版本，系统自动重新评测并在新提案正文中引用历史 `wontfix` Issue 编号供人工对照。

### 3.5 人机边界红线

月度巡检系统严格止步于「**隔离实测 + 归档证据 + 提交提案 Issue**」，绝不自动修改 `jfox/embedding_backend.py` 默认模型常量、绝不自动发起 PR、绝不写入线上 `~/.zettelkasten` 或重启常驻 `jfox daemon`。所有默认值切换均由人工审阅证据包后拍板执行。
