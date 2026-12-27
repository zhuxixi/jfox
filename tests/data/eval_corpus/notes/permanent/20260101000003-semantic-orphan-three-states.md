---
id: '20260101000003'
title: 知识图谱中的语义孤儿与链接孤儿三态分类
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [moc, graph, cleanup]
links: []
backlinks: []
---

诊断知识网络中的孤立节点时，不能把磁盘文件与向量行简单做差集。向量索引里的每条记录应先划分为三态：live（有效活跃笔记）、archived（已归档笔记，不计入孤儿告警）与 ghost（磁盘文件已删但向量残留的幽灵记录）。只有在排除 ghost 与 archived 后，既无出链又无入链、且未被任何 MOC 收录的 live 永久笔记才属于真正的孤儿节点。
