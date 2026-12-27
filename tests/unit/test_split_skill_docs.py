"""jfox-split 技能文档与技能目录登记的静态防漂移测试（#701）。

命名纪律：tests/conftest.py 按 pytest nodeid 小写子串自动打标
（search/suggest/query → slow；vector/semantic/embedding → embedding+very_slow；
bulk/batch/large/many → slow+bulk）。本文件的文件名、测试函数名与参数化 ID
均须避开这些子串，确保 Fast CI（`-m "not embedding and not slow"`）100% 选中。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_PI_DIR = REPO_ROOT / "skills-recommend" / "pi"
SPLIT_SKILL_PATH = SKILLS_PI_DIR / "jfox-split" / "SKILL.md"
OVERVIEW_SKILL_PATH = SKILLS_PI_DIR / "jfox-overview" / "SKILL.md"
SKILLS_README_PATH = REPO_ROOT / "skills-recommend" / "README.md"
CLAUDE_MD_PATH = REPO_ROOT / "CLAUDE.md"

# 开源净化检查模式：skills-recommend/pi/jfox-split/SKILL.md 不得包含私有路径或特定标识。
FORBIDDEN_PRIVATE_PATTERNS: tuple[str, ...] = (
    r"/home/elling\b",
    r"/Users/elling\b",
    r"zhuxixi/jfox-kb",
    r"\b7700K\b",
    r"\baliyun\b",
    r"\bdingtalk\b",
    r"\bfeishu\b",
)


def parse_skill_frontmatter(text: str) -> dict[str, str]:
    """解析 SKILL.md 顶部的 YAML frontmatter（纯函数，无磁盘 I/O）。"""
    match = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
    if match is None:
        raise ValueError("Missing YAML frontmatter block")
    data = yaml.safe_load(match.group(1))
    if not isinstance(data, dict):
        raise ValueError("YAML frontmatter must decode to a mapping")
    return {str(k): str(v) for k, v in data.items()}


def extract_markdown_section(text: str, heading: str) -> str:
    """按标题截取从 `heading` 到下一个同级标题之前的章节内容（纯函数）。"""
    level = heading.split(" ", 1)[0]
    if not level or set(level) != {"#"}:
        raise ValueError(f"Heading must start with markdown hashes: {heading!r}")
    pattern = re.compile(rf"^{re.escape(heading)}[^\n]*$", flags=re.MULTILINE)
    match = pattern.search(text)
    if match is None:
        raise ValueError(f"Heading not found: {heading!r}")
    rest = text[match.start() :]
    next_heading = re.search(rf"^{re.escape(level)} ", rest[1:], flags=re.MULTILINE)
    return rest if next_heading is None else rest[: next_heading.start() + 1]


def find_private_leaks(text: str, patterns: Sequence[str]) -> list[str]:
    """忽略大小写扫描 `text`，返回全部命中的正则模式列表（纯函数）。"""
    hits: list[str] = []
    for pattern in patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            hits.append(pattern)
    return hits


def find_missing_tokens(text: str, required: Sequence[str]) -> list[str]:
    """检查 `text` 中缺失的必需片段，返回缺失列表（纯函数）。"""
    return [token for token in required if token not in text]


def find_forbidden_tokens(text: str, forbidden: Sequence[str]) -> list[str]:
    """检查 `text` 中误现的禁用片段，返回命中列表（纯函数）。"""
    return [token for token in forbidden if token in text]


def test_frontmatter_parser_is_pure() -> None:
    """验证 frontmatter 解析器能正常解码有效块并拒绝畸形输入。"""
    sample = "---\nname: demo-skill\ndescription: |\n  Hello world\n---\n\n# Body\n"
    parsed = parse_skill_frontmatter(sample)
    assert parsed["name"] == "demo-skill"
    assert "Hello world" in parsed["description"]

    with pytest.raises(ValueError, match="Missing YAML frontmatter"):
        parse_skill_frontmatter("# No frontmatter\n")

    with pytest.raises(ValueError, match="mapping"):
        parse_skill_frontmatter("---\n- just-a-list\n---\n")


def test_section_extractor_is_pure() -> None:
    """验证章节截取器能准确切分同级标题边界且不跨节泄漏。"""
    doc = (
        "# Title\n\n"
        "## Stage A\n\n"
        "alpha line\n\n"
        "### Child A1\n\n"
        "child line\n\n"
        "## Stage B\n\n"
        "beta line\n"
    )
    stage_a = extract_markdown_section(doc, "## Stage A")
    assert "alpha line" in stage_a
    assert "child line" in stage_a
    assert "beta line" not in stage_a

    stage_b = extract_markdown_section(doc, "## Stage B")
    assert "beta line" in stage_b
    assert "alpha line" not in stage_b

    with pytest.raises(ValueError, match="Heading not found"):
        extract_markdown_section(doc, "## Missing")


def test_private_leak_scanner_is_pure() -> None:
    """验证私有词扫描器忽略大小写检出命中项且放行干净文本。"""
    patterns = (r"/home/alice\b", r"\bCorpInternal\b")
    assert find_private_leaks("use ~/.zettelkasten/<target>", patterns) == []
    assert find_private_leaks("see /home/alice/notes and corpinternal", patterns) == list(patterns)


def test_token_contract_helpers_are_pure() -> None:
    """验证必需/禁用片段校验器的缺失检出与禁用拦截语义。"""
    sample = "use --link-weight 0.5 with resolution_sweep"
    assert find_missing_tokens(sample, ("--link-weight", "resolution_sweep")) == []
    assert find_missing_tokens(sample, ("--link-weight", "stability_ari")) == ["stability_ari"]
    assert find_forbidden_tokens(sample, ("--threshold", "--thresholds")) == []
    assert find_forbidden_tokens(sample + " --threshold 0.7", ("--threshold", "--thresholds")) == [
        "--threshold"
    ]


def test_split_skill_frontmatter_and_triggers() -> None:
    """校验 jfox-split frontmatter 的名称与中英文触发词完整。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    fm = parse_skill_frontmatter(text)
    assert fm["name"] == "jfox-split"
    desc = fm["description"]
    for token in ("拆分知识库", "拆库", "split kb", "L0 L1 MOC", "jfox-split"):
        assert token in desc, f"缺少触发词或描述 token: {token!r}"


def test_split_skill_covers_stage_zero_and_zero_write_gate() -> None:
    """校验阶段 0 盘点指标与阶段 1 零写入边界审计及只读挂载前置检查。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")

    stage0 = extract_markdown_section(text, "## 阶段 0｜")
    for token in (
        "jfox kb list --json",
        "default_scope",
        "searchable",
        "> 60%",
        "< 40%",
    ):
        assert token in stage0, f"阶段 0 缺少 {token!r}"

    stage1 = extract_markdown_section(text, "## 阶段 1｜")
    for token in (
        "零写入门禁",
        '不含 `"readonly": true`',
        "无 `readonly` 字段",
        "permanent",
        "structure",
        "session",
        "fleeting",
        "candidate",
        "literature",
        "跨领域顶层总览 MOC",
        "跨 MOC 重叠笔记",
        "未挂图存量补漏",
        "隐私与敏感项强制拦截排除",
        "明确确认",
    ):
        assert token in stage1, f"阶段 1 缺少 {token!r}"
    # jfox kb list --json 的可写库条目省略 readonly 键，不得误导检查 `"readonly": false`。
    assert '"readonly": false' not in text


def test_split_skill_covers_backup_migration_and_diff_index_repair() -> None:
    """校验阶段 2 备份、只读校验、建目录、CLI 退场、差异化修索引与无副作用 daemon 重启。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    stage2 = extract_markdown_section(text, "## 阶段 2｜")
    for token in (
        "tar.gz",
        "~/.zk_config.json",
        "sha256",
        '不含 `"readonly": true`',
        "jfox init --name <target>",
        "--no-default",
        "jfox kb current --json",
        "jfox kb switch",
        "mkdir -p ~/.zettelkasten/<target>/notes/{permanent,structure}",
        "jfox delete <id> --force --allow-dangling --kb <source> --json",
        "synthesis_log.db",
        "jfox kb remove <old_kb> --json",
        "jfox kb remove <old_kb> --force --json",
        "jfox index rebuild --backlinks --kb <target>",
        "jfox index repair --kb <source>",
        "jfox daemon restart",
        "Error finding id",
        "jfox index verify --kb <target>",
        "jfox index verify --kb <source>",
    ):
        assert token in stage2, f"阶段 2 缺少 {token!r}"
    # 不得直接把 --no-auto-summary 当作标准重启命令（会持久化关闭用户已启用的 auto-summary）。
    assert "jfox daemon restart --no-auto-summary" not in text


def test_split_skill_covers_hygiene_pitfalls_and_l0_l1_moc() -> None:
    """校验阶段 3 强化脱敏复扫、断链去重、三项防坑与 1 L0 + N L1 地图重构口径。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    stage3 = extract_markdown_section(text, "## 阶段 3｜")
    for token in (
        "--no-ignore --hidden",
        "密码|口令|密钥",
        r"(^|[^0-9.])(10\.",
        r"192\.168\.",
        r"([^0-9.]|\.[^0-9]|\.$|$)",
        r"[^/\s:@]*:[^\s@]+@",
        "[A-Za-z]:[/\\\\]Users[/\\\\]",
        "复扫",
        "jfox check --links",
        "0.88",
        "jfox similarity check --title",
        "--content-file",
        "--exclude-id <该笔记ID>",
        "jfox redirect",
        "jfox archive <old_id>",
        "jfox delete <old_id> --force --kb <target>",
        "archived: true",
        "'<' not supported between instances of 'int' and 'str'",
        "1 L0 + N L1",
        "[[ID|标题]]",
        "100%",
        "0 孤儿节点",
        "单一连通分量",
        "clusters == 1",
        "不过滤 `archived: true`",
    ):
        assert token in stage3, f"阶段 3 缺少 {token!r}"
    # 中文笔记中 \b 会因汉字属 \w 导致私网 IP/内网域漏检，禁止回潮。
    assert "\\b(10\\." not in text
    assert "\\b[a-z0-9-]+\\.(internal" not in text


def test_split_skill_covers_git_publish_mount_and_git_sync() -> None:
    """校验阶段 4 顺序（先 README 再 git add）、暂存 blob 门禁、交接与 git-sync 语义。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    stage4 = extract_markdown_section(text, "## 阶段 4｜")
    for token in (
        ".gitignore",
        ".zk/",
        ".DS_Store",
        "notes/session/",
        "notes/fleeting/",
        "notes/candidate/",
        "notes/literature/",
        "README.md",
        "git -c core.quotepath=false diff --cached --name-only",
        "BASH_VERSION:-",
        'git show ":$p" | rg -n -i "$SECRET_PATTERN" > /dev/null',
        'ps=("${PIPESTATUS[@]}")',
        "--diff-filter=ACMRT -z",
        "禁止加 `-a`",
        "重新 `git add`",
        "post-split-<target>",
        "rev-parse --verify",
        "status --porcelain --ignored=matching",
        "--untracked-files=all",
        "knowledge_bases.<target>.searchable",
        "check_staged_gates",
        'tar -tzf "$B" >/dev/null',
        "jfox daemon stop",
        "test ! -e ~/.zettelkasten/<target>",
        "git remote add origin <git_url>",
        "jfox mount add",
        "jfox mount sync",
        "jfox git-sync run --kb <target> --json",
        "jfox git-sync disable <target> --json",
        "jfox kb remove <target> --json && mv",
        "jfox kb remove <target> --force --json",
        "jfox git-sync enable <target>",
        "jfox git-sync mount enable --json",
        "全局周期",
        "# jfox git-sync mount enable --interval 15 --json",
        "jfox git-sync mount enable --name <mount_name> --pull --json",
        "jfox daemon restart",
        "jfox git-sync status --json",
        "jfox git-sync run",
        'default_scope: "all"',
        "searchable",
        "--no-default-search",
        "删除",
        "护栏",
    ):
        assert token in stage4, f"阶段 4 缺少 {token!r}"
    # 阶段 4 中 README.md 的编写小节必须位于 git add 之前，避免首推 pathspec 失败。
    assert stage4.index("### 4.1 先写 `.gitignore` 与 `README.md`") < stage4.index(
        "git add .gitignore README.md"
    )


def test_split_skill_covers_moc_algo_version_tiers() -> None:
    """校验阶段 3.4 接入新版 MOC 聚类算法、版本/能力三档分层与透明汇报门禁（#748）。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    sec34 = extract_markdown_section(text, "### 3.4")

    required = (
        "coverage.warnings",
        "5,000",
        "jfox --version",
        "jfox moc diagnose --help",
        "jfox >= 1.26.0",
        "--link-weight",
        "mutual-kNN",
        "sem_degsqrt",
        "--link-weight 0.5",
        "--link-weight 0",
        "resolution_sweep",
        "stability_ari",
        "--resolution 1.5",
        "v1.24.0 <= jfox < 1.26.0",
        "--resolutions",
        "jfox < 1.24.0",
        "算法自动聚类产出",
        "人工收口建议",
        "orphans",
    )
    missing = find_missing_tokens(sec34, required)
    assert missing == [], f"阶段 3.4 缺少新版 MOC 算法或版本分层条目: {missing}"

    # #710 已移除旧版全局阈值参数，禁止在 §3.4 回潮。
    forbidden = ("--threshold", "--thresholds", "--suggest-threshold")
    leaked = find_forbidden_tokens(sec34, forbidden)
    assert leaked == [], f"阶段 3.4 不得出现已废弃的旧阈值参数: {leaked}"


def test_split_skill_division_mentions_moc_diagnose() -> None:
    """校验技能分工节明确 jfox-split 阶段 3.4 复用 jfox moc diagnose（#748）。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    division = extract_markdown_section(text, "## 与其他 JFox 技能的分工")
    missing = find_missing_tokens(
        division,
        ("jfox moc diagnose", "#710/#732", "1 L0 + N L1"),
    )
    assert missing == [], f"技能分工节缺少 MOC 算法衔接说明: {missing}"


def test_split_skill_has_no_private_or_host_specific_leaks() -> None:
    """校验公开发布的技能文档保持开源通用，不含本机或私有标识。"""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    leaks = find_private_leaks(text, FORBIDDEN_PRIVATE_PATTERNS)
    assert leaks == [], f"jfox-split SKILL.md 存在私有或本机特定词汇: {leaks}"


def test_overview_and_readme_register_split_skill_with_exact_count() -> None:
    """校验 jfox-overview、skills-recommend/README.md 与 CLAUDE.md 的技能登记与磁盘数量一致。"""
    actual_skills = sorted(p.parent.name for p in SKILLS_PI_DIR.glob("*/SKILL.md"))
    expected_count = len(actual_skills)
    assert "jfox-split" in actual_skills

    overview_text = OVERVIEW_SKILL_PATH.read_text(encoding="utf-8")
    assert "`jfox-split`" in overview_text
    assert "**jfox-split**" in overview_text
    assert f"{expected_count} 个 skill 一句话职责：" in overview_text
    # jfox-overview 自身作为路由入口，其余 N - 1 个技能均须出现在职责清单中。
    for skill_name in actual_skills:
        if skill_name == "jfox-overview":
            continue
        assert f"**{skill_name}**" in overview_text, f"jfox-overview 缺少 {skill_name}"

    readme_text = SKILLS_README_PATH.read_text(encoding="utf-8")
    assert f"（{expected_count} 个 skill）" in readme_text
    assert "jfox-split/" in readme_text
    assert "**jfox-split**" in readme_text
    for skill_name in actual_skills:
        assert f"{skill_name}/" in readme_text, f"README 目录树缺少 {skill_name}/"
        assert f"**{skill_name}**" in readme_text, f"README 技能清单缺少 {skill_name}"

    claude_text = CLAUDE_MD_PATH.read_text(encoding="utf-8")
    assert f"`skills-recommend/pi/` 下的 {expected_count} 个 SKILL.md" in claude_text
