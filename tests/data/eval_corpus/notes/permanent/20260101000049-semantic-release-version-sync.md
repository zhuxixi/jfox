---
id: '20260101000049'
title: 软件发版版本号三处同步规范与变更日志生成
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [release, versioning, ops]
links: []
backlinks: []
---

Python 包发版前必须保证 pyproject.toml、包内 __init__.py 中的 __version__ 与 uv.lock 三处版本号完全一致，并按修改源码后再执行 uv lock 的顺序更新锁文件。通过规范化 conventional commits 自动汇总 CHANGELOG 并触发受控发布流水线，可杜绝人工漏改版本号的发版事故。
