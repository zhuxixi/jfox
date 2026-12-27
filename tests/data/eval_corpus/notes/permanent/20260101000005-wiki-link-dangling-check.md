---
id: '20260101000005'
title: 双向链接悬空引用检测与路径重定向
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [links, graph, maintenance]
links: []
backlinks: []
---

笔记改名、合并或删除后容易留下失效的 wiki-link 引用。悬空链接体检需要先剔除代码块与 HTML 注释中的伪链接，再将悬空目标按哈希截断、省略号截断、slug 漂移、拼写错误与目标缺失五类分型。合并重复笔记时，使用 redirect 批量改写正反引用并保留别名与锚点，删除前则拒绝移除仍被其他笔记引用的条目。
