---
id: '20260101000028'
title: 原子文件写入与备份快照防止崩溃损坏配置
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [storage, reliability, safety]
links: []
backlinks: []
---

直接以覆盖模式打开 JSON 或 YAML 配置文件写入，一旦中途遭遇断电、磁盘满或 Ctrl-C 中断，文件会被截断为半成品导致下次启动彻底失效。可靠落盘模式应先将完整字节写入同目录临时文件并刷新落盘，再调用 os.replace 原子替换目标路径；覆盖核心全局配置前还应先保留 .bak 备份快照，损坏时自动隔离 .corrupt 文件以便人工恢复。
