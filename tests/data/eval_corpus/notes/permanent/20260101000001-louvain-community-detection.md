---
id: '20260101000001'
title: Louvain 社区发现算法与互为近邻图聚类原理
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [graph, moc, clustering]
links: []
backlinks: []
---

在知识图谱密度诊断中，直接按固定相似度阈值建边容易在稠密区产生巨型连通分量。采用互为近邻图（mutual-kNN，默认 k=15）构建稀疏无向加权图，再运行带权 Louvain 社区发现算法（固定随机种子 seed=42、可调分辨率 resolution=1.0），可以稳定识别主题紧密的子簇。Louvain 通过两阶段局部移动与图凝聚最大化模块度，适合百篇到数千篇永久笔记的结构化分组。
