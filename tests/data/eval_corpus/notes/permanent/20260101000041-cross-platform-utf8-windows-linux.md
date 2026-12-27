---
id: '20260101000041'
title: Windows 与 Linux 跨平台 UTF-8 编码、路径与文件锁避坑
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [windows, linux, compatibility]
links: []
backlinks: []
---

跨平台运行 Python CLI 常见三类隐蔽故障：Windows 默认控制台代码页非 UTF-8 导致中文输出报错（需设 PYTHONUTF8=1 并统一读写 encoding='utf-8'）；路径比较未统一转换为 POSIX 斜杠导致清单哈希跨平台漂移；以及 Windows 下未关闭 SQLite/Chroma 文件句柄直接删除临时目录触发 PermissionError，因此必须用上下文管理器显式 close()。
