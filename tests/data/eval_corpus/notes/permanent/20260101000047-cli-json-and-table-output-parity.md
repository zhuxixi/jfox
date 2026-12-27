---
id: '20260101000047'
title: 命令行输出双态统一：JSON 契约与人类可读表格并存
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [cli, json, design]
links: []
backlinks: []
---

面向人类与 AI Agent 共用的命令行工具，应让所有查询与写操作同时支持 --json 与紧凑表格输出。JSON 模式固定以顶层 success 布尔值开篇，失败必带非空 error 字段且避免混入彩色 ANSI 控制符；表格与 JSON 共享同一纯函数载荷组装逻辑，杜绝两态字段不一致。
