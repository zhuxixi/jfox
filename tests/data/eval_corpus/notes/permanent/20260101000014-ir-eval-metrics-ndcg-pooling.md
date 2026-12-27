---
id: '20260101000014'
title: 离线检索评测指标 NDCG@10、Recall@10、MRR 与候选池偏置
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [eval, search, metrics]
links: []
backlinks: []
---

量化比较排序算法或嵌入模型升级收益，需要在冻结语料快照上计算端到端指标：NDCG@10 用分级增益衡量最相关笔记是否排在靠前位置，Recall@10 反映召回覆盖面，MRR 衡量首个相关结果位置。采用候选池（pooling）标注时必须同时追踪未标注率 unjudged_rate@10，防止新模型捞出旧池外好笔记反而被误判为不相关。
