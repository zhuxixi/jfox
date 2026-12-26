# JFox Agent Skills

为 **pi coding agent** 与 **Antigravity** 双宿主共用的 JFox 知识管理 SKILL.md 集合（唯一事实源）。

## 目录结构

```
skills-recommend/
└── pi/                   # Pi 与 Antigravity 共用 SKILL.md 集（14 个 skill）
    ├── jfox-bookshelf/
    ├── jfox-ci/
    ├── jfox-common/
    ├── jfox-ingest/
    ├── jfox-judge/
    ├── jfox-moc/
    ├── jfox-organize/
    ├── jfox-overview/
    ├── jfox-promote/
    ├── jfox-release/
    ├── jfox-search/
    ├── jfox-session-summary/
    ├── jfox-session-to-permanent/
    └── jfox-split/
```

## 使用方法

### pi coding agent

pi 支持 [Agent Skills 标准](https://agentskills.io/specification)，通过 `SKILL.md` 的 `description` 自然语言触发，也支持 `/skill:name` 显式调用。

pi 会自动发现以下位置的 skills：

- 全局：`~/.pi/agent/skills/`、`~/.agents/skills/`
- 项目级：`.pi/skills/`、`.agents/skills/`
- Package：`package.json` 中 `pi.skills` 指定的目录

**安装方式一：通过 pi package（零侵入，推荐）**

```bash
pi install git:github.com/zhuxixi/jfox
```

安装后 pi 会自动识别 `skills-recommend/pi/` 下的所有 skills。

**安装方式二：手动复制**

```bash
mkdir -p ~/.pi/agent/skills/
cp -r skills-recommend/pi/* ~/.pi/agent/skills/
```

### Antigravity

Antigravity 同样支持 Agent Skills 标准，可直接通过 `skills.json` 注册本仓 `skills-recommend/pi/` 目录，或将其中的 skill 目录软链接至全局 skills 目录使用。

### Skill 清单

- **jfox-common** — 创建/管理知识库、只读挂载外部/Git 库（`jfox mount`）、笔记 CRUD、健康检查、Daemon 管理
- **jfox-split** — 跨库拆分与 1 L0 + N L1 知识地图重构（盘点选型、零写入边界门禁、sha256 安全迁移、差异化修索引、推仓脱敏与 `jfox git-sync` 自动同步闭环）
- **jfox-ingest** — 从仓库导入 git log / PR / Issues 为 fleeting 笔记
- **jfox-organize** — 整理知识库、提炼 permanent 笔记、生成 `[[wiki links]]`
- **jfox-moc** — 诊断主题簇密度、生成与维护 MOC 地图（structure note）
- **jfox-search** — 搜索笔记、跨库检索（`--kb` / `--all-kb`）、图谱查询、链接推荐
- **jfox-judge** — 评判采集的 prompt、起草候选笔记并确认晋升
- **jfox-promote** — 过审 candidate 候选宝石、晋升为 permanent 或拒绝归档
- **jfox-session-summary** — 将会话总结写入知识库
- **jfox-session-to-permanent** — 从当前会话提炼当前现状（事实/决策/ADR）为 permanent 笔记（强制去重 + 高确信度默认自动落库，低确信度人工审阅）
- **jfox-bookshelf** — 书架资产管理（PDF + scan2book bundle，纯文件不进索引）
- **jfox-overview** — jfox 总览与 skill 路由（判断该用哪个 skill）
- **jfox-ci** — 触发 GitHub Actions CI 工作流
- **jfox-release** — jfox CLI 版本发布（bump → CHANGELOG → PR → Release）

### 其他 Agent 适配

其他 Agent（如 OpenCode / Codex / Cursor）可直接参考 `skills-recommend/pi/` 下的 `SKILL.md` 内容，按对应平台的规则或指令格式引入：

| 平台 | 适配方式 |
|------|---------|
| **OpenCode** | 将 SKILL.md 内容放入 agent 指令或 custom instruction |
| **Codex** | 写入 `codex.md` 或 AGENTS.md 中的指令段落 |
| **Cursor** | 写入 `.cursor/rules/` 下的 rule 文件 |
| **其他** | 将命令参考和工作流提取为 system prompt 片段 |

## 前置条件

需要先安装 jfox CLI：

```bash
uv tool install jfox-cli
```

详见：<https://github.com/zhuxixi/jfox>
