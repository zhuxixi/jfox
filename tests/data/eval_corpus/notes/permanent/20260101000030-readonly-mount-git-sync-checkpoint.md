---
id: '20260101000030'
title: 只读挂载外部 Git 知识库：源仓零写入与中断检查点自愈
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [mount, git, safety]
links: []
backlinks: []
---

挂载团队共享 Git 文档仓库时，必须坚守源仓绝对零写入契约，所有向量、BM25 与状态缓存统一隔离在独立 .mounts 缓存目录中。日常同步优先通过 git diff 精确增量更新；执行 --full 全量清空重建前，需先把待同步文件清单落盘为 semantic_pending 检查点，万一中途崩溃中断，下次常规增量同步也能自动补齐所有缺失向量。
