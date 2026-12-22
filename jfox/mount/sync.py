"""挂载知识库增量索引同步引擎（#536）。

分层设计：
1. 纯函数层：parse_git_name_status_z()、plan_sync_from_git_diff()、plan_sync_from_scan()，
   完全无副作用，表驱动单元测试覆盖全部变更分支。
2. Git 边界层：git_clone_readonly()、git_pull_readonly()、git_head_sha()、
   git_commit_reachable()、git_diff_name_status()，全部 argv + shell=False 执行。
3. 同步执行层：execute_mount_sync()，优先走 git_diff 精准增量（纯重命名 R100 免重算向量），
   遇到首次挂载 / force-push / 过滤规则变更 / 非 Git 目录自动降级为 content-hash 差量同步，
   未变动文件零向量重算，源仓绝对零写入。
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..config import ZKConfig
from ..global_config import KnowledgeBaseEntry
from .filters import (
    compute_filter_signature,
    file_sha256,
    iter_mounted_markdown_files,
    load_mounted_note,
    match_mount_path,
    normalize_rel_posix,
)
from .state import MountState, TrackedFile, load_mount_state, save_mount_state

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GitChange:
    """`git diff --name-status -M -z` 的单条解析记录。"""

    status: str  # "A" | "M" | "D" | "R" | "C" | "T"
    path: str  # 新增/修改/删除路径，或重命名的目标路径
    old_path: Optional[str] = None  # 仅 R/C 有值
    similarity: Optional[int] = None  # 仅 R/C 有值（0-100）


@dataclass
class MountSyncPlan:
    """纯计算得到的增量同步执行计划。"""

    strategy: str  # "git_diff" | "hash_fallback" | "initial_scan" | "forced_full"
    to_upsert: List[str] = field(default_factory=list)  # 需重新解析并写入索引的 rel_posix
    to_delete_paths: List[str] = field(default_factory=list)  # 需从索引移除的旧 rel_posix
    # 纯重命名免重算：(old_rel_posix, new_rel_posix)
    relocated: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class MountSyncReport:
    """单次挂载同步的可观测报告。"""

    name: str
    strategy: str
    pulled: bool = False
    commit: Optional[str] = None
    added: int = 0
    updated: int = 0
    removed: int = 0
    relocated: int = 0
    unchanged: int = 0
    skipped_non_notes: int = 0
    semantic_skipped: bool = False
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    synced_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "strategy": self.strategy,
            "pulled": self.pulled,
            "commit": self.commit,
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "relocated": self.relocated,
            "unchanged": self.unchanged,
            "skipped_non_notes": self.skipped_non_notes,
            "semantic_skipped": self.semantic_skipped,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "synced_at": self.synced_at,
        }


# ---------------------------------------------------------------------------
# 纯函数：解析 git diff 与规划增量同步
# ---------------------------------------------------------------------------


def parse_git_name_status_z(raw: str) -> List[GitChange]:
    """解析 `git diff --name-status -M -z` 的 NUL 分隔输出（纯函数）。

    使用 -z 避免中文路径被 Git 八进制转义。
    """
    if not raw:
        return []
    tokens = raw.split("\0")
    changes: List[GitChange] = []
    i = 0
    n = len(tokens)
    while i < n:
        status_tok = tokens[i]
        i += 1
        if not status_tok:
            continue
        code = status_tok[0].upper()
        if code in ("R", "C"):
            if i + 1 >= n:
                break
            old_p = normalize_rel_posix(tokens[i])
            new_p = normalize_rel_posix(tokens[i + 1])
            i += 2
            sim: Optional[int] = None
            try:
                sim = int(status_tok[1:]) if len(status_tok) > 1 else None
            except ValueError:
                sim = None
            changes.append(GitChange(status=code, path=new_p, old_path=old_p, similarity=sim))
        else:
            if i >= n:
                break
            p = normalize_rel_posix(tokens[i])
            i += 1
            changes.append(GitChange(status=code, path=p))
    return changes


def plan_sync_from_git_diff(
    changes: Sequence[GitChange],
    prev_files: Mapping[str, TrackedFile],
    include_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
) -> MountSyncPlan:
    """根据 git diff 变更列表与目录过滤规则构造精确增量计划（纯函数）。"""
    to_upsert: List[str] = []
    to_delete_paths: List[str] = []
    relocated: List[Tuple[str, str]] = []
    seen_upsert: set[str] = set()
    seen_delete: set[str] = set()

    def _mark_upsert(p: str) -> None:
        if p and p not in seen_upsert:
            seen_upsert.add(p)
            to_upsert.append(p)

    def _mark_delete(p: str) -> None:
        if p and p in prev_files and p not in seen_delete:
            seen_delete.add(p)
            to_delete_paths.append(p)

    for ch in changes:
        if ch.status == "D":
            _mark_delete(ch.path)
        elif ch.status in ("A", "M", "T"):
            if match_mount_path(ch.path, include_patterns, exclude_patterns):
                _mark_upsert(ch.path)
            else:
                _mark_delete(ch.path)
        elif ch.status == "R":
            old_p = ch.old_path or ""
            new_p = ch.path
            old_tracked = old_p in prev_files
            new_matches = match_mount_path(new_p, include_patterns, exclude_patterns)
            if old_tracked and new_matches and ch.similarity == 100:
                # 100% 纯重命名且仍命中过滤：保留索引向量，仅更新状态路径映射
                relocated.append((old_p, new_p))
            else:
                if old_tracked:
                    _mark_delete(old_p)
                if new_matches:
                    _mark_upsert(new_p)
        elif ch.status == "C":
            if match_mount_path(ch.path, include_patterns, exclude_patterns):
                _mark_upsert(ch.path)

    return MountSyncPlan(
        strategy="git_diff",
        to_upsert=to_upsert,
        to_delete_paths=to_delete_paths,
        relocated=relocated,
    )


def plan_sync_from_scan(
    current_hashes: Mapping[str, str],
    prev_files: Mapping[str, TrackedFile],
    *,
    strategy: str = "hash_fallback",
    force_full: bool = False,
) -> MountSyncPlan:
    """根据当前扫描文件的 sha256 与历史状态构造差量同步计划（纯函数）。"""
    to_upsert: List[str] = []
    to_delete_paths: List[str] = []

    for rel_path, current_sha in sorted(current_hashes.items()):
        prev = prev_files.get(rel_path)
        if force_full or prev is None or prev.sha256 != current_sha:
            to_upsert.append(rel_path)

    for old_path in sorted(prev_files.keys()):
        if old_path not in current_hashes:
            to_delete_paths.append(old_path)

    return MountSyncPlan(
        strategy="forced_full" if force_full else strategy,
        to_upsert=to_upsert,
        to_delete_paths=to_delete_paths,
    )


# ---------------------------------------------------------------------------
# Git 命令边界（shell=False）
# ---------------------------------------------------------------------------


def _run_git(
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_git_repo(path: Path) -> bool:
    """检查给定本地目录是否为有效 Git 仓库。"""
    if not path.is_dir():
        return False
    proc = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=path, timeout=15)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def git_head_sha(repo_dir: Path) -> Optional[str]:
    proc = _run_git(["rev-parse", "HEAD"], cwd=repo_dir, timeout=15)
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if sha else None


def git_commit_reachable(repo_dir: Path, sha: str) -> bool:
    if not sha:
        return False
    proc = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, timeout=15)
    return proc.returncode == 0


def git_diff_name_status(repo_dir: Path, old_sha: str, new_sha: str = "HEAD") -> List[GitChange]:
    proc = _run_git(
        ["diff", "--name-status", "-M", "-z", f"{old_sha}..{new_sha}"],
        cwd=repo_dir,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed: {proc.stderr.strip()}")
    return parse_git_name_status_z(proc.stdout)


def git_has_dirty_worktree(repo_dir: Path) -> bool:
    """检查本地 Git 仓库是否存在未提交改动（含未跟踪文件跳过，仅看已跟踪改动）。"""
    proc = _run_git(["status", "--porcelain", "--untracked-files=no"], cwd=repo_dir, timeout=15)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def git_clone_readonly(url: str, dest: Path, branch: Optional[str] = None) -> None:
    """将远端 Git 仓库克隆到本机受管只读镜像目录。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["clone"]
    if branch:
        cmd.extend(["--branch", branch])
    cmd.extend([url, str(dest)])
    proc = _run_git(cmd, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"git clone failed: {proc.stderr.strip() or proc.stdout.strip()}")


def git_pull_readonly(repo_dir: Path, branch: Optional[str] = None) -> bool:
    """以只读安全模式拉取远端更新（绝不自动 merge 或改写脏工作树）。

    若未配置 remote 则视为纯本地 Git 仓，跳过拉取并返回 False。
    """
    remotes = _run_git(["remote"], cwd=repo_dir, timeout=15)
    if remotes.returncode != 0 or not remotes.stdout.strip():
        return False

    if git_has_dirty_worktree(repo_dir):
        raise RuntimeError(
            f"Git source '{repo_dir}' has uncommitted changes; "
            "commit/stash them or re-run with --no-pull"
        )

    fetch_proc = _run_git(["fetch", "--prune"], cwd=repo_dir, timeout=120)
    if fetch_proc.returncode != 0:
        raise RuntimeError(f"git fetch failed: {fetch_proc.stderr.strip()}")

    pull_cmd = ["pull", "--ff-only"]
    if branch:
        pull_cmd.extend(["origin", branch])
    pull_proc = _run_git(pull_cmd, cwd=repo_dir, timeout=120)
    if pull_proc.returncode != 0:
        raise RuntimeError(
            f"git pull --ff-only failed: {pull_proc.stderr.strip() or pull_proc.stdout.strip()}"
        )
    return True


# ---------------------------------------------------------------------------
# 同步执行器（副作用隔离，支持依赖注入 vector_store / bm25_index 便于单测）
# ---------------------------------------------------------------------------


def execute_mount_sync(
    entry: KnowledgeBaseEntry,
    *,
    no_pull: bool = False,
    force_full: bool = False,
    kb_root: Optional[Path] = None,
    vector_store: Any = None,
    bm25_index: Any = None,
    embed_available_fn: Optional[Callable[[], bool]] = None,
) -> MountSyncReport:
    """对单个只读挂载库执行增量同步并落盘 mount_state.json。"""
    source_dir = Path(entry.path).expanduser().resolve()
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Mount source not found: {source_dir}")

    cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
    cfg.ensure_dirs()

    pulled = False
    is_git = entry.mount_type == "git" and is_git_repo(source_dir)
    if is_git and not no_pull:
        pulled = git_pull_readonly(source_dir, branch=entry.mount_branch)

    current_commit = git_head_sha(source_dir) if is_git else None
    filter_sig = compute_filter_signature(entry.mount_include, entry.mount_exclude)
    prev_state = load_mount_state(cfg.zk_dir)
    prev_files: Dict[str, TrackedFile] = dict(prev_state.files) if prev_state is not None else {}

    # 决策同步策略：优先 git diff 精确增量，否则安全降级为 content-hash 差量扫描
    can_use_git_diff = (
        is_git
        and not force_full
        and prev_state is not None
        and prev_state.filter_signature == filter_sig
        and bool(prev_state.last_commit)
        and bool(current_commit)
        and git_commit_reachable(source_dir, prev_state.last_commit or "")
    )

    if can_use_git_diff:
        assert prev_state is not None and prev_state.last_commit and current_commit
        if prev_state.last_commit == current_commit:
            changes: List[GitChange] = []
        else:
            changes = git_diff_name_status(source_dir, prev_state.last_commit, current_commit)
        plan = plan_sync_from_git_diff(
            changes,
            prev_files,
            include_patterns=entry.mount_include,
            exclude_patterns=entry.mount_exclude,
        )
    else:
        scanned_files = iter_mounted_markdown_files(
            source_dir,
            include_patterns=entry.mount_include,
            exclude_patterns=entry.mount_exclude,
        )
        current_hashes = {rel: file_sha256(abs_p) for rel, abs_p in scanned_files}
        fallback_strategy = "initial_scan" if prev_state is None else "hash_fallback"
        plan = plan_sync_from_scan(
            current_hashes,
            prev_files,
            strategy=fallback_strategy,
            force_full=force_full,
        )

    # 装配本地缓存索引实例（绝不触碰源仓）
    if bm25_index is None:
        from ..bm25_index import BM25Index

        bm25_index = BM25Index(index_dir=cfg.zk_dir)
        bm25_index.check_stale_and_reload()

    if embed_available_fn is None:
        from ..embedding_backend import is_embedding_service_available

        embed_available_fn = is_embedding_service_available

    semantic_enabled = vector_store is not None or bool(embed_available_fn())
    semantic_skipped = not semantic_enabled
    warnings: List[str] = []
    if semantic_skipped:
        from ..embedding_backend import format_embed_hint

        warnings.append(format_embed_hint("挂载库语义索引同步"))
    elif vector_store is None:
        from ..vector_store import VectorStore

        vector_store = VectorStore(persist_directory=cfg.chroma_dir)

    report = MountSyncReport(
        name=entry.name,
        strategy=plan.strategy,
        pulled=pulled,
        commit=current_commit,
        semantic_skipped=semantic_skipped,
        warnings=warnings,
    )

    new_files: Dict[str, TrackedFile] = dict(prev_files)

    # 1. 处理纯重命名（R100）：零向量重算，只更新路径映射
    for old_rel, new_rel in plan.relocated:
        tracked = new_files.pop(old_rel, None)
        if tracked is not None:
            new_path = source_dir / new_rel
            if new_path.is_file():
                new_files[new_rel] = TrackedFile(
                    note_id=tracked.note_id,
                    sha256=file_sha256(new_path),
                )
                report.relocated += 1

    # 2. 收集待删除的旧 note_id（排除仍被其他路径引用的同 ID 笔记）
    delete_note_ids: List[str] = []
    for old_rel in plan.to_delete_paths:
        tracked = new_files.pop(old_rel, None)
        if tracked is not None:
            delete_note_ids.append(tracked.note_id)

    # 3. 加载待新增/修改的笔记，计算新 sha256；若同路径 note_id 变了则把旧 ID 也加入删除清单
    bm25_batch: List[Tuple[str, str, Optional[str]]] = []
    for rel_path in plan.to_upsert:
        abs_path = source_dir / rel_path
        if not abs_path.is_file():
            # 文件在 diff 后被移除：清理旧记录
            old_tf = new_files.pop(rel_path, None)
            if old_tf is not None:
                delete_note_ids.append(old_tf.note_id)
            continue

        note = load_mounted_note(abs_path)
        if note is None:
            report.skipped_non_notes += 1
            old_tf = new_files.pop(rel_path, None)
            if old_tf is not None:
                delete_note_ids.append(old_tf.note_id)
            continue

        was_tracked = rel_path in prev_files
        prev_tf = prev_files.get(rel_path)
        if prev_tf is not None and prev_tf.note_id != note.id:
            delete_note_ids.append(prev_tf.note_id)

        if vector_store is not None and not report.semantic_skipped:
            try:
                ok = vector_store.add_or_update_note(note)
                if not ok:
                    report.errors.append(f"vector upsert rejected: {rel_path}")
            except Exception as exc:  # noqa: BLE001
                from ..embedding_backend import EmbedDependencyMissingError, format_embed_hint

                if isinstance(exc, EmbedDependencyMissingError):
                    report.semantic_skipped = True
                    report.warnings.append(format_embed_hint("挂载库语义索引同步"))
                else:
                    report.errors.append(f"vector upsert failed for {rel_path}: {exc}")

        bm25_batch.append(
            (
                note.id,
                f"{note.title} {note.content}",
                note.type.value if note.type else None,
            )
        )
        new_files[rel_path] = TrackedFile(note_id=note.id, sha256=file_sha256(abs_path))
        if was_tracked:
            report.updated += 1
        else:
            report.added += 1

    # 过滤掉仍在 new_files 中的活跃 ID，避免误删同 ID 迁移项
    active_ids = {tf.note_id for tf in new_files.values()}
    final_delete_ids = list(dict.fromkeys(nid for nid in delete_note_ids if nid not in active_ids))

    if final_delete_ids:
        if vector_store is not None and not report.semantic_skipped:
            try:
                vector_store.delete_notes_batch(final_delete_ids)
            except Exception as exc:  # noqa: BLE001
                report.errors.append(f"vector delete failed: {exc}")
        removed_bm25 = bm25_index.remove_documents_batch(final_delete_ids)
        if removed_bm25 is None:
            report.errors.append("bm25 delete failed")
        report.removed = len(final_delete_ids)

    if bm25_batch:
        added_bm25 = bm25_index.add_documents_batch(bm25_batch)
        if added_bm25 is None:
            report.errors.append("bm25 upsert failed")

    report.unchanged = max(0, len(new_files) - report.added - report.updated - report.relocated)
    now_iso = datetime.now().isoformat()
    report.synced_at = now_iso

    new_state = MountState(
        last_commit=current_commit,
        filter_signature=filter_sig,
        files=new_files,
        last_synced=now_iso,
    )
    if not save_mount_state(cfg.zk_dir, new_state):
        report.errors.append("failed to persist mount_state.json")

    return report
