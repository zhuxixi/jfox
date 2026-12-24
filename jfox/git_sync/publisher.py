"""Phase 1 发布侧同步引擎：本地 Git 托管知识库定时自动 commit & push（#702）。

分层设计：
1. 纯函数层：parse_porcelain_z()、filter_allowed_entries()、check_forbidden_staged_paths()、
   evaluate_debounce()、format_auto_commit_message()、classify_git_push_error()、is_interval_due()。
2. Git 边界层：_run_git()（shell=False、显式 UTF-8、GIT_TERMINAL_PROMPT=0、BatchMode SSH）。
3. 执行器层：run_publish_sync()，严格遵守 opt-in、防抖静默、双保险禁区检查、
   禁止 force push / rebase 与单库故障隔离约束。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..global_config import GitSyncRepoConfig
from .state import (
    RepoSyncState,
    acquire_sync_lock,
    default_git_sync_dir,
    load_git_sync_state,
    update_git_sync_state,
)

logger = logging.getLogger(__name__)

# 硬编码敏感路径与资产禁区（即使误配白名单也绝不允许自动提交）
FORBIDDEN_PATH_SEGMENTS = frozenset({".zk", "bookshelf", ".mounts", ".git"})
FORBIDDEN_SUFFIXES = (
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".tar.gz",
    ".tgz",
    ".zip",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
)
FORBIDDEN_EXACT_NAMES = frozenset({".env"})

# 冲突状态组合（porcelain v1 两列 XY 中任一代表未合并冲突）
_UNMERGED_XY = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
_CREDENTIAL_URL_RE = re.compile(r"(https?://)[^@\s/]+@")

GitRunner = Callable[[Sequence[str], Path, int], subprocess.CompletedProcess[str]]


def sanitize_error_text(text: str) -> str:
    """脱敏错误消息中可能出现的 URL 内联凭据（https://user:token@host）。"""
    return _CREDENTIAL_URL_RE.sub(r"\1***@", text)


def _chunk_paths(
    paths: Sequence[str],
    *,
    max_chars: int = 8000,
    max_count: int = 100,
) -> List[List[str]]:
    """按字符预算与条数上限分批切分路径，避免 Windows CreateProcess 32KB 命令行溢出。"""
    batches: List[List[str]] = []
    current: List[str] = []
    cur_chars = 0
    for p in paths:
        p_len = len(p) + 4
        if current and (len(current) >= max_count or cur_chars + p_len > max_chars):
            batches.append(current)
            current = []
            cur_chars = 0
        current.append(p)
        cur_chars += p_len
    if current:
        batches.append(current)
    return batches


@dataclass(frozen=True)
class PorcelainEntry:
    """`git status --porcelain=v1 -z` 的单条解析记录。"""

    xy: str  # 两字符状态码（如 "??", " M", "A ", "D ", "R ", "UU"）
    path: str  # 标准化 POSIX 相对路径（重命名时为目标路径）
    old_path: Optional[str] = None  # 仅重命名/复制时有值

    @property
    def is_unmerged(self) -> bool:
        return self.xy in _UNMERGED_XY or "U" in self.xy

    @property
    def is_deleted(self) -> bool:
        return self.xy[0] == "D" or self.xy[1] == "D"

    @property
    def is_added(self) -> bool:
        return self.xy == "??" or self.xy[0] == "A" or self.xy[1] == "A"


@dataclass
class PublishSyncResult:
    """单次发布同步结果。"""

    kb_name: str
    ok: bool
    action: str  # "pushed" | "noop" | "debouncing" | "skipped_locked" | "error"
    commit: Optional[str] = None
    branch: Optional[str] = None
    added: int = 0
    modified: int = 0
    deleted: int = 0
    error: Optional[str] = None
    error_code: Optional[str] = None
    debounce_remaining_seconds: float = 0.0
    synced_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kb": self.kb_name,
            "ok": self.ok,
            "action": self.action,
            "commit": self.commit,
            "branch": self.branch,
            "added": self.added,
            "modified": self.modified,
            "deleted": self.deleted,
            "error": self.error,
            "error_code": self.error_code,
            "debounce_remaining_seconds": round(self.debounce_remaining_seconds, 1),
            "synced_at": self.synced_at,
        }


# ---------------------------------------------------------------------------
# 纯函数层
# ---------------------------------------------------------------------------


def normalize_rel_path(path: str) -> str:
    """将相对路径标准化为无前导 ./ 与尾部 / 的 POSIX 形式。"""
    raw = path.replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.rstrip("/")
    return raw


def parse_porcelain_z(raw: str) -> List[PorcelainEntry]:
    """解析 `git status --porcelain=v1 -z --untracked-files=all` 输出（纯函数）。

    注意：porcelain v1 -z 下重命名/复制记录格式为 `XY <new_path>\\0<orig_path>\\0`。
    """
    if not raw:
        return []
    tokens = raw.split("\0")
    entries: List[PorcelainEntry] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if not tok or len(tok) < 4 or tok[2] != " ":
            continue
        xy = tok[:2]
        path = normalize_rel_path(tok[3:])
        old_path: Optional[str] = None
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < n:
                old_path = normalize_rel_path(tokens[i])
                i += 1
        if path:
            entries.append(PorcelainEntry(xy=xy, path=path, old_path=old_path))
    return entries


def is_valid_allowed_path(raw_path: str) -> bool:
    """判断配置中的白名单路径是否为安全相对路径（拦截 POSIX/Windows 绝对路径与 ..）。"""
    if not isinstance(raw_path, str):
        return False
    if PureWindowsPath(raw_path).is_absolute():
        return False
    norm = normalize_rel_path(raw_path)
    if not norm or norm in (".", "..") or norm.startswith("/") or ".." in norm.split("/"):
        return False
    if ":" in norm.split("/")[0]:
        return False
    return True


def path_matches_allowed(rel_path: str, allowed_paths: Sequence[str]) -> bool:
    """判断单个相对路径是否落在允许同步的白名单路径前缀内（纯函数）。"""
    norm = normalize_rel_path(rel_path)
    if not norm:
        return False
    for raw_allowed in allowed_paths:
        if not is_valid_allowed_path(raw_allowed):
            continue
        allowed = normalize_rel_path(raw_allowed)
        if norm == allowed or norm.startswith(allowed + "/"):
            return True
    return False


def filter_allowed_entries(
    entries: Sequence[PorcelainEntry],
    allowed_paths: Sequence[str],
) -> List[PorcelainEntry]:
    """过滤出命中白名单路径的变动条目（纯函数）。"""
    result: List[PorcelainEntry] = []
    for entry in entries:
        if path_matches_allowed(entry.path, allowed_paths) or (
            entry.old_path is not None and path_matches_allowed(entry.old_path, allowed_paths)
        ):
            result.append(entry)
    return result


def is_forbidden_path(rel_path: str) -> Optional[str]:
    """检查单个路径是否命中硬编码禁区；命中返回原因字符串，安全返回 None（纯函数）。"""
    norm = normalize_rel_path(rel_path)
    if not norm:
        return None
    parts = PurePosixPath(norm).parts
    for seg in parts:
        if seg in FORBIDDEN_PATH_SEGMENTS:
            return f"forbidden path segment '{seg}': {norm}"
    name_lower = parts[-1].lower()
    if name_lower in FORBIDDEN_EXACT_NAMES or name_lower.startswith(".env."):
        return f"forbidden secret file: {norm}"
    for suffix in FORBIDDEN_SUFFIXES:
        if name_lower.endswith(suffix):
            return f"forbidden file extension '{suffix}': {norm}"
    return None


def check_forbidden_staged_paths(
    staged_paths: Sequence[str],
    allowed_paths: Sequence[str],
    file_sizes: Mapping[str, int],
    max_file_size_bytes: int,
) -> Tuple[Optional[str], List[str]]:
    """二次校验暂存区路径是否命中禁区、超出白名单或超过单文件体积上限（纯函数）。

    返回 `(error_code, violations)`；安全时返回 `(None, [])`。
    """
    violations: List[str] = []
    has_forbidden = False
    has_oversize = False

    for raw_p in staged_paths:
        p = normalize_rel_path(raw_p)
        if not p:
            continue
        forbidden_reason = is_forbidden_path(p)
        if forbidden_reason is not None:
            has_forbidden = True
            violations.append(forbidden_reason)
            continue
        if not path_matches_allowed(p, allowed_paths):
            has_forbidden = True
            violations.append(f"path outside allowed_paths: {p}")
            continue
        size = file_sizes.get(p, 0)
        if max_file_size_bytes > 0 and size > max_file_size_bytes:
            has_oversize = True
            mb = size / (1024 * 1024)
            limit_mb = max_file_size_bytes / (1024 * 1024)
            violations.append(f"file too large ({mb:.2f} MiB > {limit_mb:.2f} MiB): {p}")

    if not violations:
        return None, []
    code = (
        "forbidden_staged_path"
        if has_forbidden
        else ("file_too_large" if has_oversize else "forbidden_staged_path")
    )
    return code, violations


def evaluate_debounce(
    file_mtimes: Mapping[str, float],
    now_ts: float,
    debounce_seconds: int,
    *,
    first_seen_ts: Optional[float] = None,
) -> Tuple[bool, float]:
    """根据变动文件最新 mtime 判定是否已过静默防抖窗口（纯函数）。

    当全部改动均为删除（file_mtimes 为空）时，使用首次观测时间戳 `first_seen_ts`
    作为基准；若首次观测时间尚未记录，则需等待一个完整防抖窗口。
    返回 `(ready, remaining_seconds)`。
    """
    if debounce_seconds <= 0:
        return True, 0.0
    if file_mtimes:
        latest = max(file_mtimes.values())
    elif first_seen_ts is not None:
        latest = first_seen_ts
    else:
        return False, float(debounce_seconds)

    elapsed = now_ts - latest
    if elapsed >= debounce_seconds:
        return True, 0.0
    remaining = max(0.0, float(debounce_seconds) - max(0.0, elapsed))
    return False, remaining


def format_auto_commit_message(
    prefix: str,
    kb_name: str,
    added: int,
    modified: int,
    deleted: int,
    timestamp_iso: str,
) -> str:
    """生成可追溯的结构化自动提交消息（纯函数）。"""
    clean_prefix = (prefix or "chore(jfox): auto-sync").strip()
    ts_short = timestamp_iso[:19]
    return f"{clean_prefix} [{kb_name}] +{added} ~{modified} -{deleted} ({ts_short})"


def classify_git_push_error(stderr: str) -> Tuple[str, str]:
    """将 git push 的 stderr 归类为结构化错误码与摘要消息（纯函数）。"""
    text = (stderr or "").strip()
    lower = text.lower()
    if any(
        kw in lower
        for kw in (
            "non-fast-forward",
            "[rejected]",
            "fetch first",
            "updates were rejected",
            "cannot lock ref",
        )
    ):
        return (
            "non_fast_forward",
            f"Remote branch diverged (non-fast-forward); manual intervention required: {text}",
        )
    if any(
        kw in lower
        for kw in (
            "authentication failed",
            "permission denied",
            "could not read username",
            "terminal prompts disabled",
            "host key verification failed",
            "publickey",
            "invalid username or password",
            "repository not found",
        )
    ):
        return (
            "auth_failed",
            f"Git authentication failed (check credential helper or SSH agent): {text}",
        )
    if any(
        kw in lower
        for kw in (
            "could not resolve host",
            "connection refused",
            "connection timed out",
            "failed to connect",
            "unable to access",
            "network is unreachable",
            "temporary failure in name resolution",
            "operation timed out",
        )
    ):
        return ("network_error", f"Git remote unreachable: {text}")
    return ("push_failed", f"git push failed: {text or 'unknown error'}")


def is_interval_due(
    last_attempt_at: Optional[str],
    last_ok: Optional[bool],
    interval_minutes: int,
    now: datetime,
    *,
    failure_backoff_seconds: int = 300,
) -> bool:
    """判断距离上次尝试是否到达下一次同步周期（纯函数）。"""
    if not last_attempt_at:
        return True
    try:
        last_dt = datetime.fromisoformat(last_attempt_at)
    except (TypeError, ValueError):
        return True
    # 统一 naive/aware 比较避免 TypeError
    if last_dt.tzinfo is not None and now.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=None)
    elif last_dt.tzinfo is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    elapsed = (now - last_dt).total_seconds()
    min_wait = max(60, int(interval_minutes) * 60)
    if last_ok is False:
        min_wait = max(min_wait, max(0, int(failure_backoff_seconds)))
    return elapsed >= min_wait


# ---------------------------------------------------------------------------
# Git 命令边界（shell=False、显式 UTF-8、无交互凭据）
# ---------------------------------------------------------------------------


def _default_git_runner(
    args: Sequence[str],
    cwd: Path,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _git_dir_path(repo_dir: Path, runner: GitRunner) -> Optional[Path]:
    proc = runner(["rev-parse", "--git-dir"], repo_dir, 15)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    raw = Path(proc.stdout.strip())
    return raw if raw.is_absolute() else (repo_dir / raw)


def _has_in_progress_git_op(git_dir: Path) -> Optional[str]:
    markers = (
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
        ("BISECT_LOG", "bisect"),
    )
    for marker, label in markers:
        if (git_dir / marker).exists():
            return label
    return None


def _get_staged_paths(repo_dir: Path, runner: GitRunner) -> List[str]:
    # 必须传 --no-renames：否则从白名单外/禁区重命名到白名单内的暂存改动只显示新路径，
    # 会漏检被删除的外部源路径。
    proc = runner(["diff", "--cached", "--no-renames", "--name-only", "-z"], repo_dir, 30)
    if proc.returncode != 0:
        return []
    return [normalize_rel_path(p) for p in proc.stdout.split("\0") if p]


def _get_staged_name_status(repo_dir: Path, runner: GitRunner) -> Tuple[int, int, int]:
    """统计已暂存变更的 (added, modified, deleted) 数量。"""
    proc = runner(["diff", "--cached", "--name-status", "-z"], repo_dir, 30)
    if proc.returncode != 0 or not proc.stdout:
        return 0, 0, 0
    tokens = proc.stdout.split("\0")
    added = modified = deleted = 0
    i = 0
    n = len(tokens)
    while i < n:
        status = tokens[i]
        i += 1
        if not status:
            continue
        code = status[0].upper()
        if code in ("R", "C"):
            i += 2
            modified += 1
        else:
            i += 1
            if code == "A":
                added += 1
            elif code == "D":
                deleted += 1
            else:
                modified += 1
    return added, modified, deleted


def _unstage_paths(
    repo_dir: Path, paths: Sequence[str], *, has_head: bool, runner: GitRunner
) -> None:
    if not paths:
        return
    for batch in _chunk_paths(paths):
        if has_head:
            runner(["reset", "--", *batch], repo_dir, 30)
        else:
            runner(["rm", "--cached", "--quiet", "--", *batch], repo_dir, 30)


def _check_is_repo_root(repo_dir: Path, runner: GitRunner) -> bool:
    if not repo_dir.is_dir():
        return False
    proc = runner(["rev-parse", "--show-toplevel"], repo_dir, 15)
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    try:
        return Path(proc.stdout.strip()).expanduser().resolve() == repo_dir.expanduser().resolve()
    except OSError:
        return False


def _has_head_commit(repo_dir: Path, runner: GitRunner) -> bool:
    proc = runner(["rev-parse", "--verify", "--quiet", "HEAD"], repo_dir, 15)
    return proc.returncode == 0


def _current_head_sha(repo_dir: Path, runner: GitRunner) -> Optional[str]:
    proc = runner(["rev-parse", "HEAD"], repo_dir, 15)
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _needs_push(
    repo_dir: Path,
    remote: str,
    branch: str,
    *,
    has_head: bool,
    runner: GitRunner,
) -> Tuple[bool, bool]:
    """判断目标 remote 是否有待推送提交以及是否需要 `-u` 建立 upstream。

    仅当当前分支已配置的 upstream 远端与目标 `remote` 一致时才查 `@{u}`；
    当配置了非默认 remote 时始终对照 `refs/remotes/{remote}/{branch}`，且不覆盖已有其他 upstream。
    返回 `(should_push, set_upstream)`。
    """
    if not has_head:
        return False, False
    configured_remote_proc = runner(["config", "--get", f"branch.{branch}.remote"], repo_dir, 15)
    configured_remote = (
        configured_remote_proc.stdout.strip() if configured_remote_proc.returncode == 0 else ""
    )
    has_any_upstream = bool(configured_remote)

    if configured_remote == remote:
        up = runner(["rev-parse", "--verify", "--quiet", "@{u}"], repo_dir, 15)
        if up.returncode == 0:
            cnt = runner(["rev-list", "--count", "@{u}..HEAD"], repo_dir, 15)
            try:
                ahead = int(cnt.stdout.strip()) if cnt.returncode == 0 else 0
            except ValueError:
                ahead = 0
            return ahead > 0, False

    remote_ref = f"refs/remotes/{remote}/{branch}"
    ref_check = runner(["rev-parse", "--verify", "--quiet", remote_ref], repo_dir, 15)
    if ref_check.returncode == 0:
        cnt = runner(["rev-list", "--count", f"{remote_ref}..HEAD"], repo_dir, 15)
        try:
            ahead = int(cnt.stdout.strip()) if cnt.returncode == 0 else 0
        except ValueError:
            ahead = 0
        return ahead > 0, (not has_any_upstream)

    # 空远端或尚无该 remote 的跟踪分支：存在本地提交即执行首次安全推送
    return True, (not has_any_upstream)


# ---------------------------------------------------------------------------
# 核心发布执行器
# ---------------------------------------------------------------------------


def _record_repo_result(
    state_dir: Path,
    result: PublishSyncResult,
    *,
    now_iso: str,
    first_change_seen_at: Optional[float] = None,
    keep_first_seen: bool = False,
) -> None:
    def _mutate(st) -> None:
        prev = st.repos.get(result.kb_name, RepoSyncState())
        prev.last_attempt_at = now_iso
        prev.last_action = result.action
        if result.action == "debouncing":
            prev.first_change_seen_at = (
                first_change_seen_at
                if first_change_seen_at is not None
                else prev.first_change_seen_at
            )
            # debouncing 不算失败，保留上次健康状态
        elif result.ok:
            prev.last_ok = True
            prev.last_error = None
            prev.error_code = None
            prev.consecutive_failures = 0
            prev.first_change_seen_at = None
            if result.synced_at:
                prev.last_sync_at = result.synced_at
            if result.commit:
                prev.last_commit = result.commit
        else:
            prev.last_ok = False
            prev.last_error = result.error
            prev.error_code = result.error_code
            prev.consecutive_failures += 1
            if not keep_first_seen:
                prev.first_change_seen_at = None
        st.repos[result.kb_name] = prev

    try:
        update_git_sync_state(_mutate, state_dir=state_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入 git_sync 发布状态失败 (kb=%s): %s", result.kb_name, exc)


def run_publish_sync(
    kb_name: str,
    repo_dir: Path,
    repo_cfg: GitSyncRepoConfig,
    *,
    state_dir: Optional[Path] = None,
    ignore_debounce: bool = False,
    git_runner: Optional[GitRunner] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> PublishSyncResult:
    """对单个本地可写 Git 知识库执行一次安全自动 commit & push。"""
    runner = git_runner or _default_git_runner
    now_dt = now_fn() if now_fn is not None else datetime.now()
    now_iso = now_dt.isoformat()
    now_ts = now_dt.timestamp()
    resolved_state_dir = Path(state_dir) if state_dir is not None else default_git_sync_dir()
    resolved_repo = Path(repo_dir).expanduser().resolve()

    def _fail(
        code: str, message: str, *, branch: Optional[str] = None, commit: Optional[str] = None
    ) -> PublishSyncResult:
        res = PublishSyncResult(
            kb_name=kb_name,
            ok=False,
            action="error",
            branch=branch,
            commit=commit,
            error=sanitize_error_text(message),
            error_code=code,
        )
        _record_repo_result(resolved_state_dir, res, now_iso=now_iso)
        return res

    with acquire_sync_lock(resolved_state_dir, "publish", kb_name) as locked:
        if not locked:
            return PublishSyncResult(
                kb_name=kb_name,
                ok=True,
                action="skipped_locked",
            )

        try:
            # 1. 仓库根目录校验
            if not _check_is_repo_root(resolved_repo, runner):
                return _fail("not_git_repo", f"Path is not a Git repository root: {resolved_repo}")

            git_dir = _git_dir_path(resolved_repo, runner)
            if git_dir is None:
                return _fail("not_git_repo", f"Cannot locate .git directory for: {resolved_repo}")

            # 2. 检查进行中的合并 / 变基 / 拣选操作
            in_prog = _has_in_progress_git_op(git_dir)
            if in_prog is not None:
                return _fail(
                    "git_operation_in_progress",
                    f"Git {in_prog} is currently in progress; aborting auto-sync",
                )

            # 3. 识别当前分支（symbolic-ref 可正确区分 unborn 分支与真正 detached HEAD）
            branch_proc = runner(["symbolic-ref", "--quiet", "--short", "HEAD"], resolved_repo, 15)
            if branch_proc.returncode != 0 or not branch_proc.stdout.strip():
                return _fail(
                    "detached_head", "Repository is in detached HEAD state; aborting auto-sync"
                )
            current_branch = branch_proc.stdout.strip()

            if repo_cfg.branch and current_branch != repo_cfg.branch:
                return _fail(
                    "branch_mismatch",
                    f"Current branch '{current_branch}' does not match configured branch '{repo_cfg.branch}'",
                    branch=current_branch,
                )

            # 4. 检查远端配置（拒绝以 - 开头的选项注入风险名称）
            remote = repo_cfg.remote or "origin"
            if remote.startswith("-"):
                return _fail(
                    "invalid_remote",
                    f"Invalid Git remote name '{remote}'",
                    branch=current_branch,
                )
            remote_proc = runner(["remote", "get-url", "--", remote], resolved_repo, 15)
            if remote_proc.returncode != 0 or not remote_proc.stdout.strip():
                return _fail(
                    "remote_missing",
                    f"Git remote '{remote}' is not configured",
                    branch=current_branch,
                )

            # 5. 检查工作树状态与冲突
            status_proc = runner(
                ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
                resolved_repo,
                30,
            )
            if status_proc.returncode != 0:
                return _fail(
                    "git_status_failed",
                    f"git status failed: {status_proc.stderr.strip()}",
                    branch=current_branch,
                )

            all_entries = parse_porcelain_z(status_proc.stdout)
            if any(e.is_unmerged for e in all_entries):
                return _fail(
                    "merge_conflict",
                    "Repository has unmerged conflict entries; manual resolution required",
                    branch=current_branch,
                )

            allowed_entries = filter_allowed_entries(all_entries, repo_cfg.allowed_paths)
            has_head = _has_head_commit(resolved_repo, runner)
            head_sha = _current_head_sha(resolved_repo, runner) if has_head else None

            # 6. 若白名单内无待提交变动，检查是否有历史未推送提交可补推
            created_commit = False
            added_cnt = modified_cnt = deleted_cnt = 0

            if allowed_entries:
                # 6a. 校验既有暂存区是否存在非白名单或禁区文件（绝不越权重置或顺带提交）
                pre_staged = _get_staged_paths(resolved_repo, runner)
                if pre_staged:
                    pre_sizes: Dict[str, int] = {}
                    for p in pre_staged:
                        abs_p = resolved_repo / p
                        if abs_p.is_file():
                            try:
                                pre_sizes[p] = abs_p.stat().st_size
                            except OSError:
                                pass
                    pre_code, pre_violations = check_forbidden_staged_paths(
                        pre_staged,
                        repo_cfg.allowed_paths,
                        pre_sizes,
                        repo_cfg.max_file_size_mb * 1024 * 1024,
                    )
                    if pre_code is not None:
                        return _fail(
                            "dirty_index_outside_whitelist",
                            "Pre-existing staged files outside whitelist or forbidden: "
                            + "; ".join(pre_violations[:5]),
                            branch=current_branch,
                            commit=head_sha,
                        )

                # 6b. 静默防抖窗口判定
                if not ignore_debounce and repo_cfg.debounce_seconds > 0:
                    mtimes: Dict[str, float] = {}
                    for entry in allowed_entries:
                        abs_p = resolved_repo / entry.path
                        if abs_p.is_file():
                            try:
                                mtimes[entry.path] = abs_p.stat().st_mtime
                            except OSError:
                                pass
                    prev_state = load_git_sync_state(resolved_state_dir).repos.get(kb_name)
                    first_seen = prev_state.first_change_seen_at if prev_state else None
                    ready, remaining = evaluate_debounce(
                        mtimes,
                        now_ts,
                        repo_cfg.debounce_seconds,
                        first_seen_ts=first_seen,
                    )
                    if not ready:
                        recorded_seen = first_seen if first_seen is not None else now_ts
                        res = PublishSyncResult(
                            kb_name=kb_name,
                            ok=True,
                            action="debouncing",
                            branch=current_branch,
                            commit=head_sha,
                            debounce_remaining_seconds=remaining,
                        )
                        _record_repo_result(
                            resolved_state_dir,
                            res,
                            now_iso=now_iso,
                            first_change_seen_at=recorded_seen,
                        )
                        return res

                # 6c. 校验 Git 提交者身份（绝不伪造）
                uname = runner(["config", "user.name"], resolved_repo, 15)
                uemail = runner(["config", "user.email"], resolved_repo, 15)
                if (
                    uname.returncode != 0
                    or not uname.stdout.strip()
                    or uemail.returncode != 0
                    or not uemail.stdout.strip()
                ):
                    return _fail(
                        "git_identity_missing",
                        "Git user.name or user.email is not configured; set them before enabling auto-sync",
                        branch=current_branch,
                        commit=head_sha,
                    )

                # 6d. 预检禁区与单文件体积（避免大文件写入 .git/objects 或破坏部分暂存），
                # 随后分批暂存白名单内变动路径（绝不使用 -f，尊重 .gitignore，防 Windows 32KB 溢出）
                stage_targets: List[str] = []
                seen_targets: set[str] = set()
                for entry in allowed_entries:
                    for candidate in (entry.path, entry.old_path):
                        if candidate and path_matches_allowed(candidate, repo_cfg.allowed_paths):
                            if candidate not in seen_targets:
                                seen_targets.add(candidate)
                                stage_targets.append(candidate)

                if stage_targets:
                    pre_add_sizes: Dict[str, int] = {}
                    for p in stage_targets:
                        abs_p = resolved_repo / p
                        if abs_p.is_file():
                            try:
                                pre_add_sizes[p] = abs_p.stat().st_size
                            except OSError:
                                pass
                    pre_add_code, pre_add_violations = check_forbidden_staged_paths(
                        stage_targets,
                        repo_cfg.allowed_paths,
                        pre_add_sizes,
                        repo_cfg.max_file_size_mb * 1024 * 1024,
                    )
                    if pre_add_code is not None:
                        return _fail(
                            pre_add_code,
                            "Pre-stage safety check failed: " + "; ".join(pre_add_violations[:5]),
                            branch=current_branch,
                            commit=head_sha,
                        )

                    for batch in _chunk_paths(stage_targets):
                        add_proc = runner(["add", "--", *batch], resolved_repo, 60)
                        if add_proc.returncode != 0:
                            return _fail(
                                "git_add_failed",
                                f"git add failed: {add_proc.stderr.strip() or add_proc.stdout.strip()}",
                                branch=current_branch,
                                commit=head_sha,
                            )

                # 6e. 暂存区二次安全校验（禁区 + 白名单 + 单文件体积上限）
                post_staged = _get_staged_paths(resolved_repo, runner)
                pre_staged_set = set(pre_staged)
                newly_staged = [p for p in post_staged if p not in pre_staged_set]

                if post_staged:
                    post_sizes: Dict[str, int] = {}
                    for p in post_staged:
                        abs_p = resolved_repo / p
                        if abs_p.is_file():
                            try:
                                post_sizes[p] = abs_p.stat().st_size
                            except OSError:
                                pass
                    guard_code, violations = check_forbidden_staged_paths(
                        post_staged,
                        repo_cfg.allowed_paths,
                        post_sizes,
                        repo_cfg.max_file_size_mb * 1024 * 1024,
                    )
                    if guard_code is not None:
                        _unstage_paths(
                            resolved_repo, newly_staged, has_head=has_head, runner=runner
                        )
                        return _fail(
                            guard_code,
                            "Staged area safety check failed (newly staged paths unstaged): "
                            + "; ".join(violations[:5]),
                            branch=current_branch,
                            commit=head_sha,
                        )

                    # 6f. 生成结构化提交
                    added_cnt, modified_cnt, deleted_cnt = _get_staged_name_status(
                        resolved_repo, runner
                    )
                    commit_msg = format_auto_commit_message(
                        repo_cfg.commit_message_prefix,
                        kb_name,
                        added_cnt,
                        modified_cnt,
                        deleted_cnt,
                        now_iso,
                    )
                    commit_proc = runner(["commit", "-m", commit_msg], resolved_repo, 60)
                    if commit_proc.returncode != 0:
                        err_text = (commit_proc.stderr or commit_proc.stdout).strip()
                        if "author identity unknown" in err_text.lower():
                            return _fail(
                                "git_identity_missing",
                                f"Git author identity missing: {err_text}",
                                branch=current_branch,
                                commit=head_sha,
                            )
                        return _fail(
                            "git_commit_failed",
                            f"git commit failed: {err_text}",
                            branch=current_branch,
                            commit=head_sha,
                        )
                    created_commit = True
                    has_head = True
                    head_sha = _current_head_sha(resolved_repo, runner)

            # 7. 判断是否需要安全快进推送（含新提交或历史未推送提交补推）
            should_push, set_upstream = _needs_push(
                resolved_repo,
                remote,
                current_branch,
                has_head=has_head,
                runner=runner,
            )
            if not created_commit and not should_push:
                res = PublishSyncResult(
                    kb_name=kb_name,
                    ok=True,
                    action="noop",
                    branch=current_branch,
                    commit=head_sha,
                    synced_at=now_iso,
                )
                _record_repo_result(resolved_state_dir, res, now_iso=now_iso)
                return res

            push_args = ["push"]
            if set_upstream:
                push_args.append("-u")
            push_args.extend([remote, f"refs/heads/{current_branch}:refs/heads/{current_branch}"])
            push_proc = runner(push_args, resolved_repo, 120)
            if push_proc.returncode != 0:
                err_code, err_msg = classify_git_push_error(push_proc.stderr or push_proc.stdout)
                return _fail(err_code, err_msg, branch=current_branch, commit=head_sha)

            res = PublishSyncResult(
                kb_name=kb_name,
                ok=True,
                action="pushed",
                branch=current_branch,
                commit=head_sha,
                added=added_cnt,
                modified=modified_cnt,
                deleted=deleted_cnt,
                synced_at=now_iso,
            )
            _record_repo_result(resolved_state_dir, res, now_iso=now_iso)
            return res

        except subprocess.TimeoutExpired as exc:
            return _fail("timeout", f"Git command timed out: {exc}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("run_publish_sync 异常 (kb=%s): %s", kb_name, exc)
            return _fail("unexpected_error", str(exc))
