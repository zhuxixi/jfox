---
id: '20260101000042'
title: Typer CLI 延迟导入架构：守住轻量命令百毫秒启动
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [cli, performance, architecture]
links: []
backlinks: []
---

如果 CLI 主入口在模块顶层直接导入 chromadb、networkx 或 torch，哪怕只执行 jfox --help 或读取一篇笔记也会白白消耗数秒启动时间。应把重依赖推迟到具体命令函数内部按需导入，将纯逻辑数据契约与计算器独立成零重依赖模块，并用子进程单元测试 test_lazy_import.py 持续守住冷启动红线。
