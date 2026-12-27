---
id: '20260101000037'
title: Python uv 依赖管理、可选分组与可复现锁文件实践
type: permanent
created: '2026-01-01T00:00:00'
updated: '2026-01-01T00:00:00'
tags: [python, uv, tooling]
links: []
backlinks: []
---

现代 Python 项目推荐使用 uv 替代传统 pip 与 virtualenv 手动管理。在 pyproject.toml 中将开发工具放入 dev extra、将重型 PyTorch 与嵌入模型放入可选 embed extra，通过 uv sync --extra dev --extra embed 即可按场景快速安装；每次修改依赖或升级版本后运行 uv lock 更新 uv.lock，确保本地、Linux CI 与 Windows CI 依赖树完全一致。
