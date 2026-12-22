"""挂载增量同步状态持久化层（#536）。

在 `~/.zettelkasten/.mounts/<name>/.zk/mount_state.json` 原子保存：
- last_commit: 上次已索引的 Git 提交 SHA（非 Git 仓为 None）
- filter_signature: 上次同步时的 include/exclude 规则指纹
- files: {rel_posix_path: {"note_id": str, "sha256": str}}
- last_synced: 最近同步 ISO 时间戳
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

MOUNT_STATE_FILENAME = "mount_state.json"
MOUNT_STATE_SCHEMA_VERSION = 1


@dataclass
class TrackedFile:
    """已被索引跟踪的单个挂载笔记条目。"""

    note_id: str
    sha256: str
    note_type: Optional[str] = None


@dataclass
class MountState:
    """挂载库增量索引状态快照。"""

    last_commit: Optional[str] = None
    filter_signature: str = ""
    files: Dict[str, TrackedFile] = field(default_factory=dict)
    semantic_pending: List[str] = field(default_factory=list)
    last_synced: Optional[str] = None
    schema_version: int = MOUNT_STATE_SCHEMA_VERSION

    def to_dict(self) -> dict:
        serialized_files: Dict[str, dict] = {}
        for rel, tf in sorted(self.files.items()):
            item: Dict[str, object] = {"note_id": tf.note_id, "sha256": tf.sha256}
            if tf.note_type:
                item["note_type"] = tf.note_type
            serialized_files[rel] = item
        return {
            "schema_version": self.schema_version,
            "last_commit": self.last_commit,
            "filter_signature": self.filter_signature,
            "last_synced": self.last_synced,
            "semantic_pending": sorted({p for p in self.semantic_pending if p}),
            "files": serialized_files,
        }

    @classmethod
    def from_dict(cls, data: object) -> Optional["MountState"]:
        if not isinstance(data, dict):
            return None
        raw_files = data.get("files", {})
        files: Dict[str, TrackedFile] = {}
        if isinstance(raw_files, dict):
            for rel, item in raw_files.items():
                if not isinstance(rel, str) or not isinstance(item, dict):
                    continue
                nid = item.get("note_id")
                sha = item.get("sha256")
                ntype = item.get("note_type")
                if not isinstance(ntype, str) or not ntype:
                    ntype = None
                if isinstance(nid, str) and nid and isinstance(sha, str) and sha:
                    files[rel] = TrackedFile(note_id=nid, sha256=sha, note_type=ntype)
        raw_pending = data.get("semantic_pending", [])
        semantic_pending: List[str] = []
        if isinstance(raw_pending, list):
            semantic_pending = sorted({p for p in raw_pending if isinstance(p, str) and p})
        last_commit = data.get("last_commit")
        if last_commit is not None and not isinstance(last_commit, str):
            last_commit = None
        filter_sig = data.get("filter_signature", "")
        if not isinstance(filter_sig, str):
            filter_sig = ""
        last_synced = data.get("last_synced")
        if last_synced is not None and not isinstance(last_synced, str):
            last_synced = None
        return cls(
            last_commit=last_commit,
            filter_signature=filter_sig,
            files=files,
            semantic_pending=semantic_pending,
            last_synced=last_synced,
            schema_version=MOUNT_STATE_SCHEMA_VERSION,
        )


def load_mount_state(zk_dir: Path) -> Optional[MountState]:
    """读取 mount_state.json；不存在或损坏时返回 None 触发安全全量/差量重建。"""
    path = zk_dir / MOUNT_STATE_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return MountState.from_dict(raw)


def save_mount_state(zk_dir: Path, state: MountState) -> bool:
    """原子写入 mount_state.json（tempfile + os.replace）。"""
    path = zk_dir / MOUNT_STATE_FILENAME
    tmp: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state.to_dict(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        tmp = None
        return True
    except OSError:
        return False
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
