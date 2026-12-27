"""Golden set 数据契约、YAML 解析、强校验与确定性指纹（#452）。

本模块仅依赖 Python 标准库与 PyYAML，零 ML/Chroma/NumPy 导入，
可在精简安装环境与 Fast CI 中毫秒级运行。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import yaml

# 五类规范评测分层（#452 / Epic #723）
CANONICAL_QUERY_TYPES: Tuple[str, ...] = (
    "rare_term",
    "common_query",
    "long_chinese",
    "mixed_lang",
    "no_answer",
)

# 合法相关性分级：0=不相关、1=部分相关、2=高度相关
VALID_GRADES: Tuple[int, ...] = (0, 1, 2)


@dataclass(frozen=True)
class GoldenQuery:
    """单条评测查询及其分级人工标注。"""

    query_id: str
    query: str
    query_type: str
    judgments: Mapping[str, int] = field(default_factory=dict)
    notes: Optional[str] = None

    @property
    def has_positive_judgments(self) -> bool:
        return any(rel >= 1 for rel in self.judgments.values())


@dataclass(frozen=True)
class GoldenSet:
    """完整检索评测集合（支持冻结语料绑定与版本元信息）。"""

    queries: Tuple[GoldenQuery, ...]
    version: int = 1
    corpus_id: Optional[str] = None
    corpus_path: Optional[str] = None
    corpus_sha256: Optional[str] = None
    source_path: Optional[Path] = None

    def resolve_corpus_dir(self, override: Optional[Path] = None) -> Optional[Path]:
        """解析关联语料目录：显式参数优先，否则按 golden 文件所在目录解析相对路径。"""
        if override is not None:
            return Path(override).expanduser().resolve()
        if not self.corpus_path:
            return None
        candidate = Path(self.corpus_path).expanduser()
        if not candidate.is_absolute() and self.source_path is not None:
            candidate = self.source_path.parent / candidate
        return candidate.resolve()


@dataclass(frozen=True)
class GoldenValidationResult:
    """Golden set 强校验结果：区分阻断错误与软告警。"""

    errors: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0


def _clean_optional_str(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _parse_grade(raw_grade: Any, *, query_id: str, note_id: str, allow_null: bool) -> Optional[int]:
    """校验单条标注等级，严格拒绝 bool、浮点及越界整数。"""
    if raw_grade is None:
        if allow_null:
            return None
        raise ValueError(
            f"查询 {query_id} 的笔记 {note_id} 存在未完成的 null 占位标注，请先标注 0/1/2"
        )
    if isinstance(raw_grade, bool) or not isinstance(raw_grade, int):
        raise ValueError(
            f"查询 {query_id} 的笔记 {note_id} 标注值 {raw_grade!r} 非法，必须为整数 0/1/2"
        )
    if raw_grade not in VALID_GRADES:
        raise ValueError(f"查询 {query_id} 的笔记 {note_id} 标注值 {raw_grade} 越界，仅允许 0/1/2")
    return raw_grade


def parse_golden_data(
    data: Any,
    *,
    source_path: Optional[Path] = None,
    allow_unjudged_null: bool = False,
) -> GoldenSet:
    """将 YAML 反序列化对象解析为 GoldenSet（兼容扁平列表与带 corpus 元信息的字典结构）。"""
    version = 1
    corpus_id: Optional[str] = None
    corpus_path: Optional[str] = None
    corpus_sha256: Optional[str] = None

    if isinstance(data, list):
        raw_queries = data
    elif isinstance(data, Mapping):
        raw_ver = data.get("version", 1)
        if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
            raise ValueError(f"golden set 的 version 字段必须为正整数，收到 {raw_ver!r}")
        version = raw_ver

        raw_corpus = data.get("corpus")
        if raw_corpus is not None:
            if not isinstance(raw_corpus, Mapping):
                raise ValueError("golden set 的 corpus 字段必须为映射对象")
            corpus_id = _clean_optional_str(raw_corpus.get("id"))
            corpus_path = _clean_optional_str(raw_corpus.get("path"))
            corpus_sha256 = _clean_optional_str(raw_corpus.get("sha256"))

        raw_queries = data.get("queries")
        if not isinstance(raw_queries, list):
            raise ValueError("字典形态的 golden set 必须包含 queries 列表")
    else:
        raise ValueError("golden set 顶层必须为列表或包含 queries 的字典")

    parsed_queries: List[GoldenQuery] = []
    for idx, item in enumerate(raw_queries, start=1):
        if not isinstance(item, Mapping):
            raise ValueError(f"第 {idx} 条查询必须为字典对象，收到 {type(item).__name__}")

        raw_id = item.get("id")
        query_id = _clean_optional_str(str(raw_id)) if raw_id is not None else f"q{idx:02d}"
        if not query_id:
            query_id = f"q{idx:02d}"

        raw_query = item.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            raise ValueError(f"查询 {query_id} 缺少非空 query 字段")
        query_text = raw_query.strip()

        raw_type = item.get("type")
        if not isinstance(raw_type, str) or not raw_type.strip():
            raise ValueError(f"查询 {query_id} 缺少非空 type 分层字段")
        query_type = raw_type.strip()

        raw_judgments = item.get("judgments")
        if raw_judgments is None:
            judgments_dict: Dict[str, int] = {}
        elif isinstance(raw_judgments, Mapping):
            judgments_dict = {}
            for raw_nid, raw_grade in raw_judgments.items():
                if raw_nid is None:
                    raise ValueError(f"查询 {query_id} 包含 null note_id 键")
                note_id = str(raw_nid).strip()
                if not note_id:
                    raise ValueError(f"查询 {query_id} 包含空 note_id 键")
                grade = _parse_grade(
                    raw_grade,
                    query_id=query_id,
                    note_id=note_id,
                    allow_null=allow_unjudged_null,
                )
                if grade is not None:
                    judgments_dict[note_id] = grade
        else:
            raise ValueError(f"查询 {query_id} 的 judgments 字段必须为映射或 null")

        notes = _clean_optional_str(item.get("notes"))
        parsed_queries.append(
            GoldenQuery(
                query_id=query_id,
                query=query_text,
                query_type=query_type,
                judgments=judgments_dict,
                notes=notes,
            )
        )

    return GoldenSet(
        queries=tuple(parsed_queries),
        version=version,
        corpus_id=corpus_id,
        corpus_path=corpus_path,
        corpus_sha256=corpus_sha256,
        source_path=source_path.resolve() if source_path is not None else None,
    )


def load_golden_set(path: Path, *, allow_unjudged_null: bool = False) -> GoldenSet:
    """从磁盘加载并解析 golden_set.yaml。"""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"未找到 golden set 文件: {resolved}")
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8-sig"))
    return parse_golden_data(
        raw,
        source_path=resolved,
        allow_unjudged_null=allow_unjudged_null,
    )


def validate_golden_set(
    golden: GoldenSet,
    *,
    corpus_note_ids: Optional[Set[str]] = None,
    strict_types: bool = False,
) -> GoldenValidationResult:
    """对已解析的 GoldenSet 执行完整性与语义一致性校验（纯函数）。"""
    errors: List[str] = []
    warnings: List[str] = []

    if not golden.queries:
        errors.append("golden set 不含任何查询条目")
        return GoldenValidationResult(errors=tuple(errors), warnings=tuple(warnings))

    seen_ids: Set[str] = set()
    seen_texts: Dict[str, str] = {}

    for item in golden.queries:
        if item.query_id in seen_ids:
            errors.append(f"重复的查询 ID: {item.query_id}")
        seen_ids.add(item.query_id)

        norm_text = item.query.casefold()
        if norm_text in seen_texts:
            warnings.append(
                f"重复的查询文本 {item.query!r}（{seen_texts[norm_text]} 与 {item.query_id}）"
            )
        else:
            seen_texts[norm_text] = item.query_id

        if item.query_type not in CANONICAL_QUERY_TYPES:
            msg = f"查询 {item.query_id} 使用了非标准分层 type={item.query_type!r}"
            if strict_types:
                errors.append(msg)
            else:
                warnings.append(msg)

        for nid, rel in item.judgments.items():
            if isinstance(rel, bool) or not isinstance(rel, int) or rel not in VALID_GRADES:
                errors.append(f"查询 {item.query_id} 的笔记 {nid} 标注值 {rel!r} 非法")
            if corpus_note_ids is not None and nid not in corpus_note_ids:
                errors.append(f"查询 {item.query_id} 标注了语料中不存在的 note_id: {nid}")

        if item.query_type == "no_answer":
            if item.has_positive_judgments:
                errors.append(
                    f"无答案查询 {item.query_id}（type=no_answer）不得包含正例（1 或 2）标注"
                )
        elif not item.has_positive_judgments:
            warnings.append(
                f"可回答查询 {item.query_id}（type={item.query_type}）当前没有正例（1 或 2）标注，"
                "将不会计入 NDCG/Recall/MRR 均值"
            )

    present_types = {q.query_type for q in golden.queries}
    missing_types = [t for t in CANONICAL_QUERY_TYPES if t not in present_types]
    if missing_types:
        warnings.append(f"未覆盖规范分层: {', '.join(missing_types)}")

    return GoldenValidationResult(errors=tuple(errors), warnings=tuple(warnings))


def compute_golden_sha256(golden: GoldenSet) -> str:
    """计算 GoldenSet 内容的确定性 SHA-256（忽略路径与注释差异，用于基线对齐校验）。"""
    canonical_payload = {
        "version": golden.version,
        "corpus_id": golden.corpus_id,
        "corpus_sha256": golden.corpus_sha256,
        "queries": [
            {
                "id": q.query_id,
                "query": q.query,
                "type": q.query_type,
                "judgments": sorted((str(k), int(v)) for k, v in q.judgments.items()),
            }
            for q in golden.queries
        ],
    }
    encoded = json.dumps(canonical_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_query_list_yaml(path: Path) -> List[Dict[str, str]]:
    """读取待做候选池（pooling）的查询列表文件（支持 YAML 列表或纯文本逐行查询）。"""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"未找到查询列表文件: {resolved}")
    text = resolved.read_text(encoding="utf-8-sig")
    if resolved.suffix.lower() in (".txt",):
        out: List[Dict[str, str]] = []
        seq = 0
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            seq += 1
            out.append({"id": f"q{seq:02d}", "query": stripped, "type": "rare_term"})
        return out

    raw = yaml.safe_load(text)
    if isinstance(raw, Mapping) and isinstance(raw.get("queries"), list):
        items: Sequence[Any] = raw["queries"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("查询列表 YAML 顶层必须为列表或包含 queries 列表的字典")

    parsed: List[Dict[str, str]] = []
    for idx, item in enumerate(items, start=1):
        if isinstance(item, str) and item.strip():
            parsed.append({"id": f"q{idx:02d}", "query": item.strip(), "type": "rare_term"})
        elif isinstance(item, Mapping):
            q_text = _clean_optional_str(item.get("query"))
            if not q_text:
                raise ValueError(f"第 {idx} 条查询缺少非空 query 字段")
            raw_id = item.get("id")
            q_id = _clean_optional_str(str(raw_id)) if raw_id is not None else f"q{idx:02d}"
            q_type = _clean_optional_str(item.get("type")) or "rare_term"
            parsed.append({"id": q_id or f"q{idx:02d}", "query": q_text, "type": q_type})
        else:
            raise ValueError(f"第 {idx} 条查询格式非法: {item!r}")
    return parsed
