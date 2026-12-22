"""Issue #536 单元测试：Git diff 精确增量索引与 hash_fallback 降级 (A3, A4)。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from jfox.bm25_index import BM25Index
from jfox.global_config import KnowledgeBaseEntry
from jfox.mount.state import TrackedFile, load_mount_state
from jfox.mount.sync import (
    GitChange,
    execute_mount_sync,
    parse_git_name_status_z,
    plan_sync_from_git_diff,
)


class _RecordingStore:
    """记录每次 upsert 与 delete 调用，断言未改文件 0 次重嵌。"""

    def __init__(self):
        self.upserted_ids: list[str] = []
        self.deleted_ids: list[str] = []
        self.live: dict[str, str] = {}

    def add_or_update_note(self, note) -> bool:
        self.upserted_ids.append(note.id)
        self.live[note.id] = note.title
        return True

    def delete_notes_batch(self, note_ids) -> bool:
        for nid in note_ids:
            self.deleted_ids.append(nid)
            self.live.pop(nid, None)
        return True


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _write_md(path: Path, note_id: str, title: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\ntags: []\n---\n\n# {title}\n\n{body}\n",
        encoding="utf-8",
    )


def test_parse_git_name_status_z_handles_unicode_and_renames():
    raw = (
        "A\0shared/中文笔记.md\0M\0notes/a.md\0D\0notes/old.md\0R100\0notes/src.md\0notes/dst.md\0"
    )
    parsed = parse_git_name_status_z(raw)
    assert parsed == [
        GitChange(status="A", path="shared/中文笔记.md"),
        GitChange(status="M", path="notes/a.md"),
        GitChange(status="D", path="notes/old.md"),
        GitChange(status="R", path="notes/dst.md", old_path="notes/src.md", similarity=100),
    ]


def test_plan_sync_from_git_diff_relocates_r100_without_upsert():
    prev = {
        "shared/a.md": TrackedFile(note_id="1", sha256="aaa"),
        "shared/b.md": TrackedFile(note_id="2", sha256="bbb"),
    }
    changes = [
        GitChange(status="R", old_path="shared/a.md", path="shared/a-renamed.md", similarity=100),
        GitChange(status="R", old_path="shared/b.md", path="hosts/desktop/b.md", similarity=100),
    ]
    plan = plan_sync_from_git_diff(changes, prev, exclude_patterns=["hosts/desktop/**"])
    assert plan.relocated == [("shared/a.md", "shared/a-renamed.md")]
    assert plan.to_upsert == []
    assert plan.to_delete_paths == ["shared/b.md"]


def test_git_incremental_sync_only_reindexes_changed_and_skips_r100(tmp_path):
    """真实本地 Git 仓增/改/删/git mv：仅改动文件编码，未改与 R100 零重嵌，源仓零写入。"""
    repo = tmp_path / "peer_repo"
    kb_root = tmp_path / "zk_root"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    _write_md(repo / "shared" / "keep.md", "1001", "Keep", "unchanged content")
    _write_md(repo / "shared" / "modify.md", "1002", "Modify", "v1 body")
    _write_md(repo / "shared" / "remove.md", "1003", "Remove", "will be removed")
    _write_md(repo / "shared" / "move.md", "1004", "Move", "will be renamed")
    _write_md(repo / "hosts" / "desktop" / "map.md", "1005", "Desktop Map", "excluded map")
    (repo / "README.md").write_text("# Readme without frontmatter\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    entry = KnowledgeBaseEntry(
        name="peer",
        path=str(repo),
        created="2026-12-22",
        readonly=True,
        mount_type="git",
        mount_exclude=["hosts/desktop/**"],
    )
    store = _RecordingStore()
    bm25 = BM25Index(index_dir=kb_root / ".mounts" / "peer" / ".zk")

    # 1. 首次全量初始化扫描
    rep1 = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep1.strategy == "initial_scan"
    assert rep1.added == 4
    assert rep1.skipped_non_notes == 1  # README.md 安全跳过
    assert sorted(store.upserted_ids) == ["1001", "1002", "1003", "1004"]
    assert "1005" not in store.live  # hosts/desktop/** 被排除
    assert not (repo / ".zk").exists()  # 源仓零写入

    # 2. 第二次无改动同步：0 次编码
    store.upserted_ids.clear()
    store.deleted_ids.clear()
    rep_noop = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep_noop.strategy == "git_diff"
    assert store.upserted_ids == []
    assert store.deleted_ids == []
    assert rep_noop.unchanged == 4

    # 3. 增 1 改 1 删 1 + git mv 纯重命名 1
    _write_md(repo / "shared" / "added.md", "1006", "Added", "brand new note")
    _write_md(repo / "shared" / "modify.md", "1002", "Modify", "v2 updated body")
    (repo / "shared" / "remove.md").unlink()
    _git(repo, "mv", "shared/move.md", "shared/moved-clean.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "incremental change")

    rep2 = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep2.strategy == "git_diff"
    assert rep2.added == 1
    assert rep2.updated == 1
    assert rep2.removed == 1
    assert rep2.relocated == 1
    # 关键断言：只编码新增 1006 与修改 1002；未改 1001 与纯重命名 1004 绝对 0 次重嵌
    assert sorted(store.upserted_ids) == ["1002", "1006"]
    assert store.deleted_ids == ["1003"]
    assert _git(repo, "status", "--porcelain") == ""


def test_sync_fallback_on_filter_change_and_unreachable_commit(tmp_path):
    """修改过滤规则或上次 commit 不可达时自动走 hash_fallback，未改文件仍不重嵌。"""
    repo = tmp_path / "peer_repo"
    kb_root = tmp_path / "zk_root"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    _write_md(repo / "shared" / "a.md", "2001", "A", "body a")
    _write_md(repo / "hosts" / "desktop" / "b.md", "2002", "B", "body b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    entry = KnowledgeBaseEntry(
        name="peer2",
        path=str(repo),
        created="2026-12-22",
        readonly=True,
        mount_type="git",
    )
    store = _RecordingStore()
    bm25 = BM25Index(index_dir=kb_root / ".mounts" / "peer2" / ".zk")

    execute_mount_sync(entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25)
    assert sorted(store.live.keys()) == ["2001", "2002"]

    # 1. 新增 exclude 规则 → 触发 hash_fallback，只删 2002，绝不重嵌 2001
    store.upserted_ids.clear()
    store.deleted_ids.clear()
    entry.mount_exclude = ["hosts/desktop/**"]
    rep_filter = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep_filter.strategy == "hash_fallback"
    assert store.upserted_ids == []
    assert store.deleted_ids == ["2002"]

    # 2. 模拟 force-push 导致 last_commit 不可达 → 同样走 hash_fallback 且未改文件 0 重嵌
    state_dir = kb_root / ".mounts" / "peer2" / ".zk"
    st = load_mount_state(state_dir)
    assert st is not None
    st.last_commit = "deadbeef" * 5
    from jfox.mount.state import save_mount_state

    save_mount_state(state_dir, st)
    store.upserted_ids.clear()
    store.deleted_ids.clear()

    rep_fp = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep_fp.strategy == "hash_fallback"
    assert store.upserted_ids == []
    assert store.deleted_ids == []
