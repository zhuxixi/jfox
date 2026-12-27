---
id: '20260101000039'
title: pytest 快速单元测试分层与 CI 自动打标避坑
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [testing, pytest, ci]
links: []
backlinks: []
---

为防止 PR 阶段每次都加载真实嵌入模型拖慢流水线，测试套件通过 pytest markers 将耗时模型用例标记为 embedding 或 slow，Fast CI 仅运行 not embedding and not slow。需要特别留意 conftest.py 中基于 nodeid 关键词的自动打标规则：纯逻辑单测若文件名或函数名误含特定关键词会被 Fast CI 静默跳过，写完必须用 --collect-only 确认零漏选。
