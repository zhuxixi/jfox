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
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

from ..config import ZKConfig
from ..global_config import DEFAULT_KB_PATH, KnowledgeBaseEntry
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
    semantic_pending_count: int = 0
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
            "semantic_pending_count": self.semantic_pending_count,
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


class GitFetchError(RuntimeError):
    """git fetch 失败（远端不可达/离线/认证失败），同步层可降级基于本地 HEAD 继续。"""


def _run_git(
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_git_repo(path: Path) -> bool:
    """检查给定本地目录是否为有效 Git 仓库根目录（子目录返回 False，按 dir 挂载处理）。"""
    if not path.is_dir():
        return False
    proc = _run_git(["rev-parse", "--show-toplevel"], cwd=path, timeout=15)
    if proc.returncode != 0:
        return False
    toplevel = proc.stdout.strip()
    if not toplevel:
        return False
    try:
        return Path(toplevel).expanduser().resolve() == path.expanduser().resolve()
    except OSError:
        return False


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
        ["diff", "--relative", "--name-status", "-M", "-z", f"{old_sha}..{new_sha}"],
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
        raise GitFetchError(f"git fetch failed: {fetch_proc.stderr.strip()}")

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


def _is_managed_clone(
    entry: KnowledgeBaseEntry,
    source_dir: Path,
    *,
    kb_root: Optional[Path] = None,
) -> bool:
    """判断挂载源目录是否位于 jfox 自管缓存克隆路径 `.mounts/<name>/repo`。"""
    root = (kb_root if kb_root is not None else DEFAULT_KB_PATH).expanduser()
    try:
        managed_repo = (root / ".mounts" / entry.name / "repo").resolve()
        return source_dir == managed_repo
    except OSError:
        return False


def classify_mount_semantic_skip_reason(
    *,
    local_embed_installed: bool,
    dependency_missing: bool = False,
) -> Literal["dependency_missing", "runtime_unavailable"]:
    """区分挂载同步跳过语义索引的真实原因（纯函数，#755）。

    - `dependency_missing`：本地未安装 `sentence-transformers` 或运行期抛出
      `EmbedDependencyMissingError`；
    - `runtime_unavailable`：本地已安装语义组件，但当前运行上下文/嵌入后端未就绪或
      被调用方主动跳过（如 daemon 降级运行态）。
    """
    if dependency_missing or not local_embed_installed:
        return "dependency_missing"
    return "runtime_unavailable"


def _format_mount_embed_hint(
    kb_name: str,
    *,
    reason: Literal["dependency_missing", "runtime_unavailable"] = "dependency_missing",
) -> str:
    """生成只读挂载库专用语义提示（纯函数，#536 / #755）。"""
    if reason == "runtime_unavailable":
        return (
            "[提示] 当前运行上下文跳过挂载库语义索引同步（本地已安装语义组件，但当前嵌入后端未就绪或被调用方跳过，"
            "本次仅更新 BM25 索引，待补向量已记录到 semantic_pending）。\n"
            f"可检查 `jfox daemon status` 或手动运行 `jfox mount sync {kb_name}` "
            f"（或 `jfox mount sync --full {kb_name}`）补建该挂载库语义索引。"
        )

    from ..embedding_backend import format_embed_hint

    base = format_embed_hint("挂载库语义索引同步")
    return base.replace(
        "补装后运行 `jfox index repair` 可补建语义索引（无需全量 rebuild）。",
        f"补装后运行 `jfox mount sync {kb_name}`（或 `jfox mount sync --full {kb_name}`）可补建该挂载库语义索引。",
    )


def execute_mount_sync(
    entry: KnowledgeBaseEntry,
    *,
    pull: Optional[bool] = None,
    no_pull: bool = False,
    force_full: bool = False,
    kb_root: Optional[Path] = None,
    vector_store: Any = None,
    bm25_index: Any = None,
    embed_available_fn: Optional[Callable[[], bool]] = None,
) -> MountSyncReport:
    """对单个只读挂载库执行增量同步并落盘 mount_state.json。

    源仓零写入契约：
    - 仅 jfox 自管远端克隆（`.mounts/<name>/repo`）在默认情况下执行 git fetch/pull；
    - 用户本地外部 Git 仓库默认不执行 fetch/pull（仅显式传 pull=True 时拉取）；
    - git fetch 失败（离线/网络错误）降级为 warning 并基于本地 HEAD 继续增量同步。
    """
    source_dir = Path(entry.path).expanduser().resolve()
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Mount source not found: {source_dir}")

    cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
    cfg.ensure_dirs()

    pulled = False
    warnings: List[str] = []
    is_git = entry.mount_type == "git" and is_git_repo(source_dir)
    managed_clone = _is_managed_clone(entry, source_dir, kb_root=kb_root)
    if no_pull:
        should_pull = False
    elif pull is not None:
        should_pull = pull
    else:
        should_pull = managed_clone

    if is_git and should_pull:
        try:
            pulled = git_pull_readonly(source_dir, branch=entry.mount_branch)
        except GitFetchError as exc:
            warnings.append(f"git fetch failed; syncing from local HEAD: {exc}")

    current_commit = git_head_sha(source_dir) if is_git else None
    filter_sig = compute_filter_signature(entry.mount_include, entry.mount_exclude)
    prev_state = load_mount_state(cfg.zk_dir)
    prev_files: Dict[str, TrackedFile] = dict(prev_state.files) if prev_state is not None else {}
    prev_pending: set[str] = set(prev_state.semantic_pending) if prev_state is not None else set()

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

    scan_errors: List[str] = []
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
            errors_out=scan_errors,
        )
        current_hashes: Dict[str, str] = {}
        for rel, abs_p in scanned_files:
            try:
                current_hashes[rel] = file_sha256(abs_p)
            except OSError as exc:
                scan_errors.append(f"{abs_p}: {exc}")
        fallback_strategy = "initial_scan" if prev_state is None else "hash_fallback"
        plan = plan_sync_from_scan(
            current_hashes,
            prev_files,
            strategy=fallback_strategy,
            force_full=force_full,
        )
        if scan_errors:
            # #622 fail-closed：遍历/读取失败时「读不到 != 已删除」，中止本轮删除
            plan.to_delete_paths = []
            for err in scan_errors:
                warnings.append(f"scan error (deletions aborted): {err}")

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
    embed_hint_added = False
    owns_vector_store = False
    if semantic_skipped:
        from ..embedding_backend import is_local_embed_available

        skip_reason = classify_mount_semantic_skip_reason(
            local_embed_installed=bool(is_local_embed_available()),
            dependency_missing=False,
        )
        warnings.append(_format_mount_embed_hint(entry.name, reason=skip_reason))
        embed_hint_added = True
    elif vector_store is None:
        from ..vector_store import VectorStore

        vector_store = VectorStore(persist_directory=cfg.chroma_dir)
        owns_vector_store = True

    try:
        # 合并历史 semantic_pending：语义可用时自动重试此前向量失败或跳过的条目
        pending_set: set[str] = {
            p for p in prev_pending if match_mount_path(p, entry.mount_include, entry.mount_exclude)
        }
        delete_path_set = set(plan.to_delete_paths)
        pending_set.difference_update(delete_path_set)

        pending_retry_paths: set[str] = set()
        relocated_pending_paths: set[str] = set()
        if pending_set:
            remaining_relocated: List[Tuple[str, str]] = []
            upsert_set = set(plan.to_upsert)
            for old_rel, new_rel in plan.relocated:
                if old_rel in pending_set:
                    pending_set.discard(old_rel)
                    # 始终保留重命名映射，确保步骤 1 正常移除 old_rel 防止留下幽灵条目
                    remaining_relocated.append((old_rel, new_rel))
                    if semantic_enabled:
                        relocated_pending_paths.add(new_rel)
                        if new_rel not in upsert_set:
                            plan.to_upsert.append(new_rel)
                            upsert_set.add(new_rel)
                            pending_retry_paths.add(new_rel)
                    else:
                        pending_set.add(new_rel)
                else:
                    remaining_relocated.append((old_rel, new_rel))
            plan.relocated = remaining_relocated

            if semantic_enabled:
                for p in sorted(pending_set):
                    if p not in upsert_set and p not in delete_path_set:
                        plan.to_upsert.append(p)
                        upsert_set.add(p)
                        pending_retry_paths.add(p)

        report = MountSyncReport(
            name=entry.name,
            strategy=plan.strategy,
            pulled=pulled,
            commit=current_commit,
            semantic_skipped=semantic_skipped,
            semantic_pending_count=len(prev_pending),
            warnings=warnings,
        )

        # #718 B3：force_full 全量同步且扫描健康时先重置旧向量集合，确保同/跨维度换模型可迁移重建。
        # 防崩溃静默丢索引：reset_collection() 清空向量前先把全部待写文件落盘为 semantic_pending
        # 检查点；若中途被 Ctrl-C/进程崩溃打断，下一次增量同步（含 daemon auto-sync）会自动补回全部向量。
        if force_full and semantic_enabled and vector_store is not None and not scan_errors:
            reset_fn = getattr(vector_store, "reset_collection", None)
            if callable(reset_fn):
                checkpoint_pending = sorted(pending_set | set(plan.to_upsert))
                if prev_state is not None and checkpoint_pending:
                    checkpoint_state = MountState(
                        last_commit=prev_state.last_commit,
                        filter_signature=prev_state.filter_signature,
                        files=dict(prev_files),
                        semantic_pending=checkpoint_pending,
                        last_synced=prev_state.last_synced,
                    )
                    if not save_mount_state(cfg.zk_dir, checkpoint_state):
                        report.errors.append(
                            "failed to persist pre-reset checkpoint to mount_state.json; "
                            "aborted full vector reset"
                        )
                        return report
                reset_fn()

        new_files: Dict[str, TrackedFile] = dict(prev_files)

        # 1. 处理纯重命名（R100）：零向量重算，更新路径映射与向量元数据 filepath
        for old_rel, new_rel in plan.relocated:
            tracked = new_files.pop(old_rel, None)
            if tracked is not None:
                new_path = source_dir / new_rel
                if new_path.is_file():
                    new_files[new_rel] = TrackedFile(
                        note_id=tracked.note_id,
                        sha256=file_sha256(new_path),
                        note_type=tracked.note_type,
                    )
                    if (
                        new_rel not in relocated_pending_paths
                        and vector_store is not None
                        and not report.semantic_skipped
                        and hasattr(vector_store, "update_note_filepath")
                    ):
                        try:
                            meta_ok = vector_store.update_note_filepath(
                                tracked.note_id, str(new_path)
                            )
                            if not meta_ok:
                                report.warnings.append(
                                    f"failed to update vector filepath metadata for {new_rel}"
                                )
                        except Exception as exc:  # noqa: BLE001
                            report.warnings.append(
                                f"failed to update vector filepath metadata for {new_rel}: {exc}"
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
        upserted_rel_paths: List[str] = []
        vector_written = 0
        for rel_path in plan.to_upsert:
            abs_path = source_dir / rel_path
            if not abs_path.is_file():
                # 文件在 diff 后被移除：清理旧记录
                pending_set.discard(rel_path)
                old_tf = new_files.pop(rel_path, None)
                if old_tf is not None:
                    delete_note_ids.append(old_tf.note_id)
                continue

            note = load_mounted_note(abs_path)
            if note is None:
                report.skipped_non_notes += 1
                pending_set.discard(rel_path)
                old_tf = new_files.pop(rel_path, None)
                if old_tf is not None:
                    delete_note_ids.append(old_tf.note_id)
                continue

            was_tracked = rel_path in prev_files
            prev_tf = prev_files.get(rel_path)
            if prev_tf is not None and prev_tf.note_id != note.id:
                delete_note_ids.append(prev_tf.note_id)

            vector_ok = False
            if vector_store is not None and not report.semantic_skipped:
                try:
                    ok = vector_store.add_or_update_note(note)
                    if ok:
                        vector_ok = True
                        vector_written += 1
                    else:
                        dim_warn = getattr(vector_store, "last_dimension_warning", None)
                        if isinstance(dim_warn, str) and dim_warn:
                            if dim_warn not in report.warnings:
                                report.warnings.append(dim_warn)
                            ro_hint = (
                                f"若为只读挂载库切换模型，请执行 `jfox mount sync --full {entry.name}` "
                                "重建本地挂载索引。"
                            )
                            if ro_hint not in report.warnings:
                                report.warnings.append(ro_hint)
                        report.errors.append(f"vector upsert rejected: {rel_path}")
                except Exception as exc:  # noqa: BLE001
                    from ..embedding_backend import EmbedDependencyMissingError

                    if isinstance(exc, EmbedDependencyMissingError):
                        report.semantic_skipped = True
                        if not embed_hint_added:
                            report.warnings.append(
                                _format_mount_embed_hint(entry.name, reason="dependency_missing")
                            )
                            embed_hint_added = True
                    else:
                        report.errors.append(f"vector upsert failed for {rel_path}: {exc}")

            if vector_ok:
                pending_set.discard(rel_path)
            else:
                pending_set.add(rel_path)

            bm25_batch.append(
                (
                    note.id,
                    f"{note.title} {note.content}",
                    note.type.value if note.type else None,
                )
            )
            new_files[rel_path] = TrackedFile(
                note_id=note.id,
                sha256=file_sha256(abs_path),
                note_type=note.type.value if note.type else None,
            )
            upserted_rel_paths.append(rel_path)
            if rel_path in pending_retry_paths:
                # 纯语义补算重试（源文件内容未变），不误报为内容 updated，归入 unchanged
                pass
            elif was_tracked:
                report.updated += 1
            else:
                report.added += 1

        # 过滤掉仍在 new_files 中的活跃 ID，避免误删同 ID 迁移项
        active_ids = {tf.note_id for tf in new_files.values()}
        final_delete_ids = list(
            dict.fromkeys(nid for nid in delete_note_ids if nid not in active_ids)
        )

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

        bm25_failed = False
        if bm25_batch:
            added_bm25 = bm25_index.add_documents_batch(bm25_batch)
            if added_bm25 is None:
                bm25_failed = True
                report.errors.append("bm25 upsert failed")
                # BM25 写入失败时回退本轮文件状态，确保下次 sync 重试
                for rel_path in upserted_rel_paths:
                    if rel_path in prev_files:
                        new_files[rel_path] = prev_files[rel_path]
                    else:
                        new_files.pop(rel_path, None)

        report.unchanged = max(0, len(new_files) - report.added - report.updated - report.relocated)
        now_iso = datetime.now().isoformat()
        report.synced_at = now_iso

        state_commit = (
            prev_state.last_commit
            if (prev_state is not None and (scan_errors or bm25_failed))
            else current_commit
        )
        final_pending = sorted(pending_set)
        report.semantic_pending_count = len(final_pending)
        new_state = MountState(
            last_commit=state_commit,
            filter_signature=filter_sig,
            files=new_files,
            semantic_pending=final_pending,
            last_synced=now_iso,
        )
        if not save_mount_state(cfg.zk_dir, new_state):
            report.errors.append("failed to persist mount_state.json")

        # #718：首次或全量挂载同步成功完成语义索引时，落盘当前模型指纹至挂载缓存 .zk/index_state.json
        if (
            plan.strategy in ("initial_scan", "forced_full")
            and semantic_enabled
            and not report.semantic_skipped
            and not report.errors
        ):
            try:
                from ..embedding_backend import (
                    EmbeddingBackend,
                    get_backend,
                    resolve_runtime_identity_from_backend,
                )
                from ..index_state import (
                    IndexFingerprint,
                    extract_index_fingerprint,
                    load_index_state,
                    merge_fingerprint_state,
                    save_index_state,
                )

                existing_state = load_index_state(cfg)
                if vector_written > 0:
                    backend_obj = get_backend()
                    runtime = resolve_runtime_identity_from_backend(backend_obj)
                    runtime_verified = (
                        runtime.source in ("daemon", "local")
                        if isinstance(backend_obj, EmbeddingBackend)
                        else True
                    )
                    fp = runtime.to_index_fingerprint()
                    if runtime_verified and fp.has_model_identity():
                        save_index_state(merge_fingerprint_state(existing_state, fp), cfg)
                elif (
                    force_full
                    and existing_state is not None
                    and not extract_index_fingerprint(existing_state).is_empty()
                ):
                    # force_full 重置了空集合：清理已失效的旧指纹键，不伪造未加载模型指纹
                    save_index_state(
                        merge_fingerprint_state(existing_state, IndexFingerprint()), cfg
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Mount sync 写入模型指纹失败（已忽略）: %s", exc)

        return report
    finally:
        if owns_vector_store and vector_store is not None:
            close_fn = getattr(vector_store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as close_exc:  # noqa: BLE001 - best-effort cleanup
                    logger.debug("Mount sync 关闭自建 VectorStore 异常（忽略）: %s", close_exc)
