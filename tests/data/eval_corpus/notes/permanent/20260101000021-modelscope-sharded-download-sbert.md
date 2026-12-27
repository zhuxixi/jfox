---
id: '20260101000021'
title: ModelScope 分片权重校验与 SBERT modules.json 原子拉取
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, download, ops]
links: []
backlinks: []
---

在国内网络环境下通过 ModelScope 拉取较大嵌入模型时，需解析 model.safetensors.index.json 并完整性校验每一个分片权重文件，同时拦截平台缺失文件返回 HTTP 200 错误 JSON 的陷阱。此外，Sentence-Transformers 依赖 modules.json 与各子模块目录（如 1_Pooling/config.json）完整一致，拉取失败必须触发原子回滚，防止半残缓存目录触发退化均值池化。
