---
id: '20260101000018'
title: 同维度切换嵌入模型的静默污染与索引模型指纹防护
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, index, safety]
links: []
backlinks: []
---

当旧模型与新模型输出完全相同的向量维度（例如同为 1024 维）时，ChromaDB 仅检查向量长度无法察觉模型已更换，新写入的笔记向量会静默混入旧向量空间，导致语义检索和相似度计算彻底失真。解决方案是在 .zk/index_state.json 中持久化 embedding_model、adapter_fingerprint 与 embedding_dimension，并在每次检索、写入和批量导入前联合比对，失配时拒绝混写并保留原有旧向量。
