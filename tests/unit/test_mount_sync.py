"""Issue #536 单元测试：Git diff 精确增量索引与 hash_fallback 降级 (A3, A4)。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from jfox.bm25_index import BM25Index
from jfox.global_config import KnowledgeBaseEntry
from jfox.mount.state import TrackedFile, load_mount_state
from jfox.mount.sync import (
    GitChange,
    _run_git,
    execute_mount_sync,
    is_git_repo,
    parse_git_name_status_z,
    plan_sync_from_git_diff,
)


class _RecordingStore:
    """记录每次 upsert 与 delete 调用，断言未改文件 0 次重嵌。"""

    def __init__(self):
        self.upserted_ids: list[str] = []
        self.deleted_ids: list[str] = []
        self.relocated_meta: list[tuple[str, str]] = []
        self.live: dict[str, str] = {}
        self.fail_ids: set[str] = set()

    def add_or_update_note(self, note) -> bool:
        if note.id in self.fail_ids:
            return False
        self.upserted_ids.append(note.id)
        self.live[note.id] = note.title
        return True

    def delete_notes_batch(self, note_ids) -> bool:
        for nid in note_ids:
            self.deleted_ids.append(nid)
            self.live.pop(nid, None)
        return True

    def update_note_filepath(self, note_id: str, new_filepath: str) -> bool:
        self.relocated_meta.append((note_id, new_filepath))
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
    # 纯重命名同步更新了元数据 filepath，避免外泄过期路径
    assert store.relocated_meta == [("1004", str((repo / "shared" / "moved-clean.md").resolve()))]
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


def test_git_subdir_treated_as_dir_not_repo_root(tmp_path):
    """Git 仓库子目录不被 is_git_repo 误判为仓根，按 dir 挂载增量同步正常生效。"""
    repo = tmp_path / "mono_repo"
    kb_root = tmp_path / "zk_root"
    notes_sub = repo / "notes"
    notes_sub.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _write_md(notes_sub / "a.md", "3001", "A", "body a")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    assert is_git_repo(repo) is True
    assert is_git_repo(notes_sub) is False

    entry = KnowledgeBaseEntry(
        name="sub_mount",
        path=str(notes_sub),
        created="2026-12-22",
        readonly=True,
        mount_type="dir",
    )
    store = _RecordingStore()
    bm25 = BM25Index(index_dir=kb_root / ".mounts" / "sub_mount" / ".zk")

    rep1 = execute_mount_sync(entry, kb_root=kb_root, vector_store=store, bm25_index=bm25)
    assert rep1.added == 1

    (notes_sub / "a.md").unlink()
    _write_md(notes_sub / "b.md", "3002", "B", "body b")
    rep2 = execute_mount_sync(entry, kb_root=kb_root, vector_store=store, bm25_index=bm25)
    assert rep2.added == 1
    assert rep2.removed == 1
    assert list(store.live.keys()) == ["3002"]


def test_local_git_mount_never_pulls_by_default_and_fetch_error_degrades(tmp_path):
    """本地 Git 源仓默认绝不执行 pull（零写入）；显式 pull=True 可拉取；远端失效降级继续。"""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(remote))

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(remote), str(seed))
    _git(seed, "config", "user.email", "t@e.com")
    _git(seed, "config", "user.name", "T")
    _write_md(seed / "a.md", "4001", "A", "v1")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "v1")
    _git(seed, "push", "origin", "HEAD")

    local_repo = tmp_path / "user_local_repo"
    _git(tmp_path, "clone", str(remote), str(local_repo))
    head_before = _git(local_repo, "rev-parse", "HEAD")

    # 同事推送新提交到远端
    _write_md(seed / "b.md", "4002", "B", "v2")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "v2")
    _git(seed, "push", "origin", "HEAD")

    kb_root = tmp_path / "zk_root"
    entry = KnowledgeBaseEntry(
        name="local_git",
        path=str(local_repo),
        created="2026-12-22",
        readonly=True,
        mount_type="git",
    )
    store = _RecordingStore()
    bm25 = BM25Index(index_dir=kb_root / ".mounts" / "local_git" / ".zk")

    # 默认同步：绝不 pull 用户本地仓，源仓 HEAD 不变
    rep_default = execute_mount_sync(entry, kb_root=kb_root, vector_store=store, bm25_index=bm25)
    assert rep_default.pulled is False
    assert _git(local_repo, "rev-parse", "HEAD") == head_before
    assert not (local_repo / "b.md").exists()

    # 显式 pull=True：拉取远端新提交并增量索引 b.md
    rep_pull = execute_mount_sync(
        entry, pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep_pull.pulled is True
    assert rep_pull.added == 1
    assert (local_repo / "b.md").is_file()

    # 远端不可达时：fetch 失败降级为 warning，基于本地 HEAD 正常完成同步
    # 使用 remote set-url 指向不存在目录而非 rmtree(remote)，避免 Windows 上 .git/objects 只读文件报错
    _git(local_repo, "remote", "set-url", "origin", str(tmp_path / "nonexistent-remote.git"))
    rep_offline = execute_mount_sync(
        entry, pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep_offline.pulled is False
    assert any("git fetch failed" in w for w in rep_offline.warnings)


def test_sync_retries_pending_items_on_failure_and_no_embed_env(tmp_path):
    """upsert 失败或无 embed 环境跳过的条目记入 pending，下次 sync 自动重试，提示指向 mount sync。"""
    repo = tmp_path / "peer_repo"
    kb_root = tmp_path / "zk_root"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _write_md(repo / "shared" / "a.md", "5001", "A", "body a")
    _write_md(repo / "shared" / "b.md", "5002", "B", "body b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    entry = KnowledgeBaseEntry(
        name="retry_peer",
        path=str(repo),
        created="2026-12-22",
        readonly=True,
        mount_type="git",
    )
    zk_dir = kb_root / ".mounts" / "retry_peer" / ".zk"
    bm25 = BM25Index(index_dir=zk_dir)

    # 1. 无 embed 环境首次同步：跳过向量并记入 semantic_pending，提示指引 mount sync 而非 index repair
    rep_skip = execute_mount_sync(
        entry,
        no_pull=True,
        kb_root=kb_root,
        vector_store=None,
        bm25_index=bm25,
        embed_available_fn=lambda: False,
    )
    assert rep_skip.semantic_skipped is True
    assert any("jfox mount sync retry_peer" in w for w in rep_skip.warnings)
    assert not any("jfox index repair" in w for w in rep_skip.warnings)
    st_skip = load_mount_state(zk_dir)
    assert st_skip is not None
    assert st_skip.semantic_pending == ["shared/a.md", "shared/b.md"]

    # 2. 补装 embed 后再次 sync（HEAD 未变）：自动重试全部 pending，其中 5002 模拟一次失败
    store = _RecordingStore()
    store.fail_ids.add("5002")
    rep_partial = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert store.upserted_ids == ["5001"]
    assert any("shared/b.md" in e for e in rep_partial.errors)
    st_partial = load_mount_state(zk_dir)
    assert st_partial is not None
    assert st_partial.semantic_pending == ["shared/b.md"]

    # 3. 故障恢复后再次 sync：仅重试失败项 5002，5001 不重复编码；源内容未改，updated 为 0
    store.fail_ids.clear()
    store.upserted_ids.clear()
    rep_ok = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep_ok.errors == []
    assert rep_ok.updated == 0
    assert rep_ok.unchanged == 2
    assert store.upserted_ids == ["5002"]
    st_ok = load_mount_state(zk_dir)
    assert st_ok is not None
    assert st_ok.semantic_pending == []


def test_dir_sync_fail_closed_when_walk_errors_occur(tmp_path, monkeypatch):
    """os.walk 遇到子目录权限/IO 错误时 fail-closed 中止删除并写入 warnings（#622）。"""
    src = tmp_path / "ext_dir"
    kb_root = tmp_path / "zk_root"
    _write_md(src / "sub" / "keep.md", "6001", "Keep", "important note")

    entry = KnowledgeBaseEntry(
        name="dir_fc",
        path=str(src),
        created="2026-12-22",
        readonly=True,
        mount_type="dir",
    )
    store = _RecordingStore()
    bm25 = BM25Index(index_dir=kb_root / ".mounts" / "dir_fc" / ".zk")

    rep1 = execute_mount_sync(entry, kb_root=kb_root, vector_store=store, bm25_index=bm25)
    assert rep1.added == 1
    assert "6001" in store.live

    # 模拟 os.walk 读子目录时触发 PermissionError 且未产出任何文件
    def fake_walk(top, followlinks=False, onerror=None):
        if onerror is not None:
            onerror(PermissionError(13, "Permission denied", str(src / "sub")))
        yield (str(top), [], [])

    monkeypatch.setattr("jfox.mount.filters.os.walk", fake_walk)
    rep2 = execute_mount_sync(entry, kb_root=kb_root, vector_store=store, bm25_index=bm25)
    assert rep2.removed == 0
    assert "6001" in store.live
    assert any("deletions aborted" in w for w in rep2.warnings)


def test_run_git_sets_noninteractive_env_defaults(monkeypatch, tmp_path):
    """_run_git 默认注入非交互环境变量，且不覆盖调用方已设置的自定义值。"""
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["env"] = kwargs.get("env", {})

        class _P:
            returncode = 0
            stdout = ""
            stderr = ""

        return _P()

    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.setattr("jfox.mount.sync.subprocess.run", fake_run)

    _run_git(["status"], cwd=tmp_path)
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GIT_SSH_COMMAND"] == "ssh -oBatchMode=yes"

    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /custom/key")
    _run_git(["status"], cwd=tmp_path)
    assert captured["env"]["GIT_SSH_COMMAND"] == "ssh -i /custom/key"


def test_pending_r100_rename_then_delete_leaves_no_ghost(tmp_path):
    """semantic_pending 条目经 R100 重命名后再补建向量并删除，不残留旧路径幽灵条目。"""
    repo = tmp_path / "peer_repo"
    kb_root = tmp_path / "zk_root"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _write_md(repo / "shared" / "a.md", "8001", "A", "body a")
    _write_md(repo / "shared" / "b.md", "8002", "B", "body b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    entry = KnowledgeBaseEntry(
        name="ghost_check",
        path=str(repo),
        created="2026-12-22",
        readonly=True,
        mount_type="git",
    )
    zk_dir = kb_root / ".mounts" / "ghost_check" / ".zk"
    bm25 = BM25Index(index_dir=zk_dir)

    # 1. 无 embed 首同步 → 两条均记入 semantic_pending
    rep1 = execute_mount_sync(
        entry,
        no_pull=True,
        kb_root=kb_root,
        vector_store=None,
        bm25_index=bm25,
        embed_available_fn=lambda: False,
    )
    assert rep1.semantic_skipped is True

    # 2. R100 重命名 shared/a.md -> shared/c.md，随后在有 embed 环境下同步
    _git(repo, "mv", "shared/a.md", "shared/c.md")
    _git(repo, "commit", "-m", "rename a to c")

    store = _RecordingStore()
    rep2 = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep2.relocated == 1
    assert rep2.added == 0
    assert rep2.updated == 0
    assert rep2.unchanged == 1
    assert rep2.warnings == []
    assert sorted(store.upserted_ids) == ["8001", "8002"]
    assert store.relocated_meta == []  # pending 项走完整 upsert，不误调 update_note_filepath
    st2 = load_mount_state(zk_dir)
    assert st2 is not None
    assert sorted(st2.files.keys()) == ["shared/b.md", "shared/c.md"]
    assert st2.semantic_pending == []

    # 3. 删除 shared/c.md 后同步：8001 必须从向量与 BM25 中彻底清除
    (repo / "shared" / "c.md").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "delete c")

    store.deleted_ids.clear()
    rep3 = execute_mount_sync(
        entry, no_pull=True, kb_root=kb_root, vector_store=store, bm25_index=bm25
    )
    assert rep3.removed == 1
    assert store.deleted_ids == ["8001"]
    assert "8001" not in store.live
