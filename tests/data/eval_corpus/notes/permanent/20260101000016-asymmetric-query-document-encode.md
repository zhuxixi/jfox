---
id: '20260101000016'
title: 非对称检索编码：Query 指令前缀与 Document 模板分离
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, adapter, architecture]
links: []
backlinks: []
---

新一代嵌入模型（如 Qwen3-Embedding、E5、EmbeddingGemma）普遍采用非对称编码：查询短句需要附带任务指令前缀或 prompt_name，而文档入库则使用原始正文或 title+content 模板。嵌入后端与 daemon HTTP 接口必须显式拆分 encode_query 与 encode_document 两条语义通路，避免拿文档编码方式处理查询导致召回率骤降。
