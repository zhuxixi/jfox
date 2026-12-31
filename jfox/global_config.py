"""
全局配置管理 - 多知识库支持

管理 ~/.zk_config.json，存储所有知识库的注册信息和默认设置
"""

import copy
import json
import logging
import math
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)


_config_path_env = os.environ.get("ZK_CONFIG_PATH", "").strip()
DEFAULT_CONFIG_PATH = Path(_config_path_env or (Path.home() / ".zk_config.json")).expanduser()
DEFAULT_KB_NAME = "default"
DEFAULT_KB_PATH = Path(os.environ.get("ZK_KB_ROOT", str(Path.home() / ".zettelkasten")))

# 测试知识库命名前缀（公开常量，#584 CR-A3：cli 告警判定等处共用，避免字面量漂移）
TEST_KB_PREFIXES = ("test_", "zk_test_")
# 向后兼容别名：保留既有引用不破坏
_TEST_KB_PREFIXES = TEST_KB_PREFIXES


def pick_fallback_default(names: Iterable[str], removed: str) -> Optional[str]:
    """删除当前默认库时选择回退目标（#584）。

    优先规范库 ``default``；其次第一个非测试库；只剩测试库时返回
    ``DEFAULT_KB_NAME``（允许悬空，由 get_default_kb_path 兜底）。
    判定是启发式：不以 test_/zk_test_ 开头的残留不在此防护内。
    """
    remaining = [n for n in names if n != removed]
    if not remaining:
        return None
    if DEFAULT_KB_NAME in remaining:
        return DEFAULT_KB_NAME
    for name in remaining:
        if not name.startswith(TEST_KB_PREFIXES):
            return name
    return DEFAULT_KB_NAME


@dataclass
class KnowledgeBaseEntry:
    """知识库条目（含可选只读挂载元数据，#536）"""

    name: str
    path: str
    created: str
    description: Optional[str] = None
    last_used: Optional[str] = None
    searchable: bool = True
    readonly: bool = False
    mount_type: Optional[str] = None  # None=本地可写库 | "git" | "dir"
    mount_source: Optional[str] = None  # 原始来源（本地路径或远端 Git URL）
    mount_branch: Optional[str] = None  # Git 分支（可选）
    mount_include: List[str] = field(default_factory=list)
    mount_exclude: List[str] = field(default_factory=list)
    last_synced: Optional[str] = None
    owner: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "name": self.name,
            "path": self.path,
            "created": self.created,
            "description": self.description,
            "last_used": self.last_used,
            "searchable": self.searchable,
        }
        # 普通本地库不写冗余挂载字段，保持旧配置快照零变动
        if self.readonly or self.mount_type is not None or self.mount_source is not None:
            data.update(
                {
                    "readonly": bool(self.readonly),
                    "mount_type": self.mount_type,
                    "mount_source": self.mount_source,
                    "mount_branch": self.mount_branch,
                    "mount_include": list(self.mount_include),
                    "mount_exclude": list(self.mount_exclude),
                    "last_synced": self.last_synced,
                    "owner": self.owner,
                }
            )
        return data

    @classmethod
    def from_dict(cls, name: str, data: Dict[str, Any]) -> "KnowledgeBaseEntry":
        raw_searchable = data.get("searchable", True)
        searchable = raw_searchable if isinstance(raw_searchable, bool) else True
        raw_readonly = data.get("readonly", False)
        readonly = raw_readonly if isinstance(raw_readonly, bool) else False
        raw_mount_type = data.get("mount_type")
        mount_type = raw_mount_type if raw_mount_type in ("git", "dir") else None
        if mount_type is not None:
            readonly = True

        def _str_list(val: Any) -> List[str]:
            if not isinstance(val, list):
                return []
            return [x.strip() for x in val if isinstance(x, str) and x.strip()]

        def _opt_str(val: Any) -> Optional[str]:
            if isinstance(val, str) and val.strip():
                return val.strip()
            return None

        return cls(
            name=name,
            path=data.get("path", ""),
            created=data.get("created", datetime.now().isoformat()),
            description=data.get("description"),
            last_used=data.get("last_used"),
            searchable=searchable,
            readonly=readonly,
            mount_type=mount_type,
            mount_source=_opt_str(data.get("mount_source")),
            mount_branch=_opt_str(data.get("mount_branch")),
            mount_include=_str_list(data.get("mount_include")),
            mount_exclude=_str_list(data.get("mount_exclude")),
            last_synced=_opt_str(data.get("last_synced")),
            owner=_opt_str(data.get("owner")),
        )


def _is_valid_time(s: str) -> bool:
    """校验 HH:MM 格式且小时/分钟合法"""
    if not isinstance(s, str) or s.count(":") != 1:
        return False
    h, m = s.split(":")
    try:
        hi, mi = int(h), int(m)
    except ValueError:
        return False
    return 0 <= hi <= 23 and 0 <= mi <= 59


def _utc_corrupt_timestamp() -> str:
    """坏配置备份名的 UTC 时间戳（可被测试 monkeypatch 固定）"""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _corrupt_backup_suffix() -> str:
    """坏配置备份名的唯一后缀（可被测试 monkeypatch 固定）"""
    return uuid.uuid4().hex[:8]


@dataclass
class BackupConfig:
    """KB 滚动备份配置（opt-in，默认关闭）。

    由 jfox daemon 的 backup_loop 按 schedule_time 每日触发；
    也可 `jfox backup run` 手动触发。详见 jfox/backup/。
    """

    enabled: bool = False
    schedule_time: str = "08:00"  # 每日备份时刻 HH:MM（本地时区）
    retain: int = 7  # 滚动保留份数
    backup_root: Optional[str] = None  # None → ~/.jfox-backup

    def __post_init__(self) -> None:
        if self.retain < 1:
            self.retain = 7
        if not _is_valid_time(self.schedule_time):
            self.schedule_time = "08:00"
        if isinstance(self.backup_root, str) and not self.backup_root.strip():
            self.backup_root = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "BackupConfig":
        # 非 dict 值（如手改配置写成字符串）回默认：data.get 会抛 AttributeError，
        # 上层 _load 的宽 except 会重建默认 GlobalConfig，有清空注册表的风险（#481）
        if not isinstance(data, dict):
            return cls()
        # retain 防御：null/非数字 → 默认 7（避免 int(None) TypeError）
        try:
            retain = int(data.get("retain", 7))
        except (TypeError, ValueError):
            retain = 7
        # backup_root 防御：只接受 str，其余（数字/列表/null）→ None
        raw_root = data.get("backup_root")
        backup_root = raw_root if isinstance(raw_root, str) and raw_root.strip() else None
        return cls(
            enabled=bool(data.get("enabled", False)),
            schedule_time=str(data.get("schedule_time", "08:00")),
            retain=retain,
            backup_root=backup_root,
        )


@dataclass
class AutoSummaryConfig:
    """Claude Code 会话自动总结配置（opt-in，默认关闭）"""

    enabled: bool = False
    interval_minutes: int = 30  # 后台循环每多少分钟扫一次
    idle_threshold_minutes: int = 30  # session 文件 mtime 静默多久才视为已结束
    target_kb: Optional[str] = None  # 写入哪个知识库；None 用 default
    max_session_size_mb: int = 10  # 超过此大小的 session 跳过（避免 token 爆炸）
    min_session_size_kb: int = 5  # 太小的 session 跳过（无实质内容）
    max_per_tick: int = 5  # 每轮最多处理几个 session
    skip_after_days: int = 0  # 0 表示不跳过任何 session；可自行设置上限
    claude_timeout_seconds: int = 120  # claude -p 调用超时
    claude_binary: Optional[str] = None  # claude 命令路径；None 表示从 PATH 解析
    session_sources: List[str] = field(
        default_factory=lambda: ["claude", "kimi", "pi"]
    )  # 启用的扫描来源
    kimi_sessions_dir: Optional[str] = None  # None → ~/.kimi-code/sessions
    pi_session_dirs: Optional[List[str]] = None  # None → 官方目录 + agent-board 目录

    # 调度时间窗口配置（Issue #298）
    schedule_enabled: bool = False  # 是否启用运行时间窗口
    schedule_weekday_start_hour: int = 0  # 工作日窗口开始小时（含）
    schedule_weekday_end_hour: int = 6  # 工作日窗口结束小时（不含）
    schedule_weekend_start_hour: int = 0  # 周末窗口开始小时（含）
    schedule_weekend_end_hour: int = 8  # 周末窗口结束小时（不含）
    schedule_timezone: str = "Asia/Shanghai"  # 时间窗口判断时区
    schedule_holiday_provider: Optional[str] = None  # 节假日数据源，预留扩展

    def __post_init__(self) -> None:
        # 把负值/0 当成"用默认值"而非崩溃；空字符串 target_kb 等价于 None
        if self.interval_minutes < 1:
            self.interval_minutes = 30
        if self.idle_threshold_minutes < 1:
            self.idle_threshold_minutes = 30
        if self.max_session_size_mb < 1:
            self.max_session_size_mb = 10
        if self.min_session_size_kb < 0:
            self.min_session_size_kb = 0
        if self.max_per_tick < 1:
            self.max_per_tick = 1
        if self.skip_after_days < 0:
            self.skip_after_days = 0
        if self.claude_timeout_seconds < 30:
            self.claude_timeout_seconds = 30
        # 大小区间健全性：min_kb 不应大于 max_mb*1024
        if self.min_session_size_kb >= self.max_session_size_mb * 1024:
            self.min_session_size_kb = max(0, self.max_session_size_mb * 1024 - 1)
        if isinstance(self.target_kb, str) and not self.target_kb.strip():
            self.target_kb = None

        # 调度窗口小时校验：越界或 start >= end 时回退到默认值，避免 daemon 崩溃。
        # 结束小时允许为 24，表示窗口包含到午夜前的小时（如 [22, 24)）。
        def _clamp_schedule_window(
            start: int, end: int, default_start: int, default_end: int
        ) -> tuple[int, int]:
            if not (0 <= start < 24) or not (0 < end <= 24) or end <= start:
                return default_start, default_end
            return start, end

        cls = self.__class__
        self.schedule_weekday_start_hour, self.schedule_weekday_end_hour = _clamp_schedule_window(
            self.schedule_weekday_start_hour,
            self.schedule_weekday_end_hour,
            cls.schedule_weekday_start_hour,
            cls.schedule_weekday_end_hour,
        )
        self.schedule_weekend_start_hour, self.schedule_weekend_end_hour = _clamp_schedule_window(
            self.schedule_weekend_start_hour,
            self.schedule_weekend_end_hour,
            cls.schedule_weekend_start_hour,
            cls.schedule_weekend_end_hour,
        )
        if not isinstance(self.schedule_timezone, str) or not self.schedule_timezone.strip():
            self.schedule_timezone = "Asia/Shanghai"
        if (
            isinstance(self.schedule_holiday_provider, str)
            and not self.schedule_holiday_provider.strip()
        ):
            self.schedule_holiday_provider = None

        # 运行时 stop_event，由 daemon loop 注入，不序列化
        object.__setattr__(self, "_stop_event", None)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "AutoSummaryConfig":
        # 非 dict 值（如手改配置写成字符串）回默认：data.get 会抛 AttributeError，
        # 上层 _load 的宽 except 会重建默认 GlobalConfig，有清空注册表的风险（#481）
        if not isinstance(data, dict):
            return cls()

        def _safe_int(v: Any, default: int) -> int:
            try:
                return int(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return default

        def _safe_str_list(v: Any) -> Optional[List[str]]:
            """非 list 或元素非 str 时逐元素过滤；过滤后为空则回 None。

            手工编辑配置写入数字等脏值时，不能让 Path(p) 在解析期抛 TypeError
            （与 #481 的损坏配置回退取向一致）。
            """
            if not isinstance(v, list):
                return None
            items = [str(x).strip() for x in v if isinstance(x, str) and x.strip()]
            return items or None

        return cls(
            enabled=bool(data.get("enabled", False)),
            interval_minutes=int(data.get("interval_minutes", 30)),
            idle_threshold_minutes=int(data.get("idle_threshold_minutes", 30)),
            target_kb=data.get("target_kb"),
            max_session_size_mb=int(data.get("max_session_size_mb", 10)),
            min_session_size_kb=int(data.get("min_session_size_kb", 5)),
            max_per_tick=int(data.get("max_per_tick", 5)),
            skip_after_days=int(data.get("skip_after_days", 0)),
            claude_timeout_seconds=int(data.get("claude_timeout_seconds", 120)),
            claude_binary=data.get("claude_binary"),
            session_sources=(
                list(data["session_sources"])
                if isinstance(data.get("session_sources"), list)
                else ["claude", "kimi", "pi"]
            ),
            kimi_sessions_dir=data.get("kimi_sessions_dir"),
            pi_session_dirs=_safe_str_list(data.get("pi_session_dirs")),
            schedule_enabled=bool(data.get("schedule_enabled", False)),
            schedule_weekday_start_hour=_safe_int(data.get("schedule_weekday_start_hour"), 0),
            schedule_weekday_end_hour=_safe_int(data.get("schedule_weekday_end_hour"), 6),
            schedule_weekend_start_hour=_safe_int(data.get("schedule_weekend_start_hour"), 0),
            schedule_weekend_end_hour=_safe_int(data.get("schedule_weekend_end_hour"), 8),
            schedule_timezone=data.get("schedule_timezone", "Asia/Shanghai") or "Asia/Shanghai",
            schedule_holiday_provider=data.get("schedule_holiday_provider") or None,
        )


@dataclass
class FragmentCaptureConfig:
    """Claude Code Hook 碎片采集配置（默认启用）"""

    enabled: bool = True
    # 纠正信号关键词（命中 → fragment_type=correction）
    correction_keywords: List[str] = field(
        default_factory=lambda: [
            "不对",
            "错了",
            "应该",
            "不要",
            "等等",
            "停",
            "不是",
            "别",
            "换一种",
            "反过来",
        ]
    )
    # 决策信号关键词（命中 → fragment_type=decision）
    decision_keywords: List[str] = field(
        default_factory=lambda: ["用方案", "选", "因为", "理由是", "我决定", "就这样", "先不做"]
    )
    # content 字段截断长度
    max_content_chars: int = 500

    def __post_init__(self) -> None:
        # 与 AutoSummaryConfig 一致：非正值回退到默认，避免 0/负数破坏截断逻辑
        if not isinstance(self.max_content_chars, int) or self.max_content_chars < 1:
            self.max_content_chars = 500

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "FragmentCaptureConfig":
        # 非 dict 值（如手改配置写成字符串）回默认：data.get 会抛 AttributeError，
        # 上层 _load 的宽 except 会重建默认 GlobalConfig，有清空注册表的风险（#481）
        if not isinstance(data, dict):
            return cls()
        raw_enabled = data.get("enabled", True)
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            enabled = bool(raw_enabled)
        # 安全 int：非数字字符串不应抛 ValueError（否则 GlobalConfigManager._load 的 except
        # 会吞掉异常并重置整份全局配置——auto_summary、KB 列表、默认 KB 全失效）
        raw_max = data.get("max_content_chars", 500)
        try:
            max_content_chars = int(raw_max) if raw_max is not None else 500
        except (TypeError, ValueError):
            max_content_chars = 500
        return cls(
            enabled=enabled,
            correction_keywords=(
                list(data["correction_keywords"])
                if isinstance(data.get("correction_keywords"), list)
                else cls().correction_keywords
            ),
            decision_keywords=(
                list(data["decision_keywords"])
                if isinstance(data.get("decision_keywords"), list)
                else cls().decision_keywords
            ),
            max_content_chars=max_content_chars,
        )


# prompt judge 允许读取的默认 transcript 根目录白名单（CC + Antigravity 三端，#399/#651）
_LEGACY_DEFAULT_TRANSCRIPT_ROOTS: Tuple[str, ...] = ("~/.claude/projects",)
DEFAULT_TRANSCRIPT_ROOTS: Tuple[str, ...] = (
    "~/.claude/projects",
    "~/.gemini/antigravity/brain",
    "~/.gemini/antigravity-cli/brain",
    "~/.gemini/antigravity-ide/brain",
)


@dataclass
class PromptCaptureConfig:
    """UserPromptSubmit 全量记录配置（默认启用，覆盖 CC / pi / Antigravity）。

    与旧 FragmentCaptureConfig 的区别：不截断、不分类，prompt 原文全量落盘。
    """

    enabled: bool = True
    spool_dir: Optional[str] = None  # None → ~/.zettelkasten/prompt-spool/
    endpoint_url: str = "http://127.0.0.1:18700/api/prompt"
    endpoint_timeout_seconds: int = 1
    max_payload_bytes: int = 16777216  # 16 MiB：单请求上限
    max_spool_bytes: int = 1073741824  # 1 GiB：spool 总量上限
    retain_raw_event: bool = True  # metadata_json 保存完整原始 event
    transcript_roots: List[str] = field(default_factory=lambda: list(DEFAULT_TRANSCRIPT_ROOTS))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "PromptCaptureConfig":
        # 非 dict 值（如手改配置写成字符串）回默认：data.get 会抛 AttributeError，
        # 上层 _load 的宽 except 会重建默认 GlobalConfig，有清空注册表的风险（#481）
        if not isinstance(data, dict):
            return cls()
        raw_enabled = data.get("enabled", True)
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            enabled = bool(raw_enabled)

        def _safe_int(key, default):
            try:
                return int(data.get(key, default))
            except (TypeError, ValueError):
                return default

        raw_roots = data.get("transcript_roots")
        if isinstance(raw_roots, list):
            # 兼容 #399 旧版持久化配置：若仅为旧默认 ["~/.claude/projects"]，自动升级为新默认集合（#651）；
            # 用户自定义列表（如 ["/custom"] 或显式清空 []）保持原样不覆盖。
            if raw_roots == list(_LEGACY_DEFAULT_TRANSCRIPT_ROOTS):
                transcript_roots = list(DEFAULT_TRANSCRIPT_ROOTS)
            else:
                transcript_roots = list(raw_roots)
        else:
            transcript_roots = list(DEFAULT_TRANSCRIPT_ROOTS)

        return cls(
            enabled=enabled,
            spool_dir=data.get("spool_dir"),
            endpoint_url=data.get("endpoint_url") or cls().endpoint_url,
            endpoint_timeout_seconds=_safe_int("endpoint_timeout_seconds", 1),
            max_payload_bytes=_safe_int("max_payload_bytes", 16777216),
            max_spool_bytes=_safe_int("max_spool_bytes", 1073741824),
            retain_raw_event=bool(data.get("retain_raw_event", True)),
            transcript_roots=transcript_roots,
        )


@dataclass
class PromptJudgeConfig:
    """prompt 判断外部 runner 配置。

    安全约束：extra_args 不能覆盖保留安全参数；custom_command 必须是 argv 数组。
    """

    runner: str = "pi"  # "pi" | "argv"
    binary: str = "pi"
    model: str = "ollama/deepseek-v4-pro:0813-cloud"
    thinking: str = "off"
    extra_args: List[str] = field(default_factory=list)
    custom_command: Optional[List[str]] = None  # runner=argv 时必填
    runner_scope: str = "remote"  # "local" | "remote"
    allow_remote: bool = False
    timeout_seconds: int = 300
    max_output_chars: int = 1_500_000
    max_stderr_chars: int = 20_000
    max_batch_input_chars: int = 6_000_000
    max_transcript_chars: int = 4_000_000
    max_grounding_chars: int = 4000
    default_limit: int = 50
    session_batch_limit: int = 20
    history_limit: int = 20
    context_turns_before: int = 3
    context_turns_after: int = 3
    claim_timeout_seconds: int = 420
    working_dir: str = "~/.jfox-prompt-judge-runs"

    def __post_init__(self) -> None:
        if self.runner not in ("pi", "argv"):
            raise ValueError(f"runner 必须是 'pi' 或 'argv'，得到 {self.runner!r}")
        if self.timeout_seconds < 30:
            self.timeout_seconds = 300
        if self.claim_timeout_seconds <= self.timeout_seconds + 60:
            raise ValueError(
                f"claim_timeout_seconds ({self.claim_timeout_seconds}) 必须大于 "
                f"timeout_seconds + 60 ({self.timeout_seconds + 60})"
            )
        if self.runner == "argv":
            if not self.custom_command or not isinstance(self.custom_command, list):
                raise ValueError("runner=argv 时 custom_command 必须是非空 argv 数组")
        for limit_field in (
            "max_output_chars",
            "max_stderr_chars",
            "max_batch_input_chars",
            "max_transcript_chars",
            "max_grounding_chars",
            "default_limit",
            "session_batch_limit",
            "history_limit",
        ):
            val = getattr(self, limit_field)
            if not isinstance(val, int) or val < 1:
                setattr(self, limit_field, getattr(type(self), limit_field))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "PromptJudgeConfig":
        # 非 dict 值（如手改配置写成字符串）回默认：data.get 会抛 AttributeError，
        # 上层 _load 的宽 except 会重建默认 GlobalConfig，有清空注册表的风险（#481）
        if not isinstance(data, dict):
            return cls()

        def _safe_int(key, default):
            try:
                return int(data.get(key, default))
            except (TypeError, ValueError):
                return default

        return cls(
            runner=data.get("runner") or "pi",
            binary=data.get("binary") or "pi",
            model=data.get("model") or cls().model,
            thinking=data.get("thinking") or "off",
            extra_args=(
                list(data["extra_args"]) if isinstance(data.get("extra_args"), list) else []
            ),
            custom_command=(
                list(data["custom_command"])
                if isinstance(data.get("custom_command"), list)
                else None
            ),
            runner_scope=data.get("runner_scope") or "remote",
            allow_remote=bool(data.get("allow_remote", False)),
            timeout_seconds=_safe_int("timeout_seconds", 300),
            max_output_chars=_safe_int("max_output_chars", 1_500_000),
            max_stderr_chars=_safe_int("max_stderr_chars", 20_000),
            max_batch_input_chars=_safe_int("max_batch_input_chars", 6_000_000),
            max_transcript_chars=_safe_int("max_transcript_chars", 4_000_000),
            max_grounding_chars=_safe_int("max_grounding_chars", 4000),
            default_limit=_safe_int("default_limit", 50),
            session_batch_limit=_safe_int("session_batch_limit", 20),
            history_limit=_safe_int("history_limit", 20),
            context_turns_before=_safe_int("context_turns_before", 3),
            context_turns_after=_safe_int("context_turns_after", 3),
            claim_timeout_seconds=_safe_int("claim_timeout_seconds", 420),
            working_dir=data.get("working_dir") or "~/.jfox-prompt-judge-runs",
        )


def _sanitize_unit_threshold(val: Any) -> Optional[float]:
    """清洗 [0.0, 1.0] 内的有限浮点阈值（拒绝 bool/NaN/Inf/非数值）。"""
    if (
        val is None
        or isinstance(val, bool)
        or not isinstance(val, (int, float))
        or math.isnan(val)
        or math.isinf(val)
    ):
        return None
    return max(0.0, min(1.0, float(val)))


@dataclass
class NoteAddConfig:
    """jfox add 落库防重配置（#383 / #718：permanent 双通道查重 + 按模型阈值覆写）"""

    dedup_enabled: bool = True  # 总开关；False 时 add 完全跳过防重
    title_dedup: bool = True  # 标题通道：非 archived 同标题（大小写不敏感）拦截
    embedding_dedup: bool = True  # 正文通道：仅 embedding daemon 可用时生效
    dedup_threshold: float = 0.95  # 近逐字级（add 是二值拒绝，严于 gem_synth 的 0.88）
    model_dedup_thresholds: Dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 同 GemSynthesisConfig 的 sanitize：非法值回默认，合法值钳到 [0, 1]
        # （NaN 与任何数比较返回 False → cosine >= NaN 永假 → dedup 永不触发，必须挡）
        sanitized = _sanitize_unit_threshold(self.dedup_threshold)
        self.dedup_threshold = 0.95 if sanitized is None else sanitized

        if not isinstance(self.model_dedup_thresholds, dict):
            self.model_dedup_thresholds = {}
        else:
            cleaned: Dict[str, float] = {}
            for model_key, raw_th in self.model_dedup_thresholds.items():
                if not isinstance(model_key, str) or not model_key.strip():
                    continue
                th = _sanitize_unit_threshold(raw_th)
                if th is not None:
                    cleaned[model_key.strip()] = th
            self.model_dedup_thresholds = cleaned

    def resolve_dedup_threshold(self, model_name: Optional[str] = None) -> float:
        """按活跃模型名解析生效防重阈值（命中按模型覆写优先，否则回落全局 dedup_threshold）。"""
        if isinstance(model_name, str) and model_name.strip():
            override = self.model_dedup_thresholds.get(model_name.strip())
            if override is not None:
                return override
        return self.dedup_threshold

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dedup_enabled": self.dedup_enabled,
            "title_dedup": self.title_dedup,
            "embedding_dedup": self.embedding_dedup,
            "dedup_threshold": self.dedup_threshold,
            "model_dedup_thresholds": dict(sorted(self.model_dedup_thresholds.items())),
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "NoteAddConfig":
        # 非 dict 值（如手改配置写成字符串）回默认：data.get 会抛 AttributeError，
        # 上层 _load 的宽 except 会重建默认 GlobalConfig，有清空注册表的风险
        if not isinstance(data, dict):
            return cls()
        raw_models = data.get("model_dedup_thresholds")
        # 只取已知键，忽略多余键（向前兼容）
        return cls(
            dedup_enabled=data.get("dedup_enabled", True),
            title_dedup=data.get("title_dedup", True),
            embedding_dedup=data.get("embedding_dedup", True),
            dedup_threshold=data.get("dedup_threshold", 0.95),
            model_dedup_thresholds=raw_models if isinstance(raw_models, dict) else {},
        )


@dataclass
class SearchConfig:
    """全局搜索默认范围配置（#534：跨库检索）。

    default_scope 允许：
    - "default"：仅检索当前默认知识库（默认，保证向后兼容）
    - "all"：检索所有 searchable=True 的已注册知识库
    - List[str]：显式默认检索的知识库名称列表（去空、去重保序）
    """

    default_scope: Union[str, List[str]] = "default"

    def __post_init__(self) -> None:
        self.default_scope = self._sanitize_scope(self.default_scope)

    @staticmethod
    def _sanitize_scope(value: Any) -> Union[str, List[str]]:
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in ("default", "all"):
                return normalized
            return "default"
        if isinstance(value, list):
            cleaned: List[str] = []
            seen: set[str] = set()
            for item in value:
                if not isinstance(item, str):
                    return "default"
                name = item.strip()
                if name and name not in seen:
                    seen.add(name)
                    cleaned.append(name)
            return cleaned if cleaned else "default"
        return "default"

    def to_dict(self) -> Dict[str, Any]:
        return {"default_scope": copy.deepcopy(self.default_scope)}

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "SearchConfig":
        if not isinstance(data, dict):
            return cls()
        return cls(default_scope=data.get("default_scope", "default"))


@dataclass
class GitSyncRepoConfig:
    """发布侧单库定时 Git 自动同步配置（#702，显式按库 opt-in）。

    凭据零落盘约束：绝不存储 token、密码或 SSH 私钥，仅复用本机 Git 凭据助手/SSH Agent。
    """

    enabled: bool = True
    interval_minutes: int = 15
    debounce_seconds: int = 300
    remote: str = "origin"
    branch: Optional[str] = None
    allowed_paths: List[str] = field(default_factory=lambda: ["notes"])
    max_file_size_mb: int = 5
    commit_message_prefix: str = "chore(jfox): auto-sync"

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            self.enabled = bool(self.enabled)
        if (
            not isinstance(self.interval_minutes, int)
            or isinstance(self.interval_minutes, bool)
            or self.interval_minutes < 1
        ):
            self.interval_minutes = 15
        if (
            not isinstance(self.debounce_seconds, int)
            or isinstance(self.debounce_seconds, bool)
            or self.debounce_seconds < 0
        ):
            self.debounce_seconds = 300
        if (
            not isinstance(self.remote, str)
            or not self.remote.strip()
            or self.remote.strip().startswith("-")
        ):
            self.remote = "origin"
        else:
            self.remote = self.remote.strip()
        if isinstance(self.branch, str) and self.branch.strip():
            self.branch = self.branch.strip()
        else:
            self.branch = None
        if not isinstance(self.allowed_paths, list):
            self.allowed_paths = ["notes"]
        else:
            from pathlib import PureWindowsPath

            cleaned: List[str] = []
            seen: set[str] = set()
            for item in self.allowed_paths:
                if not isinstance(item, str) or PureWindowsPath(item).is_absolute():
                    continue
                p = item.replace("\\", "/").strip()
                while p.startswith("./"):
                    p = p[2:]
                p = p.rstrip("/")
                if (
                    not p
                    or p in (".", "..")
                    or p.startswith("/")
                    or ".." in p.split("/")
                    or ":" in p.split("/")[0]
                ):
                    continue
                if p not in seen:
                    seen.add(p)
                    cleaned.append(p)
            self.allowed_paths = cleaned if cleaned else ["notes"]
        if (
            not isinstance(self.max_file_size_mb, int)
            or isinstance(self.max_file_size_mb, bool)
            or self.max_file_size_mb < 1
        ):
            self.max_file_size_mb = 5
        if (
            not isinstance(self.commit_message_prefix, str)
            or not self.commit_message_prefix.strip()
        ):
            self.commit_message_prefix = "chore(jfox): auto-sync"
        else:
            self.commit_message_prefix = self.commit_message_prefix.strip()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "GitSyncRepoConfig":
        if not isinstance(data, dict):
            return cls()

        def _safe_int(key: str, default: int) -> int:
            raw = data.get(key, default)
            if isinstance(raw, bool):
                return default
            try:
                return int(raw)
            except (TypeError, ValueError):
                return default

        raw_enabled = data.get("enabled", True)
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            enabled = bool(raw_enabled)

        return cls(
            enabled=enabled,
            interval_minutes=_safe_int("interval_minutes", 15),
            debounce_seconds=_safe_int("debounce_seconds", 300),
            remote=data.get("remote") if isinstance(data.get("remote"), str) else "origin",
            branch=data.get("branch") if isinstance(data.get("branch"), str) else None,
            allowed_paths=(
                list(data["allowed_paths"])
                if isinstance(data.get("allowed_paths"), list)
                else ["notes"]
            ),
            max_file_size_mb=_safe_int("max_file_size_mb", 5),
            commit_message_prefix=(
                data.get("commit_message_prefix")
                if isinstance(data.get("commit_message_prefix"), str)
                else "chore(jfox): auto-sync"
            ),
        )


@dataclass
class MountSyncOverride:
    """消费侧单个只读挂载库的自动同步覆盖项（#702）。"""

    enabled: bool = True
    pull: Optional[bool] = None  # None=沿用 #536 默认 | True=强制 pull | False=--no-pull

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        if self.pull is not None and not isinstance(self.pull, bool):
            self.pull = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "MountSyncOverride":
        if isinstance(data, bool):
            return cls(enabled=data, pull=None)
        if not isinstance(data, dict):
            return cls()
        raw_pull = data.get("pull")
        pull = raw_pull if isinstance(raw_pull, bool) else None
        raw_enabled = data.get("enabled", True)
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            enabled = bool(raw_enabled)
        return cls(enabled=enabled, pull=pull)


@dataclass
class MountAutoSyncConfig:
    """Phase 2 消费侧只读挂载定时同步配置（#702，默认关闭）。"""

    enabled: bool = False
    interval_minutes: int = 15
    include_local_mounts: bool = False
    overrides: Dict[str, MountSyncOverride] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        if (
            not isinstance(self.interval_minutes, int)
            or isinstance(self.interval_minutes, bool)
            or self.interval_minutes < 1
        ):
            self.interval_minutes = 15
        self.include_local_mounts = bool(self.include_local_mounts)
        if not isinstance(self.overrides, dict):
            self.overrides = {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_minutes": self.interval_minutes,
            "include_local_mounts": self.include_local_mounts,
            "overrides": {k: v.to_dict() for k, v in sorted(self.overrides.items())},
        }

    @classmethod
    def from_dict(cls, data: Any) -> "MountAutoSyncConfig":
        if not isinstance(data, dict):
            return cls()
        raw_enabled = data.get("enabled", False)
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            enabled = bool(raw_enabled)
        raw_interval = data.get("interval_minutes", 15)
        if isinstance(raw_interval, bool):
            interval_minutes = 15
        else:
            try:
                interval_minutes = int(raw_interval)
            except (TypeError, ValueError):
                interval_minutes = 15
        overrides: Dict[str, MountSyncOverride] = {}
        raw_overrides = data.get("overrides")
        if isinstance(raw_overrides, dict):
            for name, ov in raw_overrides.items():
                if isinstance(name, str) and name.strip():
                    overrides[name.strip()] = MountSyncOverride.from_dict(ov)
        raw_include_local = data.get("include_local_mounts", False)
        if isinstance(raw_include_local, str):
            include_local = raw_include_local.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            include_local = bool(raw_include_local)
        return cls(
            enabled=enabled,
            interval_minutes=interval_minutes,
            include_local_mounts=include_local,
            overrides=overrides,
        )


@dataclass
class GitSyncConfig:
    """Daemon 定时 Git 自动同步与只读挂载自动拉取配置（#702，默认全关闭）。"""

    enabled: bool = False
    tick_seconds: int = 60
    repos: Dict[str, GitSyncRepoConfig] = field(default_factory=dict)
    mount_sync: MountAutoSyncConfig = field(default_factory=MountAutoSyncConfig)

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        if not isinstance(self.tick_seconds, int) or isinstance(self.tick_seconds, bool):
            self.tick_seconds = 60
        elif self.tick_seconds < 15:
            self.tick_seconds = 15
        elif self.tick_seconds > 3600:
            self.tick_seconds = 3600
        if not isinstance(self.repos, dict):
            self.repos = {}
        if not isinstance(self.mount_sync, MountAutoSyncConfig):
            self.mount_sync = MountAutoSyncConfig()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "tick_seconds": self.tick_seconds,
            "repos": {k: v.to_dict() for k, v in sorted(self.repos.items())},
            "mount_sync": self.mount_sync.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "GitSyncConfig":
        # 非 dict 值安全回默认，绝不因手改脏配置导致清空注册表（#481）
        if not isinstance(data, dict):
            return cls()
        raw_enabled = data.get("enabled", False)
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            enabled = bool(raw_enabled)
        raw_tick = data.get("tick_seconds", 60)
        if isinstance(raw_tick, bool):
            tick_seconds = 60
        else:
            try:
                tick_seconds = int(raw_tick)
            except (TypeError, ValueError):
                tick_seconds = 60
        repos: Dict[str, GitSyncRepoConfig] = {}
        raw_repos = data.get("repos")
        if isinstance(raw_repos, dict):
            for kb_name, repo_data in raw_repos.items():
                if isinstance(kb_name, str) and kb_name.strip():
                    repos[kb_name.strip()] = GitSyncRepoConfig.from_dict(repo_data)
        mount_sync = MountAutoSyncConfig.from_dict(data.get("mount_sync"))
        return cls(
            enabled=enabled,
            tick_seconds=tick_seconds,
            repos=repos,
            mount_sync=mount_sync,
        )


def _parse_optional_percentile(raw: Any, *, low: int, high: int) -> Optional[int]:
    """解析可选百分位整数（拒绝 bool、非整数与越界值，畸形静默回 None，#714）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    else:
        return None
    if low <= val <= high:
        return val
    return None


@dataclass
class SimilarityPolicyOverride:
    """单个知识库的 similarity S2 分位策略覆盖项（#714）。"""

    pass_below: Optional[int] = None
    gray_below: Optional[int] = None

    def __post_init__(self) -> None:
        self.pass_below = _parse_optional_percentile(self.pass_below, low=0, high=99)
        self.gray_below = _parse_optional_percentile(self.gray_below, low=1, high=100)
        if (
            self.pass_below is not None
            and self.gray_below is not None
            and self.pass_below >= self.gray_below
        ):
            logger.warning(
                "Invalid similarity override (pass_below=%s >= gray_below=%s); ignoring override",
                self.pass_below,
                self.gray_below,
            )
            self.pass_below = None
            self.gray_below = None

    def is_empty(self) -> bool:
        return self.pass_below is None and self.gray_below is None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pass_below": self.pass_below,
            "gray_below": self.gray_below,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SimilarityPolicyOverride":
        if not isinstance(data, dict):
            return cls()
        return cls(
            pass_below=data.get("pass_below"),
            gray_below=data.get("gray_below"),
        )


def _clean_similarity_override_map(raw: Any) -> Dict[str, SimilarityPolicyOverride]:
    """清洗按库或按模型的 similarity 覆写映射，丢弃空键与畸形项（#714 / #718）。"""
    if not isinstance(raw, dict):
        return {}
    cleaned: Dict[str, SimilarityPolicyOverride] = {}
    for key, ov in raw.items():
        if not isinstance(key, str) or not key.strip():
            continue
        parsed = (
            ov
            if isinstance(ov, SimilarityPolicyOverride)
            else SimilarityPolicyOverride.from_dict(ov)
        )
        if not parsed.is_empty():
            cleaned[key.strip()] = parsed
    return cleaned


@dataclass
class SimilarityConfig:
    """jfox similarity S2 分位判重策略配置（#714 / #718，默认全 None 走按维度内置校准值）。

    优先级：CLI --pass-below/--gray-below > overrides[kb] > model_overrides[model] > 全局 pass_below/gray_below > 维度内置校准默认。
    """

    pass_below: Optional[int] = None
    gray_below: Optional[int] = None
    overrides: Dict[str, SimilarityPolicyOverride] = field(default_factory=dict)
    model_overrides: Dict[str, SimilarityPolicyOverride] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.pass_below = _parse_optional_percentile(self.pass_below, low=0, high=99)
        self.gray_below = _parse_optional_percentile(self.gray_below, low=1, high=100)
        if (
            self.pass_below is not None
            and self.gray_below is not None
            and self.pass_below >= self.gray_below
        ):
            logger.warning(
                "Invalid global similarity policy (pass_below=%s >= gray_below=%s); "
                "falling back to built-in defaults",
                self.pass_below,
                self.gray_below,
            )
            self.pass_below = None
            self.gray_below = None
        self.overrides = _clean_similarity_override_map(self.overrides)
        self.model_overrides = _clean_similarity_override_map(self.model_overrides)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pass_below": self.pass_below,
            "gray_below": self.gray_below,
            "overrides": {k: v.to_dict() for k, v in sorted(self.overrides.items())},
            "model_overrides": {k: v.to_dict() for k, v in sorted(self.model_overrides.items())},
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SimilarityConfig":
        # 非 dict 值安全回默认，绝不因手改脏配置导致清空注册表（#481）
        if not isinstance(data, dict):
            return cls()
        return cls(
            pass_below=data.get("pass_below"),
            gray_below=data.get("gray_below"),
            overrides=_clean_similarity_override_map(data.get("overrides")),
            model_overrides=_clean_similarity_override_map(data.get("model_overrides")),
        )


@dataclass
class AutoUpgradeConfig:
    """Daemon 后台定时自动升级与安全重启配置（#747，默认关闭 opt-in）。"""

    enabled: bool = False
    interval_hours: int = 6
    tick_seconds: int = 300
    auto_restart: bool = True
    allow_prerelease: bool = False
    failure_cooldown_hours: int = 24
    max_consecutive_failures: int = 3
    pypi_index_url: str = "https://pypi.org"
    upgrade_timeout_seconds: int = 600

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.auto_restart = bool(self.auto_restart)
        self.allow_prerelease = bool(self.allow_prerelease)

        def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
            if isinstance(val, bool):
                return default
            try:
                parsed = int(val)
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, parsed))

        self.interval_hours = _clamp_int(self.interval_hours, 6, 1, 168)
        self.tick_seconds = _clamp_int(self.tick_seconds, 300, 30, 3600)
        self.failure_cooldown_hours = _clamp_int(self.failure_cooldown_hours, 24, 1, 168)
        self.max_consecutive_failures = _clamp_int(self.max_consecutive_failures, 3, 1, 20)
        self.upgrade_timeout_seconds = _clamp_int(self.upgrade_timeout_seconds, 600, 60, 3600)

        from urllib.parse import urlparse

        raw_url = (
            self.pypi_index_url.strip().rstrip("/") if isinstance(self.pypi_index_url, str) else ""
        )
        parsed_url = urlparse(raw_url) if raw_url else None
        if (
            parsed_url is None
            or parsed_url.scheme not in ("http", "https")
            or not parsed_url.netloc
        ):
            self.pypi_index_url = "https://pypi.org"
        else:
            self.pypi_index_url = raw_url

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_hours": self.interval_hours,
            "tick_seconds": self.tick_seconds,
            "auto_restart": self.auto_restart,
            "allow_prerelease": self.allow_prerelease,
            "failure_cooldown_hours": self.failure_cooldown_hours,
            "max_consecutive_failures": self.max_consecutive_failures,
            "pypi_index_url": self.pypi_index_url,
            "upgrade_timeout_seconds": self.upgrade_timeout_seconds,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AutoUpgradeConfig":
        # 非 dict 值安全回默认，绝不因手改脏配置导致清空注册表（#481）
        if not isinstance(data, dict):
            return cls()

        def _parse_bool(val: Any, default: bool) -> bool:
            if val is None:
                return default
            if isinstance(val, str):
                return val.strip().lower() not in ("false", "0", "no", "off", "")
            return bool(val)

        return cls(
            enabled=_parse_bool(data.get("enabled"), False),
            interval_hours=data.get("interval_hours", 6),
            tick_seconds=data.get("tick_seconds", 300),
            auto_restart=_parse_bool(data.get("auto_restart"), True),
            allow_prerelease=_parse_bool(data.get("allow_prerelease"), False),
            failure_cooldown_hours=data.get("failure_cooldown_hours", 24),
            max_consecutive_failures=data.get("max_consecutive_failures", 3),
            pypi_index_url=data.get("pypi_index_url", "https://pypi.org"),
            upgrade_timeout_seconds=data.get("upgrade_timeout_seconds", 600),
        )


# GlobalConfig 已知顶层键集合与已知子节键集合（#294：未知键前向兼容保留）
_SECTION_CONFIG_KEYS: Tuple[str, ...] = (
    "auto_summary",
    "auto_upgrade",
    "fragment_capture",
    "backup",
    "note_add",
    "prompt_capture",
    "prompt_judge",
    "search",
    "git_sync",
    "similarity",
)
_KNOWN_GLOBAL_CONFIG_KEYS = frozenset(("default", "knowledge_bases", *_SECTION_CONFIG_KEYS))


@dataclass
class GlobalConfig:
    """全局配置"""

    default: str = DEFAULT_KB_NAME
    knowledge_bases: Dict[str, KnowledgeBaseEntry] = field(default_factory=dict)
    auto_summary: AutoSummaryConfig = field(default_factory=AutoSummaryConfig)
    auto_upgrade: AutoUpgradeConfig = field(default_factory=AutoUpgradeConfig)
    fragment_capture: FragmentCaptureConfig = field(default_factory=FragmentCaptureConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    note_add: NoteAddConfig = field(default_factory=NoteAddConfig)
    prompt_capture: PromptCaptureConfig = field(default_factory=PromptCaptureConfig)
    prompt_judge: PromptJudgeConfig = field(default_factory=PromptJudgeConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    git_sync: GitSyncConfig = field(default_factory=GitSyncConfig)
    similarity: SimilarityConfig = field(default_factory=SimilarityConfig)
    # 保留加载时遇到的未知顶层键与各已知子节内的未知键，to_dict() 回写以实现前向兼容（#294）
    _extra_fields: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    _extra_section_fields: Dict[str, Dict[str, Any]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            k: copy.deepcopy(v)
            for k, v in self._extra_fields.items()
            if k not in _KNOWN_GLOBAL_CONFIG_KEYS
        }
        sections: Dict[str, Dict[str, Any]] = {}
        for sec in _SECTION_CONFIG_KEYS:
            known_dict = getattr(self, sec).to_dict()
            raw_extra = self._extra_section_fields.get(sec)
            if isinstance(raw_extra, dict) and raw_extra:
                merged = {k: copy.deepcopy(v) for k, v in raw_extra.items() if k not in known_dict}
                merged.update(known_dict)
                sections[sec] = merged
            else:
                sections[sec] = known_dict

        result.update(
            {
                "default": self.default,
                "knowledge_bases": {
                    name: kb.to_dict() for name, kb in self.knowledge_bases.items()
                },
                **sections,
            }
        )
        return result

    @classmethod
    def from_dict(cls, data: Any) -> "GlobalConfig":
        # 根级非 dict：纯解析入口不抛异常，回默认对象（文件级恢复由 _load 负责）
        if not isinstance(data, dict):
            logger.warning(f"Ignoring non-dict global config root: {type(data).__name__}")
            data = {}
        kbs: Dict[str, KnowledgeBaseEntry] = {}
        raw_kbs = data.get("knowledge_bases", {})
        if isinstance(raw_kbs, dict):
            for name, kb_data in raw_kbs.items():
                if isinstance(kb_data, dict):
                    kbs[name] = KnowledgeBaseEntry.from_dict(name, kb_data)
                else:
                    # 坏 entry 跳过：回默认会造出 path="" 的伪 entry 污染注册表
                    logger.warning(f"Skipping malformed KB entry {name!r}: not a dict")
        else:
            logger.warning(f"Ignoring malformed knowledge_bases: {type(raw_kbs).__name__}")

        auto_summary = AutoSummaryConfig.from_dict(data.get("auto_summary"))
        auto_upgrade = AutoUpgradeConfig.from_dict(data.get("auto_upgrade"))
        fragment_capture = FragmentCaptureConfig.from_dict(data.get("fragment_capture"))
        backup = BackupConfig.from_dict(data.get("backup"))
        note_add = NoteAddConfig.from_dict(data.get("note_add"))
        prompt_capture = PromptCaptureConfig.from_dict(
            data.get("prompt_capture")
            if data.get("prompt_capture") is not None
            # 兼容：无新 section 时从旧 fragment_capture.enabled 继承
            else {"enabled": fragment_capture.enabled}
        )
        prompt_judge = PromptJudgeConfig.from_dict(data.get("prompt_judge"))
        search = SearchConfig.from_dict(data.get("search"))
        git_sync = GitSyncConfig.from_dict(data.get("git_sync"))
        similarity = SimilarityConfig.from_dict(data.get("similarity"))

        section_objs = {
            "auto_summary": auto_summary,
            "auto_upgrade": auto_upgrade,
            "fragment_capture": fragment_capture,
            "backup": backup,
            "note_add": note_add,
            "prompt_capture": prompt_capture,
            "prompt_judge": prompt_judge,
            "search": search,
            "git_sync": git_sync,
            "similarity": similarity,
        }
        extra_fields = {
            k: copy.deepcopy(v) for k, v in data.items() if k not in _KNOWN_GLOBAL_CONFIG_KEYS
        }
        extra_section_fields: Dict[str, Dict[str, Any]] = {}
        for sec, obj in section_objs.items():
            raw_sec = data.get(sec)
            if isinstance(raw_sec, dict):
                known_sec_keys = set(obj.to_dict().keys())
                sec_extras = {
                    k: copy.deepcopy(v) for k, v in raw_sec.items() if k not in known_sec_keys
                }
                if sec_extras:
                    extra_section_fields[sec] = sec_extras

        return cls(
            default=data.get("default", DEFAULT_KB_NAME),
            knowledge_bases=kbs,
            auto_summary=auto_summary,
            auto_upgrade=auto_upgrade,
            fragment_capture=fragment_capture,
            backup=backup,
            note_add=note_add,
            prompt_capture=prompt_capture,
            prompt_judge=prompt_judge,
            search=search,
            git_sync=git_sync,
            similarity=similarity,
            _extra_fields=extra_fields,
            _extra_section_fields=extra_section_fields,
        )


class GlobalConfigManager:
    """
    全局配置管理器

    负责管理 ~/.zk_config.json 的读写操作
    """

    def __init__(self, config_path: Optional[Path] = None):
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        self._config: Optional[GlobalConfig] = None

    def reload(self) -> GlobalConfig:
        """强制重新从磁盘加载配置（丢弃进程内缓存）

        daemon 后台循环或跨进程协作中，CLI 可能已修改磁盘上的配置；
        调用此方法使配置从文件重新读取，而非返回旧缓存。
        """
        self._config = None
        return self._load()

    def _load(self) -> GlobalConfig:
        """加载配置，如果不存在则创建默认配置"""
        if self._config is not None:
            return self._config

        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                # 根级非 dict 视为文件级加载失败（整个文件无法按配置格式解释），
                # 交由下方 except 的恢复路径处理，而不是静默变成空配置（#481）
                if not isinstance(data, dict):
                    raise ValueError(f"config root is {type(data).__name__}, expected dict")
                self._config = GlobalConfig.from_dict(data)
                # 迁移旧版默认 KB 路径（~/.zettelkasten/ → ~/.zettelkasten/default/）
                self._migrate_default_kb_path()
                logger.debug(f"Loaded global config from {self.config_path}")
            except Exception as e:
                # exc_info 保留原始 traceback：未来任何解析缺陷都可诊断，
                # 避免只剩一行消息无从排查（#481）
                logger.warning(f"Failed to load config: {e}, creating default", exc_info=True)
                # 先备份原文件字节，再按备份结果决定是否持久化默认配置：
                # 备份失败（返回 False）时不落盘，原文件保持原样等用户修复（#481）
                backup_ok = self._backup_corrupted_config()
                self._config = self._create_default_config(persist=backup_ok)
        else:
            self._config = self._create_default_config()

        return self._config

    def _migrate_default_kb_path(self):
        """迁移旧版默认 KB 路径：~/.zettelkasten/ → ~/.zettelkasten/default/"""
        if self._config is None:
            return
        default_kb = self._config.knowledge_bases.get(DEFAULT_KB_NAME)
        if default_kb is None:
            return
        old_path = DEFAULT_KB_PATH
        new_path = DEFAULT_KB_PATH / "default"
        # 检查当前路径是否是旧版路径（~/.zettelkasten/ 而非 ~/.zettelkasten/default/）
        try:
            current_resolved = Path(default_kb.path).expanduser().resolve()
            if current_resolved == old_path.resolve():
                if old_path.exists() and not new_path.exists():
                    import shutil

                    new_path.mkdir(parents=True, exist_ok=True)
                    try:
                        # 移动 notes/ 和 .zk/ 目录
                        for subdir in ["notes", ".zk"]:
                            src = old_path / subdir
                            if src.exists():
                                shutil.move(str(src), str(new_path / subdir))
                    except Exception as move_error:
                        # 回滚：移回已迁移的子目录
                        rollback_errors = []
                        for subdir in ["notes", ".zk"]:
                            moved = new_path / subdir
                            if moved.exists():
                                try:
                                    shutil.move(str(moved), str(old_path / subdir))
                                except Exception as rb_err:
                                    rollback_errors.append(
                                        f"Failed to roll back {subdir}: {rb_err}"
                                    )
                        # 清理空的 new_path 目录
                        try:
                            new_path.rmdir()
                        except OSError:
                            logger.debug(f"Could not remove {new_path} during rollback")
                        if rollback_errors:
                            logger.error(
                                f"Migration failed ({move_error}) AND rollback had "
                                f"errors: {'; '.join(rollback_errors)}"
                            )
                        raise
                    logger.info(f"Migrated default KB from {old_path} to {new_path}")
                    # 仅在文件迁移成功后才更新 config
                    default_kb.path = str(new_path)
                    self._save()
                else:
                    # 旧路径已不存在或新路径已存在，仅更新 config 指向
                    default_kb.path = str(new_path)
                    self._save()
        except Exception as e:
            logger.error(
                f"Failed to migrate default KB path from {old_path} to " f"{new_path}: {e}",
                exc_info=True,
            )

    def _backup_before_save(self) -> None:
        """覆盖保存前将原合法配置文件原子备份为 <name>.bak（#294）。

        仅当原文件存在且内容可解析为合法 JSON dict 时才写备份，避免损坏恢复路径（#481）
        用坏字节覆盖上一份健康的 .bak 快照；备份失败仅记 WARNING，不阻断正常保存。
        """
        if not self.config_path.exists():
            return
        bak_path = self.config_path.with_name(f"{self.config_path.name}.bak")
        tmp_path: Optional[str] = None
        try:
            original = self.config_path.read_bytes()
            parsed = json.loads(original.decode("utf-8"))
            if not isinstance(parsed, dict):
                return
            fd, tmp_path = tempfile.mkstemp(
                prefix=bak_path.name + ".",
                suffix=".tmp",
                dir=str(bak_path.parent),
            )
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(original)
                os.replace(tmp_path, bak_path)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        except (ValueError, UnicodeDecodeError):
            # 原文件非合法 JSON：由 #481 .corrupt-* 负责留存，绝不覆盖既有 .bak
            return
        except Exception as e:
            logger.warning(f"Failed to write pre-save config backup {bak_path}: {e}")

    def _save(self) -> bool:
        """原子保存配置到文件（先原子留存 .bak 备份，再 tempfile + os.replace，#294）"""
        try:
            from jfox.utils import atomic_write_json

            if self._config is None:
                return False
            self._backup_before_save()
            atomic_write_json(self.config_path, self._config.to_dict())
            logger.debug(f"Saved global config to {self.config_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to save config: {e}")
            return False

    def _backup_corrupted_config(self) -> bool:
        """文件级加载失败时先把原文件字节备份为 .corrupt-* 快照。

        契约（spec §3.4）：备份原始字节而非重新序列化；独占创建、冲突重试、
        绝不覆盖已有快照；任何失败记 ERROR（含 traceback）并返回 False，
        不得抛异常——调用方据此决定是否允许默认配置覆盖原文件。
        """
        try:
            original = self.config_path.read_bytes()
        except Exception as e:
            logger.error(f"Failed to read corrupted config for backup: {e}", exc_info=True)
            return False
        for _ in range(5):
            try:
                candidate = self.config_path.parent / (
                    f"{self.config_path.name}.corrupt-"
                    f"{_utc_corrupt_timestamp()}-{_corrupt_backup_suffix()}"
                )
                with open(candidate, "xb") as f:
                    f.write(original)
                logger.warning(f"Backed up corrupted config to {candidate}")
                return True
            except FileExistsError:
                continue  # 同秒冲突：换后缀重试，绝不覆盖
            except Exception as e:
                logger.error(f"Failed to write config backup: {e}", exc_info=True)
                return False
        logger.error("Failed to write config backup: suffix collisions exhausted")
        return False

    def _create_default_config(self, persist: bool = True) -> GlobalConfig:
        """创建默认配置

        persist=False 供加载失败但备份未成功时使用：返回内存默认配置，
        但不落盘覆盖原文件（spec §3.3，#481）。
        """
        default_kb = KnowledgeBaseEntry(
            name=DEFAULT_KB_NAME,
            path=str(DEFAULT_KB_PATH / "default"),
            created=datetime.now().isoformat(),
            description="Default knowledge base",
        )

        config = GlobalConfig(
            default=DEFAULT_KB_NAME, knowledge_bases={DEFAULT_KB_NAME: default_kb}
        )

        # 如果默认知识库已存在，保留它；备份失败时不得覆盖原文件
        if persist and DEFAULT_KB_PATH.exists():
            self._config = config
            self._save()

        return config

    def get_config(self) -> GlobalConfig:
        """获取当前配置"""
        return self._load()

    def get_default_kb_name(self) -> str:
        """获取默认知识库名称"""
        return self._load().default

    def get_default_kb_path(self) -> Path:
        """获取默认知识库路径"""
        config = self._load()
        default_name = config.default

        if default_name in config.knowledge_bases:
            return Path(config.knowledge_bases[default_name].path)

        # 回退到默认路径
        return DEFAULT_KB_PATH / "default"

    def get_kb_path(self, name: str) -> Optional[Path]:
        """获取指定知识库的路径"""
        config = self._load()
        if name in config.knowledge_bases:
            return Path(config.knowledge_bases[name].path)
        return None

    def get_kb_entry(self, name: str) -> Optional[KnowledgeBaseEntry]:
        """获取指定知识库的完整注册条目（#536）"""
        config = self._load()
        return config.knowledge_bases.get(name)

    def add_mounted_kb(self, entry: KnowledgeBaseEntry) -> bool:
        """注册外部只读挂载知识库（#536）"""
        config = self._load()
        if entry.name in config.knowledge_bases:
            logger.warning(f"Knowledge base '{entry.name}' already exists")
            return False
        entry.readonly = True
        config.knowledge_bases[entry.name] = entry
        self._config = config
        return self._save()

    def update_mount_sync_time(self, name: str, synced_at: str) -> bool:
        """更新挂载知识库最近同步时间戳（#536）"""
        config = self._load()
        entry = config.knowledge_bases.get(name)
        if entry is None:
            return False
        entry.last_synced = synced_at
        self._config = config
        return self._save()

    def list_knowledge_bases(self) -> List[KnowledgeBaseEntry]:
        """列出所有知识库"""
        config = self._load()
        return list(config.knowledge_bases.values())

    def kb_exists(self, name: str) -> bool:
        """检查知识库是否存在"""
        config = self._load()
        return name in config.knowledge_bases

    def add_knowledge_base(self, name: str, path: Path, description: Optional[str] = None) -> bool:
        """添加新知识库"""
        config = self._load()

        if name in config.knowledge_bases:
            logger.warning(f"Knowledge base '{name}' already exists")
            return False

        resolved_path = path.expanduser().resolve()

        kb = KnowledgeBaseEntry(
            name=name,
            path=str(resolved_path),
            created=datetime.now().isoformat(),
            description=description or f"Knowledge base: {name}",
        )

        config.knowledge_bases[name] = kb
        self._config = config
        return self._save()

    def remove_knowledge_base(self, name: str) -> bool:
        """从配置中移除知识库（不删除实际数据）"""
        config = self._load()

        if name not in config.knowledge_bases:
            logger.warning(f"Knowledge base '{name}' not found")
            return False

        # 不能删除最后一个知识库
        if len(config.knowledge_bases) <= 1:
            logger.error("Cannot remove the last knowledge base")
            return False

        del config.knowledge_bases[name]

        # 如果删除的是默认知识库，优先回退到 default，其次第一个非测试库（#584）
        if config.default == name:
            fallback = pick_fallback_default(list(config.knowledge_bases.keys()), name)
            if fallback is not None:
                config.default = fallback

        self._config = config
        return self._save()

    def set_default(self, name: str) -> bool:
        """设置默认知识库（拒绝将只读挂载库设为默认库，#536）"""
        config = self._load()

        if name not in config.knowledge_bases:
            logger.warning(f"Knowledge base '{name}' not found")
            return False

        if config.knowledge_bases[name].readonly:
            logger.warning(f"Knowledge base '{name}' is mounted read-only and cannot be default")
            return False

        config.default = name

        # 更新最后使用时间
        config.knowledge_bases[name].last_used = datetime.now().isoformat()

        self._config = config
        return self._save()

    def rename_knowledge_base(self, old_name: str, new_name: str) -> bool:
        """重命名知识库"""
        config = self._load()

        if old_name not in config.knowledge_bases:
            logger.warning(f"Knowledge base '{old_name}' not found")
            return False

        if new_name in config.knowledge_bases:
            logger.warning(f"Knowledge base '{new_name}' already exists")
            return False

        kb = config.knowledge_bases[old_name]
        kb.name = new_name
        config.knowledge_bases[new_name] = kb
        del config.knowledge_bases[old_name]

        # 如果重命名的是默认知识库，更新默认设置
        if config.default == old_name:
            config.default = new_name

        self._config = config
        return self._save()

    def update_last_used(self, name: str) -> bool:
        """更新知识库最后使用时间（5分钟内不重复写入）"""
        config = self._load()

        if name in config.knowledge_bases:
            existing = config.knowledge_bases[name].last_used
            if existing:
                try:
                    last_time = datetime.fromisoformat(existing)
                    if last_time.tzinfo is not None:
                        last_time = last_time.replace(tzinfo=None)
                    elapsed = (datetime.now() - last_time).total_seconds()
                    if 0 <= elapsed < 300:
                        return True
                except (ValueError, TypeError) as e:
                    logger.warning(f"Invalid last_used format for '{name}': {e}")
            config.knowledge_bases[name].last_used = datetime.now().isoformat()
            self._config = config
            return self._save()

        return False

    def get_auto_summary_config(self) -> AutoSummaryConfig:
        """获取自动总结配置"""
        return self._load().auto_summary

    def update_auto_summary_config(self, **changes: Any) -> bool:
        """更新自动总结配置中的若干字段，未传入的字段保持原样"""
        config = self._load()
        current = asdict(config.auto_summary)
        current.update({k: v for k, v in changes.items() if k in current})
        config.auto_summary = AutoSummaryConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_fragment_capture_config(self) -> FragmentCaptureConfig:
        """获取碎片采集配置"""
        return self._load().fragment_capture

    def update_fragment_capture_config(self, **changes: Any) -> bool:
        """更新碎片采集配置中的若干字段，未传入的字段保持原样"""
        config = self._load()
        current = asdict(config.fragment_capture)
        current.update({k: v for k, v in changes.items() if k in current})
        config.fragment_capture = FragmentCaptureConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_backup_config(self) -> BackupConfig:
        """获取 KB 备份配置"""
        return self._load().backup

    def get_prompt_capture_config(self) -> PromptCaptureConfig:
        """获取 prompt 记录配置"""
        return self._load().prompt_capture

    def update_prompt_capture_config(self, **changes: Any) -> bool:
        """更新 prompt 记录配置中的若干字段，未传入的字段保持原样"""
        config = self._load()
        current = asdict(config.prompt_capture)
        current.update({k: v for k, v in changes.items() if k in current})
        config.prompt_capture = PromptCaptureConfig.from_dict(current)
        self._config = config
        return self._save()

    def update_backup_config(self, **changes: Any) -> bool:
        """更新备份配置中的若干字段，未传入的字段保持原样"""
        config = self._load()
        current = asdict(config.backup)
        current.update({k: v for k, v in changes.items() if k in current})
        config.backup = BackupConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_prompt_judge_config(self) -> PromptJudgeConfig:
        """获取 prompt 判断 runner 配置"""
        return self._load().prompt_judge

    def update_prompt_judge_config(self, **changes: Any) -> bool:
        """更新 prompt 判断配置中的若干字段，未传入的字段保持原样"""
        config = self._load()
        current = asdict(config.prompt_judge)
        current.update({k: v for k, v in changes.items() if k in current})
        config.prompt_judge = PromptJudgeConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_note_add_config(self) -> NoteAddConfig:
        """获取 add 防重配置"""
        return self._load().note_add

    def update_note_add_config(self, **changes: Any) -> bool:
        """更新 add 防重配置"""
        config = self._load()
        current = asdict(config.note_add)
        current.update({k: v for k, v in changes.items() if k in current})
        config.note_add = NoteAddConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_search_config(self) -> SearchConfig:
        """获取全局搜索配置（#534）"""
        return self._load().search

    def update_search_config(self, **changes: Any) -> bool:
        """更新全局搜索配置（#534）"""
        config = self._load()
        current = config.search.to_dict()
        current.update({k: v for k, v in changes.items() if k in current})
        config.search = SearchConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_git_sync_config(self) -> GitSyncConfig:
        """获取 daemon 定时 Git 同步配置（#702）"""
        return self._load().git_sync

    def update_git_sync_config(self, **changes: Any) -> bool:
        """更新 daemon 定时 Git 同步配置（#702），未传入字段保持原样。"""
        config = self._load()
        current = config.git_sync.to_dict()
        current.update({k: v for k, v in changes.items() if k in current})
        config.git_sync = GitSyncConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_auto_upgrade_config(self) -> AutoUpgradeConfig:
        """获取 daemon 后台自动升级配置（#747）"""
        return self._load().auto_upgrade

    def update_auto_upgrade_config(self, **changes: Any) -> bool:
        """更新 daemon 后台自动升级配置（#747），未传入字段保持原样。"""
        config = self._load()
        current = config.auto_upgrade.to_dict()
        current.update({k: v for k, v in changes.items() if k in current})
        config.auto_upgrade = AutoUpgradeConfig.from_dict(current)
        self._config = config
        return self._save()

    def get_similarity_config(self) -> SimilarityConfig:
        """获取 similarity S2 分位判重策略配置（#714）"""
        return self._load().similarity

    def update_similarity_config(self, **changes: Any) -> bool:
        """更新 similarity S2 分位判重策略配置（#714），未传入字段保持原样。"""
        config = self._load()
        current = config.similarity.to_dict()
        current.update({k: v for k, v in changes.items() if k in current})
        config.similarity = SimilarityConfig.from_dict(current)
        self._config = config
        return self._save()

    def set_kb_searchable(self, name: str, searchable: bool) -> bool:
        """设置指定知识库是否参与默认全库 / --all-kb 检索（#534）"""
        config = self._load()
        if name not in config.knowledge_bases:
            logger.warning(f"Knowledge base '{name}' not found")
            return False
        config.knowledge_bases[name].searchable = bool(searchable)
        self._config = config
        return self._save()


# 全局配置管理器实例
_global_config_manager: Optional[GlobalConfigManager] = None


def get_global_config_manager() -> GlobalConfigManager:
    """获取全局配置管理器实例"""
    global _global_config_manager
    if _global_config_manager is None:
        _global_config_manager = GlobalConfigManager()
    return _global_config_manager
