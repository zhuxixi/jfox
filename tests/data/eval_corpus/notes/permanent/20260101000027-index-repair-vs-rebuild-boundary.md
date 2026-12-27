---
id: '20260101000027'
title: 双索引增量修复（repair）与全量重建（rebuild）的适用边界
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [index, repair, ops]
links: []
backlinks: []
---

面对少量笔记缺失或孤儿残留，优先运行 index repair 按 ID 级差集同时修复向量库与 BM25 索引，避免重算全部数千篇笔记带来的漫长等待。但若是切换嵌入模型、调整分词策略、发生维度/指纹失配或底层 ChromaDB SQLite 损坏，增量修复无法消除旧向量空间污染，此时必须运行全量 index rebuild 彻底清库重建。
