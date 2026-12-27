---
id: '20260101000024'
title: BM25 本地索引的 filelock 进程锁与乐观并发控制
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [bm25, concurrency, storage]
links: []
backlinks: []
---

当守护进程与多个命令行窗口并发读写本地 BM25 索引文件时，后写覆盖前写极易造成文档丢失或 pickle 文件截断。安全做法是在写路径引入跨进程 filelock 文件锁，结合磁盘元数据中的 write_version 乐观并发版本号检测并发冲突：写前发现磁盘版本领先则先重新加载并重放增量操作，最后经临时文件与原子替换落盘。
