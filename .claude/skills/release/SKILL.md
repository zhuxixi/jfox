---
name: release
description: Release a new version of jfox. Bumps version, generates CHANGELOG, creates PR and GitHub Release. Triggers on "发版", "release", "bump version", "发布版本".
---

# Release Skill

本技能已统一委托仓库正式确定性脚本 `scripts/release.py`（#734），全程在临时隔离 worktree 中完成改版、本地校验、纯发版 PR 快速 CI、squash 合并、合并后 `verify` 与锁定 `--target <merge_sha>` 创建 Release。

## 用法

```text
/release                # auto（有 feat/fix/perf 时升 patch，否则安静跳过）
/release patch          # 手动升 patch
/release minor          # 手动升 minor
/release major          # 手动升 major
/release 1.25.0         # 指定具体版本号
```

## 执行步骤

1. **只读预览并等待确认**：

   ```bash
   uv run python scripts/release.py run --bump <auto|patch|minor|major|X.Y.Z> --dry-run
   ```

   向用户展示 `current_version`、`new_version`、`changelog_summary` 与 `changelog_preview`；若 `status == "skipped"` 直接说明跳过原因。

2. **获得用户确认后执行端到端闭环**：

   ```bash
   uv run python scripts/release.py run --bump <auto|patch|minor|major|X.Y.Z>
   ```

   脚本自动完成临时 worktree 改版、本地 lint/build、PR 与快速 CI 等待、squash 合并、`mergeCommit` SHA `verify` 校验与 `gh release create --target <merge_sha>`，最后返回结构化 JSON 结果。

## 注意事项

- 绝不使用 `--no-verify`；绝不在主仓库工作区直接切分支。
- 若 `verify` 因合并窗口并发 PR 报错，补 `docs(changelog)` PR 合并并通过 `uv run python scripts/release.py verify --ref origin/main --version <X.Y.Z>` 后再创建 Release。
