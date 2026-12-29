"""模型雷达可插拔发现源与受控轻量 HTTP 传输边界（#720 / Epic #723）。

顶层严格零重依赖（仅标准库 `urllib.request` + `yaml`）：
- 支持 HuggingFace Hub 机构白名单源、公开榜单/社区源（远程 JSON 或本地快照）与本地手工清单；
- 所有网络 I/O 均通过可注入的 `HttpGetFn` 抽象，便于离线单元测试 100% mock；
- 仅拉取 KB 级元数据与 `config.json`（严格字节上限 + 超时），绝不下载模型权重；
- `HF_TOKEN` 仅发送给 HF endpoint 同域请求，绝不泄露到第三方榜单 URL 或日志中。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

import yaml

from .radar_admission import extract_hf_model_metadata
from .radar_models import (
    DiscoveredCandidate,
    HFHubSourceConfig,
    LeaderboardSourceConfig,
    ManualCandidateSpec,
    SourceError,
    is_valid_model_id,
    normalize_revision_sha,
)

DEFAULT_HF_ENDPOINT = "https://huggingface.co"

# 各类轻量元数据响应体最大字节上限（防止异常大响应耗尽内存）
MAX_HF_LIST_BYTES = 10 * 1024 * 1024
MAX_HF_DETAIL_BYTES = 2 * 1024 * 1024
MAX_CONFIG_JSON_BYTES = 512 * 1024
MAX_LEADERBOARD_BYTES = 10 * 1024 * 1024

HttpGetFn = Callable[[str, Mapping[str, str], float, int], Tuple[int, bytes]]


def _validate_http_url(url: str, *, label: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{label} URL 仅允许 http/https 且必须含主机名: {url!r}")
    return cleaned


def resolve_hf_endpoint(config_endpoint: Optional[str] = None) -> str:
    """按优先级（配置 > 环境变量 HF_ENDPOINT > 默认 huggingface.co）解析 HF 接口基址。"""
    raw = config_endpoint or os.environ.get("HF_ENDPOINT", "").strip() or DEFAULT_HF_ENDPOINT
    return _validate_http_url(raw, label="HF endpoint")


def _hf_auth_headers() -> Dict[str, str]:
    """按需读取 HF_TOKEN / HUGGING_FACE_HUB_TOKEN（仅内存构造，绝不写日志）。"""
    token = (
        os.environ.get("HF_TOKEN", "").strip()
        or os.environ.get("HUGGING_FACE_HUB_TOKEN", "").strip()
    )
    headers = {
        "User-Agent": "jfox-model-radar/1.0",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _public_headers() -> Dict[str, str]:
    """第三方公开榜单请求头（绝不附带 HF_TOKEN）。"""
    return {
        "User-Agent": "jfox-model-radar/1.0",
        "Accept": "application/json",
    }


def _origin_key(url: str) -> Tuple[str, str, Optional[int]]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


class _CrossOriginSafeRedirectHandler(HTTPRedirectHandler):
    """3xx 重定向安全守卫：拒绝非 http/https 跳转，跨主机跳转自动剥离 Authorization 头。"""

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[Request]:
        parsed_new = urlparse(newurl)
        if parsed_new.scheme.lower() not in ("http", "https") or not parsed_new.netloc:
            raise URLError(f"拒绝重定向至非法协议目标: {newurl!r}")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        if _origin_key(req.full_url) != _origin_key(new_req.full_url):
            for header_dict in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(header_dict.keys()):
                    if key.lower() == "authorization":
                        header_dict.pop(key, None)
        return new_req


def default_http_get(
    url: str,
    headers: Mapping[str, str],
    timeout_seconds: float,
    max_bytes: int,
) -> Tuple[int, bytes]:
    """标准库 HTTP GET 实现（强制协议校验、跨主机剥离鉴权头、超时与最大响应字节上限）。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"非法 HTTP URL: {url!r}")

    req = Request(url, headers=dict(headers), method="GET")
    opener = build_opener(_CrossOriginSafeRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:  # noqa: S310
            status = int(getattr(resp, "status", 200))
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"响应体超过最大允许上限 ({max_bytes} bytes)")
            return status, data
    except HTTPError as exc:
        body = b""
        try:
            body = exc.read(min(max_bytes, 4096))
        except Exception:  # noqa: BLE001
            body = b""
        return int(exc.code), body
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"网络请求失败: {exc}") from exc


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _matches_hf_task_tags(
    pipeline_tag: Optional[str],
    tags: Sequence[str],
    required_tags: Sequence[str],
) -> bool:
    if not required_tags:
        return True
    req_set = {t.strip().lower() for t in required_tags if t.strip()}
    if not req_set:
        return True
    if pipeline_tag and pipeline_tag.lower() in req_set:
        return True
    tag_set = {t.lower() for t in tags}
    return bool(tag_set & req_set)


def discover_from_hf_hub(
    cfg: HFHubSourceConfig,
    *,
    timeout_seconds: float,
    http_get: HttpGetFn = default_http_get,
    now_utc: Optional[datetime] = None,
) -> Tuple[List[DiscoveredCandidate], List[SourceError]]:
    """按机构白名单与任务标签从 HF Hub REST API 发现近期新模型（单机构失败隔离降级）。"""
    if not cfg.enabled or not cfg.organizations:
        return [], []

    errors: List[SourceError] = []
    discovered: List[DiscoveredCandidate] = []
    try:
        endpoint = resolve_hf_endpoint(cfg.endpoint)
    except ValueError as exc:
        return [], [SourceError(source="hf_hub", error=str(exc))]

    headers = _hf_auth_headers()
    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=cfg.lookback_days) if cfg.lookback_days is not None else None

    for org in cfg.organizations:
        source_label = f"hf_hub:{org}"
        query = urlencode(
            {
                "author": org,
                "sort": "lastModified",
                "direction": "-1",
                "limit": str(cfg.limit_per_org),
                "full": "true",
            }
        )
        url = f"{endpoint}/api/models?{query}"
        try:
            status, body = http_get(url, headers, timeout_seconds, MAX_HF_LIST_BYTES)
        except Exception as exc:  # noqa: BLE001
            errors.append(SourceError(source=source_label, error=str(exc)))
            continue

        if status != 200:
            errors.append(
                SourceError(
                    source=source_label,
                    error=f"HF API 返回 HTTP {status}",
                    status_code=status,
                )
            )
            continue

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(SourceError(source=source_label, error=f"HF API JSON 解析失败: {exc}"))
            continue

        if not isinstance(payload, list):
            errors.append(SourceError(source=source_label, error="HF API 响应顶层非数组"))
            continue

        for raw_item in payload:
            if not isinstance(raw_item, Mapping):
                continue
            meta = extract_hf_model_metadata(raw_item)
            mid = meta["model_id"]
            if not is_valid_model_id(mid):
                continue
            if not _matches_hf_task_tags(meta["pipeline_tag"], meta["tags"], cfg.task_tags):
                continue
            if cutoff is not None:
                mod_dt = _parse_iso_datetime(meta["last_modified"])
                if mod_dt is not None and mod_dt < cutoff:
                    continue

            discovered.append(
                DiscoveredCandidate(
                    model_id=mid,
                    sources=(source_label,),
                    revision_sha=meta["revision_sha"],
                    license=meta["license"],
                    license_source=meta["license_source"],
                    gated=meta["gated"],
                    params_b=meta["params_b"],
                    params_source=meta["params_source"],
                    weight_gb=meta["weight_gb"],
                    pipeline_tag=meta["pipeline_tag"],
                    tags=meta["tags"],
                    last_modified=meta["last_modified"],
                )
            )

    return discovered, errors


def _parse_leaderboard_payload(
    source_name: str,
    payload: Any,
    *,
    top_n: Optional[int],
    min_score: Optional[float],
    languages: Sequence[str],
) -> List[DiscoveredCandidate]:
    """解析公开榜单 JSON/YAML 内容（纯函数，兼容列表或 models/results/data 映射）。"""
    items: Any
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, Mapping):
        for key in ("models", "results", "data", "entries"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
        else:
            raise ValueError(f"榜单 {source_name!r} 缺少列表字段 (models/results/data)")
    else:
        raise ValueError(f"榜单 {source_name!r} 顶层必须为列表或映射")

    req_langs = {x.strip().lower() for x in languages if x.strip()}
    results: List[DiscoveredCandidate] = []
    source_label = f"leaderboard:{source_name}"

    for idx, entry in enumerate(items, start=1):
        if isinstance(entry, str):
            mid = entry.strip()
            if not is_valid_model_id(mid):
                continue
            results.append(
                DiscoveredCandidate(
                    model_id=mid,
                    sources=(source_label,),
                    leaderboard_rank=idx,
                )
            )
            continue

        if not isinstance(entry, Mapping):
            continue
        mid_raw = entry.get("model_id") or entry.get("model_name") or entry.get("id")
        if not isinstance(mid_raw, str) or not is_valid_model_id(mid_raw.strip()):
            continue
        mid = mid_raw.strip()

        score_raw = entry.get("score")
        if score_raw is None:
            score_raw = entry.get("avg_score")
        score: Optional[float] = None
        if not isinstance(score_raw, bool) and isinstance(score_raw, (int, float)):
            score = float(score_raw)
        if min_score is not None and (score is None or score < min_score):
            continue

        if req_langs:
            raw_lang = entry.get("languages") or entry.get("language")
            entry_langs: set[str] = set()
            if isinstance(raw_lang, str) and raw_lang.strip():
                entry_langs.add(raw_lang.strip().lower())
            elif isinstance(raw_lang, list):
                entry_langs.update(
                    x.strip().lower() for x in raw_lang if isinstance(x, str) and x.strip()
                )
            if entry_langs and not (entry_langs & req_langs):
                continue

        rank_raw = entry.get("rank")
        rank = (
            rank_raw
            if isinstance(rank_raw, int) and not isinstance(rank_raw, bool) and rank_raw > 0
            else idx
        )
        lic_raw = entry.get("license")
        lic = lic_raw.strip().lower() if isinstance(lic_raw, str) and lic_raw.strip() else None
        rev_raw = entry.get("revision_sha") or entry.get("revision")
        rev = normalize_revision_sha(rev_raw if isinstance(rev_raw, str) else None)
        params_raw = entry.get("params_b")
        params_b = (
            float(params_raw)
            if not isinstance(params_raw, bool)
            and isinstance(params_raw, (int, float))
            and float(params_raw) > 0
            else None
        )

        results.append(
            DiscoveredCandidate(
                model_id=mid,
                sources=(source_label,),
                revision_sha=rev,
                license=lic,
                license_source="leaderboard" if lic else "unknown",
                params_b=params_b,
                params_source="leaderboard" if params_b is not None else "unknown",
                leaderboard_score=score,
                leaderboard_rank=rank,
            )
        )

    if top_n is not None:
        return results[:top_n]
    return results


def discover_from_leaderboard(
    cfg: LeaderboardSourceConfig,
    *,
    offline: bool,
    timeout_seconds: float,
    http_get: HttpGetFn = default_http_get,
) -> Tuple[List[DiscoveredCandidate], Optional[SourceError]]:
    """从单个公开榜单/社区源（本地文件或远程 HTTP JSON）发现候选模型。"""
    if not cfg.enabled:
        return [], None

    source_label = f"leaderboard:{cfg.name}"
    if cfg.path is not None:
        file_path = Path(cfg.path).expanduser()
        if not file_path.is_file():
            return [], SourceError(source=source_label, error=f"本地榜单文件不存在: {file_path}")
        try:
            text = file_path.read_text(encoding="utf-8")
            payload = (
                json.loads(text) if file_path.suffix.lower() == ".json" else yaml.safe_load(text)
            )
            candidates = _parse_leaderboard_payload(
                cfg.name,
                payload,
                top_n=cfg.top_n,
                min_score=cfg.min_score,
                languages=cfg.languages,
            )
            return candidates, None
        except Exception as exc:  # noqa: BLE001
            return [], SourceError(source=source_label, error=f"读取本地榜单失败: {exc}")

    if cfg.url is None:
        return [], SourceError(source=source_label, error="榜单配置缺少 url 或 path")

    if offline:
        return [], SourceError(source=source_label, error="离线模式已跳过远程榜单源")

    try:
        safe_url = _validate_http_url(cfg.url, label=f"leaderboard:{cfg.name}")
        status, body = http_get(safe_url, _public_headers(), timeout_seconds, MAX_LEADERBOARD_BYTES)
    except Exception as exc:  # noqa: BLE001
        return [], SourceError(source=source_label, error=str(exc))

    if status != 200:
        return [], SourceError(
            source=source_label,
            error=f"远程榜单返回 HTTP {status}",
            status_code=status,
        )

    try:
        payload = json.loads(body.decode("utf-8"))
        candidates = _parse_leaderboard_payload(
            cfg.name,
            payload,
            top_n=cfg.top_n,
            min_score=cfg.min_score,
            languages=cfg.languages,
        )
        return candidates, None
    except Exception as exc:  # noqa: BLE001
        return [], SourceError(source=source_label, error=f"解析远程榜单失败: {exc}")


def candidates_from_manual_specs(
    specs: Sequence[ManualCandidateSpec],
    *,
    source_label: str = "manual",
) -> List[DiscoveredCandidate]:
    """将本地手工候选规格转换为 DiscoveredCandidate 列表（纯函数）。"""
    out: List[DiscoveredCandidate] = []
    for spec in specs:
        out.append(
            DiscoveredCandidate(
                model_id=spec.model_id,
                sources=(source_label,),
                revision_sha=normalize_revision_sha(spec.revision_sha),
                license=spec.license,
                license_source="manual_override" if spec.license else "unknown",
                gated=spec.gated,
                params_b=spec.params_b,
                params_source="manual_override" if spec.params_b is not None else "unknown",
                weight_gb=spec.weight_gb,
            )
        )
    return out


def merge_discovered_candidates(
    candidates: Sequence[DiscoveredCandidate],
) -> List[DiscoveredCandidate]:
    """按 model_id 合并多源候选并保留确定顺序（手工覆写 > HF 实时 > 榜单）。"""
    source_priority = {
        "manual_override": 4,
        "hf_card_data": 3,
        "hf_safetensors": 3,
        "hf_tags": 2,
        "leaderboard": 1,
        "name_heuristic": 1,
        "unknown": 0,
    }
    merged: Dict[str, DiscoveredCandidate] = {}
    order: List[str] = []

    for cand in candidates:
        mid = cand.model_id
        if mid not in merged:
            merged[mid] = cand
            order.append(mid)
            continue

        prev = merged[mid]
        combined_sources = tuple(dict.fromkeys((*prev.sources, *cand.sources)))

        # revision: 非 unknown 优先（manual 覆写优先于旧值）
        rev = prev.revision_sha
        if cand.revision_sha != "unknown" and (
            rev == "unknown" or any(s.startswith("manual") for s in cand.sources)
        ):
            rev = cand.revision_sha

        # license 按来源优先级合并
        if source_priority.get(cand.license_source, 0) > source_priority.get(
            prev.license_source, 0
        ):
            lic, lic_src = cand.license, cand.license_source
        else:
            lic, lic_src = prev.license, prev.license_source

        # params_b 按来源优先级合并
        if cand.params_b is not None and (
            prev.params_b is None
            or source_priority.get(cand.params_source, 0)
            > source_priority.get(prev.params_source, 0)
        ):
            params_b, params_src = cand.params_b, cand.params_source
        else:
            params_b, params_src = prev.params_b, prev.params_source

        gated = prev.gated if prev.gated is not None else cand.gated
        if cand.gated is True:
            gated = True

        weight_gb = prev.weight_gb if prev.weight_gb is not None else cand.weight_gb
        if cand.weight_gb is not None and any(s.startswith("manual") for s in cand.sources):
            weight_gb = cand.weight_gb

        merged[mid] = DiscoveredCandidate(
            model_id=mid,
            sources=combined_sources,
            revision_sha=rev,
            license=lic,
            license_source=lic_src,
            gated=gated,
            params_b=params_b,
            params_source=params_src,
            weight_gb=weight_gb,
            pipeline_tag=prev.pipeline_tag or cand.pipeline_tag,
            tags=tuple(dict.fromkeys((*prev.tags, *cand.tags))),
            last_modified=prev.last_modified or cand.last_modified,
            leaderboard_score=(
                prev.leaderboard_score
                if prev.leaderboard_score is not None
                else cand.leaderboard_score
            ),
            leaderboard_rank=(
                prev.leaderboard_rank
                if prev.leaderboard_rank is not None
                else cand.leaderboard_rank
            ),
            config_data=prev.config_data if prev.config_data is not None else cand.config_data,
            config_source=(
                prev.config_source if prev.config_data is not None else cand.config_source
            ),
            config_error=prev.config_error or cand.config_error,
            config_error_detail=prev.config_error_detail or cand.config_error_detail,
            warnings=tuple(dict.fromkeys((*prev.warnings, *cand.warnings))),
        )

    return [merged[mid] for mid in order]


def fetch_hf_model_detail(
    model_id: str,
    *,
    endpoint: str,
    timeout_seconds: float,
    http_get: HttpGetFn = default_http_get,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """拉取单模型轻量 HF API 详情（含 blobs 大小）；返回 (meta_dict, error_code, detail)。"""
    encoded_id = quote(model_id, safe="/")
    url = f"{endpoint}/api/models/{encoded_id}?blobs=true"
    req_headers = _hf_auth_headers()
    has_token = "Authorization" in req_headers
    try:
        status, body = http_get(url, req_headers, timeout_seconds, MAX_HF_DETAIL_BYTES)
    except Exception as exc:  # noqa: BLE001
        return None, "detail_fetch_failed", str(exc)

    if status == 401 and has_token:
        return None, "auth_failed", "HF 模型详情接口返回 HTTP 401（请检查 HF_TOKEN 是否失效或过期）"
    if status in (401, 403):
        return None, "gated_model", f"HF 模型详情接口返回 HTTP {status}（需要授权访问）"
    if status == 404:
        return None, "model_not_found", f"HF 仓库不存在（HTTP 404）: {model_id}"
    if status != 200:
        return None, "detail_fetch_failed", f"HF 模型详情接口返回 HTTP {status}"

    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, "detail_fetch_failed", f"HF 模型详情 JSON 解析失败: {exc}"
    if not isinstance(raw, Mapping):
        return None, "detail_fetch_failed", "HF 模型详情顶层非 JSON 对象"

    return extract_hf_model_metadata(raw), None, None


def fetch_hf_config_json(
    model_id: str,
    *,
    revision_sha: str,
    endpoint: str,
    timeout_seconds: float,
    http_get: HttpGetFn = default_http_get,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """仅拉取 KB 级 `config.json` 做架构兼容预检，绝不下载权重。"""
    encoded_id = quote(model_id, safe="/")
    rev = revision_sha if revision_sha and revision_sha != "unknown" else "main"
    encoded_rev = quote(rev, safe="")
    url = f"{endpoint}/{encoded_id}/resolve/{encoded_rev}/config.json"
    req_headers = _hf_auth_headers()
    has_token = "Authorization" in req_headers
    try:
        status, body = http_get(url, req_headers, timeout_seconds, MAX_CONFIG_JSON_BYTES)
    except Exception as exc:  # noqa: BLE001
        return None, "config_fetch_failed", f"拉取 config.json 超时或网络失败: {exc}"

    if status == 401 and has_token:
        return (
            None,
            "auth_failed",
            "访问 config.json 返回 HTTP 401（请检查 HF_TOKEN 是否失效或过期）",
        )
    if status in (401, 403):
        return None, "gated_model", f"访问 config.json 返回 HTTP {status}（门控或需授权）"
    if status == 404:
        return None, "missing_config_json", f"仓库 {model_id!r} 缺少顶层 config.json（HTTP 404）"
    if status != 200:
        return None, "config_fetch_failed", f"拉取 config.json 返回 HTTP {status}"

    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, "invalid_config", f"config.json JSON 损坏: {exc}"
    if not isinstance(data, dict):
        return None, "invalid_config", "config.json 顶层必须为 JSON 对象"
    return data, None, None


def _safe_cache_dirname(model_id: str) -> str:
    return model_id.replace("/", "--").replace("\\", "--").replace("..", "--")


def read_local_cached_config_json(
    model_id: str,
    *,
    local_models_root: Optional[Path] = None,
    hf_hub_cache_root: Optional[Path] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """只读探测本机已有缓存中的 `config.json`（用于 `--offline` 模式，绝不触发网络下载）。

    返回 `(config_dict, revision_sha_or_none, error_code_or_none)`。
    """
    safe = _safe_cache_dirname(model_id)
    local_root = local_models_root or (Path.home() / ".zettelkasten" / ".models")
    local_cfg = local_root / safe / "config.json"
    if local_cfg.is_file():
        try:
            data = json.loads(local_cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data, None, None
            return None, None, "invalid_config"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None, None, "invalid_config"

    hf_root = hf_hub_cache_root
    if hf_root is None:
        env_hf_cache = os.environ.get("HF_HUB_CACHE", "").strip()
        env_hf_home = os.environ.get("HF_HOME", "").strip()
        if env_hf_cache:
            hf_root = Path(env_hf_cache).expanduser()
        elif env_hf_home:
            hf_root = Path(env_hf_home).expanduser() / "hub"
        else:
            hf_root = Path.home() / ".cache" / "huggingface" / "hub"

    repo_dir = hf_root / f"models--{safe}"
    snapshots_dir = repo_dir / "snapshots"
    if snapshots_dir.is_dir():
        # 优先按 refs/main 定位当前快照 revision
        ref_main = repo_dir / "refs" / "main"
        preferred_revs: List[str] = []
        if ref_main.is_file():
            try:
                rev_txt = ref_main.read_text(encoding="utf-8").strip()
                if rev_txt:
                    preferred_revs.append(rev_txt)
            except OSError:
                pass
        try:
            for child in sorted(snapshots_dir.iterdir(), reverse=True):
                if child.is_dir() and child.name not in preferred_revs:
                    preferred_revs.append(child.name)
        except OSError:
            pass

        for rev in preferred_revs:
            cfg_path = snapshots_dir / rev / "config.json"
            if cfg_path.is_file():
                try:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data, rev, None
                    return None, rev, "invalid_config"
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    return None, rev, "invalid_config"

    return None, None, None


__all__ = [
    "DEFAULT_HF_ENDPOINT",
    "HttpGetFn",
    "MAX_CONFIG_JSON_BYTES",
    "MAX_HF_DETAIL_BYTES",
    "MAX_HF_LIST_BYTES",
    "MAX_LEADERBOARD_BYTES",
    "candidates_from_manual_specs",
    "default_http_get",
    "discover_from_hf_hub",
    "discover_from_leaderboard",
    "fetch_hf_config_json",
    "fetch_hf_model_detail",
    "merge_discovered_candidates",
    "read_local_cached_config_json",
    "resolve_hf_endpoint",
]
