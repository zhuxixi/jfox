"""Similarity baseline and candidate dedup judgment for the S2 gate.

Pure functions live at the top of the module; the I/O layer (Chroma snapshot,
note index, embedding daemon) lives below and is imported lazily so importing
this module never loads a model or ChromaDB.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence

import numpy as np

from .config import ZKConfig
from .index_state import (
    evaluate_index_compatibility,
    extract_index_fingerprint,
    format_fingerprint_mismatch_warning,
    load_index_state,
)
from .models import NoteType
from .note_index import NoteMeta

logger = logging.getLogger(__name__)


class SimilarityError(RuntimeError):
    """Raised when the permanent vector snapshot cannot be read safely."""


@dataclass
class LiveRecords:
    """Live permanent notes with their stored vectors, sorted by note id."""

    ids: List[str]
    titles: List[str]
    matrix: np.ndarray


def classify_vector_id(
    note_id: str, permanent_meta: Mapping[str, NoteMeta]
) -> Literal["ghost", "archived", "live"]:
    """Classify a permanent vector row as ghost / archived / live.

    ghost: no matching permanent note on disk; archived: frontmatter marks it
    archived; live: active permanent note. Duplicate rows are handled by the
    caller's ``seen`` set, not here.
    """
    meta = permanent_meta.get(note_id)
    if meta is None:
        return "ghost"
    if meta.archived:
        return "archived"
    return "live"


def filter_live_records(
    vector_ids: Sequence[str],
    vector_meta: Sequence[Optional[Mapping[str, Any]]],
    embeddings: np.ndarray,
    permanent_meta: Mapping[str, NoteMeta],
) -> LiveRecords:
    """Filter a Chroma snapshot down to live permanent rows.

    Archived, ghost and duplicate id rows are skipped; records are sorted by
    note id so downstream sampling is deterministic.
    """
    matrix = np.asarray(embeddings, dtype=np.float32)
    if len(vector_ids) != len(vector_meta):
        raise SimilarityError(
            f"Corrupt permanent vector data: ids={len(vector_ids)}, metadata={len(vector_meta)}"
        )
    if matrix.ndim != 2 or matrix.shape[0] != len(vector_ids):
        raise SimilarityError(
            f"Corrupt permanent vector data: ids={len(vector_ids)}, "
            f"embeddings_shape={matrix.shape}"
        )
    records: List[tuple[str, str, np.ndarray]] = []
    seen = set()
    for index, note_id in enumerate(vector_ids):
        if note_id in seen:
            continue
        if classify_vector_id(note_id, permanent_meta) != "live":
            continue
        seen.add(note_id)
        records.append((note_id, permanent_meta[note_id].title, matrix[index]))
    records.sort(key=lambda record: record[0])
    if not records:
        return LiveRecords(
            ids=[], titles=[], matrix=np.empty((0, matrix.shape[1]), dtype=np.float32)
        )
    return LiveRecords(
        ids=[record[0] for record in records],
        titles=[record[1] for record in records],
        matrix=np.asarray([record[2] for record in records], dtype=np.float32),
    )


MIN_BASELINE_NOTES = 30
MAX_FULL_COMPUTE_NOTES = 5000
MAX_BASELINE_QUERIES = 512
DEFAULT_CHUNK_SIZE = 512
# Default S2 percentile policy:
# - 512-dim CPU default (BAAI/bge-small-zh-v1.5) & uncalibrated dims: 20/90 (#586 dogfood, 2026-10-28)
# - 1024-dim GPU default (BAAI/bge-m3): 45/90 (#714 paired benchmark, 2026-12-27)
DEFAULT_PASS_BELOW = 20
DEFAULT_PASS_BELOW_1024 = 45
DEFAULT_GRAY_BELOW = 90
DIMENSION_DEFAULT_PASS_BELOW: Mapping[int, int] = {
    1024: DEFAULT_PASS_BELOW_1024,
}
QUANTILE_POINTS = (50, 75, 90, 95, 99)

PolicySource = Literal[
    "default", "dimension_default", "global_config", "model_config", "kb_config", "cli"
]


@dataclass(frozen=True)
class ResolvedPolicy:
    """Effective S2 percentile policy and its provenance."""

    pass_below: int
    gray_below: int
    source: PolicySource

    def to_dict(self) -> Dict[str, int]:
        return {"pass_below": self.pass_below, "gray_below": self.gray_below}


def default_policy_for_dimension(dimension: int) -> tuple[int, int]:
    """Return calibrated built-in ``(pass_below, gray_below)`` for an embedding dimension."""
    return (
        DIMENSION_DEFAULT_PASS_BELOW.get(dimension, DEFAULT_PASS_BELOW),
        DEFAULT_GRAY_BELOW,
    )


def _valid_int_percentile(value: Any, *, low: int, high: int) -> Optional[int]:
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def resolve_policy(
    *,
    dimension: int = 0,
    kb_name: Optional[str] = None,
    model_name: Optional[str] = None,
    config_policy: Optional[Any] = None,
    cli_pass_below: Optional[int] = None,
    cli_gray_below: Optional[int] = None,
) -> ResolvedPolicy:
    """Resolve effective S2 policy across CLI > KB config > model config > global config > dimension default.

    Config-layer conflicts fall back safely to the built-in dimension default with a warning.
    Explicit CLI overrides are validated strictly and raise ``ValueError`` when invalid.
    """
    base_pass, base_gray = default_policy_for_dimension(dimension)
    base_source: PolicySource = (
        "dimension_default" if dimension in DIMENSION_DEFAULT_PASS_BELOW else "default"
    )
    eff_pass, eff_gray, source = base_pass, base_gray, base_source

    if config_policy is not None:
        cand_pass = base_pass
        cand_gray = base_gray
        used_global = False
        used_model = False
        used_kb = False

        g_pass = _valid_int_percentile(getattr(config_policy, "pass_below", None), low=0, high=99)
        g_gray = _valid_int_percentile(getattr(config_policy, "gray_below", None), low=1, high=100)
        if g_pass is not None:
            cand_pass = g_pass
            used_global = True
        if g_gray is not None:
            cand_gray = g_gray
            used_global = True

        model_overrides = getattr(config_policy, "model_overrides", None)
        norm_model = (
            model_name.strip()
            if isinstance(model_name, str)
            and model_name.strip()
            and model_name.strip().lower() not in ("auto", "unknown", "unavailable")
            else None
        )
        if norm_model and isinstance(model_overrides, Mapping):
            mov = model_overrides.get(norm_model)
            if mov is not None:
                m_pass = _valid_int_percentile(getattr(mov, "pass_below", None), low=0, high=99)
                m_gray = _valid_int_percentile(getattr(mov, "gray_below", None), low=1, high=100)
                if m_pass is not None:
                    cand_pass = m_pass
                    used_model = True
                if m_gray is not None:
                    cand_gray = m_gray
                    used_model = True

        overrides = getattr(config_policy, "overrides", None)
        if kb_name and isinstance(overrides, Mapping):
            ov = overrides.get(kb_name)
            if ov is not None:
                ov_pass = _valid_int_percentile(getattr(ov, "pass_below", None), low=0, high=99)
                ov_gray = _valid_int_percentile(getattr(ov, "gray_below", None), low=1, high=100)
                if ov_pass is not None:
                    cand_pass = ov_pass
                    used_kb = True
                if ov_gray is not None:
                    cand_gray = ov_gray
                    used_kb = True

        if used_global or used_model or used_kb:
            if 0 <= cand_pass < cand_gray <= 100:
                eff_pass, eff_gray = cand_pass, cand_gray
                if used_kb:
                    source = "kb_config"
                elif used_model:
                    source = "model_config"
                else:
                    source = "global_config"
            else:
                logger.warning(
                    "Invalid configured similarity policy "
                    "(pass_below=%s, gray_below=%s for kb=%s, model=%s); "
                    "falling back to built-in default %s/%s",
                    cand_pass,
                    cand_gray,
                    kb_name,
                    norm_model,
                    base_pass,
                    base_gray,
                )

    if cli_pass_below is not None or cli_gray_below is not None:
        if cli_pass_below is not None and (
            isinstance(cli_pass_below, bool) or not isinstance(cli_pass_below, int)
        ):
            raise ValueError("require 0 <= pass_below < gray_below <= 100")
        if cli_gray_below is not None and (
            isinstance(cli_gray_below, bool) or not isinstance(cli_gray_below, int)
        ):
            raise ValueError("require 0 <= pass_below < gray_below <= 100")
        final_pass = cli_pass_below if cli_pass_below is not None else eff_pass
        final_gray = cli_gray_below if cli_gray_below is not None else eff_gray
        if not 0 <= final_pass < final_gray <= 100:
            raise ValueError("require 0 <= pass_below < gray_below <= 100")
        eff_pass, eff_gray = final_pass, final_gray
        source = "cli"

    return ResolvedPolicy(pass_below=eff_pass, gray_below=eff_gray, source=source)


def serialize_document(title: str, content: str) -> str:
    """Mirror vector_store.add_note's indexed document exactly.

    Keep this identical to ``jfox/vector_store.py`` ``add_note``:
    ``document = f"{note.title}\\n{note.content}"``.
    """
    return f"{title}\n{content}"


def chunk_ranges(count: int, chunk_size: int = DEFAULT_CHUNK_SIZE) -> List[tuple[int, int]]:
    """Return ``(start, end)`` half-open blocks covering ``[0, count)``."""
    if count < 0:
        raise ValueError("count must be non-negative")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    return [(start, min(start + chunk_size, count)) for start in range(0, count, chunk_size)]


def _normalize_rows(matrix: np.ndarray) -> np.ndarray:
    arr = np.asarray(matrix, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError("matrix must be two-dimensional")
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    return np.divide(arr, norms, out=np.zeros_like(arr), where=norms != 0)


def nearest_neighbor_scores_for(
    queries: np.ndarray,
    corpus: np.ndarray,
    *,
    query_indices: Optional[Sequence[int]] = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> np.ndarray:
    """Return each query row's max cosine against the corpus, excluding self.

    ``query_indices[i]`` is the corpus row corresponding to query row ``i``;
    it is excluded from that row's maximum. Zero-norm rows score 0.
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    normalized_queries = _normalize_rows(queries)
    normalized_corpus = _normalize_rows(corpus)
    query_count = normalized_queries.shape[0]
    corpus_count = normalized_corpus.shape[0]
    if query_count == 0:
        return np.empty(0, dtype=np.float32)
    if corpus_count == 0:
        return np.zeros(query_count, dtype=np.float32)

    scores = np.zeros(query_count, dtype=np.float32)
    for start, end in chunk_ranges(query_count, chunk_size):
        block = normalized_queries[start:end] @ normalized_corpus.T
        if query_indices is not None:
            for local, corpus_index in enumerate(query_indices[start:end]):
                if 0 <= corpus_index < corpus_count:
                    block[local, corpus_index] = -np.inf
        row_max = block.max(axis=1)
        row_max[~np.isfinite(row_max)] = 0.0
        scores[start:end] = row_max
    return scores


def nearest_neighbor_scores(matrix: np.ndarray, chunk_size: int = DEFAULT_CHUNK_SIZE) -> np.ndarray:
    """Return each row's nearest-neighbor cosine within the same matrix."""
    arr = np.asarray(matrix, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError("matrix must be two-dimensional")
    return nearest_neighbor_scores_for(
        arr,
        arr,
        query_indices=list(range(arr.shape[0])),
        chunk_size=chunk_size,
    )


def quantiles(values: Sequence[float], ps: Sequence[float] = QUANTILE_POINTS) -> Dict[str, float]:
    """Return ``pXX`` quantiles; empty input yields zeros for every point."""
    arr = np.asarray(values, dtype=np.float32)
    if arr.size == 0:
        return {f"p{int(point)}": 0.0 for point in ps}
    return {f"p{int(point)}": float(np.percentile(arr, point)) for point in ps}


def percentile_rank(value: float, sorted_values: Sequence[float]) -> float:
    """Return the percentage of values strictly below ``value``."""
    arr = np.sort(np.asarray(sorted_values, dtype=np.float32))
    if arr.size == 0:
        return 0.0
    return float(100.0 * np.searchsorted(arr, value, side="left") / arr.size)


def classify_verdict(
    percentile: float,
    pass_below: int = DEFAULT_PASS_BELOW,
    gray_below: int = DEFAULT_GRAY_BELOW,
) -> str:
    """Map a percentile to ``new`` / ``gray`` / ``covered``."""
    if not 0 <= pass_below < gray_below <= 100:
        raise ValueError("require 0 <= pass_below < gray_below <= 100")
    if percentile < pass_below:
        return "new"
    if percentile < gray_below:
        return "gray"
    return "covered"


def baseline_is_usable(note_count: int) -> bool:
    """A baseline needs enough notes for stable percentiles."""
    return note_count >= MIN_BASELINE_NOTES


def baseline_query_indices(note_count: int) -> Optional[List[int]]:
    """Return the query row indices used to compute the baseline.

    ``None`` means every note is used (N ≤ ``MAX_FULL_COMPUTE_NOTES``); otherwise
    an equal-interval sample of ``MAX_BASELINE_QUERIES`` indices spanning the
    full note id range, so the distribution is not biased toward the front.
    """
    if note_count <= MAX_FULL_COMPUTE_NOTES:
        return None
    return np.linspace(0, note_count - 1, MAX_BASELINE_QUERIES, dtype=int).tolist()


def load_live_records(cfg: ZKConfig) -> LiveRecords:
    """Read the current Chroma snapshot and filter it to live permanent notes."""
    from .note_index import get_note_index
    from .vector_store import VectorStore, VectorStoreReadError

    if not (cfg.chroma_dir / "chroma.sqlite3").is_file():
        return LiveRecords(ids=[], titles=[], matrix=np.empty((0, 0), dtype=np.float32))
    note_index = get_note_index(cfg)
    permanent_meta = {
        meta.id: meta for meta in note_index.get_all_meta() if meta.type == NoteType.PERMANENT
    }
    vector_store = VectorStore(persist_directory=cfg.chroma_dir)
    try:
        vector_ids, vector_meta, embeddings = vector_store.get_all_embeddings("permanent")
    except VectorStoreReadError as exc:
        raise SimilarityError(str(exc)) from exc
    return filter_live_records(vector_ids, vector_meta, embeddings, permanent_meta)


STATS_FILENAME = "similarity_stats.json"
STATS_VERSION = 1
CACHE_MAX_AGE = timedelta(days=7)


@dataclass
class Baseline:
    """Nearest-neighbor distribution for the current permanent snapshot."""

    model: str
    dimension: int
    note_count: int
    sampled: bool
    quantiles: Dict[str, float]
    nn_values: np.ndarray
    index_rebuilt_at: Optional[str]
    computed_at: str
    from_cache: bool = False

    def to_cache_dict(self) -> dict:
        return {
            "version": STATS_VERSION,
            "model": self.model,
            "dimension": self.dimension,
            "note_count": self.note_count,
            "sampled": self.sampled,
            "quantiles": self.quantiles,
            "nn_values": [float(value) for value in self.nn_values],
            "index_rebuilt_at": self.index_rebuilt_at,
            "computed_at": self.computed_at,
        }


def baseline_public_dict(baseline: Baseline) -> dict:
    """Return the stable public shape (no raw nn_values array)."""
    return {
        "p50": baseline.quantiles.get("p50", 0.0),
        "p75": baseline.quantiles.get("p75", 0.0),
        "p90": baseline.quantiles.get("p90", 0.0),
        "p95": baseline.quantiles.get("p95", 0.0),
        "p99": baseline.quantiles.get("p99", 0.0),
        "note_count": baseline.note_count,
        "sampled": baseline.sampled,
    }


def stats_path(cfg: ZKConfig) -> Path:
    return cfg.zk_dir / STATS_FILENAME


def load_cached_baseline(
    cfg: ZKConfig,
    *,
    model: str,
    dimension: int,
    note_count: int,
    index_rebuilt_at: Optional[str],
    now: Optional[datetime] = None,
) -> Optional[Baseline]:
    """Load a cache entry when every key matches and it is under 7 days old.

    Any unreadable, mismatched, expired or malformed entry yields ``None`` so a
    corrupt cache degrades to recomputation instead of failing.
    """
    try:
        data = json.loads(stats_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != STATS_VERSION:
        return None
    if data.get("model") != model or data.get("dimension") != dimension:
        return None
    if data.get("note_count") != note_count:
        return None
    if data.get("index_rebuilt_at") != index_rebuilt_at:
        return None
    try:
        computed_at = datetime.fromisoformat(data["computed_at"])
    except (KeyError, TypeError, ValueError):
        return None
    quantiles_data = data.get("quantiles")
    nn_raw = data.get("nn_values")
    sampled = bool(data.get("sampled"))
    if not isinstance(quantiles_data, dict) or not isinstance(nn_raw, list):
        return None
    if not {f"p{p}" for p in QUANTILE_POINTS}.issubset(quantiles_data.keys()):
        return None
    try:
        quantiles_data = {str(key): float(value) for key, value in quantiles_data.items()}
        nn_values = np.asarray([float(value) for value in nn_raw], dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if computed_at.tzinfo is not None:
        computed_at = computed_at.astimezone().replace(tzinfo=None)
    current = now or datetime.now()
    if current - computed_at > CACHE_MAX_AGE:
        return None
    expected_len = MAX_BASELINE_QUERIES if sampled else note_count
    if len(nn_values) != expected_len:
        return None
    return Baseline(
        model=model,
        dimension=dimension,
        note_count=note_count,
        sampled=sampled,
        quantiles=quantiles_data,
        nn_values=np.sort(nn_values),
        index_rebuilt_at=index_rebuilt_at,
        computed_at=data["computed_at"],
        from_cache=True,
    )


def save_cached_baseline(cfg: ZKConfig, baseline: Baseline) -> bool:
    """Atomically write the cache; failures are reported, never fatal."""
    import tempfile

    path = stats_path(cfg)
    tmp: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(baseline.to_cache_dict(), handle, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        return False
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def current_model_name(cfg: ZKConfig) -> str:
    """Best-effort model label without loading the model.

    Prefers concrete ``cfg.embedding_model``; when ``auto``/empty, falls back to
    the concrete ``embedding_model`` recorded in ``.zk/index_state.json`` (#718).
    """
    raw_cfg = str(cfg.embedding_model or "").strip()
    if raw_cfg and raw_cfg.lower() != "auto":
        return raw_cfg
    fp = extract_index_fingerprint(load_index_state(cfg))
    if fp.embedding_model:
        return fp.embedding_model
    return raw_cfg or "auto"


def compute_baseline(
    cfg: ZKConfig,
    *,
    refresh: bool = False,
    records: Optional[LiveRecords] = None,
    model: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[Baseline]:
    """Compute (or load) the nearest-neighbor baseline for live permanent notes."""
    live = records if records is not None else load_live_records(cfg)
    note_count = len(live.ids)
    if not baseline_is_usable(note_count):
        return None
    dimension = int(live.matrix.shape[1]) if live.matrix.size else 0
    model_name = model or current_model_name(cfg)
    state = load_index_state(cfg) or {}
    index_rebuilt_at = state.get("last_rebuild") if isinstance(state, dict) else None
    if not refresh:
        cached = load_cached_baseline(
            cfg,
            model=model_name,
            dimension=dimension,
            note_count=note_count,
            index_rebuilt_at=index_rebuilt_at,
            now=now,
        )
        if cached is not None:
            return cached

    query_indices = baseline_query_indices(note_count)
    sampled = query_indices is not None
    if query_indices is not None:
        nn_scores = nearest_neighbor_scores_for(
            live.matrix[query_indices],
            live.matrix,
            query_indices=query_indices,
        )
    else:
        nn_scores = nearest_neighbor_scores(live.matrix)

    baseline = Baseline(
        model=model_name,
        dimension=dimension,
        note_count=note_count,
        sampled=sampled,
        quantiles=quantiles(nn_scores),
        nn_values=np.sort(nn_scores),
        index_rebuilt_at=index_rebuilt_at,
        computed_at=(now or datetime.now()).isoformat(timespec="seconds"),
    )
    save_cached_baseline(cfg, baseline)
    return baseline


def _unavailable(
    reason: str,
    *,
    kb_name: str,
    candidate: dict,
    baseline: Optional[Baseline],
    policy: ResolvedPolicy,
    warnings: List[str],
) -> dict:
    return {
        "success": True,
        "kb": kb_name,
        "candidate": candidate,
        "top1": None,
        "matches": [],
        "baseline": baseline_public_dict(baseline) if baseline is not None else None,
        "policy": policy.to_dict(),
        "policy_source": policy.source,
        "verdict": "unavailable",
        "unavailable_reason": reason,
        "warnings": warnings,
    }


def check_candidate(
    cfg: ZKConfig,
    title: str,
    content: str,
    *,
    exclude_id: Optional[str] = None,
    top: int = 3,
    pass_below: Optional[int] = None,
    gray_below: Optional[int] = None,
    kb_name: Optional[str] = None,
    policy_config: Optional[Any] = None,
    refresh: bool = False,
    records: Optional[LiveRecords] = None,
    baseline: Optional[Baseline] = None,
    backend: Any = None,
) -> dict:
    """Compare a candidate note against the library and return a verdict.

    ``backend`` is injectable for tests; production callers leave it ``None``
    so the embedding daemon is used with ``daemon_only=True``.
    """
    import math

    if pass_below is not None and (
        isinstance(pass_below, bool) or not isinstance(pass_below, int) or not 0 <= pass_below < 100
    ):
        raise ValueError("require 0 <= pass_below < gray_below <= 100")
    if gray_below is not None and (
        isinstance(gray_below, bool) or not isinstance(gray_below, int) or not 0 < gray_below <= 100
    ):
        raise ValueError("require 0 <= pass_below < gray_below <= 100")
    if pass_below is not None and gray_below is not None and not pass_below < gray_below:
        raise ValueError("require 0 <= pass_below < gray_below <= 100")
    if top < 1:
        raise ValueError("top must be at least 1")

    warnings: List[str] = []
    if not title:
        warnings.append("title missing; comparison may be less accurate")
    candidate = {"title": title, "chars": len(content)}

    live = records if records is not None else load_live_records(cfg)
    base = (
        baseline if baseline is not None else compute_baseline(cfg, refresh=refresh, records=live)
    )
    resolved_kb = kb_name or cfg.base_dir.name
    dimension = (
        int(live.matrix.shape[1])
        if live.matrix.size
        else (base.dimension if base is not None else 0)
    )
    policy = resolve_policy(
        dimension=dimension,
        kb_name=resolved_kb,
        model_name=current_model_name(cfg),
        config_policy=policy_config,
        cli_pass_below=pass_below,
        cli_gray_below=gray_below,
    )

    if base is None:
        return _unavailable(
            f"baseline needs at least {MIN_BASELINE_NOTES} permanent notes",
            kb_name=resolved_kb,
            candidate=candidate,
            baseline=None,
            policy=policy,
            warnings=warnings,
        )
    if live.matrix.size == 0:
        return _unavailable(
            "no permanent notes with embeddings",
            kb_name=resolved_kb,
            candidate=candidate,
            baseline=base,
            policy=policy,
            warnings=warnings,
        )

    if backend is None:
        from .embedding_backend import get_backend

        backend = get_backend()
    try:
        from .embedding_backend import encode_document_with_backend

        vector = np.asarray(
            encode_document_with_backend(
                backend,
                serialize_document(title, content),
                title=title,
                content=content,
                daemon_only=True,
            ),
            dtype=np.float32,
        )
    except Exception as exc:
        return _unavailable(
            f"embedding unavailable: {exc}",
            kb_name=resolved_kb,
            candidate=candidate,
            baseline=base,
            policy=policy,
            warnings=warnings,
        )
    if vector.ndim != 1 or vector.shape[0] != live.matrix.shape[1]:
        return _unavailable(
            "embedding dimension mismatch; run `jfox index rebuild`",
            kb_name=resolved_kb,
            candidate=candidate,
            baseline=base,
            policy=policy,
            warnings=warnings,
        )

    # 同维度换模型/适配指纹失配 fail-closed 拦截（#718）：防止跨向量空间误判 verdict="new"
    stored_fp = extract_index_fingerprint(load_index_state(cfg))
    if stored_fp.has_model_identity():
        from .embedding_backend import resolve_runtime_identity_from_backend

        runtime = resolve_runtime_identity_from_backend(backend)
        fp_check = evaluate_index_compatibility(
            stored_fp,
            runtime,
            observed_dimension=int(live.matrix.shape[1]),
        )
        if fp_check.status == "mismatch":
            return _unavailable(
                format_fingerprint_mismatch_warning(
                    stored_fp,
                    runtime,
                    fp_check,
                    for_readonly_mount=bool(cfg.readonly),
                    kb_name=resolved_kb,
                ),
                kb_name=resolved_kb,
                candidate=candidate,
                baseline=base,
                policy=policy,
                warnings=warnings,
            )

    norms = np.linalg.norm(live.matrix, axis=1)
    denominator = np.where(norms == 0, 1.0, norms) * (float(np.linalg.norm(vector)) or 1.0)
    scores = (live.matrix @ vector) / denominator
    if exclude_id is not None:
        for index, note_id in enumerate(live.ids):
            if note_id == exclude_id:
                scores[index] = -np.inf

    order = np.argsort(-scores)[:top]
    matches = []
    for index in order:
        score = float(scores[index])
        if not math.isfinite(score):
            continue
        matches.append(
            {
                "id": live.ids[index],
                "title": live.titles[index],
                "score": round(score, 6),
                "percentile": round(percentile_rank(score, base.nn_values), 1),
            }
        )
    if not matches:
        return _unavailable(
            "no comparable permanent notes after exclusion",
            kb_name=resolved_kb,
            candidate=candidate,
            baseline=base,
            policy=policy,
            warnings=warnings,
        )

    top1 = matches[0]
    verdict = classify_verdict(float(top1["percentile"]), policy.pass_below, policy.gray_below)
    return {
        "success": True,
        "kb": resolved_kb,
        "candidate": candidate,
        "top1": top1,
        "matches": matches,
        "baseline": baseline_public_dict(base),
        "policy": policy.to_dict(),
        "policy_source": policy.source,
        "verdict": verdict,
        "unavailable_reason": None,
        "warnings": warnings,
    }
