"""CLI subapp: `jfox git-sync`（#702）。

统一收口发布侧（Phase 1：本地 Git 托管库自动 commit/push）与消费侧（Phase 2：只读挂载库定时 mount sync）：
- `jfox git-sync status [--format table|json] [--json]`
- `jfox git-sync enable <kb> [--interval 15] [--debounce 300] [--remote origin] [--branch ...] [--path notes ...] [--max-size-mb 5]`
- `jfox git-sync disable [<kb>] [--all]`
- `jfox git-sync run [--kb <name>] [--mounts] [--all] [--respect-debounce]`
- `jfox git-sync mount enable [--interval 15] [--include-local] [--name <mount>] [--pull/--no-pull]`
- `jfox git-sync mount disable [--name <mount>]`

注意：顶层绝不导入 chromadb / networkx / watchdog，保持 CLI 惰性导入契约。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from ..global_config import (
    DEFAULT_KB_PATH,
    GitSyncRepoConfig,
    MountSyncOverride,
    get_global_config_manager,
)

git_sync_app = typer.Typer(
    name="git-sync",
    help="Git 托管知识库定时自动 commit/push 与只读挂载库自动 mount sync",
    no_args_is_help=True,
)
mount_sync_app = typer.Typer(
    name="mount",
    help="管理只读挂载库的定时自动增量同步（Phase 2）",
    no_args_is_help=True,
)
git_sync_app.add_typer(mount_sync_app, name="mount")

_console = Console(legacy_windows=False)


def _print_json(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_error(message: str, *, json_out: bool, code: Optional[str] = None) -> None:
    if json_out:
        payload: Dict[str, Any] = {"success": False, "error": message}
        if code:
            payload["code"] = code
        _print_json(payload)
    else:
        _console.print(f"[red]✗[/red] {rich_escape(message)}")
    raise typer.Exit(1)


def _resolve_json_output(output_format: str, json_output: bool) -> bool:
    fmt = output_format.lower().strip()
    if fmt not in ("table", "json"):
        _emit_error(
            f"Invalid --format '{output_format}': expected table or json",
            json_out=json_output,
        )
    return json_output or fmt == "json"


def _probe_live_task_running() -> Optional[bool]:
    """尝试查询运行中的 daemon `/git_sync/status` 获取 `task_running`，不可达返回 None。"""
    try:
        from ..daemon.process import get_daemon_status

        info = get_daemon_status()
        if isinstance(info, dict) and isinstance(info.get("git_sync"), dict):
            val = info["git_sync"].get("task_running")
            return bool(val) if isinstance(val, bool) else None
    except Exception:  # noqa: BLE001
        pass
    return None


@git_sync_app.command("status")
def status_cmd(
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """查看发布侧与挂载消费侧的定时同步配置和运行健康状态。"""
    from .loop import build_git_sync_status_payload

    json_out = _resolve_json_output(output_format, json_output)
    task_running = _probe_live_task_running()
    data = build_git_sync_status_payload(task_running=task_running)

    if json_out:
        _print_json({"success": True, **data})
        return

    overview = Table(title="JFox Git Sync Overview")
    overview.add_column("属性", style="cyan")
    overview.add_column("值")
    overview.add_row(
        "发布侧自动同步 (Phase 1)",
        "[green]已启用[/green]" if data["enabled"] else "[dim]未启用[/dim]",
    )
    overview.add_row(
        "挂载侧自动同步 (Phase 2)",
        "[green]已启用[/green]" if data["mount_sync_enabled"] else "[dim]未启用[/dim]",
    )
    overview.add_row("轮询间隔 (tick_seconds)", f"{data['tick_seconds']}s")
    if task_running is True:
        task_label = "[green]运行中[/green]"
    elif task_running is False:
        if data["enabled"] or data["mount_sync_enabled"]:
            task_label = "[yellow]未运行（请重启 daemon 生效）[/yellow]"
        else:
            task_label = "[dim]未启用[/dim]"
    else:
        task_label = "[dim]daemon 未运行或不可达[/dim]"
    overview.add_row("Daemon 同步循环", task_label)
    _console.print(overview)

    repos = data["repos"]
    if repos:
        rt = Table(title="Publish Repositories (Phase 1)")
        rt.add_column("KB", style="bold")
        rt.add_column("Enabled")
        rt.add_column("Interval")
        rt.add_column("Debounce")
        rt.add_column("Last OK")
        rt.add_column("Action")
        rt.add_column("Commit")
        rt.add_column("Last Sync")
        rt.add_column("Error")
        for kb_name, info in repos.items():
            ok_str = (
                "[green]✓[/green]"
                if info["last_ok"] is True
                else ("[red]✗[/red]" if info["last_ok"] is False else "-")
            )
            rt.add_row(
                rich_escape(kb_name),
                "yes" if info["enabled"] else "no",
                f"{info['interval_minutes']}m",
                f"{info['debounce_seconds']}s",
                ok_str,
                rich_escape(info["last_action"] or "-"),
                rich_escape((info["last_commit"] or "-")[:8]),
                rich_escape((info["last_sync_at"] or "-")[:19]),
                rich_escape((info["last_error"] or "-")[:60]),
            )
        _console.print(rt)
    else:
        _console.print(
            "[dim]未配置任何发布侧同步仓库（运行 `jfox git-sync enable <kb>` 添加）。[/dim]"
        )

    mounts = data["mounts"]
    if mounts:
        mt = Table(title="Mounted Read-Only KBs (Phase 2)")
        mt.add_column("Mount", style="bold")
        mt.add_column("Auto Sync")
        mt.add_column("Interval")
        mt.add_column("Last OK")
        mt.add_column("Action", min_width=8)
        mt.add_column("Commit")
        mt.add_column("Last Sync")
        mt.add_column("Error")
        for mname, info in mounts.items():
            ok_str = (
                "[green]✓[/green]"
                if info["last_ok"] is True
                else ("[red]✗[/red]" if info["last_ok"] is False else "-")
            )
            action_raw = info["last_action"] or "-"
            pending_cnt = int(info.get("semantic_pending_count") or 0)
            action_label = (
                f"{action_raw} (pending={pending_cnt})" if pending_cnt > 0 else action_raw
            )
            if action_raw == "error":
                action_cell = f"[red]{rich_escape(action_label)}[/red]"
            elif action_raw == "degraded" or pending_cnt > 0:
                action_cell = f"[yellow]{rich_escape(action_label)}[/yellow]"
            else:
                action_cell = rich_escape(action_label)
            mt.add_row(
                rich_escape(mname),
                "yes" if info["enabled"] else "no",
                f"{info['interval_minutes']}m",
                ok_str,
                action_cell,
                rich_escape((info["last_commit"] or "-")[:8]),
                rich_escape((info["last_sync_at"] or "-")[:19]),
                rich_escape((info["last_error"] or "-")[:60]),
            )
        _console.print(mt)


@git_sync_app.command("enable")
def enable_cmd(
    kb: str = typer.Argument(..., help="要启用自动 commit/push 的本地可写 Git 知识库名"),
    interval: int = typer.Option(15, "--interval", help="同步周期（分钟，>= 1）"),
    debounce: int = typer.Option(300, "--debounce", help="静默防抖窗口（秒，>= 0）"),
    remote: str = typer.Option("origin", "--remote", help="Git 远端名"),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="锁定目标分支名（可选）"),
    paths: Optional[List[str]] = typer.Option(
        None, "--path", help="允许提交的相对路径白名单（可重复，默认 notes）"
    ),
    max_size_mb: int = typer.Option(5, "--max-size-mb", help="单文件体积安全上限（MiB，>= 1）"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """显式为指定本地 Git 知识库开启定时自动 commit/push（默认关闭，绝不盲扫）。"""
    from .publisher import (
        _check_is_repo_root,
        _default_git_runner,
        is_forbidden_path,
        is_valid_allowed_path,
        normalize_rel_path,
    )

    json_out = _resolve_json_output(output_format, json_output)
    if interval < 1:
        _emit_error(f"--interval must be >= 1, got {interval}", json_out=json_out)
    if debounce < 0:
        _emit_error(f"--debounce must be >= 0, got {debounce}", json_out=json_out)
    if max_size_mb < 1:
        _emit_error(f"--max-size-mb must be >= 1, got {max_size_mb}", json_out=json_out)
    clean_remote = remote.strip() or "origin"
    if clean_remote.startswith("-"):
        _emit_error(f"Invalid --remote value: '{remote}'", json_out=json_out)

    mgr = get_global_config_manager()
    entry = mgr.get_kb_entry(kb)
    if entry is None:
        _emit_error(f"Knowledge base '{kb}' not found", json_out=json_out, code="kb_not_found")
    if entry.readonly:
        _emit_error(
            f"Knowledge base '{kb}' is mounted read-only; use `jfox git-sync mount enable` instead",
            json_out=json_out,
            code="kb_readonly",
        )

    repo_path = Path(entry.path).expanduser().resolve()
    if not _check_is_repo_root(repo_path, _default_git_runner):
        _emit_error(
            f"Knowledge base '{kb}' ({repo_path}) is not a Git repository root",
            json_out=json_out,
            code="not_git_repo",
        )

    cleaned_allowed: List[str] = []
    for raw_p in paths or ["notes"]:
        if not is_valid_allowed_path(raw_p):
            _emit_error(f"Invalid --path value: '{raw_p}'", json_out=json_out)
        p = normalize_rel_path(raw_p)
        if is_forbidden_path(p) is not None:
            _emit_error(f"Forbidden path in --path: '{p}'", json_out=json_out)
        if p not in cleaned_allowed:
            cleaned_allowed.append(p)

    cfg = mgr.get_git_sync_config()
    repos = {k: v.to_dict() for k, v in cfg.repos.items()}
    repo_cfg = GitSyncRepoConfig(
        enabled=True,
        interval_minutes=interval,
        debounce_seconds=debounce,
        remote=clean_remote,
        branch=branch.strip() if branch and branch.strip() else None,
        allowed_paths=cleaned_allowed,
        max_file_size_mb=max_size_mb,
    )
    repos[kb] = repo_cfg.to_dict()
    if not mgr.update_git_sync_config(enabled=True, repos=repos):
        _emit_error("Failed to persist git_sync config", json_out=json_out)

    actual = mgr.get_git_sync_config().repos[kb]
    if json_out:
        _print_json(
            {
                "success": True,
                "kb": kb,
                "enabled": True,
                "repo": actual.to_dict(),
                "restart_hint": "首次开启需重启 daemon 生效（jfox daemon restart）",
            }
        )
        return

    _console.print(
        f"[green]✓[/green] 已启用 git-sync 发布同步：[bold]{rich_escape(kb)}[/bold] "
        f"(interval={actual.interval_minutes}m, debounce={actual.debounce_seconds}s, "
        f"paths={', '.join(actual.allowed_paths)})"
    )
    _console.print("[dim]提示：首次启用需重启 daemon 生效（jfox daemon restart）[/dim]")


@git_sync_app.command("disable")
def disable_cmd(
    kb: Optional[str] = typer.Argument(
        None, help="要禁用的知识库名（留空或传 --all 关闭全局发布同步）"
    ),
    all_repos: bool = typer.Option(False, "--all", help="关闭全局发布侧定时同步总开关"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """禁用指定库或全部发布侧自动 commit/push。"""
    json_out = _resolve_json_output(output_format, json_output)
    mgr = get_global_config_manager()
    cfg = mgr.get_git_sync_config()

    if all_repos or not kb:
        if not mgr.update_git_sync_config(enabled=False):
            _emit_error("Failed to persist git_sync config", json_out=json_out)
        if json_out:
            _print_json({"success": True, "enabled": False, "scope": "all"})
        else:
            _console.print("[green]✓[/green] 已关闭全局发布侧 git-sync 定时调度")
        return

    if kb not in cfg.repos:
        _emit_error(f"KB '{kb}' is not configured in git_sync.repos", json_out=json_out)

    repos = {k: v.to_dict() for k, v in cfg.repos.items()}
    repos[kb]["enabled"] = False
    if not mgr.update_git_sync_config(repos=repos):
        _emit_error("Failed to persist git_sync config", json_out=json_out)

    if json_out:
        _print_json({"success": True, "kb": kb, "enabled": False})
    else:
        _console.print(f"[green]✓[/green] 已禁用知识库 '{rich_escape(kb)}' 的自动同步")


@git_sync_app.command("run")
def run_cmd(
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="仅立即发布同步指定本地 Git 知识库"),
    mounts: bool = typer.Option(False, "--mounts", help="仅立即执行只读挂载库自动同步"),
    all_targets: bool = typer.Option(False, "--all", help="执行所有已启用的发布库与挂载库同步"),
    respect_debounce: bool = typer.Option(
        False, "--respect-debounce", help="手动触发时仍遵守防抖静默窗口（默认手动立即提交）"
    ),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """手动立即触发一次发布侧或挂载消费侧同步（用于即时同步与排查）。"""
    from .consumer import run_mount_auto_sync, select_auto_sync_mounts
    from .publisher import run_publish_sync

    json_out = _resolve_json_output(output_format, json_output)
    if kb and mounts:
        _emit_error("Cannot specify both --kb and --mounts", json_out=json_out)

    mgr = get_global_config_manager()
    mgr.reload()
    cfg = mgr.get_git_sync_config()

    run_publish = bool(kb) or (not mounts and (all_targets or cfg.enabled))
    run_mounts = bool(mounts) or (not kb and (all_targets or cfg.mount_sync.enabled))

    publish_results: List[Dict[str, Any]] = []
    mount_results: List[Dict[str, Any]] = []
    errors: List[str] = []

    if run_publish:
        if kb:
            entry = mgr.get_kb_entry(kb)
            if entry is None:
                _emit_error(
                    f"Knowledge base '{kb}' not found", json_out=json_out, code="kb_not_found"
                )
            if entry.readonly:
                _emit_error(
                    f"Knowledge base '{kb}' is mounted read-only",
                    json_out=json_out,
                    code="kb_readonly",
                )
            repo_cfg = cfg.repos.get(kb, GitSyncRepoConfig())
            res = run_publish_sync(
                kb,
                Path(entry.path),
                repo_cfg,
                ignore_debounce=not respect_debounce,
            )
            publish_results.append(res.to_dict())
            if not res.ok:
                errors.append(f"{kb}: {res.error}")
        else:
            for kb_name, repo_cfg in sorted(cfg.repos.items()):
                if not repo_cfg.enabled:
                    continue
                entry = mgr.get_kb_entry(kb_name)
                if entry is None or entry.readonly:
                    err = f"KB '{kb_name}' missing or readonly"
                    publish_results.append(
                        {"kb": kb_name, "ok": False, "action": "error", "error": err}
                    )
                    errors.append(f"{kb_name}: {err}")
                    continue
                res = run_publish_sync(
                    kb_name,
                    Path(entry.path),
                    repo_cfg,
                    ignore_debounce=not respect_debounce,
                )
                publish_results.append(res.to_dict())
                if not res.ok:
                    errors.append(f"{kb_name}: {res.error}")

    if run_mounts:
        targets = select_auto_sync_mounts(
            mgr.list_knowledge_bases(),
            cfg.mount_sync,
            kb_root=DEFAULT_KB_PATH,
        )
        for entry, pull_ov in targets:
            mres = run_mount_auto_sync(
                entry,
                pull=pull_ov,
                kb_root=DEFAULT_KB_PATH,
                notify_daemon=True,
            )
            mount_results.append(mres.to_dict())
            if not mres.ok:
                errors.append(f"mount:{entry.name}: {mres.error}")

    ok = len(errors) == 0
    if json_out:
        payload: Dict[str, Any] = {
            "success": ok,
            "publish": publish_results,
            "mounts": mount_results,
        }
        if errors:
            payload["error"] = "; ".join(errors)
        _print_json(payload)
        if not ok:
            raise typer.Exit(1)
        return

    if not publish_results and not mount_results:
        _console.print("[dim]没有已启用的发布库或挂载同步目标。[/dim]")
        return

    for item in publish_results:
        if item["ok"]:
            _console.print(
                f"[green]✓[/green] publish [bold]{rich_escape(item['kb'])}[/bold]: "
                f"{rich_escape(item['action'])}"
                + (f" ({rich_escape(item['commit'][:8])})" if item.get("commit") else "")
            )
        else:
            _console.print(
                f"[red]✗[/red] publish [bold]{rich_escape(item['kb'])}[/bold]: "
                f"{rich_escape(item.get('error') or 'failed')}"
            )

    for item in mount_results:
        if item["ok"]:
            if item.get("action") == "degraded":
                pending_cnt = int(item.get("semantic_pending_count") or 0)
                _console.print(
                    f"[yellow]⚠[/yellow] mount [bold]{rich_escape(item['name'])}[/bold]: "
                    f"+{item['added']} ~{item['updated']} -{item['removed']} "
                    f"(degraded: semantic skipped, {pending_cnt} pending)"
                )
            else:
                _console.print(
                    f"[green]✓[/green] mount [bold]{rich_escape(item['name'])}[/bold]: "
                    f"+{item['added']} ~{item['updated']} -{item['removed']}"
                )
        else:
            _console.print(
                f"[red]✗[/red] mount [bold]{rich_escape(item['name'])}[/bold]: "
                f"{rich_escape(item.get('error') or 'failed')}"
            )

    if not ok:
        raise typer.Exit(1)


@mount_sync_app.command("enable")
def mount_enable_cmd(
    interval: Optional[int] = typer.Option(
        None, "--interval", help="挂载自动同步周期（分钟，>= 1）"
    ),
    include_local: Optional[bool] = typer.Option(
        None,
        "--include-local/--no-include-local",
        help="是否默认将本地外部挂载纳入定时索引（仍不自动 git pull）",
    ),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="为指定只读挂载库设置单库覆盖"),
    pull: bool = typer.Option(False, "--pull", help="单库覆盖：显式允许 git pull --ff-only"),
    no_pull: bool = typer.Option(False, "--no-pull", help="单库覆盖：禁止 git pull，仅增量索引"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """启用 Phase 2 只读挂载库定时自动同步，或配置单挂载库覆盖开关。"""
    json_out = _resolve_json_output(output_format, json_output)
    if pull and no_pull:
        _emit_error("Cannot specify both --pull and --no-pull", json_out=json_out)
    if (pull or no_pull) and not name:
        _emit_error("--pull / --no-pull requires --name <mount>", json_out=json_out)
    if interval is not None and interval < 1:
        _emit_error(f"--interval must be >= 1, got {interval}", json_out=json_out)

    mgr = get_global_config_manager()
    if name:
        entry = mgr.get_kb_entry(name)
        if entry is None or not entry.readonly:
            _emit_error(f"Mounted knowledge base '{name}' not found", json_out=json_out)

    cfg = mgr.get_git_sync_config()
    ms_dict = cfg.mount_sync.to_dict()
    ms_dict["enabled"] = True
    if interval is not None:
        ms_dict["interval_minutes"] = interval
    if include_local is not None:
        ms_dict["include_local_mounts"] = include_local
    if name:
        pull_val: Optional[bool] = True if pull else (False if no_pull else None)
        overrides = dict(ms_dict.get("overrides") or {})
        overrides[name] = MountSyncOverride(enabled=True, pull=pull_val).to_dict()
        ms_dict["overrides"] = overrides

    if not mgr.update_git_sync_config(mount_sync=ms_dict):
        _emit_error("Failed to persist mount_sync config", json_out=json_out)

    actual = mgr.get_git_sync_config().mount_sync
    if json_out:
        _print_json(
            {
                "success": True,
                "mount_sync": actual.to_dict(),
                "restart_hint": "首次开启需重启 daemon 生效（jfox daemon restart）",
            }
        )
        return

    if name:
        _console.print(
            f"[green]✓[/green] 已启用只读挂载 '{rich_escape(name)}' 定时同步 "
            f"(interval={actual.interval_minutes}m)"
        )
    else:
        _console.print(
            f"[green]✓[/green] 已启用只读挂载定时自动同步 "
            f"(interval={actual.interval_minutes}m, include_local={actual.include_local_mounts})"
        )
    _console.print("[dim]提示：首次启用需重启 daemon 生效（jfox daemon restart）[/dim]")


@mount_sync_app.command("disable")
def mount_disable_cmd(
    name: Optional[str] = typer.Option(
        None, "--name", "-n", help="仅禁用指定只读挂载库（留空关闭全局挂载定时同步）"
    ),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """禁用全局或指定只读挂载库的定时自动同步。"""
    json_out = _resolve_json_output(output_format, json_output)
    mgr = get_global_config_manager()
    cfg = mgr.get_git_sync_config()
    ms_dict = cfg.mount_sync.to_dict()

    if name:
        entry = mgr.get_kb_entry(name)
        if entry is None or not entry.readonly:
            _emit_error(f"Mounted knowledge base '{name}' not found", json_out=json_out)
        overrides = dict(ms_dict.get("overrides") or {})
        overrides[name] = MountSyncOverride(enabled=False, pull=None).to_dict()
        ms_dict["overrides"] = overrides
    else:
        ms_dict["enabled"] = False

    if not mgr.update_git_sync_config(mount_sync=ms_dict):
        _emit_error("Failed to persist mount_sync config", json_out=json_out)

    actual = mgr.get_git_sync_config().mount_sync
    if json_out:
        _print_json({"success": True, "mount_sync": actual.to_dict()})
        return

    if name:
        _console.print(f"[green]✓[/green] 已排除只读挂载 '{rich_escape(name)}' 的定时同步")
    else:
        _console.print("[green]✓[/green] 已关闭只读挂载定时自动同步")
