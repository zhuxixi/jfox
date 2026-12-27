---
id: '20260101000019'
title: 切换嵌入模型后的相似度分布漂移与防重阈值重校准
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, similarity, threshold]
links: []
backlinks: []
---

不同嵌入模型的余弦相似度背景地板差异巨大：某些 512 维模型无关笔记的相似度分布在 0.35 左右，而 1024 维模型无关对的相似度地板可能高达 0.60。因此切换嵌入模型后，原本写死的 cosine 阈值会大量误拦正常笔记。需要用库内 live 永久笔记的最近邻分位基线（p50–p99）做相对分位判定，并支持按模型配置 model_overrides 与 model_dedup_thresholds 独立校准。
