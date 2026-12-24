"""`jfox mount` 子命令应用（#536）：只读挂载外部 / Git 知识库管理。

提供 add / list / sync / info / remove 五个子命令，支持 --format json / --json 结构化输出。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from ..global_config import DEFAULT_KB_PATH, KnowledgeBaseEntry, get_global_config_manager
from .filters import is_remote_git_url
from .state import load_mount_state
from .sync import execute_mount_sync, git_clone_readonly, is_git_repo

mount_app = typer.Typer(
    help="只读挂载外部 / Git 知识库管理（源仓零写入 + 增量索引）",
    no_args_is_help=True,
)
_console = Console()

_RESERVED_MOUNT_NAMES = frozenset({"notes", ".zk", ".mounts", ".zk_config.json"})


def _print_json(data: Dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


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


def _mount_cache_root(name: str, kb_root: Optional[Path] = None) -> Path:
    root = (kb_root if kb_root is not None else DEFAULT_KB_PATH).expanduser()
    return root / ".mounts" / name


def _entry_to_mount_dict(entry: KnowledgeBaseEntry) -> Dict[str, Any]:
    cache_zk = _mount_cache_root(entry.name) / ".zk"
    state = load_mount_state(cache_zk)
    return {
        "name": entry.name,
        "path": entry.path,
        "readonly": True,
        "mount_type": entry.mount_type,
        "mount_source": entry.mount_source,
        "mount_branch": entry.mount_branch,
        "mount_include": list(entry.mount_include),
        "mount_exclude": list(entry.mount_exclude),
        "searchable": entry.searchable,
        "owner": entry.owner,
        "description": entry.description,
        "created": entry.created,
        "last_used": entry.last_used,
        "last_synced": (state.last_synced if state and state.last_synced else entry.last_synced),
        "last_commit": state.last_commit if state else None,
        "indexed_notes": len(state.files) if state else 0,
        "cache_dir": str(_mount_cache_root(entry.name)),
    }


@mount_app.command("add")
def mount_add(
    name: str = typer.Argument(..., help="挂载知识库名称（全局唯一）"),
    source: str = typer.Argument(..., help="本地 Git 仓库路径、只读目录路径或远端 Git URL"),
    mount_type: str = typer.Option("auto", "--type", help="挂载类型: auto, git, dir"),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Git 分支名（可选）"),
    include: Optional[List[str]] = typer.Option(
        None, "--include", help="仅纳入匹配的相对路径 glob（可重复传入）"
    ),
    exclude: Optional[List[str]] = typer.Option(
        None, "--exclude", help="排除匹配的相对路径 glob，优先级高于 include（可重复传入）"
    ),
    owner: Optional[str] = typer.Option(None, "--owner", help="来源归属标识（如 laptop / 同事名）"),
    description: Optional[str] = typer.Option(None, "--desc", "-d", help="描述信息"),
    no_sync: bool = typer.Option(False, "--no-sync", help="仅注册挂载，跳过首次索引同步"),
    no_default_search: bool = typer.Option(
        False, "--no-default-search", help="设为 searchable=false（不参与 --all-kb 默认跨库检索）"
    ),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """只读挂载外部目录或 Git 知识库，并在本机独立缓存目录建立增量索引。"""
    json_out = _resolve_json_output(output_format, json_output)
    clean_name = name.strip()
    if (
        not clean_name
        or clean_name.lower() in _RESERVED_MOUNT_NAMES
        or "/" in clean_name
        or "\\" in clean_name
        or ".." in clean_name
    ):
        _emit_error(f"Invalid mount name: '{name}'", json_out=json_out)

    if mount_type not in ("auto", "git", "dir"):
        _emit_error(f"Invalid --type '{mount_type}': expected auto, git, or dir", json_out=json_out)

    mgr = get_global_config_manager()
    if mgr.kb_exists(clean_name):
        _emit_error(f"Knowledge base '{clean_name}' already exists", json_out=json_out)

    is_remote = is_remote_git_url(source)
    if is_remote:
        if mount_type == "dir":
            _emit_error("Remote URL cannot use --type dir", json_out=json_out)
        resolved_type = "git"
        repo_dir = _mount_cache_root(clean_name) / "repo"
        try:
            git_clone_readonly(source, repo_dir, branch=branch)
        except Exception as exc:  # noqa: BLE001
            _emit_error(f"Failed to clone '{source}': {exc}", json_out=json_out)
        local_path = repo_dir.resolve()
        source_display = source.strip()
    else:
        local_path = Path(source).expanduser().resolve()
        if not local_path.is_dir():
            _emit_error(f"Source directory does not exist: {local_path}", json_out=json_out)
        if mount_type == "auto":
            resolved_type = "git" if is_git_repo(local_path) else "dir"
        elif mount_type == "git":
            if not is_git_repo(local_path):
                _emit_error(f"Source is not a Git repository: {local_path}", json_out=json_out)
            resolved_type = "git"
        else:
            resolved_type = "dir"
        source_display = str(local_path)

    entry = KnowledgeBaseEntry(
        name=clean_name,
        path=str(local_path),
        created=datetime.now().isoformat(),
        description=description or f"Read-only mounted {resolved_type} KB: {clean_name}",
        searchable=not no_default_search,
        readonly=True,
        mount_type=resolved_type,
        mount_source=source_display,
        mount_branch=branch,
        mount_include=[p.strip() for p in (include or []) if p.strip()],
        mount_exclude=[p.strip() for p in (exclude or []) if p.strip()],
        owner=owner,
    )

    if not mgr.add_mounted_kb(entry):
        _emit_error(f"Failed to register mounted KB '{clean_name}'", json_out=json_out)

    sync_report = None
    if not no_sync:
        try:
            # 远端仓刚完成 clone、本地仓绝不写源仓：add 首次同步统一不触发 pull
            sync_report = execute_mount_sync(entry, no_pull=True, kb_root=DEFAULT_KB_PATH)
            mgr.update_mount_sync_time(clean_name, sync_report.synced_at)
        except Exception as exc:  # noqa: BLE001
            # 注册成功但首次同步失败：保留注册便于排查后重跑 mount sync，明确返回错误
            _emit_error(
                f"Mounted '{clean_name}' registered, but initial sync failed: {exc}",
                json_out=json_out,
            )

    payload: Dict[str, Any] = {
        "success": True,
        "mount": _entry_to_mount_dict(mgr.get_kb_entry(clean_name) or entry),
    }
    if sync_report is not None:
        payload["sync"] = sync_report.to_dict()

    if json_out:
        _print_json(payload)
    else:
        _console.print(
            f"[green]✓[/green] Mounted read-only {rich_escape(resolved_type)} KB "
            f"'[bold]{rich_escape(clean_name)}[/bold]' from {rich_escape(source_display)}"
        )
        if sync_report is not None:
            _console.print(
                f"  Indexed: +{sync_report.added} added, ~{sync_report.updated} updated, "
                f"-{sync_report.removed} removed (strategy={rich_escape(sync_report.strategy)})"
            )
            for warn in sync_report.warnings:
                _console.print(f"[yellow]⚠ {rich_escape(warn)}[/yellow]")


@mount_app.command("list")
def mount_list(
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """列出所有已注册的只读挂载知识库。"""
    json_out = _resolve_json_output(output_format, json_output)
    mgr = get_global_config_manager()
    mounts = [_entry_to_mount_dict(e) for e in mgr.list_knowledge_bases() if e.readonly]

    if json_out:
        _print_json({"success": True, "total": len(mounts), "mounts": mounts})
        return

    if not mounts:
        _console.print("No mounted read-only knowledge bases.")
        return

    table = Table(title="Mounted Read-Only Knowledge Bases")
    table.add_column("Name", style="bold")
    table.add_column("Type")
    table.add_column("Notes", justify="right")
    table.add_column("Searchable")
    table.add_column("Owner")
    table.add_column("Last Synced")
    table.add_column("Source")
    for m in mounts:
        table.add_row(
            rich_escape(m["name"]),
            rich_escape(m["mount_type"] or "dir"),
            str(m["indexed_notes"]),
            "yes" if m["searchable"] else "no",
            rich_escape(m["owner"] or "-"),
            rich_escape((m["last_synced"] or "-")[:19]),
            rich_escape(m["mount_source"] or m["path"]),
        )
    _console.print(table)


@mount_app.command("info")
def mount_info(
    name: str = typer.Argument(..., help="挂载知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """查看单个只读挂载知识库的详细信息与过滤规则。"""
    json_out = _resolve_json_output(output_format, json_output)
    mgr = get_global_config_manager()
    entry = mgr.get_kb_entry(name)
    if entry is None or not entry.readonly:
        _emit_error(f"Mounted knowledge base '{name}' not found", json_out=json_out)

    info = _entry_to_mount_dict(entry)
    if json_out:
        _print_json({"success": True, "mount": info})
        return

    _console.print(f"[bold]Name:[/bold] {rich_escape(info['name'])} [magenta](read-only)[/magenta]")
    _console.print(f"[bold]Type:[/bold] {rich_escape(info['mount_type'] or 'dir')}")
    _console.print(f"[bold]Source:[/bold] {rich_escape(info['mount_source'] or info['path'])}")
    _console.print(f"[bold]Local Path:[/bold] {rich_escape(info['path'])}")
    _console.print(f"[bold]Cache Dir:[/bold] {rich_escape(info['cache_dir'])}")
    _console.print(f"[bold]Indexed Notes:[/bold] {info['indexed_notes']}")
    _console.print(f"[bold]Searchable:[/bold] {info['searchable']}")
    if info["owner"]:
        _console.print(f"[bold]Owner:[/bold] {rich_escape(info['owner'])}")
    if info["mount_branch"]:
        _console.print(f"[bold]Branch:[/bold] {rich_escape(info['mount_branch'])}")
    if info["mount_include"]:
        _console.print(f"[bold]Include:[/bold] {rich_escape(', '.join(info['mount_include']))}")
    if info["mount_exclude"]:
        _console.print(f"[bold]Exclude:[/bold] {rich_escape(', '.join(info['mount_exclude']))}")
    _console.print(f"[bold]Last Commit:[/bold] {rich_escape(info['last_commit'] or '-')}")
    _console.print(f"[bold]Last Synced:[/bold] {rich_escape(info['last_synced'] or '-')}")


@mount_app.command("sync")
def mount_sync(
    name: Optional[str] = typer.Argument(None, help="挂载知识库名称（不传时需配 --all）"),
    all_mounts: bool = typer.Option(False, "--all", help="同步所有已注册的只读挂载库"),
    pull: bool = typer.Option(
        False, "--pull", help="显式对本地 Git 源仓执行 git pull --ff-only（默认仅拉取远端托管克隆）"
    ),
    no_pull: bool = typer.Option(
        False, "--no-pull", help="跳过 git pull（含远端托管克隆），仅基于当前磁盘状态增量索引"
    ),
    force_full: bool = typer.Option(False, "--full", help="强制全量重建本机缓存索引"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """增量同步一个或多个只读挂载库（优先 git diff，自动兜底 content-hash）。"""
    json_out = _resolve_json_output(output_format, json_output)
    if name and all_mounts:
        _emit_error("Cannot specify both a mount name and --all", json_out=json_out)
    if not name and not all_mounts:
        _emit_error("Specify a mount name or pass --all", json_out=json_out)
    if pull and no_pull:
        _emit_error("Cannot specify both --pull and --no-pull", json_out=json_out)

    mgr = get_global_config_manager()
    targets: List[KnowledgeBaseEntry] = []
    if all_mounts:
        targets = [e for e in mgr.list_knowledge_bases() if e.readonly]
        if not targets:
            if json_out:
                _print_json({"success": True, "synced": [], "errors": {}})
            else:
                _console.print("No mounted knowledge bases to sync.")
            return
    else:
        assert name is not None
        entry = mgr.get_kb_entry(name)
        if entry is None or not entry.readonly:
            _emit_error(f"Mounted knowledge base '{name}' not found", json_out=json_out)
        targets = [entry]

    reports: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    for entry in targets:
        try:
            rep = execute_mount_sync(
                entry,
                pull=True if pull else None,
                no_pull=no_pull,
                force_full=force_full,
                kb_root=DEFAULT_KB_PATH,
            )
            mgr.update_mount_sync_time(entry.name, rep.synced_at)
            # 跨进程通知 daemon 精准失效该挂载库常驻检索句柄（best-effort，不阻断 CLI 同步）
            try:
                from ..git_sync.consumer import notify_daemon_invalidate_kb

                notify_daemon_invalidate_kb(entry.name)
            except Exception:  # noqa: BLE001
                pass
            reports.append(rep.to_dict())
        except Exception as exc:  # noqa: BLE001
            errors[entry.name] = str(exc)

    if errors and not reports:
        detail = "; ".join(f"{k}: {v}" for k, v in errors.items())
        _emit_error(f"Mount sync failed: {detail}", json_out=json_out)

    if json_out:
        payload: Dict[str, Any] = {"success": len(errors) == 0, "synced": reports}
        if errors:
            payload["errors"] = errors
            payload["error"] = "; ".join(f"{k}: {v}" for k, v in errors.items())
        _print_json(payload)
        if errors:
            raise typer.Exit(1)
        return

    for rep in reports:
        _console.print(
            f"[green]✓[/green] Synced '[bold]{rich_escape(rep['name'])}[/bold]' "
            f"({rich_escape(rep['strategy'])}): +{rep['added']} ~{rep['updated']} "
            f"-{rep['removed']} ⇄{rep['relocated']} ={rep['unchanged']}"
        )
        for warn in rep.get("warnings", []):
            _console.print(f"[yellow]⚠ {rich_escape(warn)}[/yellow]")
        for err in rep.get("errors", []):
            _console.print(f"[yellow]⚠ {rich_escape(err)}[/yellow]")
    for k, v in errors.items():
        _console.print(f"[red]✗[/red] Failed to sync '{rich_escape(k)}': {rich_escape(v)}")
    if errors:
        raise typer.Exit(1)


def _remove_cache_tree(cache_root: Path) -> bool:
    """安全删除本机受管缓存目录（兼容 Windows 下 .git/objects 只读文件清理，永不抛异常）。"""
    if not cache_root.exists():
        return False

    def _clear_readonly_and_retry(func: Any, path: str, _exc: Any) -> None:
        # 仅对单参数删除操作补写权限后重试，避免 os.open 等多参数函数抛 TypeError
        if func not in (os.unlink, os.remove, os.rmdir):
            return
        try:
            if os.name == "nt":
                os.chmod(path, stat.S_IWRITE)
            else:
                mode = os.stat(path).st_mode
                os.chmod(path, mode | stat.S_IWUSR)
            func(path)
        except Exception:  # noqa: BLE001
            pass

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(cache_root, onexc=_clear_readonly_and_retry)
        else:
            shutil.rmtree(cache_root, onerror=_clear_readonly_and_retry)
    except Exception:  # noqa: BLE001
        pass
    return not cache_root.exists()


@mount_app.command("remove")
def mount_remove(
    name: str = typer.Argument(..., help="要卸载的挂载知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（等同 --format json）"),
) -> None:
    """卸载只读挂载库并清理本机缓存索引（绝不删除外部本地源目录）。"""
    json_out = _resolve_json_output(output_format, json_output)
    mgr = get_global_config_manager()
    entry = mgr.get_kb_entry(name)
    if entry is None or not entry.readonly:
        _emit_error(f"Mounted knowledge base '{name}' not found", json_out=json_out)

    if not mgr.remove_knowledge_base(name):
        _emit_error(f"Failed to unregister mounted KB '{name}'", json_out=json_out)

    # 仅清理受管本机缓存目录 ~/.zettelkasten/.mounts/<name>/（含远端 URL 克隆副本）
    # 绝不触碰用户本地外部源目录
    cache_root = _mount_cache_root(name)
    cache_existed = cache_root.exists()
    cache_removed = _remove_cache_tree(cache_root)

    if json_out:
        _print_json(
            {
                "success": True,
                "removed": name,
                "cache_removed": cache_removed,
                "source_preserved": entry.mount_source or entry.path,
            }
        )
    else:
        if cache_existed and not cache_removed:
            _console.print(
                f"[green]✓[/green] Unmounted '{rich_escape(name)}' (external source untouched)"
            )
            _console.print(
                f"[yellow]⚠ Local cache could not be fully removed: "
                f"{rich_escape(str(cache_root))}[/yellow]"
            )
        else:
            _console.print(
                f"[green]✓[/green] Unmounted '{rich_escape(name)}' "
                "(local cache cleaned; external source untouched)"
            )
