"""模型下载器 - 支持内网自动降级下载与多分片权重兼容"""

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Tuple
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import urlopen

logger = logging.getLogger(__name__)

# 重试超时（秒）
_TIMEOUT_HF_HUB = 60
_TIMEOUT_CURL = 120

# 默认镜像站
_DEFAULT_MIRROR = "https://modelscope.cn"

# 本地模型目录
_LOCAL_MODEL_DIR = Path.home() / ".zettelkasten" / ".models"

# ModelScope API 模板
_MODELSCOPE_API_TEMPLATE = (
    "{mirror}/api/v1/models/{model_id}/repo" "?FilePath={file_path}&Revision=master"
)

# 权重文件候选列表（按优先级排序：safetensors 优先，PyTorch 回退）
_WEIGHT_FILE_CANDIDATES = [
    "model.safetensors",
    "pytorch_model.bin",
]

# 多分片 safetensors 索引文件（单文件权重均缺失时的回退方案）
_SAFETENSORS_INDEX_FILE = "model.safetensors.index.json"


def _safe_model_name(model_name: str) -> str:
    """将模型名转换为安全的目录名，防止路径遍历"""
    return model_name.replace("/", "--").replace("\\", "--").replace("..", "--")


def _get_local_model_path_for_name(model_name: str) -> Path:
    """获取指定模型名的本地目录路径"""
    return _LOCAL_MODEL_DIR / _safe_model_name(model_name)


# 非权重必需文件列表
_REQUIRED_FILES = [
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
]

# 可选适配元文件列表（缺失不阻断下载；modules.json 由原子子模块下载器单独处理，严禁裸下）
_OPTIONAL_ADAPTER_FILES = [
    "config_sentence_transformers.json",
]

# SBERT 架构清单文件（仅在所有引用的子模块文件全部就绪后才原子落盘）
_SBERT_MODULES_FILE = "modules.json"


def _is_modelscope_error_payload(path: Path) -> bool:
    """检测 ModelScope API 以 HTTP 200 返回的 JSON 错误响应（如 {"Code":..., "Success":false}）。"""
    try:
        size = path.stat().st_size
        if size == 0 or size > 4096:
            return False
        head = path.read_bytes()
        if not head.lstrip().startswith(b"{"):
            return False
        data = json.loads(head.decode("utf-8"))
        return isinstance(data, dict) and data.get("Success") is False and "Code" in data
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False


def _is_safe_path_component(name: str) -> bool:
    """校验单级文件名/子目录名安全，阻断路径遍历、Windows 盘符与 NUL 字节。"""
    if not name or name in (".", ".."):
        return False
    if any(ch in name for ch in ("/", "\\", ":", "\x00")):
        return False
    if ".." in name:
        return False
    return True


def parse_sbert_modules(modules_data: Any) -> List[Tuple[str, str]]:
    """解析 SentenceTransformers modules.json，返回安全的非空子模块 (sub_path, module_type) 列表。

    拒绝非列表结构及包含路径遍历（.. / 绝对路径 / 反斜杠 / Windows 盘符 / NUL）的子路径。
    """
    if not isinstance(modules_data, list) or not modules_data:
        raise ValueError("modules.json must be a non-empty JSON array")

    submodules: List[Tuple[str, str]] = []
    for entry in modules_data:
        if not isinstance(entry, Mapping):
            raise ValueError("modules.json entry must be an object")
        raw_path = entry.get("path", "")
        raw_type = entry.get("type", "")
        if not isinstance(raw_path, str) or not isinstance(raw_type, str) or not raw_type.strip():
            raise ValueError(f"invalid modules.json entry: {entry!r}")
        sub = raw_path.strip()
        if not sub:
            continue
        if not _is_safe_path_component(sub):
            raise ValueError(f"unsafe submodule path in modules.json: {sub!r}")
        submodules.append((sub, raw_type.strip()))
    return submodules


def parse_safetensors_index(index_data: Mapping[str, Any]) -> List[str]:
    """解析 model.safetensors.index.json，返回去重排序后的安全分片文件名列表。

    拒绝非字典结构、空 weight_map 以及包含路径遍历、Windows 盘符或 NUL 字节的条目。
    """
    if not isinstance(index_data, Mapping):
        raise ValueError("safetensors index must be a JSON object")
    weight_map = index_data.get("weight_map")
    if not isinstance(weight_map, Mapping) or not weight_map:
        raise ValueError("safetensors index missing non-empty 'weight_map'")

    shards: set[str] = set()
    for raw_name in weight_map.values():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"invalid shard filename in weight_map: {raw_name!r}")
        name = raw_name.strip()
        if not _is_safe_path_component(name):
            raise ValueError(f"unsafe shard filename in weight_map: {name!r}")
        shards.add(name)

    return sorted(shards)


def has_valid_model_weights(model_dir: Path) -> bool:
    """检查模型目录是否包含完整权重（单文件权重或完整分片 safetensors）。

    仅校验权重，不要求 config.json（调用方按需额外校验 config.json）。
    """
    if not model_dir.is_dir():
        return False

    for candidate in _WEIGHT_FILE_CANDIDATES:
        weight_path = model_dir / candidate
        try:
            if weight_path.is_file() and weight_path.stat().st_size > 0:
                return True
        except OSError:
            continue

    index_path = model_dir / _SAFETENSORS_INDEX_FILE
    if index_path.is_file():
        try:
            index_data = json.loads(index_path.read_text(encoding="utf-8"))
            shards = parse_safetensors_index(index_data)
            return bool(shards) and all(
                (model_dir / shard).is_file() and (model_dir / shard).stat().st_size > 0
                for shard in shards
            )
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            return False

    return False


def has_complete_sbert_modules(model_dir: Path) -> bool:
    """检查模型目录是否包含完整有效的 SBERT modules.json 及全部引用的子模块文件（#731）。

    校验：
    - ``modules.json`` 存在且可通过 ``parse_sbert_modules`` 安全解析；
    - 所有 ``Pooling`` 子目录含 ``config.json``；
    - 所有 ``Dense`` 子目录含 ``config.json`` 及非空权重文件；
    - ``Normalize`` 无需额外文件。
    """
    if not model_dir.is_dir():
        return False
    modules_path = model_dir / _SBERT_MODULES_FILE
    if not modules_path.is_file():
        return False
    try:
        modules_data = json.loads(modules_path.read_text(encoding="utf-8"))
        submodules = parse_sbert_modules(modules_data)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return False

    for sub_path, mod_type in submodules:
        if mod_type.endswith(".Normalize"):
            continue
        sub_dir = model_dir / sub_path
        if mod_type.endswith(".Pooling"):
            if not (sub_dir / "config.json").is_file():
                return False
        elif mod_type.endswith(".Dense"):
            if not (sub_dir / "config.json").is_file():
                return False
            has_dense_weight = False
            for weight_name in _WEIGHT_FILE_CANDIDATES:
                weight_path = sub_dir / weight_name
                try:
                    if weight_path.is_file() and weight_path.stat().st_size > 0:
                        has_dense_weight = True
                        break
                except OSError:
                    continue
            if not has_dense_weight:
                return False
        else:
            return False
    return True


def _resolve_hf_hub_cache_dir(hub_cache: Optional[Path] = None) -> Path:
    """解析 HuggingFace Hub 缓存目录（不强制要求已安装 huggingface_hub）。

    优先级：显式参数 > HF_HUB_CACHE > HUGGINGFACE_HUB_CACHE > HF_HOME/hub
    > huggingface_hub.constants > ~/.cache/huggingface/hub。
    """
    if hub_cache is not None:
        return hub_cache
    env_hub = (
        os.environ.get("HF_HUB_CACHE", "").strip()
        or os.environ.get("HUGGINGFACE_HUB_CACHE", "").strip()
    )
    if env_hub:
        return Path(env_hub).expanduser()
    env_home = os.environ.get("HF_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser() / "hub"
    try:
        import huggingface_hub.constants

        return Path(
            getattr(
                huggingface_hub.constants,
                "HF_HUB_CACHE",
                huggingface_hub.constants.HUGGINGFACE_HUB_CACHE,
            )
        )
    except ImportError:
        return Path.home() / ".cache" / "huggingface" / "hub"


def find_hf_hub_snapshot_dir(model_name: str, hub_cache: Optional[Path] = None) -> Optional[Path]:
    """定位模型在 HuggingFace Hub 缓存中的 snapshot 目录（只读探测用）。

    优先选择同时具备有效权重与完整 SBERT modules.json 的快照（``refs/main`` 指向的
    revision 最优先）；若缓存中不存在完整 SBERT 快照，再回退到 ``refs/main`` 指向的
    有效快照，或按修改时间倒序选择含有效权重（或含 ``config.json``）的目录。
    """
    cache_root = _resolve_hf_hub_cache_dir(hub_cache)
    model_cache = cache_root / f"models--{_safe_model_name(model_name)}"
    snapshots_dir = model_cache / "snapshots"
    if not snapshots_dir.is_dir():
        return None

    ref_main_fallback: Optional[Path] = None
    ref_main = model_cache / "refs" / "main"
    if ref_main.is_file():
        try:
            rev = ref_main.read_text(encoding="utf-8").strip()
            if _is_safe_path_component(rev):
                cand = snapshots_dir / rev
                if cand.is_dir():
                    if has_valid_model_weights(cand) and has_complete_sbert_modules(cand):
                        return cand
                    if has_valid_model_weights(cand) or (cand / "config.json").is_file():
                        ref_main_fallback = cand
        except OSError:
            pass

    try:
        subdirs = [d for d in snapshots_dir.iterdir() if d.is_dir()]
        subdirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
    except OSError:
        return ref_main_fallback

    for d in subdirs:
        if has_valid_model_weights(d) and has_complete_sbert_modules(d):
            return d
    if ref_main_fallback is not None:
        return ref_main_fallback
    for d in subdirs:
        if has_valid_model_weights(d):
            return d
    for d in subdirs:
        if (d / "config.json").is_file():
            return d
    return None


class ModelDownloader:
    """模型下载器，支持全自动降级重试链（兼容单文件与多分片 safetensors 权重）"""

    def __init__(self, model_name: str):
        self.model_name = model_name
        self._hf_hub_cache = self._get_hf_hub_cache()
        safe_name = _safe_model_name(model_name)
        self._model_cache = self._hf_hub_cache / f"models--{safe_name}"

    def _get_hf_hub_cache(self) -> Path:
        """获取 HuggingFace Hub 缓存目录"""
        return _resolve_hf_hub_cache_dir()

    def ensure_cached(self) -> bool:
        """
        确保模型已缓存。按重试链逐层降级。
        返回 True 表示成功（无论哪一步成功）。
        """
        if self._check_cached():
            logger.info(f"模型已缓存: {self.model_name}")
            return True

        logger.info(f"缓存未命中: {self.model_name}，开始下载")

        # Step 1: 正常下载
        logger.info("步骤 1: 使用 huggingface_hub 正常下载...")
        if self._try_hf_hub_download():
            logger.info("步骤 1 成功，模型已缓存")
            return True
        logger.warning("步骤 1 失败，进入步骤 2")

        # Step 2: ModelScope HTTP 下载
        logger.info("步骤 2: 使用 ModelScope HTTP 下载...")
        if self._try_modelscope_http():
            logger.info("步骤 2 成功，模型已缓存")
            return True
        logger.warning("步骤 2 失败，进入步骤 3")

        # Step 3: curl 子进程下载
        logger.info("步骤 3: 使用 curl 从 ModelScope 下载...")
        if self._try_curl_download():
            logger.info("步骤 3 成功，模型已缓存")
            return True
        logger.error("步骤 3 失败，所有自动方式均已尝试")

        return False

    def _check_cached(self) -> bool:
        """检查模型是否已缓存（HF Hub 缓存或本地目录）"""
        # 优先检查 HF Hub 缓存（现有用户）
        if self._check_hf_hub_cached():
            return True
        # 再检查本地模型目录（ModelScope 下载）
        local_path = self._get_local_model_path()
        if local_path.exists():
            if has_valid_model_weights(local_path) and (local_path / "config.json").is_file():
                return True
        return False

    def _check_hf_hub_cached(self) -> bool:
        """检查模型是否已在 HuggingFace 缓存目录中存在有效权重"""
        if not self._model_cache.exists():
            return False
        snapshots_dir = self._model_cache / "snapshots"
        if not snapshots_dir.exists():
            return False
        try:
            for snapshot in snapshots_dir.iterdir():
                if snapshot.is_dir() and has_valid_model_weights(snapshot):
                    return True
        except OSError:
            logger.warning(f"无法遍历缓存目录: {snapshots_dir}")
            return False
        return False

    def _get_local_model_path(self) -> Path:
        """获取本地模型目录路径"""
        return _get_local_model_path_for_name(self.model_name)

    def _try_hf_hub_download(self) -> bool:
        """
        使用 huggingface_hub 直接下载模型（单文件权重优先，失败后回退多分片 safetensors）。
        """
        try:
            from huggingface_hub import hf_hub_download

            # 按优先级尝试下载单文件权重
            weight_downloaded = False
            for candidate in _WEIGHT_FILE_CANDIDATES:
                try:
                    hf_hub_download(
                        repo_id=self.model_name,
                        filename=candidate,
                        cache_dir=str(self._hf_hub_cache),
                        local_files_only=False,
                    )
                    weight_downloaded = True
                    logger.debug(f"权重文件 {candidate} 下载成功")
                    break
                except Exception as e:
                    logger.warning(f"权重文件 {candidate} 尝试失败 ({e})，尝试下一个")
                    continue

            # 单文件权重均缺失时，回退尝试多分片 safetensors
            if not weight_downloaded:
                try:
                    index_file = hf_hub_download(
                        repo_id=self.model_name,
                        filename=_SAFETENSORS_INDEX_FILE,
                        cache_dir=str(self._hf_hub_cache),
                        local_files_only=False,
                    )
                    index_data = json.loads(Path(index_file).read_text(encoding="utf-8"))
                    shards = parse_safetensors_index(index_data)
                    for shard in shards:
                        hf_hub_download(
                            repo_id=self.model_name,
                            filename=shard,
                            cache_dir=str(self._hf_hub_cache),
                            local_files_only=False,
                        )
                    weight_downloaded = True
                    logger.debug(f"多分片权重下载成功 ({len(shards)} 个分片)")
                except Exception as e:
                    logger.warning(f"多分片权重回退尝试失败 ({e})")

            if not weight_downloaded:
                logger.warning("所有权重文件候选均下载失败")
                return False

            # 尝试下载其他必要文件（不失败；捕获 Exception 兼容 EntryNotFoundError）
            for fname in _REQUIRED_FILES:
                try:
                    hf_hub_download(
                        repo_id=self.model_name,
                        filename=fname,
                        cache_dir=str(self._hf_hub_cache),
                        local_files_only=False,
                    )
                except Exception:
                    pass  # 非核心文件，缺失不影响基本功能

            # 尽力下载可选适配元文件（如 config_sentence_transformers.json）
            for fname in _OPTIONAL_ADAPTER_FILES:
                try:
                    hf_hub_download(
                        repo_id=self.model_name,
                        filename=fname,
                        cache_dir=str(self._hf_hub_cache),
                        local_files_only=False,
                    )
                except Exception as e:
                    logger.debug(f"可选适配文件 {fname} 未找到或跳过: {e}")

            # 尽力下载 SBERT modules.json 及其引用的子模块配置（如 1_Pooling/config.json）
            self._try_hf_hub_sbert_modules(hf_hub_download)

            return True
        except Exception as e:
            logger.warning(f"huggingface_hub 下载失败: {e}")
            return False

    def _try_hf_hub_sbert_modules(self, hf_hub_download: Callable[..., str]) -> None:
        """在 HF Hub 缓存中原子补齐 modules.json 及引用的子模块文件；任一必需子模块失败则回滚移除裸 modules.json。"""
        modules_file: Optional[Path] = None
        try:
            downloaded = hf_hub_download(
                repo_id=self.model_name,
                filename=_SBERT_MODULES_FILE,
                cache_dir=str(self._hf_hub_cache),
                local_files_only=False,
            )
            modules_file = Path(downloaded)
            modules_data = json.loads(modules_file.read_text(encoding="utf-8"))
            for sub_path, mod_type in parse_sbert_modules(modules_data):
                if mod_type.endswith(".Normalize"):
                    continue
                if mod_type.endswith(".Pooling"):
                    hf_hub_download(
                        repo_id=self.model_name,
                        filename=f"{sub_path}/config.json",
                        cache_dir=str(self._hf_hub_cache),
                        local_files_only=False,
                    )
                elif mod_type.endswith(".Dense"):
                    hf_hub_download(
                        repo_id=self.model_name,
                        filename=f"{sub_path}/config.json",
                        cache_dir=str(self._hf_hub_cache),
                        local_files_only=False,
                    )
                    dense_ok = False
                    for w in _WEIGHT_FILE_CANDIDATES:
                        try:
                            hf_hub_download(
                                repo_id=self.model_name,
                                filename=f"{sub_path}/{w}",
                                cache_dir=str(self._hf_hub_cache),
                                local_files_only=False,
                            )
                            dense_ok = True
                            break
                        except Exception:
                            continue
                    if not dense_ok:
                        raise RuntimeError(f"missing weight in {sub_path}")
                else:
                    raise RuntimeError(f"unsupported SBERT submodule type: {mod_type}")
        except Exception as e:
            logger.debug(f"HF Hub SBERT 子模块文件未完整补齐，已回滚 modules.json: {e}")
            if modules_file is not None:
                try:
                    modules_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def _download_sbert_modules_local(
        self,
        local_path: Path,
        download_to: Callable[[str, Path], bool],
    ) -> bool:
        """原子下载 modules.json 及其全部引用的子模块文件；任一必需子模块失败则回滚删掉 modules.json。

        这样既保证 Qwen3/Harrier 等 last-token pooling 模型能以原生 SBERT 管道加载
        （保留 1_Pooling/config.json、2_Normalize 与 config_sentence_transformers.json prompts），
        又彻底避免裸 modules.json 导致 SentenceTransformer 加载崩溃。
        """
        tmp_modules = local_path / f".{_SBERT_MODULES_FILE}.tmp"
        created_dirs: List[Path] = []
        try:
            if not download_to(_SBERT_MODULES_FILE, tmp_modules):
                return False
            modules_data = json.loads(tmp_modules.read_text(encoding="utf-8"))
            submodules = parse_sbert_modules(modules_data)

            for sub_path, mod_type in submodules:
                if mod_type.endswith(".Normalize"):
                    continue
                sub_dir = local_path / sub_path
                existed = sub_dir.exists()
                sub_dir.mkdir(parents=True, exist_ok=True)
                if not existed:
                    created_dirs.append(sub_dir)

                if mod_type.endswith(".Pooling"):
                    if not download_to(f"{sub_path}/config.json", sub_dir / "config.json"):
                        raise RuntimeError(f"missing {sub_path}/config.json")
                elif mod_type.endswith(".Dense"):
                    if not download_to(f"{sub_path}/config.json", sub_dir / "config.json"):
                        raise RuntimeError(f"missing {sub_path}/config.json")
                    dense_ok = any(
                        download_to(f"{sub_path}/{w}", sub_dir / w) for w in _WEIGHT_FILE_CANDIDATES
                    )
                    if not dense_ok:
                        raise RuntimeError(f"missing weight in {sub_path}")
                else:
                    raise RuntimeError(f"unsupported SBERT submodule type: {mod_type}")

            tmp_modules.replace(local_path / _SBERT_MODULES_FILE)
            return True
        except Exception as e:
            logger.debug(f"SBERT modules.json 原子下载未完成，已回滚: {e}")
            tmp_modules.unlink(missing_ok=True)
            (local_path / _SBERT_MODULES_FILE).unlink(missing_ok=True)
            for d in created_dirs:
                shutil.rmtree(d, ignore_errors=True)
            return False

    def repair_local_sbert_modules(self) -> bool:
        """为已有权重但缺完整 SBERT modules.json 的遗留本地目录尽力原子补齐子模块文件（#731）。

        按 ModelScope HTTP -> curl 顺序尝试补齐；失败由 ``_download_sbert_modules_local``
        原子回滚，不破坏既有权重与 ``config.json``。
        """
        local_path = self._get_local_model_path()
        if not (
            local_path.is_dir()
            and has_valid_model_weights(local_path)
            and (local_path / "config.json").is_file()
        ):
            return False
        if has_complete_sbert_modules(local_path):
            return True

        mirror = os.environ.get("JFOX_MODEL_MIRROR", _DEFAULT_MIRROR).rstrip("/")
        if self._download_sbert_modules_local(
            local_path,
            lambda remote_name, target_path: self._download_modelscope_file_http(
                mirror, local_path, remote_name, dest_override=target_path
            ),
        ):
            return has_complete_sbert_modules(local_path)

        if shutil.which("curl") and self._download_sbert_modules_local(
            local_path,
            lambda remote_name, target_path: self._download_modelscope_file_curl(
                mirror, local_path, remote_name, dest_override=target_path
            ),
        ):
            return has_complete_sbert_modules(local_path)

        return False

    def _download_modelscope_file_http(
        self, mirror: str, local_path: Path, filename: str, dest_override: Optional[Path] = None
    ) -> bool:
        """通过 urllib.request 从 ModelScope 原子下载单个文件。"""
        url = _MODELSCOPE_API_TEMPLATE.format(
            mirror=mirror,
            model_id=quote(self.model_name, safe=""),
            file_path=quote(filename, safe=""),
        )
        dest = dest_override if dest_override is not None else local_path / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.parent / f".{dest.name}.tmp"
        try:
            with urlopen(url, timeout=60) as resp:
                with open(tmp_dest, "wb") as f:
                    shutil.copyfileobj(resp, f)
            if (
                tmp_dest.exists()
                and tmp_dest.stat().st_size > 0
                and not _is_modelscope_error_payload(tmp_dest)
            ):
                tmp_dest.replace(dest)
                return True
            logger.warning(f"{filename} 下载后为空或为镜像错误响应，跳过")
            tmp_dest.unlink(missing_ok=True)
            return False
        except (OSError, URLError, ValueError) as e:
            logger.warning(f"{filename} 下载失败 ({e})")
            tmp_dest.unlink(missing_ok=True)
            return False

    def _try_modelscope_http(self) -> bool:
        """
        使用 urllib.request 从 ModelScope HTTP 下载模型文件到本地目录。
        """
        mirror = os.environ.get("JFOX_MODEL_MIRROR", _DEFAULT_MIRROR).rstrip("/")
        local_path = self._get_local_model_path()
        try:
            local_path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.error(f"无法创建模型目录 {local_path}: {e}")
            return False

        # 按优先级尝试下载单文件权重
        weight_downloaded = False
        for candidate in _WEIGHT_FILE_CANDIDATES:
            logger.info(f"试用权重文件 {candidate}...")
            if self._download_modelscope_file_http(mirror, local_path, candidate):
                logger.info(f"权重文件 {candidate} 下载成功")
                weight_downloaded = True
                break

        # 单文件失败时尝试多分片 safetensors
        if not weight_downloaded:
            logger.info(f"单文件权重未命中，尝试多分片索引 {_SAFETENSORS_INDEX_FILE}...")
            if self._download_modelscope_file_http(mirror, local_path, _SAFETENSORS_INDEX_FILE):
                try:
                    index_data = json.loads(
                        (local_path / _SAFETENSORS_INDEX_FILE).read_text(encoding="utf-8")
                    )
                    shards = parse_safetensors_index(index_data)
                    all_ok = True
                    for shard in shards:
                        if not self._download_modelscope_file_http(mirror, local_path, shard):
                            all_ok = False
                            break
                    weight_downloaded = all_ok
                except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as e:
                    logger.warning(f"解析分片索引失败: {e}")

        if not weight_downloaded:
            logger.warning("所有权重文件候选均下载失败")
            self._cleanup_partial(local_path)
            return False

        # 下载其他必需文件与可选适配元文件
        for fname in _REQUIRED_FILES + _OPTIONAL_ADAPTER_FILES:
            self._download_modelscope_file_http(mirror, local_path, fname)

        # 验证 config.json 存在（SentenceTransformer 必需）
        if not (local_path / "config.json").exists():
            logger.error("config.json 下载失败，模型不完整")
            self._cleanup_partial(local_path)
            return False

        # 原子补齐 SBERT modules.json 及引用的子模块配置（失败回滚，不影响基本加载）
        self._download_sbert_modules_local(
            local_path,
            lambda remote_name, target_path: self._download_modelscope_file_http(
                mirror, local_path, remote_name, dest_override=target_path
            ),
        )

        return True

    def _download_modelscope_file_curl(
        self, mirror: str, local_path: Path, filename: str, dest_override: Optional[Path] = None
    ) -> bool:
        """通过 curl 子进程从 ModelScope 原子下载单个文件。"""
        url = _MODELSCOPE_API_TEMPLATE.format(
            mirror=mirror,
            model_id=quote(self.model_name, safe=""),
            file_path=quote(filename, safe=""),
        )
        dest = dest_override if dest_override is not None else local_path / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.parent / f".{dest.name}.tmp"
        try:
            result = subprocess.run(
                [
                    "curl",
                    "-L",
                    "-f",
                    "-s",
                    "-S",
                    "--connect-timeout",
                    "10",
                    "--max-time",
                    str(_TIMEOUT_CURL),
                    "-o",
                    str(tmp_dest),
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_CURL + 5,
            )
            if (
                result.returncode == 0
                and tmp_dest.exists()
                and tmp_dest.stat().st_size > 0
                and not _is_modelscope_error_payload(tmp_dest)
            ):
                tmp_dest.replace(dest)
                return True
            logger.warning(f"{filename} 下载失败、为空或为镜像错误响应，跳过")
            tmp_dest.unlink(missing_ok=True)
            return False
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning(f"{filename} 下载异常: {e}")
            tmp_dest.unlink(missing_ok=True)
            return False

    def _try_curl_download(self) -> bool:
        """
        使用 curl 子进程从 ModelScope API 下载模型文件到本地目录。
        """
        if not shutil.which("curl"):
            logger.warning("系统未安装 curl，跳过步骤 3")
            return False

        mirror = os.environ.get("JFOX_MODEL_MIRROR", _DEFAULT_MIRROR).rstrip("/")
        local_path = self._get_local_model_path()
        try:
            local_path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.error(f"无法创建模型目录 {local_path}: {e}")
            return False

        # 按优先级尝试下载单文件权重
        weight_downloaded = False
        for candidate in _WEIGHT_FILE_CANDIDATES:
            logger.info(f"试用权重文件 {candidate}...")
            if self._download_modelscope_file_curl(mirror, local_path, candidate):
                weight_downloaded = True
                break

        # 单文件失败时尝试多分片 safetensors
        if not weight_downloaded:
            logger.info(f"单文件权重未命中，尝试多分片索引 {_SAFETENSORS_INDEX_FILE}...")
            if self._download_modelscope_file_curl(mirror, local_path, _SAFETENSORS_INDEX_FILE):
                try:
                    index_data = json.loads(
                        (local_path / _SAFETENSORS_INDEX_FILE).read_text(encoding="utf-8")
                    )
                    shards = parse_safetensors_index(index_data)
                    all_ok = True
                    for shard in shards:
                        if not self._download_modelscope_file_curl(mirror, local_path, shard):
                            all_ok = False
                            break
                    weight_downloaded = all_ok
                except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as e:
                    logger.warning(f"解析分片索引失败: {e}")

        if not weight_downloaded:
            logger.error("所有权重文件候选下载失败，步骤 3 未完成")
            self._cleanup_partial(local_path)
            return False

        # 下载非权重必需文件与可选适配元文件
        for fname in _REQUIRED_FILES + _OPTIONAL_ADAPTER_FILES:
            logger.info(f"下载 {fname}...")
            self._download_modelscope_file_curl(mirror, local_path, fname)

        # 验证 config.json 存在
        if not (local_path / "config.json").exists():
            logger.error("config.json 下载失败，模型不完整")
            self._cleanup_partial(local_path)
            return False

        # 原子补齐 SBERT modules.json 及引用的子模块配置（失败回滚，不影响基本加载）
        self._download_sbert_modules_local(
            local_path,
            lambda remote_name, target_path: self._download_modelscope_file_curl(
                mirror, local_path, remote_name, dest_override=target_path
            ),
        )

        return True

    def _cleanup_partial(self, local_path: Path):
        """下载失败时清理残留文件（含分片索引、已落盘分片、SBERT 子模块、可选元文件与临时文件）和空目录"""
        try:
            modules_path = local_path / _SBERT_MODULES_FILE
            if modules_path.is_file():
                try:
                    modules_data = json.loads(modules_path.read_text(encoding="utf-8"))
                    for sub_path, _ in parse_sbert_modules(modules_data):
                        shutil.rmtree(local_path / sub_path, ignore_errors=True)
                except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
                    pass
                modules_path.unlink(missing_ok=True)
            index_path = local_path / _SAFETENSORS_INDEX_FILE
            if index_path.is_file():
                try:
                    index_data = json.loads(index_path.read_text(encoding="utf-8"))
                    for shard in parse_safetensors_index(index_data):
                        (local_path / shard).unlink(missing_ok=True)
                except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
                    pass
                index_path.unlink(missing_ok=True)
            for shard_file in local_path.glob("model-*-of-*.safetensors"):
                shard_file.unlink(missing_ok=True)
            # 清理已下载的单文件权重、必需文件与可选适配文件
            for candidate in _WEIGHT_FILE_CANDIDATES:
                (local_path / candidate).unlink(missing_ok=True)
            for fname in _REQUIRED_FILES + _OPTIONAL_ADAPTER_FILES:
                (local_path / fname).unlink(missing_ok=True)
            # 清理临时文件
            for tmp in local_path.glob(".*.tmp"):
                tmp.unlink(missing_ok=True)
            # 如果目录为空则删除
            if local_path.exists() and not any(local_path.iterdir()):
                local_path.rmdir()
        except OSError:
            pass

    def get_manual_instructions(self) -> str:
        """获取手动下载说明"""
        mirror = os.environ.get("JFOX_MODEL_MIRROR", _DEFAULT_MIRROR).rstrip("/")
        candidates = " / ".join(_WEIGHT_FILE_CANDIDATES)
        local_path = self._get_local_model_path()
        return (
            f"自动下载失败。请手动下载模型:\n"
            f"  1. 访问 {mirror}/models/{self.model_name}\n"
            f"  2. 下载权重文件（{candidates} 或分片权重与 {_SAFETENSORS_INDEX_FILE}）和 config.json\n"
            f"  3. 放置到 {local_path}/\n"
            f"  或设置环境变量 JFOX_MODEL_MIRROR 使用其他镜像"
        )
