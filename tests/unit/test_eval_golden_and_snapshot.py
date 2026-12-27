"""Golden set 解析强校验、语料冻结快照与候选池合并单测（#452 A2）。

命名严格避开 conftest.py 慢测自动打标关键词，确保全量进入 Fast CI（0 deselected）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from jfox.eval.golden import (
    CANONICAL_QUERY_TYPES,
    compute_golden_sha256,
    load_golden_set,
    parse_golden_data,
    validate_golden_set,
)
from jfox.eval.snapshot import (
    MANIFEST_FILENAME,
    build_pooling_candidates,
    compute_corpus_manifest,
    freeze_kb_snapshot,
    merge_pooling_into_golden,
    render_pooling_draft_yaml,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_note(path: Path, note_id: str, title: str, body: str, *, archived: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arch_line = "archived: true\n" if archived else ""
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\n{arch_line}---\n\n# {title}\n\n{body}\n",
        encoding="utf-8",
    )


class TestGoldenParsingAndValidation:
    """校验双格式 YAML 解析、非法分级拒识与仓库内置 golden_set.yaml 完整性。"""

    def test_flat_list_and_structured_dict_formats(self, tmp_path: Path):
        flat = [
            {"query": "Louvain 算法", "type": "rare_term", "judgments": {"n1": 2, "n2": 0}},
            {"query": "量子计算", "type": "no_answer", "judgments": {"n1": 0}},
        ]
        gs_flat = parse_golden_data(flat)
        assert len(gs_flat.queries) == 2
        assert gs_flat.queries[0].query_id == "q01"
        assert gs_flat.queries[1].query_id == "q02"

        structured = {
            "version": 1,
            "corpus": {"id": "snap-1", "path": "eval_corpus", "sha256": "abc123"},
            "queries": [
                {"id": "q01", "query": "Louvain 算法", "type": "rare_term", "judgments": {"n1": 2}}
            ],
        }
        gs_file = tmp_path / "golden.yaml"
        gs_struct = parse_golden_data(structured, source_path=gs_file)
        assert gs_struct.corpus_id == "snap-1"
        assert gs_struct.resolve_corpus_dir() == (tmp_path / "eval_corpus").resolve()
        assert compute_golden_sha256(gs_struct) == compute_golden_sha256(
            parse_golden_data(structured)
        )

    def test_rejects_bool_null_out_of_range_and_no_answer_positive(self):
        # 拒绝 bool 当作 1/0
        with pytest.raises(ValueError, match="整数 0/1/2"):
            parse_golden_data([{"query": "x", "type": "rare_term", "judgments": {"n1": True}}])
        # 拒绝越界等级 3
        with pytest.raises(ValueError, match="越界"):
            parse_golden_data([{"query": "x", "type": "rare_term", "judgments": {"n1": 3}}])
        # 默认拒绝未标注 null 占位；allow_unjudged_null=True 时跳过 null
        with pytest.raises(ValueError, match="null 占位标注"):
            parse_golden_data([{"query": "x", "type": "rare_term", "judgments": {"n1": None}}])
        draft = parse_golden_data(
            [{"query": "x", "type": "rare_term", "judgments": {"n1": 2, "n2": None}}],
            allow_unjudged_null=True,
        )
        assert dict(draft.queries[0].judgments) == {"n1": 2}

        # no_answer 含正例标注与语料缺失 note_id 均被 validate 拒绝
        bad_gs = parse_golden_data(
            [
                {"id": "q1", "query": "空题", "type": "no_answer", "judgments": {"n1": 1}},
                {"id": "q2", "query": "正常", "type": "rare_term", "judgments": {"ghost_id": 2}},
            ]
        )
        res = validate_golden_set(bad_gs, corpus_note_ids={"n1"}, strict_types=True)
        assert not res.ok
        assert any("no_answer" in e for e in res.errors)
        assert any("ghost_id" in e for e in res.errors)

    def test_repo_builtin_golden_set_and_corpus_manifest_match(self):
        golden_path = REPO_ROOT / "tests" / "data" / "golden_set.yaml"
        assert golden_path.is_file()
        golden = load_golden_set(golden_path)
        assert 20 <= len(golden.queries) <= 30

        present_types = {q.query_type for q in golden.queries}
        assert set(CANONICAL_QUERY_TYPES).issubset(present_types)

        corpus_dir = golden.resolve_corpus_dir()
        assert corpus_dir is not None and corpus_dir.is_dir()
        manifest = compute_corpus_manifest(corpus_dir)
        assert manifest.note_count >= 40
        assert golden.corpus_sha256 == manifest.corpus_sha256

        val = validate_golden_set(golden, corpus_note_ids=set(manifest.note_ids), strict_types=True)
        assert val.ok, f"builtin golden set invalid: {val.errors}"
        assert val.warnings == ()


class TestSnapshotFreezeAndPoolingMerge:
    """校验只读快照冻结、确定性清单哈希与候选池增量合并。"""

    def test_freeze_snapshot_is_readonly_deterministic_and_guards_overwrite(self, tmp_path: Path):
        src = tmp_path / "src_kb"
        _write_note(src / "notes" / "permanent" / "b.md", "id_b", "Title B", "Content B")
        _write_note(src / "notes" / "permanent" / "a.md", "id_a", "Title A", "Content A")
        _write_note(
            src / "notes" / "permanent" / "old.md", "id_old", "Archived", "Old", archived=True
        )
        (src / ".zk").mkdir(parents=True)
        (src / ".zk" / "dummy.txt").write_text("do not copy", encoding="utf-8")

        dst = tmp_path / "frozen_snap"
        manifest = freeze_kb_snapshot(src, dst, source_kb="my_kb")
        assert manifest.note_count == 2
        assert manifest.note_ids == ("id_a", "id_b")
        assert (dst / MANIFEST_FILENAME).is_file()
        assert not (dst / ".zk").exists()
        saved_meta = json.loads((dst / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        assert saved_meta["corpus_sha256"] == manifest.corpus_sha256

        # 重新扫描导出快照的 sha256 与冻结前 100% 一致
        recheck = compute_corpus_manifest(dst)
        assert recheck.corpus_sha256 == manifest.corpus_sha256

        # 非空目标目录默认拒绝覆盖，显式 overwrite=True 才放行
        with pytest.raises(FileExistsError):
            freeze_kb_snapshot(src, dst)
        manifest_overwrite = freeze_kb_snapshot(src, dst, overwrite=True)
        assert manifest_overwrite.corpus_sha256 == manifest.corpus_sha256

    def test_duplicate_note_id_rejected_by_manifest(self, tmp_path: Path):
        src = tmp_path / "dup_corpus"
        _write_note(src / "a.md", "same_id", "A", "Body A")
        _write_note(src / "b.md", "same_id", "B", "Body B")
        with pytest.raises(ValueError, match="重复 note_id"):
            compute_corpus_manifest(src)

    def test_pooling_union_and_incremental_merge_preserves_existing_grades(self):
        cases = [{"id": "q01", "query": "RRF 融合", "type": "rare_term"}]

        def _dense(text: str, k: int):
            return [
                {"id": "n1", "metadata": {"title": "RRF 核心"}, "distance": 0.25},
                {"id": "n3", "metadata": {"title": "新模型召回"}, "distance": 0.35},
            ]

        def _lexical(text: str, k: int):
            return [
                {"id": "n1", "metadata": {"title": "RRF 核心"}, "score": 5.0},
                {"id": "n2", "metadata": {"title": "BM25 详情"}, "score": 3.0},
            ]

        pools = build_pooling_candidates(
            cases,
            semantic_search_fn=_dense,
            keyword_search_fn=_lexical,
            top_k=10,
        )
        assert len(pools) == 1
        cand_ids = [c.note_id for c in pools[0].candidates]
        # 双路共识 n1 排最前
        assert cand_ids[0] == "n1"
        assert set(cand_ids) == {"n1", "n2", "n3"}

        existing = parse_golden_data(
            [
                {
                    "id": "q01",
                    "query": "RRF 融合",
                    "type": "rare_term",
                    "judgments": {"n1": 2, "n2": 1},
                }
            ]
        )
        merged = merge_pooling_into_golden(existing, pools)
        assert merged[0]["existing_judgments"] == {"n1": 2, "n2": 1}
        assert [c.note_id for c in merged[0]["new_candidates"]] == ["n3"]

        draft_yaml = render_pooling_draft_yaml(
            merged, corpus_id="snap-1", corpus_path="eval_corpus", corpus_sha256="deadbeef"
        )
        parsed_draft = yaml.safe_load(draft_yaml)
        j = parsed_draft["queries"][0]["judgments"]
        assert j["n1"] == 2
        assert j["n2"] == 1
        assert j["n3"] is None

    def test_crlf_sha_parity_ancestor_guard_and_id_collision_safe_merge(self, tmp_path: Path):
        # 1. Windows CRLF 与 Linux LF 产出完全一致的 corpus_sha256（用 write_bytes 避免 Windows write_text 二次转 CRLF）
        lf_dir = tmp_path / "lf"
        crlf_dir = tmp_path / "crlf"
        lf_dir.mkdir(parents=True)
        crlf_dir.mkdir(parents=True)
        lf_bytes = (
            "---\nid: 'id1'\ntitle: Title\ntype: permanent\n---\n\nLine 1\nLine 2\n"
        ).encode("utf-8")
        (lf_dir / "a.md").write_bytes(lf_bytes)
        (crlf_dir / "a.md").write_bytes(lf_bytes.replace(b"\n", b"\r\n"))
        assert (
            compute_corpus_manifest(lf_dir).corpus_sha256
            == compute_corpus_manifest(crlf_dir).corpus_sha256
        )

        # 2. freeze_kb_snapshot 禁止目标为源的祖先目录，且源目录扫描失败前绝不删旧快照
        parent = tmp_path / "parent"
        src_child = parent / "child_kb"
        _write_note(src_child / "a.md", "id1", "A", "Body")
        with pytest.raises(ValueError, match="父子包含关系"):
            freeze_kb_snapshot(src_child, parent, overwrite=True)

        bad_src = tmp_path / "bad_src"
        _write_note(bad_src / "1.md", "dup", "A", "Body")
        _write_note(bad_src / "2.md", "dup", "B", "Body")
        existing_dst = tmp_path / "existing_snap"
        existing_dst.mkdir()
        sentinel = existing_dst / "keep_me.txt"
        sentinel.write_text("safe", encoding="utf-8")
        with pytest.raises(ValueError, match="重复 note_id"):
            freeze_kb_snapshot(bad_src, existing_dst, overwrite=True)
        assert sentinel.is_file()  # 扫描失败未破坏旧快照

        # 3. merge_pooling_into_golden 新增未带 ID 的条目不会撞号覆盖旧 q01
        existing = parse_golden_data(
            [{"id": "q01", "query": "旧问题", "type": "rare_term", "judgments": {"n1": 2}}]
        )
        new_pools = build_pooling_candidates(
            [{"id": "q01", "query": "全新问题", "type": "common_query"}],
            keyword_search_fn=lambda _t, _k: [{"id": "n2", "metadata": {"title": "新候选"}}],
            top_k=5,
        )
        merged = merge_pooling_into_golden(existing, new_pools)
        by_text = {e["query"]: e for e in merged}
        assert set(by_text) == {"旧问题", "全新问题"}
        assert by_text["旧问题"]["id"] == "q01"
        assert by_text["旧问题"]["existing_judgments"] == {"n1": 2}
        assert by_text["全新问题"]["id"] != "q01"
        assert by_text["全新问题"]["existing_judgments"] == {}
        assert [c.note_id for c in by_text["全新问题"]["new_candidates"]] == ["n2"]
