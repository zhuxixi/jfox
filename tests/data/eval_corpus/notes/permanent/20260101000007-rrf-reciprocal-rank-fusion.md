---
id: '20260101000007'
title: RRF 倒数排名融合算法与 k 常数取舍
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [search, rrf, ranking]
links: []
backlinks: []
---

混合检索需要把语义向量路与 BM25 关键词路的结果合并为统一排序，但两路原始分数分布与量纲完全不同。RRF（Reciprocal Rank Fusion）仅依赖各路排名位置计算融合分：score = sum(1 / (k + rank))，默认常数 k=60。RRF 无需拟合分数校准参数，既能保留两路同时命中的高共识结果，又能避免单路极端高分霸榜。
