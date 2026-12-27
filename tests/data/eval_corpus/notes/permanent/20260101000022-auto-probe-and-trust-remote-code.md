---
id: '20260101000022'
title: 未知模型目录自动探测与默认禁止 trust_remote_code 安全护栏
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, security, adapter]
links: []
backlinks: []
---

接入未写入内置注册表的第三方开源嵌入模型时，适配层可只读探测本地模型目录中的 config.json 与 config_sentence_transformers.json，自动识别隐藏维度、精度策略及查询提示词名称。出于供应链安全考虑，若 config.json 声明 auto_map 且本地 transformers 无原生架构支持，系统默认拒绝执行远端 Python 代码，仅在用户显式开启 embedding_allow_remote_code 或环境变量后才放行。
