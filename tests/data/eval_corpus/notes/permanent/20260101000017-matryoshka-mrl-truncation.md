---
id: '20260101000017'
title: Matryoshka Representation Learning 维度截断与存储加速
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, mrl, performance]
links: []
backlinks: []
---

支持 Matryoshka Representation Learning（MRL）的嵌入模型把最重要语义信息集中在向量前部维度，允许在推理或建索引时通过 truncate_dim 将 1024 维向量安全截断至 512 维或 256 维并重新 L2 归一化。截断后可在几乎不损失检索精度的情况下减半 ChromaDB 磁盘占用与距离计算耗时，但改变 truncate_dim 等价于切换向量空间，必须同步计入适配指纹。
