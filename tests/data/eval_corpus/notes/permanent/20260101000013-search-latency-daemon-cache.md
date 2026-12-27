---
id: '20260101000013'
title: 检索延迟优化：守护进程常驻引擎与多库 LRU 缓存
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [search, performance, daemon]
links: []
backlinks: []
---

命令行每次冷启动都重新加载几百兆的嵌入模型与 ChromaDB 句柄，会让单次搜索耗时从几十毫秒暴涨到数秒。将嵌入模型与多知识库检索引擎常驻到本地 HTTP 守护进程，并使用独立 LRU 缓存池（默认上限 8 个库）复用已热加载的向量与 BM25 实例，可以把常见查询的端到端检索速度优化到 100 毫秒以内。
