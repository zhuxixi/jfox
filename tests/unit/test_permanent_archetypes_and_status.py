"""永久笔记 9 套原型模板（subtype）与正交生命周期状态轴（status）单元测试（#736）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from jfox.bm25_index import BM25Index
from jfox.cli import app
from jfox.config import ZKConfig
from jfox.models import (
    VALID_PERMANENT_STATUSES,
    VALID_PERMANENT_SUBTYPES,
    Note,
    NoteType,
    PermanentStatus,
    PermanentSubtype,
    normalize_permanent_status,
    normalize_permanent_subtype,
    validate_as_of,
)
from jfox.note_index import NoteIndex, select_preferred_title_meta, title_priority_key
from jfox.search_engine import HybridSearchEngine, SearchMode
from jfox.search_remote import RemoteSearchEngine, build_search_payload
from jfox.template import TemplateManager

runner = CliRunner()


class TestPermanentModelsAndSerialization:
    """数据模型枚举、校验与三维序列化一致性（to_markdown / to_dict / to_show_dict）。"""

    def test_enum_counts_and_values(self):
        assert VALID_PERMANENT_SUBTYPES == (
            "gotcha",
            "playbook",
            "mechanism",
            "profile",
            "adr",
            "rule",
            "eval",
            "study",
            "snapshot",
        )
        assert VALID_PERMANENT_STATUSES == ("active", "hypothesis", "deprecated")

    def test_normalizers_and_validators(self):
        assert normalize_permanent_subtype(" ADR ") == "adr"
        assert normalize_permanent_subtype("") is None
        assert normalize_permanent_subtype(None) is None
        with pytest.raises(ValueError, match="Invalid subtype"):
            normalize_permanent_subtype("unknown")

        assert normalize_permanent_status(" HYPOTHESIS ") == "hypothesis"
        assert normalize_permanent_status("") is None
        with pytest.raises(ValueError, match="Invalid status"):
            normalize_permanent_status("pending")

        assert validate_as_of("2026-12-27") == "2026-12-27"
        assert validate_as_of("") is None
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            validate_as_of("2026/12/27")

    def test_active_default_does_not_pollute_frontmatter_or_json(self):
        now = datetime(2026, 12, 27, 14, 0, 0)
        n = Note(
            id="202612271400001234",
            title="Plain Permanent",
            content="Body text",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            status=PermanentStatus.ACTIVE.value,
        )
        md = n.to_markdown()
        assert "status:" not in md
        assert "subtype:" not in md
        assert "as_of:" not in md

        d = n.to_dict()
        sd = n.to_show_dict(md)
        for key in ("status", "subtype", "superseded_by", "deprecated_reason", "as_of"):
            assert key not in d
            assert key not in sd

    def test_permanent_fields_three_way_consistency_and_yaml_date_parsing(self):
        now = datetime(2026, 12, 27, 14, 0, 0)
        n = Note(
            id="202612271400005678",
            title="Old Snapshot",
            content="Snapshot content",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype=PermanentSubtype.SNAPSHOT.value,
            status=PermanentStatus.DEPRECATED.value,
            superseded_by="202612271405009999",
            deprecated_reason="replaced by M5",
            as_of="2026-12-27",
        )
        md = n.to_markdown()
        parsed = Note.from_markdown(md)
        assert parsed.subtype == "snapshot"
        assert parsed.status == "deprecated"
        assert parsed.superseded_by == "202612271405009999"
        assert parsed.deprecated_reason == "replaced by M5"
        assert parsed.as_of == "2026-12-27"

        d = parsed.to_dict()
        sd = parsed.to_show_dict(md)
        for key, expected in (
            ("subtype", "snapshot"),
            ("status", "deprecated"),
            ("superseded_by", "202612271405009999"),
            ("deprecated_reason", "replaced by M5"),
            ("as_of", "2026-12-27"),
        ):
            assert d[key] == expected
            assert sd[key] == expected

    def test_from_markdown_handles_unquoted_yaml_date_and_int_superseded_by(self):
        raw = (
            "---\n"
            "id: '202612271400001111'\n"
            "title: Unquoted YAML types\n"
            "type: permanent\n"
            "created: 2026-12-27T14:00:00\n"
            "updated: 2026-12-27T14:00:00\n"
            "tags: []\n"
            "links: []\n"
            "backlinks: []\n"
            "subtype: eval\n"
            "status: deprecated\n"
            "superseded_by: 202612271499990000\n"
            "as_of: 2026-12-27\n"
            "---\n\n"
            "# Unquoted YAML types\n\n"
            "Body\n"
        )
        parsed = Note.from_markdown(raw)
        assert parsed.as_of == "2026-12-27"
        assert parsed.superseded_by == "202612271499990000"

    def test_candidate_status_unchanged(self):
        now = datetime(2026, 12, 27, 14, 0, 0)
        cand = Note(
            id="202612271400002222",
            title="Candidate",
            content="Draft",
            type=NoteType.CANDIDATE,
            created=now,
            updated=now,
            status="pending",
            subtype="adr",  # 非 permanent 不应序列化 permanent 专属字段
        )
        md = cand.to_markdown()
        assert "status: pending" in md
        assert "subtype:" not in md
        assert cand.to_dict()["status"] == "pending"
        assert "subtype" not in cand.to_dict()


class TestPostFilterPolicy:
    """Fast CI 覆盖 #736 后过滤 over-fetch 判定真值表（nodeid 避开 slow 关键字）。"""

    @pytest.mark.parametrize(
        ("include_archived", "include_deprecated", "subtype", "status", "expected"),
        [
            (True, True, None, None, False),
            (True, True, None, "   ", False),
            (True, False, None, None, True),
            (False, True, None, None, True),
            (True, True, "adr", None, True),
            (True, True, None, "active", True),
            (True, False, None, "deprecated", True),
            (True, True, None, "deprecated", True),
        ],
    )
    def test_post_filter_flag_truth_table(
        self,
        include_archived: bool,
        include_deprecated: bool,
        subtype: str | None,
        status: str | None,
        expected: bool,
    ):
        assert (
            HybridSearchEngine._has_post_filter(
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
            is expected
        )


class TestTemplateManagerNineArchetypes:
    """内置 9 套永久笔记原型模板与自定义覆写保护。"""

    def test_builtin_templates_include_four_legacy_and_nine_permanent(self, tmp_path: Path):
        mgr = TemplateManager(tmp_path / "templates")
        templates = {t.name: t for t in mgr.list_templates()}

        for legacy in ("quick", "meeting", "literature", "session"):
            assert legacy in templates
            assert templates[legacy].is_builtin is True

        for subtype in VALID_PERMANENT_SUBTYPES:
            assert subtype in templates
            tpl = templates[subtype]
            assert tpl.is_builtin is True
            assert tpl.note_type == "permanent"
            assert tpl.subtype == subtype
            rendered = mgr.render(subtype, {"title": "My Title", "content": "Hello"})
            assert rendered["note_type"] == "permanent"
            assert rendered["subtype"] == subtype
            assert rendered["title"] == "My Title"
            assert "Hello" in rendered["content"]

    def test_custom_override_is_preserved_across_reinit(self, tmp_path: Path):
        tdir = tmp_path / "templates"
        TemplateManager(tdir)
        eval_path = tdir / "eval.yaml"
        eval_path.write_text(
            "name: eval\n"
            "description: Custom vocabo eval\n"
            "note_type: permanent\n"
            "subtype: eval\n"
            "title_format: '{{title}}'\n"
            "content: '## 对 vocabo 的含义\\n\\n{{content}}'\n"
            "tags: [vocabo]\n"
            "is_builtin: false\n",
            encoding="utf-8",
        )
        mgr2 = TemplateManager(tdir)
        tpl = mgr2.get_template("eval")
        assert tpl is not None
        assert tpl.description == "Custom vocabo eval"
        assert tpl.subtype == "eval"
        assert "对 vocabo 的含义" in tpl.content


class TestNoteIndexAndSearchFiltering:
    """NoteIndex 元数据解析、同名消歧优先级、三模式后过滤与结果富化。"""

    def _write_note(self, cfg: ZKConfig, note_obj: Note) -> Path:
        target = cfg.notes_dir / note_obj.type.value / note_obj.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(note_obj.to_markdown(), encoding="utf-8")
        note_obj.set_filepath(target)
        return target

    def test_note_index_filters_and_title_priority(self, tmp_path: Path):
        cfg = ZKConfig.for_kb(tmp_path / "kb")
        now = datetime(2026, 12, 27, 14, 0, 0)

        n_active = Note(
            id="202612271400000001",
            title="Same Title",
            content="active adr",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype="adr",
        )
        n_hyp = Note(
            id="202612271400000002",
            title="Hypothesis Note",
            content="unverified assumption",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype="eval",
            status="hypothesis",
            as_of="2026-12-27",
        )
        n_dep = Note(
            id="202612271400000003",
            title="Same Title",
            content="deprecated adr",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype="adr",
            status="deprecated",
            superseded_by=n_active.id,
            deprecated_reason="replaced",
        )
        n_arch = Note(
            id="202612271400000004",
            title="Same Title",
            content="archived",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            archived=True,
        )
        for n in (n_active, n_hyp, n_dep, n_arch):
            self._write_note(cfg, n)

        idx = NoteIndex(cfg)
        idx.rebuild()

        # 同名优先级：active > deprecated > archived
        assert title_priority_key(idx.find_by_id(n_active.id)) > title_priority_key(
            idx.find_by_id(n_dep.id)
        )
        assert title_priority_key(idx.find_by_id(n_dep.id)) > title_priority_key(
            idx.find_by_id(n_arch.id)
        )
        winner = select_preferred_title_meta(idx.find_all_by_title("Same Title"))
        assert winner is not None and winner.id == n_active.id

        # 默认 list_meta 排除 archived 和 deprecated
        default_ids = {m.id for m in idx.list_meta()}
        assert default_ids == {n_active.id, n_hyp.id}

        # include_deprecated 放行 deprecated（仍排除 archived）
        with_dep_ids = {m.id for m in idx.list_meta(include_deprecated=True)}
        assert with_dep_ids == {n_active.id, n_hyp.id, n_dep.id}

        # 按 subtype / status 精确筛选
        assert [m.id for m in idx.list_meta(subtype="eval")] == [n_hyp.id]
        assert [m.id for m in idx.list_meta(status="hypothesis")] == [n_hyp.id]
        assert [m.id for m in idx.list_meta(status="deprecated")] == [n_dep.id]
        assert [m.id for m in idx.list_meta(status="active")] == [n_active.id]

    def test_search_engine_all_modes_filter_and_enrich(self, tmp_path: Path):
        cfg = ZKConfig.for_kb(tmp_path / "kb")
        now = datetime(2026, 12, 27, 14, 0, 0)

        n_active = Note(
            id="202612271410000001",
            title="Token Cache ADR",
            content="token cache active decision",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype="adr",
        )
        n_hyp = Note(
            id="202612271410000002",
            title="Token Cache Hypothesis",
            content="token cache unverified hypothesis",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype="eval",
            status="hypothesis",
            as_of="2026-12-27",
        )
        n_dep = Note(
            id="202612271410000003",
            title="Token Cache Old",
            content="token cache deprecated design",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
            subtype="adr",
            status="deprecated",
            superseded_by=n_active.id,
            deprecated_reason="outdated",
        )
        for n in (n_active, n_hyp, n_dep):
            self._write_note(cfg, n)

        idx = NoteIndex(cfg)
        idx.rebuild()

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.rebuild_from_notes([n_active, n_hyp, n_dep])

        class _FakeVS:
            last_dimension_warning = None

            def search(self, query, top_k=5, note_type=None, tags=None):
                return [
                    {
                        "id": n.id,
                        "document": n.content,
                        "metadata": {"title": n.title, "type": n.type.value, "tags": ""},
                        "score": 0.9 - i * 0.05,
                    }
                    for i, n in enumerate((n_dep, n_hyp, n_active))
                ][:top_k]

        engine = HybridSearchEngine(
            vector_store=_FakeVS(), bm25_index=bm25, cfg=cfg, note_index=idx
        )

        for mode in (SearchMode.HYBRID, SearchMode.SEMANTIC, SearchMode.KEYWORD):
            # 默认排除 deprecated，但保留 active 和 hypothesis 并富化元数据
            res = engine.search("token cache", top_k=5, mode=mode)
            ids = {r["id"] for r in res}
            assert ids == {n_active.id, n_hyp.id}
            hyp_item = next(r for r in res if r["id"] == n_hyp.id)
            assert hyp_item["status"] == "hypothesis"
            assert hyp_item["subtype"] == "eval"
            assert hyp_item["as_of"] == "2026-12-27"
            assert hyp_item["metadata"]["status"] == "hypothesis"

            # include_deprecated 放行 deprecated 并带出 superseded_by / deprecated_reason
            res_all = engine.search("token cache", top_k=5, mode=mode, include_deprecated=True)
            assert {r["id"] for r in res_all} == {n_active.id, n_hyp.id, n_dep.id}
            dep_item = next(r for r in res_all if r["id"] == n_dep.id)
            assert dep_item["status"] == "deprecated"
            assert dep_item["superseded_by"] == n_active.id
            assert dep_item["deprecated_reason"] == "outdated"

            # 按 subtype 和 status 组合筛选
            res_sub = engine.search("token cache", top_k=5, mode=mode, subtype="adr")
            assert [r["id"] for r in res_sub] == [n_active.id]

            res_dep_only = engine.search("token cache", top_k=5, mode=mode, status="deprecated")
            assert [r["id"] for r in res_dep_only] == [n_dep.id]

            res_hyp_only = engine.search("token cache", top_k=5, mode=mode, status="hypothesis")
            assert [r["id"] for r in res_hyp_only] == [n_hyp.id]


class TestRemoteSearchBackcompatAndFallback:
    """RemoteSearchEngine 新过滤参数透传与旧 daemon 降级防护。"""

    def test_build_payload_omits_default_new_fields(self):
        payload = build_search_payload(
            query="q",
            top_k=5,
            mode=SearchMode.HYBRID,
            note_type=None,
            tags=None,
            include_archived=False,
            kb="default",
        )
        assert "include_deprecated" not in payload
        assert "subtype" not in payload
        assert "status" not in payload

    def test_build_payload_includes_explicit_filters(self):
        payload = build_search_payload(
            query="q",
            top_k=5,
            mode=SearchMode.HYBRID,
            note_type="permanent",
            tags=None,
            include_archived=False,
            kb="jfox",
            include_deprecated=True,
            subtype="adr",
            status="deprecated",
        )
        assert payload["include_deprecated"] is True
        assert payload["subtype"] == "adr"
        assert payload["status"] == "deprecated"

    def test_old_daemon_without_capability_falls_back_to_local_on_new_filters(self, monkeypatch):
        local_results = [{"id": "local-1", "score": 0.8, "status": "hypothesis"}]
        fake_local = MagicMock()
        fake_local.search.return_value = local_results
        fake_local.last_embed_warning = None
        fake_local.last_dimension_warning = None

        monkeypatch.setattr(
            "jfox.search_remote._post_search",
            lambda payload, timeout: {"results": [{"id": "stale-daemon-1"}]},
        )

        remote = RemoteSearchEngine(kb="default")
        monkeypatch.setattr(remote, "_build_local_engine", lambda: fake_local)

        got = remote.search("q", status="hypothesis")
        assert got == local_results
        fake_local.search.assert_called_once()
        assert fake_local.search.call_args.kwargs["status"] == "hypothesis"

    def test_new_daemon_with_capability_returns_remote_results(self, monkeypatch):
        remote_results = [{"id": "remote-1", "score": 0.9, "subtype": "gotcha"}]
        monkeypatch.setattr(
            "jfox.search_remote._post_search",
            lambda payload, timeout: {
                "results": remote_results,
                "supports_status_filters": True,
            },
        )
        remote = RemoteSearchEngine(kb="default")
        got = remote.search("q", subtype="gotcha")
        assert got == remote_results

    def test_daemon_search_endpoint_forwards_filters_and_advertises_capability(self, monkeypatch):
        from jfox.daemon import search_holder, server

        fake_engine = MagicMock()
        fake_engine._cfg = MagicMock()
        fake_engine.last_embed_warning = None
        fake_engine.last_dimension_warning = None
        fake_engine.search.return_value = [{"id": "n1", "score": 0.9, "subtype": "adr"}]

        monkeypatch.setattr(search_holder, "get_daemon_search", lambda: fake_engine)
        monkeypatch.setattr(search_holder, "get_daemon_search_kb", lambda: "jfox")
        monkeypatch.setattr(search_holder, "get_daemon_search_for_kb", lambda kb: fake_engine)
        monkeypatch.setattr(search_holder, "note_request_served", lambda: None)

        req = server.SearchRequest(
            query="release",
            top_k=5,
            mode="hybrid",
            kb="jfox",
            include_deprecated=True,
            subtype="adr",
            status="deprecated",
        )
        resp = server.search(req)
        assert resp["supports_status_filters"] is True
        assert resp["results"] == [{"id": "n1", "score": 0.9, "subtype": "adr"}]
        call_kw = fake_engine.search.call_args.kwargs
        assert call_kw["include_deprecated"] is True
        assert call_kw["subtype"] == "adr"
        assert call_kw["status"] == "deprecated"


class TestCliWorkflows:
    """CLI 端到端测试：add --template / deprecate / edit / list / search。"""

    def _setup_isolated_env(self, tmp_path: Path, monkeypatch, *, mock_dedup: bool = True) -> Path:
        kb_dir = tmp_path / "kb"
        kb_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = tmp_path / "zk_config.json"

        from jfox import bm25_index as bm25_mod
        from jfox import config as config_mod
        from jfox import global_config as gc_mod
        from jfox import kb_manager as km_mod
        from jfox import note_index as ni_mod
        from jfox import search_engine as se_mod
        from jfox import vector_store as vs_mod

        monkeypatch.setenv("ZK_CONFIG_PATH", str(cfg_file))
        monkeypatch.setenv("ZK_KB_ROOT", str(tmp_path / "kbs"))
        monkeypatch.setenv("JFOX_SEARCH_LOCAL", "1")

        # 初始化单库配置，并 mock 向量存储避免加载 embedding 模型
        old_base = config_mod.config.base_dir
        config_mod.config.base_dir = kb_dir
        config_mod.config.ensure_dirs()

        gc_mod._global_config_manager = None
        km_mod._kb_manager = None
        mgr = gc_mod.GlobalConfigManager(config_path=cfg_file)
        gcfg = mgr.get_config()
        gcfg.knowledge_bases["default"] = gc_mod.KnowledgeBaseEntry(
            name="default",
            path=str(kb_dir),
            created=datetime.now().isoformat(),
            description="test",
        )
        gcfg.default = "default"
        mgr._save()
        monkeypatch.setattr(gc_mod, "_global_config_manager", mgr)
        monkeypatch.setattr(gc_mod, "get_global_config_manager", lambda: mgr)
        monkeypatch.setattr(km_mod, "_kb_manager", None)

        ni_mod.reset_note_index()
        se_mod._search_engine = None
        bm25_mod._bm25_index = None

        fake_vs = MagicMock()
        fake_vs.last_dimension_warning = None
        fake_vs.last_embed_warning = None
        fake_vs.search.return_value = []
        monkeypatch.setattr(vs_mod, "get_vector_store", lambda: fake_vs)
        if mock_dedup:
            monkeypatch.setattr("jfox.add_dedup.check_add_duplicate", lambda *args, **kwargs: None)
            monkeypatch.setattr(
                "jfox.add_dedup.record_added_permanent", lambda *args, **kwargs: None
            )

        monkeypatch.setattr(
            "jfox.config.config.base_dir",
            kb_dir,
        )
        # 确保退出后复原全局单测状态
        monkeypatch.setattr(config_mod.config, "base_dir", kb_dir)
        assert old_base is not None
        return kb_dir

    def test_add_template_deprecate_edit_list_search_roundtrip(self, tmp_path: Path, monkeypatch):
        self._setup_isolated_env(tmp_path, monkeypatch)

        # 1. 使用 snapshot 模板创建：自动设 permanent + subtype=snapshot + 默认当天 as_of
        r_snap = runner.invoke(
            app,
            [
                "add",
                "M4 milestone summary",
                "--title",
                "M4 Snapshot",
                "--template",
                "snapshot",
                "--json",
            ],
        )
        assert r_snap.exit_code == 0, r_snap.output
        snap_data = json.loads(r_snap.output)
        assert snap_data["success"] is True
        snap_id = snap_data["id"]
        assert snap_data["note"]["type"] == "permanent"
        assert snap_data["note"]["subtype"] == "snapshot"
        assert snap_data["note"]["as_of"] == datetime.now().strftime("%Y-%m-%d")

        # 2. 创建 hypothesis 永久笔记
        r_hyp = runner.invoke(
            app,
            [
                "add",
                "Hypothesis about cloze distractors",
                "--title",
                "Cloze Hypothesis",
                "--type",
                "permanent",
                "--subtype",
                "eval",
                "--status",
                "hypothesis",
                "--as-of",
                "2026-12-27",
                "--json",
            ],
        )
        assert r_hyp.exit_code == 0, r_hyp.output
        hyp_data = json.loads(r_hyp.output)
        hyp_id = hyp_data["id"]
        assert hyp_data["note"]["status"] == "hypothesis"

        # 3. 创建新快照作为替代者
        r_new = runner.invoke(
            app,
            [
                "add",
                "M5 milestone summary",
                "--title",
                "M5 Snapshot",
                "--type",
                "permanent",
                "--subtype",
                "snapshot",
                "--json",
            ],
        )
        assert r_new.exit_code == 0, r_new.output
        new_id = json.loads(r_new.output)["id"]

        # 4. 非 permanent 不允许传 --subtype
        r_bad = runner.invoke(
            app,
            ["add", "quick note", "--type", "fleeting", "--subtype", "adr", "--json"],
        )
        assert r_bad.exit_code != 0
        assert json.loads(r_bad.output)["success"] is False

        # 5. jfox deprecate 标记旧快照为过时并指向新快照（按标题或 ID 均支持）
        r_dep = runner.invoke(
            app,
            [
                "deprecate",
                "M4 Snapshot",
                "--by",
                new_id,
                "--reason",
                "superseded by M5",
                "--json",
            ],
        )
        assert r_dep.exit_code == 0, r_dep.output
        dep_data = json.loads(r_dep.output)
        assert dep_data["success"] is True
        assert dep_data["deprecated"] == snap_id
        assert dep_data["status"] == "deprecated"
        assert dep_data["superseded_by"] == new_id
        assert dep_data["deprecated_reason"] == "superseded by M5"

        # 6. 自指 --by 被拒绝
        r_self = runner.invoke(app, ["deprecate", new_id, "--by", new_id, "--json"])
        assert r_self.exit_code != 0

        # 7. jfox list 默认隐藏 deprecated，--include-deprecated 与 --status/--subtype 正确过滤
        r_list = runner.invoke(app, ["list", "--type", "permanent", "--json"])
        assert r_list.exit_code == 0
        listed_ids = {n["id"] for n in json.loads(r_list.output)["notes"]}
        assert listed_ids == {hyp_id, new_id}

        r_list_all = runner.invoke(
            app, ["list", "--type", "permanent", "--include-deprecated", "--json"]
        )
        assert {n["id"] for n in json.loads(r_list_all.output)["notes"]} == {
            snap_id,
            hyp_id,
            new_id,
        }

        r_list_sub = runner.invoke(app, ["list", "--subtype", "snapshot", "--json"])
        assert [n["id"] for n in json.loads(r_list_sub.output)["notes"]] == [new_id]

        # 8. jfox search 默认排除 deprecated；table 输出包含字面量 [hypothesis] 与 [deprecated → ...]
        r_search_def = runner.invoke(app, ["search", "milestone", "--mode", "keyword", "--json"])
        assert r_search_def.exit_code == 0, r_search_def.output
        s_def = json.loads(r_search_def.output)
        assert s_def["include_deprecated"] is False
        def_ids = {r["id"] for r in s_def["results"]}
        assert new_id in def_ids
        assert snap_id not in def_ids

        # 叠加 --subtype snapshot 时仅返回活跃的新快照
        r_search_sub = runner.invoke(
            app, ["search", "milestone", "--mode", "keyword", "--subtype", "snapshot", "--json"]
        )
        assert r_search_sub.exit_code == 0, r_search_sub.output
        assert [r["id"] for r in json.loads(r_search_sub.output)["results"]] == [new_id]

        r_search_all = runner.invoke(
            app,
            [
                "search",
                "milestone",
                "--mode",
                "keyword",
                "--include-deprecated",
                "--format",
                "table",
            ],
        )
        assert r_search_all.exit_code == 0, r_search_all.output
        assert f"[deprecated → {new_id}]" in r_search_all.output

        r_search_hyp = runner.invoke(
            app,
            ["search", "cloze", "--mode", "keyword", "--format", "table"],
        )
        assert r_search_hyp.exit_code == 0, r_search_hyp.output
        assert "[hypothesis]" in r_search_hyp.output

        # 9. jfox edit --status active 恢复后自动清空 superseded_by 和 deprecated_reason
        r_restore = runner.invoke(app, ["edit", snap_id, "--status", "active", "--json"])
        assert r_restore.exit_code == 0, r_restore.output
        restored_note = json.loads(r_restore.output)["note"]
        assert "status" not in restored_note
        assert "superseded_by" not in restored_note
        assert "deprecated_reason" not in restored_note

        r_show = runner.invoke(app, ["show", snap_id, "--json"])
        show_data = json.loads(r_show.output)
        assert "status" not in show_data
        assert "superseded_by" not in show_data
        assert show_data["subtype"] == "snapshot"

    def test_deprecate_then_add_same_title_permanent_succeeds(self, tmp_path: Path, monkeypatch):
        """作废旧笔记后创建同名替代永久笔记：防重闸门放行且 post_deprecate 清理 dedup 行（#736）。"""
        import hashlib

        import numpy as np

        from jfox.dedup import DedupStore, set_store
        from jfox.dedup_lifecycle import register_lifecycle
        from jfox.global_config import NoteAddConfig

        kb_dir = self._setup_isolated_env(tmp_path, monkeypatch, mock_dedup=False)
        store = DedupStore(db_path=tmp_path / "synthesis_test.db")
        set_store(store)
        register_lifecycle()

        class _StubBackend:
            def encode_single(self, text: str, *, daemon_only: bool = False):
                parts = [hashlib.sha256(f"{i}:{text}".encode()).digest()[:8] for i in range(4)]
                vec = np.concatenate([np.frombuffer(p, dtype=np.uint8) for p in parts]).astype(
                    np.float32
                )
                return vec / (np.linalg.norm(vec) + 1e-12)

        monkeypatch.setattr("jfox.add_dedup._daemon_available", lambda: True)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _StubBackend())
        monkeypatch.setattr("jfox.add_dedup._load_note_add_config", lambda: NoteAddConfig())

        body = (
            "这是一段超过五十个字符的永久笔记正文，用来完整验证标题防重与正文余弦防重两条通道，"
            "确保作废旧笔记后允许创建同名替代笔记。"
        )
        try:
            # 1. 创建旧版永久笔记，并验证已写入 dedup 表
            r_old = runner.invoke(
                app,
                ["add", body, "--title", "Deploy Strategy", "--type", "permanent", "--json"],
            )
            assert r_old.exit_code == 0, r_old.output
            old_id = json.loads(r_old.output)["id"]
            assert store.get_hash(kb_dir.name, old_id) is not None

            # 2. 作废前再次添加同名笔记应被防重闸门拦截
            r_dup = runner.invoke(
                app,
                [
                    "add",
                    "全新正文内容" * 10,
                    "--title",
                    "Deploy Strategy",
                    "--type",
                    "permanent",
                    "--json",
                ],
            )
            assert r_dup.exit_code != 0
            dup_data = json.loads(r_dup.output)
            assert dup_data["skipped"] == "duplicate"
            assert dup_data["duplicate"]["matched_by"] == "title"

            # 3. 作废旧笔记：触发 post_deprecate 钩子清理 dedup 行
            r_dep = runner.invoke(
                app,
                ["deprecate", old_id, "--reason", "v2 replacement", "--json"],
            )
            assert r_dep.exit_code == 0, r_dep.output
            assert store.get_hash(kb_dir.name, old_id) is None

            # 4. 作废后无需 --force 即可创建同名且高相似正文的新替代永久笔记
            r_new = runner.invoke(
                app,
                ["add", body, "--title", "Deploy Strategy", "--type", "permanent", "--json"],
            )
            assert r_new.exit_code == 0, r_new.output
            new_id = json.loads(r_new.output)["id"]
            assert new_id != old_id
            assert store.get_hash(kb_dir.name, new_id) is not None

            # 5. 同名消歧优先解析到活跃替代笔记
            r_show = runner.invoke(app, ["show", "Deploy Strategy", "--json"])
            assert r_show.exit_code == 0, r_show.output
            assert json.loads(r_show.output)["id"] == new_id
        finally:
            set_store(None)
            store.close()
