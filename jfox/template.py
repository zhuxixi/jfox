"""Template management for standardized note creation"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from jinja2 import Template, UndefinedError


@dataclass
class NoteTemplate:
    """Template definition for creating notes"""

    name: str
    description: str
    note_type: str
    title_format: str
    content: str
    tags: List[str] = field(default_factory=list)
    is_builtin: bool = False
    subtype: Optional[str] = None


class TemplateError(Exception):
    """Template-related error"""

    pass


class TemplateNotFoundError(TemplateError):
    """Template not found error"""

    pass


class TemplateRenderError(TemplateError):
    """Template rendering error"""

    pass


class TemplateManager:
    """Manage note templates"""

    # Built-in template definitions
    BUILTIN_TEMPLATES = {
        "quick": {
            "name": "quick",
            "description": "快速记录想法",
            "note_type": "fleeting",
            "title_format": "{{date}}-{{title}}",
            "content": "## 快速笔记\n\n创建于 {{datetime}}\n\n{{content}}",
            "tags": ["fleeting"],
        },
        "meeting": {
            "name": "meeting",
            "description": "会议记录模板",
            "note_type": "permanent",
            "title_format": "{{date}}-{{title}}",
            "content": "## 会议信息\n- **日期**: {{date}}\n- **时间**: {{time}}\n\n## 参会人员\n\n## 议程\n\n## 会议内容\n\n{{content}}\n\n## 行动项\n- [ ] ",
            "tags": ["meeting", "permanent"],
        },
        "literature": {
            "name": "literature",
            "description": "阅读笔记模板",
            "note_type": "literature",
            "title_format": "{{title}}",
            "content": "## 文献信息\n- **来源**: {{source}}\n- **作者**: \n- **阅读日期**: {{date}}\n\n## 核心观点\n\n## 个人思考\n\n## 关联笔记\n\n{{content}}",
            "tags": ["literature"],
        },
        "session": {
            "name": "session",
            "description": "AI Agent 会话记录",
            "note_type": "session",
            "title_format": "{{date}}-{{time}}-{{topic}}",
            "content": (
                "## 背景\n<!-- 本次会话的起因/上下文 -->\n\n"
                "## 完成的工作\n<!-- 本轮会话做了什么 -->\n\n"
                "## 我的决策\n<!-- AI Agent 做出的决策 -->\n\n"
                "| 决策 | 状态 | 说明 |\n|------|------|------|\n"
                "|      | 采纳 |      |\n|      | 否决 |      |\n\n"
                "采纳率：采纳 X/N，否决 Y/N\n\n"
                "## 关键决策\n<!-- 外部输入的高权重决策，必须以此为准 -->\n\n"
                "## 意外收获\n<!-- 会话中发现的非当前问题的问题 -->\n\n"
                "| 发现 | 是否有跟进 | 跟进方式 |\n|------|-----------|----------|\n"
                "|      | 是/否     | issue / 项目管理 |\n\n"
                "## 待办\n<!-- 后续需要处理的事项 -->\n- [ ] \n\n"
                "{{content}}"
            ),
            "tags": ["session"],
        },
        # 永久笔记 9 套原型模板（#736）
        "gotcha": {
            "name": "gotcha",
            "description": "永久笔记-踩坑排障卡（症状前置 + ❌/✅ 对照，重型事故可加时间线与防呆）",
            "note_type": "permanent",
            "subtype": "gotcha",
            "title_format": "{{title}}",
            "content": (
                "> **症状**：<!-- 报错原文或异常现象，方便检索直击 -->\n\n"
                "{{content}}\n\n"
                "## 根因\n"
                "<!-- 一句话到一段讲清底层机制 -->\n\n"
                "## 对照修正\n"
                "- ❌ 错误写法：\n"
                "- ✅ 正确写法：\n\n"
                "## 核验与防呆\n"
                "<!-- 怎么验证修好；若为重大事故可补充时间线与防呆清单，否则可省略 -->\n\n"
                "---\n\n"
                "> 依据：<!-- PR / commit / 实测日志 -->"
            ),
            "tags": [],
        },
        "playbook": {
            "name": "playbook",
            "description": "永久笔记-速查操作卡（可执行命令前置 + 参数注意 + 真源核对）",
            "note_type": "permanent",
            "subtype": "playbook",
            "title_format": "{{title}}",
            "content": (
                "<!-- 一句话说明适用场景与前置条件 -->\n\n"
                "{{content}}\n\n"
                "## 直接执行\n"
                "```bash\n"
                "# 最常用命令或严格步骤\n"
                "```\n\n"
                "## 关键参数与注意\n"
                "- \n\n"
                "## 真源核对\n"
                "<!-- 如涉及易变路径/端口/版本，注明以哪个配置文件或命令输出为准 -->\n\n"
                "---\n\n"
                "> 依据：<!-- 命令实测记录 / 文档路径 -->"
            ),
            "tags": [],
        },
        "mechanism": {
            "name": "mechanism",
            "description": "永久笔记-系统机制卡（组件运作链路 + 简图 + 关键边界与不变量）",
            "note_type": "permanent",
            "subtype": "mechanism",
            "title_format": "{{title}}",
            "content": (
                "<!-- 一句话概括该机制的核心工作原理 -->\n\n"
                "{{content}}\n\n"
                "## 运作链路\n"
                "<!-- 建议用 5-8 行 ASCII/Mermaid 简图或编号步骤说明数据流与状态流转 -->\n\n"
                "## 关键边界与不变量\n"
                "- \n\n"
                "## 关联组件\n"
                "<!-- 使用 [[精确标题]] 链接关联模块 -->\n\n"
                "---\n\n"
                "> 依据：<!-- 源码路径 / 实测验证 -->"
            ),
            "tags": [],
        },
        "profile": {
            "name": "profile",
            "description": "永久笔记-实体档案卡（机器/服务器/项目/个人长期名片与速查入口）",
            "note_type": "permanent",
            "subtype": "profile",
            "title_format": "{{title}}",
            "content": (
                "<!-- 一句话说明该实体的定位与职责 -->\n\n"
                "{{content}}\n\n"
                "## 基本信息与入口\n"
                "| 维度 | 当前值 |\n"
                "| :--- | :--- |\n"
                "| 位置 / 地址 | |\n"
                "| 运行环境 / 版本 | |\n"
                "| 凭据 / 配置路径 | 只记位置，不记密钥值 |\n\n"
                "## 架构与核心组件\n"
                "- \n\n"
                "## 常用运维与维护\n"
                "- \n\n"
                "---\n\n"
                "> 依据：<!-- 实机核查日期与来源 -->"
            ),
            "tags": [],
        },
        "adr": {
            "name": "adr",
            "description": "永久笔记-架构决策卡（拍板结论 + 被放弃选项理由 + 推翻条件）",
            "note_type": "permanent",
            "subtype": "adr",
            "title_format": "{{title}}",
            "content": (
                "**结论**：<!-- 1-2 句明确拍板结果 -->\n\n"
                "{{content}}\n\n"
                "## 触发背景与硬约束\n"
                "- \n\n"
                "## 方案取舍\n"
                "| 方案 | 结论 | 核心理由 |\n"
                "| :--- | :--- | :--- |\n"
                "| 方案 A | **采纳** | |\n"
                "| 方案 B | **放弃** | |\n\n"
                "## 推翻条件\n"
                "<!-- 什么前提或约束变化时应当重新评估此决策 -->\n\n"
                "---\n\n"
                "> 依据：<!-- Issue / PR / 决策会话 -->"
            ),
            "tags": [],
        },
        "rule": {
            "name": "rule",
            "description": "永久笔记-规则红线卡（铁律宣言 + 触发情境 + 红黑线 + 合法例外）",
            "note_type": "permanent",
            "subtype": "rule",
            "title_format": "{{title}}",
            "content": (
                "**铁律**：<!-- 一句话清晰陈述可直接拿来审查的规则或红线 -->\n\n"
                "{{content}}\n\n"
                "## 触发情境\n"
                "<!-- 什么操作或阶段必须唤起这条规则 -->\n\n"
                "## 红黑线\n"
                "- ❌ 禁止：\n"
                "- ✅ 必须：\n\n"
                "## 合法例外与边界\n"
                "<!-- 什么前提下允许破例，以及违反时的真实后果 -->\n\n"
                "---\n\n"
                "> 依据：<!-- 合规原文 / 事故教训 / 架构约束出处 -->"
            ),
            "tags": [],
        },
        "eval": {
            "name": "eval",
            "description": "永久笔记-调研评测卡（评测口径 + 横向对比矩阵 + 对本方项目的含义）",
            "note_type": "permanent",
            "subtype": "eval",
            "title_format": "{{title}}",
            "content": (
                "**结论**（截至 {{date}}）：<!-- 一句话评测判断与推荐结论 -->\n\n"
                "{{content}}\n\n"
                "## 评测口径与对象\n"
                "- 样本 / 版本 / 环境：\n\n"
                "## 横向对比矩阵\n"
                "| 候选对象 | 核心优势 | 关键短板 / 实测指标 | 结论 |\n"
                "| :--- | :--- | :--- | :--- |\n"
                "| | | | |\n\n"
                "## 对本方项目的含义\n"
                "- \n\n"
                "---\n\n"
                "> 依据：<!-- 评测脚本 / 一手文档 / 调研日期 {{date}} -->"
            ),
            "tags": [],
        },
        "study": {
            "name": "study",
            "description": "永久笔记-迁移学习卡（反直觉命题 + 新旧认知对照 + 边界代价 + 项目映射）",
            "note_type": "permanent",
            "subtype": "study",
            "title_format": "{{title}}",
            "content": (
                "<!-- 一句话反直觉核心命题，先打破旧认知 -->\n\n"
                "{{content}}\n\n"
                "## 新旧认知对照\n"
                "| 维度 | 旧认知 / 熟悉参照 | 新概念 / 目标领域 |\n"
                "| :--- | :--- | :--- |\n"
                "| | | |\n\n"
                "## 底层逻辑与代价\n"
                "<!-- 为什么这么设计，以及为了换取它放弃了什么 -->\n\n"
                "## 落地映射与出处\n"
                "- 对当前项目的含义：\n"
                "- 原书 / 资料定位：\n\n"
                "---\n\n"
                "> 依据：<!-- 书名与页码 / 课程或实验锚点 -->"
            ),
            "tags": [],
        },
        "snapshot": {
            "name": "snapshot",
            "description": "永久笔记-进度快照卡（截至日期 + 资产状态速查表 + 边界缺口 + 滚动变更日志）",
            "note_type": "permanent",
            "subtype": "snapshot",
            "title_format": "{{title}}",
            "content": (
                "<!-- 截至 {{date}} 的一句话当前阶段概括 -->\n\n"
                "{{content}}\n\n"
                "## 关键资产与状态速览\n"
                "| 模块 / 交付物 | 位置 / 入口 | 当前状态 |\n"
                "| :--- | :--- | :--- |\n"
                "| | | |\n\n"
                "## 当前边界与已知缺口\n"
                "- 已支持 / 已验证：\n"
                "- 未覆盖 / 下一步卡点：\n\n"
                "## 变更日志\n"
                "- {{date}}：初始快照\n\n"
                "---\n\n"
                "> 依据：<!-- 仓库 commit / Issue / 实测核验 -->"
            ),
            "tags": [],
        },
    }

    def __init__(self, templates_dir: Path):
        """
        Initialize template manager

        Args:
            templates_dir: Directory to store templates
        """
        self.templates_dir = templates_dir
        self._ensure_templates_dir()
        self._ensure_builtin_templates()

    def _ensure_templates_dir(self) -> None:
        """Create templates directory if it doesn't exist"""
        self.templates_dir.mkdir(parents=True, exist_ok=True)

    def _ensure_builtin_templates(self) -> None:
        """Create built-in templates if they don't exist"""
        for name, template_data in self.BUILTIN_TEMPLATES.items():
            template_path = self.templates_dir / f"{name}.yaml"
            if not template_path.exists():
                self._save_template_file(template_path, template_data, is_builtin=True)

    def _save_template_file(
        self, path: Path, data: Dict[str, Any], is_builtin: bool = False
    ) -> None:
        """Save template to YAML file"""
        template_data = {
            "name": data["name"],
            "description": data["description"],
            "note_type": data["note_type"],
            "title_format": data["title_format"],
            "content": data["content"],
            "tags": data.get("tags", []),
            "is_builtin": is_builtin,
        }
        if data.get("subtype"):
            template_data["subtype"] = data["subtype"]
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(template_data, f, allow_unicode=True, sort_keys=False)

    def list_templates(self) -> List[NoteTemplate]:
        """
        List all available templates

        Returns:
            List of NoteTemplate objects
        """
        templates = []

        # Scan templates directory for YAML files
        for template_file in self.templates_dir.glob("*.yaml"):
            try:
                template = self._load_template_file(template_file)
                if template:
                    templates.append(template)
            except Exception:
                # Skip invalid template files
                continue

        # Sort by name
        templates.sort(key=lambda t: t.name)
        return templates

    def _load_template_file(self, path: Path) -> Optional[NoteTemplate]:
        """Load a single template from file"""
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not data:
            return None

        return NoteTemplate(
            name=data.get("name", path.stem),
            description=data.get("description", ""),
            note_type=data.get("note_type", "fleeting"),
            title_format=data.get("title_format", "{{title}}"),
            content=data.get("content", ""),
            tags=data.get("tags", []),
            is_builtin=data.get("is_builtin", False),
            subtype=data.get("subtype"),
        )

    def get_template(self, name: str) -> Optional[NoteTemplate]:
        """
        Get a template by name

        Args:
            name: Template name

        Returns:
            NoteTemplate or None if not found
        """
        template_path = self.templates_dir / f"{name}.yaml"

        if not template_path.exists():
            return None

        return self._load_template_file(template_path)

    def render(self, name: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        """
        Render a template with variables

        Args:
            name: Template name
            variables: Variables to use in rendering

        Returns:
            Dict with rendered title, content, note_type, and tags

        Raises:
            TemplateNotFoundError: If template doesn't exist
            TemplateRenderError: If template rendering fails
        """
        template = self.get_template(name)

        if not template:
            available = [t.name for t in self.list_templates()]
            raise TemplateNotFoundError(
                f"Template '{name}' not found. "
                f"Available templates: {', '.join(available) if available else 'none'}"
            )

        # Merge provided variables with defaults
        render_vars = self._get_default_variables()
        render_vars.update(variables)

        try:
            # Render title
            title_template = Template(template.title_format)
            rendered_title = title_template.render(**render_vars)

            # Render content
            content_template = Template(template.content)
            rendered_content = content_template.render(**render_vars)

        except UndefinedError as e:
            raise TemplateRenderError(f"Template variable undefined: {e}")
        except Exception as e:
            raise TemplateRenderError(f"Failed to render template: {e}")

        return {
            "title": rendered_title,
            "content": rendered_content,
            "note_type": template.note_type,
            "tags": template.tags.copy(),
            "subtype": template.subtype,
        }

    def _get_default_variables(self) -> Dict[str, str]:
        """Get default template variables (date, time, etc.)"""
        now = datetime.now()
        return {
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M"),
            "datetime": now.strftime("%Y-%m-%d %H:%M"),
        }

    def get_available_templates(self) -> List[str]:
        """Get list of available template names"""
        return [t.name for t in self.list_templates()]

    def create_template(
        self,
        name: str,
        description: str,
        note_type: str,
        title_format: str,
        content: str,
        tags: List[str],
        subtype: Optional[str] = None,
    ) -> NoteTemplate:
        """
        Create a new custom template

        Args:
            name: Template name
            description: Template description
            note_type: Note type (fleeting/literature/permanent)
            title_format: Title format with variables
            content: Template content
            tags: Default tags
            subtype: Optional permanent note subtype (#736)

        Returns:
            Created NoteTemplate

        Raises:
            TemplateError: If template already exists
        """
        template_path = self.templates_dir / f"{name}.yaml"

        if template_path.exists():
            raise TemplateError(f"Template '{name}' already exists")

        template_data = {
            "name": name,
            "description": description,
            "note_type": note_type,
            "title_format": title_format,
            "content": content,
            "tags": tags,
            "is_builtin": False,
        }
        if subtype:
            template_data["subtype"] = subtype

        self._save_template_file(template_path, template_data, is_builtin=False)

        return NoteTemplate(
            name=name,
            description=description,
            note_type=note_type,
            title_format=title_format,
            content=content,
            tags=tags,
            is_builtin=False,
            subtype=subtype,
        )

    def delete_template(self, name: str) -> None:
        """
        Delete a custom template

        Args:
            name: Template name

        Raises:
            TemplateNotFoundError: If template doesn't exist
            TemplateError: If trying to delete a built-in template
        """
        template = self.get_template(name)

        if not template:
            raise TemplateNotFoundError(f"Template '{name}' not found")

        if template.is_builtin:
            raise TemplateError(f"Cannot remove built-in template '{name}'")

        template_path = self.templates_dir / f"{name}.yaml"
        template_path.unlink()

    def get_template_path(self, name: str) -> Optional[Path]:
        """Get the file path of a template"""
        template_path = self.templates_dir / f"{name}.yaml"
        if template_path.exists():
            return template_path
        return None
