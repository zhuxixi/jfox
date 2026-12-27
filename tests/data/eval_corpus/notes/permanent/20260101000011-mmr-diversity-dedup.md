---
id: '20260101000011'
title: MMR 最大边际相关性与文档内去重策略
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [search, mmr, ranking]
links: []
backlinks: []
---

当长笔记拆分为多个分块或库中存在多篇高度相似草稿时，纯相关性排序容易让同一主题的近似片段占满整个 top-10。MMR（Maximal Marginal Relevance）在逐个挑选结果时同时权衡「与查询的相关度」和「与已选结果的最大相似度」，通过衰减系数 lambda 在相关性与多样性之间取得平衡，显著提高 top-10 的唯一笔记覆盖数。
