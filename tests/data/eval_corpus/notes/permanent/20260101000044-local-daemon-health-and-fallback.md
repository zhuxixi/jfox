---
id: '20260101000044'
title: 本地 HTTP 守护进程健康检查与客户端透明回退策略
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [daemon, reliability, architecture]
links: []
backlinks: []
---

为兼顾常驻性能与离线可用性，客户端访问本地 HTTP 守护进程前先执行 200ms 级 /health 探活并缓存模型与适配指纹。若守护进程未启动、请求超时或服务端返回 500/503，检索客户端应自动 fail-open 透明回退到本地引擎继续服务；同时支持通过 JFOX_SEARCH_LOCAL=1 环境变量强制走本地逃生舱方便排障。
