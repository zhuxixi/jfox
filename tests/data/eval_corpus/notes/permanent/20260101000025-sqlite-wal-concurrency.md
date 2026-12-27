---
id: '20260101000025'
title: SQLite WAL 模式并发读性能与碎片存储防锁死配置
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [sqlite, concurrency, database]
links: []
backlinks: []
---

在本地知识库工具中，去重记录表与 prompt 采集表均基于 SQLite 存储。开启 WAL（Write-Ahead Logging）日志模式并设置合理的 busy_timeout，可以让多个命令行读进程与后台 daemon 写入进程无阻塞并发访问，显著降低 database is locked 报错概率，同时保持崩溃时的事务原子性。
