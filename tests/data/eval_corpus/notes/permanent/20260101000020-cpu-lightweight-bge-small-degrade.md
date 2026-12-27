---
id: '20260101000020'
title: 纯 CPU 轻量部署：bge-small-zh-v1.5 与软依赖降级方案
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [embedding, cpu, installation]
links: []
backlinks: []
---

在没有独立 GPU 的普通笔记本或轻量服务器上，默认可选用体积约 95MB、512 维的 BAAI/bge-small-zh-v1.5 运行纯 CPU 嵌入推理。如果机器资源更受限，甚至可以不安装 torch 与 sentence-transformers（将 [embed] 拆为可选依赖），系统在检测到语义组件缺失时会自动平滑降级为纯 BM25 关键词检索并附带清晰的补装提示，绝不阻塞日常查笔记。
