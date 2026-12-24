"""#702 A2/A3/A4：Phase 1 发布侧纯函数、真实 bare 仓端到端与异常防线单元测试。"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from jfox.git_sync.publisher import (
    PorcelainEntry,
    check_forbidden_staged_paths,
    classify_git_push_error,
    evaluate_debounce,
    filter_allowed_entries,
    format_auto_commit_message,
    is_interval_due,
    parse_porcelain_z,
    run_publish_sync,
)
from jfox.git_sync.state import acquire_sync_lock, load_git_sync_state
from jfox.global_config import GitSyncRepoConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _git(cwd: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_repo_with_bare_remote(
    tmp_path: Path,
    *,
    initial_commit: bool = True,
    set_identity: bool = True,
) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    local = tmp_path / "kb"
    local.mkdir()
    _git(local, "init", "-b", "main")
    if set_identity:
        _git(local, "config", "user.name", "JFox Tester")
        _git(local, "config", "user.email", "tester@example.com")
    _git(local, "remote", "add", "origin", str(bare))

    (local / ".gitignore").write_text(".zk/\nbookshelf/\n*.db\n", encoding="utf-8")
    (local / "notes" / "permanent").mkdir(parents=True)

    if initial_commit:
        (local / "notes" / "permanent" / "init.md").write_text("# Init\n", encoding="utf-8")
        _git(local, "add", ".gitignore", "notes/permanent/init.md")
        _git(local, "commit", "-m", "initial commit")
        _git(local, "push", "-u", "origin", "main")

    return local, bare


# ---------------------------------------------------------------------------
# A2：纯函数表驱动测试
# ---------------------------------------------------------------------------


class TestPublisherPure:
    def test_pure_parse_porcelain_z_chinese_spaces_and_rename(self):
        raw = (
            "?? notes/permanent/中文 笔记.md\0"
            " M notes/fleeting/a.md\0"
            "D  notes/old.md\0"
            "R  notes/new name.md\0notes/old name.md\0"
            "UU notes/conflict.md\0"
        )
        entries = parse_porcelain_z(raw)
        assert entries == [
            PorcelainEntry(xy="??", path="notes/permanent/中文 笔记.md"),
            PorcelainEntry(xy=" M", path="notes/fleeting/a.md"),
            PorcelainEntry(xy="D ", path="notes/old.md"),
            PorcelainEntry(xy="R ", path="notes/new name.md", old_path="notes/old name.md"),
            PorcelainEntry(xy="UU", path="notes/conflict.md"),
        ]
        assert entries[4].is_unmerged is True
        assert entries[0].is_unmerged is False

    def test_pure_filter_allowed_entries(self):
        entries = [
            PorcelainEntry(xy="??", path="notes/a.md"),
            PorcelainEntry(xy=" M", path="README.md"),
            PorcelainEntry(xy="??", path=".zk/bm25.pkl"),
            PorcelainEntry(xy="??", path="private/secret.md"),
        ]
        filtered = filter_allowed_entries(entries, ["notes", "README.md"])
        assert [e.path for e in filtered] == ["notes/a.md", "README.md"]

    @pytest.mark.parametrize(
        ("staged", "sizes", "limit", "expected_code"),
        [
            (["notes/ok.md"], {"notes/ok.md": 100}, 1024, None),
            ([".zk/chroma.sqlite3"], {".zk/chroma.sqlite3": 10}, 1024, "forbidden_staged_path"),
            (
                ["notes/bookshelf/a.pdf"],
                {"notes/bookshelf/a.pdf": 10},
                1024,
                "forbidden_staged_path",
            ),
            (["notes/fragments.db"], {"notes/fragments.db": 10}, 1024, "forbidden_staged_path"),
            (["notes/.env"], {"notes/.env": 10}, 1024, "forbidden_staged_path"),
            (["notes/private.key"], {"notes/private.key": 10}, 1024, "forbidden_staged_path"),
            (["other/file.md"], {"other/file.md": 10}, 1024, "forbidden_staged_path"),
            (["notes/big.bin"], {"notes/big.bin": 2048}, 1024, "file_too_large"),
        ],
        ids=["ok", "zk", "bookshelf", "db", "env", "key", "outside", "oversize"],
    )
    def test_pure_check_forbidden_staged_paths(self, staged, sizes, limit, expected_code):
        code, violations = check_forbidden_staged_paths(staged, ["notes"], sizes, limit)
        assert code == expected_code
        assert (len(violations) > 0) == (expected_code is not None)

    def test_pure_evaluate_debounce_windows(self):
        ready, rem = evaluate_debounce({"notes/a.md": 1000.0}, now_ts=1100.0, debounce_seconds=300)
        assert ready is False
        assert rem == pytest.approx(200.0)

        ready, rem = evaluate_debounce({"notes/a.md": 1000.0}, now_ts=1305.0, debounce_seconds=300)
        assert ready is True
        assert rem == 0.0

        # 纯删除无 mtime：首次观测需等待，之后满窗口放行
        ready, rem = evaluate_debounce({}, now_ts=1000.0, debounce_seconds=60, first_seen_ts=None)
        assert ready is False
        assert rem == 60.0

        ready, rem = evaluate_debounce({}, now_ts=1070.0, debounce_seconds=60, first_seen_ts=1000.0)
        assert ready is True
        assert rem == 0.0

    def test_pure_format_commit_message(self):
        msg = format_auto_commit_message(
            "chore(jfox): auto-sync", "jfox", 2, 1, 0, "2026-12-24T23:10:00.123456"
        )
        assert msg == "chore(jfox): auto-sync [jfox] +2 ~1 -0 (2026-12-24T23:10:00)"

    @pytest.mark.parametrize(
        ("stderr", "expected_code"),
        [
            ("! [rejected] main -> main (non-fast-forward)", "non_fast_forward"),
            ("Updates were rejected because the remote contains work", "non_fast_forward"),
            ("fatal: Authentication failed for 'https://github.com/a/b.git'", "auth_failed"),
            ("Permission denied (publickey).", "auth_failed"),
            (
                "fatal: unable to access 'https://github.com/a/b.git/': Could not resolve host",
                "network_error",
            ),
            ("some unexpected git stderr", "push_failed"),
        ],
    )
    def test_pure_classify_git_push_error(self, stderr, expected_code):
        code, _ = classify_git_push_error(stderr)
        assert code == expected_code

    def test_pure_is_interval_due(self):
        now = datetime(2026, 12, 24, 12, 0, 0)
        assert is_interval_due(None, None, 15, now) is True
        assert is_interval_due((now - timedelta(minutes=10)).isoformat(), True, 15, now) is False
        assert is_interval_due((now - timedelta(minutes=16)).isoformat(), True, 15, now) is True
        # interval=1m 但失败退避默认 300s
        assert is_interval_due((now - timedelta(minutes=2)).isoformat(), False, 1, now) is False
        assert is_interval_due((now - timedelta(minutes=6)).isoformat(), False, 1, now) is True


# ---------------------------------------------------------------------------
# A3：真实 bare 仓端到端发布测试
# ---------------------------------------------------------------------------


class TestPublisherBareRepo:
    def test_bare_repo_unborn_first_push_and_noop(self, tmp_path):
        local, bare = _init_repo_with_bare_remote(tmp_path, initial_commit=False)
        state_dir = tmp_path / "state"
        (local / "notes" / "permanent" / "first.md").write_text("# First\n", encoding="utf-8")

        repo_cfg = GitSyncRepoConfig(debounce_seconds=0, allowed_paths=["notes"])
        res = run_publish_sync("jfox", local, repo_cfg, state_dir=state_dir)

        assert res.ok is True
        assert res.action == "pushed"
        assert res.added == 1
        assert res.commit is not None

        remote_head = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
        assert remote_head == res.commit
        remote_msg = _git(bare, "log", "-1", "--pretty=%s", "main").stdout.strip()
        assert "chore(jfox): auto-sync [jfox] +1 ~0 -0" in remote_msg

        # 无变更周期不产生空 commit
        res2 = run_publish_sync("jfox", local, repo_cfg, state_dir=state_dir)
        assert res2.ok is True
        assert res2.action == "noop"
        assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == remote_head

    def test_bare_repo_debounce_then_commit_and_ignore_untracked_zk(self, tmp_path):
        local, bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        state_dir = tmp_path / "state"
        note = local / "notes" / "permanent" / "新笔记.md"
        note.write_text("# 新笔记\n", encoding="utf-8")
        # 放入被忽略的 .zk 文件，确认绝不被提交
        (local / ".zk").mkdir()
        (local / ".zk" / "bm25.pkl").write_bytes(b"index")

        mtime = note.stat().st_mtime
        repo_cfg = GitSyncRepoConfig(debounce_seconds=300, allowed_paths=["notes"])

        # 距修改仅 30 秒 → debouncing，不生成 commit
        res_wait = run_publish_sync(
            "jfox",
            local,
            repo_cfg,
            state_dir=state_dir,
            now_fn=lambda: datetime.fromtimestamp(mtime + 30),
        )
        assert res_wait.ok is True
        assert res_wait.action == "debouncing"
        assert res_wait.debounce_remaining_seconds > 200

        # 静默满 305 秒 → 自动提交并推送
        res_push = run_publish_sync(
            "jfox",
            local,
            repo_cfg,
            state_dir=state_dir,
            now_fn=lambda: datetime.fromtimestamp(mtime + 305),
        )
        assert res_push.ok is True
        assert res_push.action == "pushed"
        assert res_push.added == 1

        committed_files = [
            p
            for p in _git(bare, "ls-tree", "-r", "-z", "--name-only", "main").stdout.split("\0")
            if p
        ]
        assert "notes/permanent/新笔记.md" in committed_files
        assert not any(f.startswith(".zk/") for f in committed_files)


# ---------------------------------------------------------------------------
# A4：异常分支与安全护栏测试
# ---------------------------------------------------------------------------


class TestPublisherGuardsAndErrors:
    def test_guard_non_fast_forward_never_force_pushes(self, tmp_path):
        local, bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        state_dir = tmp_path / "state"

        # 另一客户端先推一条提交制造远端分叉
        peer = tmp_path / "peer"
        _git(tmp_path, "clone", str(bare), str(peer))
        _git(peer, "config", "user.name", "Peer")
        _git(peer, "config", "user.email", "peer@example.com")
        (peer / "notes" / "permanent" / "peer.md").write_text("# Peer\n", encoding="utf-8")
        _git(peer, "add", "notes/permanent/peer.md")
        _git(peer, "commit", "-m", "peer commit")
        _git(peer, "push", "origin", "main")
        remote_before = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()

        # 本地新增笔记触发同步
        (local / "notes" / "permanent" / "local.md").write_text("# Local\n", encoding="utf-8")
        repo_cfg = GitSyncRepoConfig(debounce_seconds=0)
        res = run_publish_sync("jfox", local, repo_cfg, state_dir=state_dir)

        assert res.ok is False
        assert res.error_code == "non_fast_forward"
        # 远端未被 force push 改写
        assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == remote_before
        st = load_git_sync_state(state_dir).repos["jfox"]
        assert st.last_ok is False
        assert st.error_code == "non_fast_forward"

    def test_guard_missing_git_identity_aborts(self, tmp_path, monkeypatch):
        local, _bare = _init_repo_with_bare_remote(
            tmp_path, initial_commit=False, set_identity=False
        )
        # 屏蔽全局 gitconfig 确保真无身份
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty_gitconfig"))
        (local / "notes" / "permanent" / "a.md").write_text("# A\n", encoding="utf-8")

        res = run_publish_sync(
            "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=tmp_path / "state"
        )
        assert res.ok is False
        assert res.error_code == "git_identity_missing"

    def test_guard_detached_head_and_branch_mismatch_and_merge_in_progress(self, tmp_path):
        local, _bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        state_dir = tmp_path / "state"

        # 1. branch mismatch
        res_bm = run_publish_sync(
            "jfox",
            local,
            GitSyncRepoConfig(branch="release", debounce_seconds=0),
            state_dir=state_dir,
        )
        assert res_bm.ok is False
        assert res_bm.error_code == "branch_mismatch"

        # 2. merge in progress
        merge_head = local / ".git" / "MERGE_HEAD"
        merge_head.write_text("0" * 40 + "\n", encoding="utf-8")
        res_merge = run_publish_sync(
            "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=state_dir
        )
        assert res_merge.ok is False
        assert res_merge.error_code == "git_operation_in_progress"
        merge_head.unlink()

        # 3. detached HEAD
        head_sha = _git(local, "rev-parse", "HEAD").stdout.strip()
        _git(local, "checkout", "--detach", head_sha)
        res_det = run_publish_sync(
            "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=state_dir
        )
        assert res_det.ok is False
        assert res_det.error_code == "detached_head"

    def test_guard_dirty_index_outside_whitelist_preserved(self, tmp_path):
        local, _bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        (local / "notes" / "permanent" / "ok.md").write_text("# OK\n", encoding="utf-8")
        (local / "scratch.txt").write_text("user staged\n", encoding="utf-8")
        _git(local, "add", "scratch.txt")

        res = run_publish_sync(
            "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=tmp_path / "state"
        )
        assert res.ok is False
        assert res.error_code == "dirty_index_outside_whitelist"
        # 用户手动暂存的 scratch.txt 未被破坏
        staged = _git(local, "diff", "--cached", "--name-only").stdout.splitlines()
        assert "scratch.txt" in staged

    def test_guard_forbidden_file_and_oversize_unstages_only_newly_staged(self, tmp_path):
        local, _bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        # 移除 *.db 忽略规则，模拟敏感文件落入 notes/ 白名单目录
        (local / ".gitignore").write_text(".zk/\n", encoding="utf-8")
        # 用户事先合法暂存一篇笔记
        (local / "notes" / "permanent" / "pre.md").write_text("# Pre\n", encoding="utf-8")
        _git(local, "add", "notes/permanent/pre.md")
        # 新增敏感 db 文件
        (local / "notes" / "permanent" / "leak.db").write_bytes(b"sqlite")

        res = run_publish_sync(
            "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=tmp_path / "state"
        )
        assert res.ok is False
        assert res.error_code == "forbidden_staged_path"
        staged = _git(local, "diff", "--cached", "--name-only").stdout.splitlines()
        assert "notes/permanent/pre.md" in staged
        assert "notes/permanent/leak.db" not in staged

        # 删除 leak.db，改为放入超过 1 MiB 的大文件
        (local / "notes" / "permanent" / "leak.db").unlink()
        (local / "notes" / "permanent" / "huge.md").write_bytes(b"x" * (1024 * 1024 + 128))
        res_big = run_publish_sync(
            "jfox",
            local,
            GitSyncRepoConfig(debounce_seconds=0, max_file_size_mb=1),
            state_dir=tmp_path / "state",
        )
        assert res_big.ok is False
        assert res_big.error_code == "file_too_large"
        staged2 = _git(local, "diff", "--cached", "--name-only").stdout.splitlines()
        assert "notes/permanent/pre.md" in staged2
        assert "notes/permanent/huge.md" not in staged2

    def test_error_network_retry_pushes_existing_unpushed_commit(self, tmp_path):
        local, bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        state_dir = tmp_path / "state"
        # 指向一个不存在的远端路径模拟断网/不可达
        _git(local, "remote", "set-url", "origin", str(tmp_path / "offline.git"))
        (local / "notes" / "permanent" / "retry.md").write_text("# Retry\n", encoding="utf-8")

        repo_cfg = GitSyncRepoConfig(debounce_seconds=0)
        res1 = run_publish_sync("jfox", local, repo_cfg, state_dir=state_dir)
        assert res1.ok is False
        local_head_after_fail = _git(local, "rev-parse", "HEAD").stdout.strip()

        # 恢复远端地址，下一轮无新工作区改动但自动补推历史本地提交
        _git(local, "remote", "set-url", "origin", str(bare))
        res2 = run_publish_sync("jfox", local, repo_cfg, state_dir=state_dir)
        assert res2.ok is True
        assert res2.action == "pushed"
        assert res2.commit == local_head_after_fail
        assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == local_head_after_fail

    def test_guard_concurrent_lock_skips_cleanly(self, tmp_path):
        local, _bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        state_dir = tmp_path / "state"
        with acquire_sync_lock(state_dir, "publish", "jfox") as held:
            assert held is True
            res = run_publish_sync(
                "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=state_dir
            )
            assert res.ok is True
            assert res.action == "skipped_locked"

    def test_guard_staged_rename_from_outside_whitelist_blocked(self, tmp_path):
        """CR Blocking #2：手工 git mv outside -> notes 必须命中 dirty_index_outside_whitelist。"""
        local, _bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        (local / "outside.txt").write_text("outside secret\n", encoding="utf-8")
        _git(local, "add", "outside.txt")
        _git(local, "commit", "-m", "add outside")
        _git(local, "mv", "outside.txt", "notes/permanent/moved.md")

        res = run_publish_sync(
            "jfox", local, GitSyncRepoConfig(debounce_seconds=0), state_dir=tmp_path / "state"
        )
        assert res.ok is False
        assert res.error_code == "dirty_index_outside_whitelist"

    def test_error_non_default_remote_retries_even_when_origin_synced(self, tmp_path):
        """CR Blocking #3：配置非默认 remote 时不受 origin upstream 误判，可补推且不篡改 origin。"""
        local, _bare = _init_repo_with_bare_remote(tmp_path, initial_commit=True)
        mirror = tmp_path / "mirror.git"
        mirror.mkdir()
        _git(mirror, "init", "--bare", "-b", "main")
        _git(local, "remote", "add", "mirror", str(mirror))

        # origin 已完全同步，但 mirror 尚无提交
        repo_cfg = GitSyncRepoConfig(remote="mirror", debounce_seconds=0)
        res = run_publish_sync("jfox", local, repo_cfg, state_dir=tmp_path / "state")
        assert res.ok is True
        assert res.action == "pushed"
        local_head = _git(local, "rev-parse", "HEAD").stdout.strip()
        assert _git(mirror, "rev-parse", "refs/heads/main").stdout.strip() == local_head
        # 原 upstream origin 未被篡改
        assert _git(local, "config", "--get", "branch.main.remote").stdout.strip() == "origin"

    def test_pure_chunk_paths_and_sanitize_error_text(self):
        from jfox.git_sync.publisher import _chunk_paths, is_valid_allowed_path, sanitize_error_text

        batches = _chunk_paths([f"notes/n{i}.md" for i in range(250)], max_chars=500, max_count=100)
        assert len(batches) > 3
        assert sum(len(b) for b in batches) == 250
        assert (
            sanitize_error_text("fatal: https://alice:ghp_secret@github.com/a/b.git failed")
            == "fatal: https://***@github.com/a/b.git failed"
        )
        assert is_valid_allowed_path("C:\\Users\\a\\notes") is False
        assert is_valid_allowed_path("notes") is True
