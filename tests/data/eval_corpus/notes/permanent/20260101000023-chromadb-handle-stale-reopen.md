---
id: '20260101000023'
title: ChromaDB HNSW 句柄失效与 SharedSystemClient 安全重开
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [chromadb, vector-store, bugfix]
links: []
backlinks: []
---

当外部命令行进程执行全量重建替换磁盘上的 ChromaDB 目录后，长驻守护进程持有的旧 HNSW 内存索引句柄会抛出找不到段文件或 ID 异常。由于 ChromaDB 1.5 的 SharedSystemClient 会按路径缓存进程级引用计数，简单新建客户端会复用陈旧系统；必须在线程锁内先置空并显式关闭旧客户端使引用归零，再重新打开集合句柄，方可从磁盘重载最新索引。
