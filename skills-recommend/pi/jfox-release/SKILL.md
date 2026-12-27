---
name: jfox-release
description: |
  Release a new version of jfox. Bumps version, generates CHANGELOG,
  creates PR and GitHub Release.
  Triggers on: "发版", "release", "bump version", "发布版本", "new version",
  "版本发布".
---

# Release Skill

将 jfox 发版流程收口至确定性编排脚本 `scripts/release.py`（#734），支持在临时隔离 worktree 中完成版本号 bump、清理 `## [Unreleased]` 残留、本地校验、纯发版 PR 快速 CI（自动跳过耗时 `test-fast`，仅跑 ~25 秒 `lint` + `quality-gate`）、自动合并、合并后 `verify` 防并发漏项与锁定 `--target <merge_sha>` 创建 GitHub Release（自动触发 PyPI OIDC 发布）。

## 用法

```text
/skill:jfox-release                # 等价 auto（存在 feat/fix/perf 时升 patch，否则安静跳过）
/skill:jfox-release patch          # 手动升 patch: 1.24.0 → 1.24.1
/skill:jfox-release minor          # 手动升 minor: 1.24.0 → 1.25.0
/skill:jfox-release major          # 手动升 major: 1.24.0 → 2.0.0
/skill:jfox-release 1.25.0         # 指定具体版本号
```

> 应急不占会话触发：可在终端直接运行 `uv run python scripts/release.py run --bump minor`，或通过本机 Zima PJob `zima pjob run jfox-release --set-var=bump=minor` 一键触发。

## 执行流程

严格按以下两步执行，不在会话中手工拼接 git/PR/Release 命令。

### Step 1: 只读预览并等待确认

先以 `--dry-run` 预览本次发版计划（该命令先 fetch `origin/main` 与 tags，不修改任何主仓文件或分支）：

```bash
uv run python scripts/release.py run --bump <auto|patch|minor|major|X.Y.Z> --dry-run
```

解析 stdout 的 JSON 输出：

- 若 `status == "skipped"`：向用户如实报告跳过原因（例如 `no_releasable_commits`），结束流程。
- 若 `status == "dry_run"`：向用户展示：

```text
📦 Release 预览:
  当前版本: {current_version}
  新版本号: {new_version}
  基线 Tag: {last_tag}
  变更摘要: {changelog_summary}

CHANGELOG 预览:
{changelog_preview}

将修改的文件（在临时隔离 worktree 中）:
  - pyproject.toml
  - jfox/__init__.py
  - uv.lock
  - CHANGELOG.md
```

**必须等待用户明确确认后才进入 Step 2。** 如果用户拒绝或要求调整版本号，停止流程。

### Step 2: 执行确定性全链路发版

获得确认后运行正式命令：

```bash
uv run python scripts/release.py run --bump <auto|patch|minor|major|X.Y.Z>
```

该命令自动完成：

1. 在临时隔离 worktree 更新 `pyproject.toml`、`jfox/__init__.py`、`uv.lock` 与 `CHANGELOG.md`（并自动清理残留 `## [Unreleased]`）。
2. 本地执行 `ruff`、`black`、`markdownlint-cli2` 与 `uv build` 校验。
3. 推送 `chore/bump-version-{new_version}`、创建 PR、等待 CI 快速通道（`detect-release-only` + `lint` + `quality-gate`）绿灯后 squash 合并并删分支。
4. 拉取合并后的精确 `mergeCommit` SHA 执行 `verify` 防并发抢跑漏项，校验通过后以 `--target <merge_sha>` 创建 GitHub Release（杜绝孤儿 tag），并等待 `.github/workflows/publish.yml` 推送 PyPI。
5. 清理临时 worktree 与临时本地分支，输出最终结构化 JSON 摘要。

## 失败与恢复处理

- **`verify` 报 `missing`（并发 PR 抢跑）**：脚本会 fail-closed 停在创建 Release 之前。先开 `docs(changelog)` PR 将缺失的 `(#NNN)` 补入 `CHANGELOG.md` 顶段（遵守 MD022/MD032 空行规则），合并到 `main` 后执行 `uv run python scripts/release.py verify --ref origin/main --version <X.Y.Z>` 返回 `ok: true`，再手动 `gh release create v<X.Y.Z> --target <new_main_sha>`。
- **其他任意阶段失败**：脚本自动清理临时 worktree 并返回 `{"ok": false, "error": "..."}` 与非零退出码，向用户原文汇报错误即可，不得使用 `--no-verify` 绕过检查。
