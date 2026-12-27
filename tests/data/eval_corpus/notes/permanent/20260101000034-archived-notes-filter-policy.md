---
id: '20260101000034'
title: 归档笔记默认排除策略与历史回溯查询
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [archive, search, workflow]
links: []
backlinks: []
---

过时的方案草稿和已淘汰配置直接物理删除可能丢失历史上下文，但留在默认检索结果里又会干扰当下决策。通过 frontmatter 标记 archived: true 将旧笔记软归档后，默认搜索与防重自动过滤已归档条目（在检索层按 5 倍过采样补偿过滤损耗），仅当用户显式传入 --include-archived 时才纳入历史回溯。
