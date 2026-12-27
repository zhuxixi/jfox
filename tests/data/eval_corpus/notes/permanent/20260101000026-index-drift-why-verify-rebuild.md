---
id: '20260101000026'
title: 索引滞后与漂移的成因：为何需要定期校验与重建索引
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [index, ops, maintenance]
links: []
backlinks: []
---

用户直接用外部编辑器修改、重命名或删除 Markdown 笔记，或者在语义组件缺失状态下批量导入文档后，磁盘笔记与向量索引、BM25 索引之间就会产生差集与内容漂移。定期运行 index verify 体检可以及时暴露缺失条目、孤儿向量与异常范数；当索引大面积滞后或切换嵌入模型后，必须执行 index rebuild 从磁盘笔记源事实全量重算。
