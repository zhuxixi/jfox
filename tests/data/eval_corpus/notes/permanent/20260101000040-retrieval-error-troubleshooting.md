---
id: '20260101000040'
title: 常见检索与索引报错排查清单：维度失配、编码失败与端口占用
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [troubleshooting, ops, debug]
links: []
backlinks: []
---

遇到检索报错或结果明显异常时，可按四步定位：首先运行 jfox daemon status 与 index status 检查模型指纹与维度是否失配；其次查看日志是否出现 ChromaDB 维度不匹配或 HNSW 句柄失效；再次确认 18700 端口未被残留僵尸进程占用且未受本地代理干扰；最后运行 index verify 核查磁盘笔记与双索引差集，按需执行 repair 或 rebuild 恢复。
