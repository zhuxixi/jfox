---
id: '20260101000012'
title: 跨知识库混合检索的复合键融合与容错编排
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [search, multi-kb, architecture]
links: []
backlinks: []
---

同时检索多个知识库（含主库、专题库与只读挂载库）时，不同库可能存在相同的笔记 ID。跨库编排应先在单库过采样检索，再以 (kb_name, note_id) 复合键执行跨库 RRF 融合以防 ID 碰撞。若某个挂载库索引损坏或暂时不可读，应将该库异常收敛为告警字段并继续返回其余健康知识库的融合结果。
