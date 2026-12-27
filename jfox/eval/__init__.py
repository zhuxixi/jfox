"""JFox 检索质量评测基建核心包（#452 / Epic #723）。

顶层严格零重依赖（不导入 torch / transformers / sentence_transformers / chromadb / numpy），
供开发评测脚本（scripts/eval_retrieval.py）与后续 #719（jfox eval bench）共同调用。
"""

from .golden import (
    CANONICAL_QUERY_TYPES,
    VALID_GRADES,
    GoldenQuery,
    GoldenSet,
    GoldenValidationResult,
    compute_golden_sha256,
    load_golden_set,
    parse_golden_data,
    parse_query_list_yaml,
    validate_golden_set,
)
from .metrics import (
    EvalSummary,
    NoAnswerStats,
    QueryEvalResult,
    StratumMetrics,
    aggregate_eval_results,
    compare_eval_reports,
    evaluate_query,
    extract_min_distance,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    unique_notes_at_k,
    unjudged_rate_at_k,
)
from .report import format_report_markdown, report_to_dict
from .runner import VALID_EVAL_MODES, EvalReport, run_retrieval_eval
from .snapshot import (
    MANIFEST_FILENAME,
    CorpusFileEntry,
    CorpusManifest,
    PoolingCandidate,
    QueryPool,
    build_pooling_candidates,
    compute_corpus_manifest,
    freeze_kb_snapshot,
    merge_pooling_into_golden,
    render_pooling_draft_yaml,
)

__all__ = [
    "CANONICAL_QUERY_TYPES",
    "MANIFEST_FILENAME",
    "VALID_EVAL_MODES",
    "VALID_GRADES",
    "CorpusFileEntry",
    "CorpusManifest",
    "EvalReport",
    "EvalSummary",
    "GoldenQuery",
    "GoldenSet",
    "GoldenValidationResult",
    "NoAnswerStats",
    "PoolingCandidate",
    "QueryEvalResult",
    "QueryPool",
    "StratumMetrics",
    "aggregate_eval_results",
    "build_pooling_candidates",
    "compare_eval_reports",
    "compute_corpus_manifest",
    "compute_golden_sha256",
    "evaluate_query",
    "extract_min_distance",
    "format_report_markdown",
    "freeze_kb_snapshot",
    "load_golden_set",
    "merge_pooling_into_golden",
    "mrr_at_k",
    "ndcg_at_k",
    "parse_golden_data",
    "parse_query_list_yaml",
    "recall_at_k",
    "render_pooling_draft_yaml",
    "report_to_dict",
    "run_retrieval_eval",
    "unique_notes_at_k",
    "unjudged_rate_at_k",
    "validate_golden_set",
]
