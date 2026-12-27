---
id: '20260101000004'
title: 聚类稳定性指标 ARI 与分辨率网格搜索
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [moc, clustering, metrics]
links: []
backlinks: []
---

调整 Louvain 社区发现的 resolution 参数时，单一随机种子的模块度不足以判断分组是否稳健。可以在 resolution 网格（如 1.0 到 3.0）上固定多组随机种子重复聚类，并使用纯 NumPy 实现的 Adjusted Rand Index（ARI）衡量不同种子划分结果的一致性。同时设置单簇上限护栏（如 max-size=150），防止过大社区失去导航价值。
