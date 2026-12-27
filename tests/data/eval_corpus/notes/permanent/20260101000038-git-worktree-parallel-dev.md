---
id: '20260101000038'
title: git worktree 隔离多分支并行开发与主分支保护流程
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [git, workflow, engineering]
links: []
backlinks: []
---

使用 git worktree add .worktrees/issue-N-slug -b issue-N-slug main 可以为每个研发任务创建独立工作目录与分支，同时共享同一底层对象库。所有文件编辑、单测和提交都在 worktree 内部完成，主仓库目录始终停留在干净的 main 分支上；多个 Agent 或并行修复任务互不踩踏，PR 合并后再执行 worktree remove 干净回收。
