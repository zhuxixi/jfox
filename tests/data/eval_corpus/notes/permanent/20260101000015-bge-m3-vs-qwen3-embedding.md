---
id: '20260101000015'
title: BAAI/bge-m3 与 Qwen3-Embedding-0.6B 中文检索对比
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, models, benchmark]
links: []
backlinks: []
---

BAAI/bge-m3 与 Qwen/Qwen3-Embedding-0.6B 同为 1024 维开源多语言嵌入模型。bge-m3 属于对称编码架构，无需查询指令前缀、支持最长 8192 token，在老款 Turing 显卡上默认精度开箱稳定；Qwen3-Embedding-0.6B 是基于大语言模型底座的非对称指令模型，查询侧需注入 Instruct 任务提示并使用左填充（left padding），在长上下文语义理解上有潜力但需实测验证增益与显存开销。
