"""
pytest 配置和 fixtures

提供：
1. 临时知识库 fixture
2. CLI 封装 fixture
3. 笔记生成器 fixture
4. 模型缓存（session 级别）
5. Mock embedding 支持（快速测试）
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

# 添加项目根目录到路径
sys.path.insert(0, str(Path(__file__).parent.parent))

# 在导入 zk 模块之前设置测试 KB 根目录
# 这样 DEFAULT_KB_PATH 会指向临时目录，路径验证在测试中自然通过
_TEST_ROOT = Path(tempfile.mkdtemp(prefix="zk_test_root_"))
os.environ["ZK_KB_ROOT"] = str(_TEST_ROOT)
# 隔离全局 KB 注册表；CLI 子进程会继承该环境变量，避免写入真实 ~/.zk_config.json。
os.environ["ZK_CONFIG_PATH"] = str(_TEST_ROOT / "zk_config.json")

# 隔离 daemon 常驻检索（#609）：测试进程与 CLI 子进程一律走本地引擎，
# 避免开发机上真实 daemon 被探测到后改变检索路径。集成测试可显式
# monkeypatch.delenv("JFOX_SEARCH_LOCAL") 覆盖。
os.environ.setdefault("JFOX_SEARCH_LOCAL", "1")

# 隔离真实 synthesis db（#383 关联项）：测试进程与 CLI 子进程都指向临时路径，
# 防 DedupStore 默认单例写真实 ~/.zettelkasten/synthesis_log.db。
# 无条件赋值（同 ZK_KB_ROOT）：保证任何环境跑测试都写临时路径——
# 预设值语义仅在 nightly 脚本层（换假 HOME）有意义，conftest 层一律覆盖
os.environ["JFOX_SYNTHESIS_DB"] = str(_TEST_ROOT / "synthesis_test.db")

# 隔离真实 fragments/prompts db（#502 契约测试）：两者共用 JFOX_FRAGMENTS_DB，
# 测试进程与 CLI 子进程都指向临时路径，防 fragments-list / prompts list 契约测试
# 读到机器真实 ~/.zettelkasten/fragments.db（形状断言对空库同样成立）。
# 无条件赋值，同上。
os.environ["JFOX_FRAGMENTS_DB"] = str(_TEST_ROOT / "fragments_test.db")

# 隔离真实 backup root / claude projects 目录（#502 契约测试）：backup 子应用读
# backup_root 下的 state.json 与快照（真实 ~/.jfox-backup 可达数十 GB，list 逐个
# sha256 会超时），auto-summary scan/status 读 ~/.claude/projects 的真实 session。
# 两者指向临时空目录——形状断言对空数据同样成立。无条件赋值，同上。
os.environ["JFOX_BACKUP_ROOT"] = str(_TEST_ROOT / "backup_test")
os.environ["JFOX_CLAUDE_PROJECTS_DIR"] = str(_TEST_ROOT / "claude_projects_test")
# 隔离真实 prompt spool 目录（#594）：daemon 启动期会自动执行 drain_spool，
# 测试进程与集成测试拉起的子进程 daemon 绝不能触碰开发机真实 ~/.zettelkasten/prompt-spool/。
# 无条件赋值，同 JFOX_FRAGMENTS_DB。
os.environ["JFOX_PROMPT_SPOOL_DIR"] = str(_TEST_ROOT / "prompt_spool_test")
# 隔离真实 git-sync 状态与锁目录（#702）：防测试读写开发机真实 ~/.jfox-git-sync/。
os.environ["JFOX_GIT_SYNC_DIR"] = str(_TEST_ROOT / "git_sync_test")
# 隔离真实模型雷达评测历史账本（#720 / #721）：防测试读写开发机真实 ~/.jfox-eval/model_radar_ledger.json。
os.environ["JFOX_MODEL_RADAR_LEDGER"] = str(_TEST_ROOT / "model_radar_ledger_test.json")

import pytest

# ============================================================================
# 模型缓存 - Session 级别（大幅减少重复加载）
# ============================================================================


@pytest.fixture(scope="session")
def embedding_model():
    """
    Session 级别的模型缓存

    所有测试共享一个模型实例，避免重复加载（节省 30-60 秒/测试）
    """
    # 使用环境变量控制是否使用真实模型
    if os.environ.get("ZK_TEST_MOCK_EMBEDDING", "0") == "1":
        # 返回 mock 模型
        return None

    try:
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
        return model
    except Exception as e:
        print(f"Warning: Failed to load embedding model: {e}")
        return None


@pytest.fixture(scope="session")
def mock_embedding_backend():
    """
    Mock embedding backend 用于快速测试

    返回随机向量，不加载真实模型，测试速度快 10-20 倍
    """
    import numpy as np

    class MockEmbeddingBackend:
        """Mock embedding backend - 返回随机向量（适配 GPU 接口）"""

        def __init__(self):
            self.model_name = "mock-model"
            self.device = "cpu"
            self._resolved_device = "cpu"
            self._resolved_dim = 384
            self.dimension = 384

        def encode(self, texts, **kwargs):
            """返回随机向量"""
            if isinstance(texts, str):
                texts = [texts]
            return np.random.rand(len(texts), self.dimension).astype("float32")

        def encode_batch(self, texts, batch_size=32):
            """批量编码"""
            return self.encode(texts)

        def encode_single(
            self,
            text: str,
            *,
            daemon_only: bool = False,
            mode: str = "document",
            title=None,
            content=None,
        ):
            """单条编码（vector_store.add_note / dedup._embed 调用）"""
            return self.encode([text])[0]

        def encode_query(self, query: str, *, daemon_only: bool = False):
            """检索查询编码"""
            return self.encode([query])[0]

        def encode_queries(self, queries, batch_size=32, *, daemon_only: bool = False):
            """批量检索查询编码"""
            return self.encode(queries)

        def encode_document(
            self, text: str, *, title=None, content=None, daemon_only: bool = False
        ):
            """单篇文档编码"""
            return self.encode([text])[0]

        def encode_documents(
            self, texts, batch_size=32, *, titles=None, contents=None, daemon_only: bool = False
        ):
            """批量文档编码"""
            return self.encode(texts)

        def _resolve_device(self):
            return "cpu"

        def _resolve_model_name(self, resolved_device):
            return "mock-model"

    return MockEmbeddingBackend()


# ============================================================================
# 知识库和 CLI Fixtures
# ============================================================================

# 从 utils 目录导入（pytest 自动将 tests 目录加入路径）
from utils.jfox_cli import ZKCLI
from utils.note_generator import NoteGenerator, generate_test_dataset
from utils.temp_kb import temp_knowledge_base


@pytest.fixture
def temp_kb():
    """
    提供临时知识库的 fixture

    用法:
        def test_something(temp_kb):
            cli = ZKCLI(temp_kb)
            cli.init()
            # 测试代码...
    """
    with temp_knowledge_base() as kb_path:
        yield kb_path


@pytest.fixture
def cli(temp_kb):
    """
    提供已初始化的 CLI 实例

    用法:
        def test_something(cli):
            result = cli.add("内容", title="测试")
            assert result.success
    """
    zk_cli = ZKCLI(temp_kb)
    zk_cli.init()
    try:
        yield zk_cli
    finally:
        try:
            zk_cli.cleanup()
        except Exception:
            pass


@pytest.fixture
def cli_fast(temp_kb, mock_embedding_backend):
    """
    使用 mock embedding 的快速 CLI 实例

    用于不需要真实语义搜索的测试，速度快 10-20 倍

    用法:
        @pytest.mark.fast
        def test_something(cli_fast):
            result = cli_fast.add("内容", title="测试")
            assert result.success
    """
    # 使用 mock backend
    import unittest.mock

    from jfox import embedding_backend

    def mock_get_backend():
        return mock_embedding_backend

    with unittest.mock.patch.object(embedding_backend, "get_backend", mock_get_backend):
        zk_cli = ZKCLI(temp_kb)
        zk_cli.init()
        try:
            yield zk_cli
        finally:
            try:
                zk_cli.cleanup()
            except Exception:
                pass


@pytest.fixture
def generator():
    """
    提供笔记生成器

    用法:
        def test_bulk(generator):
            notes = generator.generate(100, NoteType.PERMANENT)
            # 测试代码...
    """
    return NoteGenerator(seed=42)


@pytest.fixture
def small_dataset():
    """提供小型测试数据集（50条）"""
    return generate_test_dataset("small")


@pytest.fixture
def medium_dataset():
    """提供中型测试数据集（200条）"""
    return generate_test_dataset("medium")


@pytest.fixture(scope="session")
def large_dataset():
    """提供大型测试数据集（1000条）- 会话级别缓存"""
    return generate_test_dataset("large")


# ============================================================================
# pytest 配置
# ============================================================================


def pytest_configure(config):
    """配置 pytest 标记"""
    # 测试类型标记
    config.addinivalue_line("markers", "unit: marks tests as unit tests (fast, isolated)")
    config.addinivalue_line(
        "markers", "integration: marks tests as integration tests (tests multiple components)"
    )
    config.addinivalue_line("markers", "performance: marks tests as performance tests")
    config.addinivalue_line("markers", "e2e: marks tests as end-to-end tests")

    # 耗时分级标记
    config.addinivalue_line("markers", "fast: marks tests as fast (< 1 second)")
    config.addinivalue_line("markers", "normal: marks tests as normal speed (1-10 seconds)")
    config.addinivalue_line("markers", "slow: marks tests as slow (10-60 seconds)")
    config.addinivalue_line("markers", "very_slow: marks tests as very slow (> 60 seconds)")

    # 功能标记（保留原有标记兼容）
    config.addinivalue_line("markers", "workflow: marks tests as workflow tests")
    config.addinivalue_line("markers", "bulk: marks tests that import large amount of data (slow)")
    config.addinivalue_line(
        "markers", "embedding: marks tests that require real embedding model (very slow)"
    )


def pytest_addoption(parser):
    """添加命令行选项"""
    parser.addoption(
        "--keep-data",
        action="store_true",
        default=False,
        help="Keep test data after tests finish (for debugging)",
    )
    parser.addoption(
        "--benchmark", action="store_true", default=False, help="Run performance benchmarks"
    )


def pytest_collection_modifyitems(config, items):
    """
    自动标记测试

    根据测试路径和名称自动添加标记，方便筛选
    """
    for item in items:
        nodeid = item.nodeid.lower()

        # 根据路径自动添加测试类型标记
        if "/unit/" in nodeid or "\\unit\\" in nodeid:
            if "unit" not in item.keywords:
                item.add_marker(pytest.mark.unit)
        elif "/integration/" in nodeid or "\\integration\\" in nodeid:
            if "integration" not in item.keywords:
                item.add_marker(pytest.mark.integration)
        elif "/performance/" in nodeid or "\\performance\\" in nodeid:
            if "performance" not in item.keywords:
                item.add_marker(pytest.mark.performance)

        # 如果测试名称包含 'embedding' 或 'semantic'，自动添加 embedding 和 very_slow 标记
        if any(keyword in nodeid for keyword in ["embedding", "semantic", "vector"]):
            if "embedding" not in item.keywords:
                item.add_marker(pytest.mark.embedding)
            if "very_slow" not in item.keywords:
                item.add_marker(pytest.mark.very_slow)

        # 如果测试名称包含 'search' 或 'suggest'，自动添加 slow 标记
        if any(keyword in nodeid for keyword in ["search", "suggest", "query"]):
            if "slow" not in item.keywords and "very_slow" not in item.keywords:
                item.add_marker(pytest.mark.slow)

        # 如果测试名称包含 'bulk' 或 'batch'，自动添加 slow 和 bulk 标记
        if any(keyword in nodeid for keyword in ["bulk", "batch", "large", "many"]):
            if "slow" not in item.keywords:
                item.add_marker(pytest.mark.slow)
            if "bulk" not in item.keywords:
                item.add_marker(pytest.mark.bulk)


def _release_leaked_chroma_systems(
    systems_map: dict,
    refcount_map: dict,
    refcount_lock,
    before_keys: set,
) -> int:
    """释放当前测试期间新增且尚未关闭的 ChromaDB SharedSystemClient 实例（#683）。

    ChromaDB 1.5.x 的 SharedSystemClient 会按路径强引用缓存底层 Rust System，
    每个未关闭实例占用约 6 个 FD；clear_system_cache() 仅清空字典不调 system.stop()，
    必须 pop 出新增键后显式 stop() 才能回收句柄。仅清理 before_keys 之外的新增键，
    避免误伤 session/module 级 fixture。
    """
    to_stop = []
    if refcount_lock is not None:
        with refcount_lock:
            added_keys = [k for k in list(systems_map.keys()) if k not in before_keys]
            for key in added_keys:
                system = systems_map.pop(key, None)
                refcount_map.pop(key, None)
                if system is not None:
                    to_stop.append(system)
    else:
        added_keys = [k for k in list(systems_map.keys()) if k not in before_keys]
        for key in added_keys:
            system = systems_map.pop(key, None)
            refcount_map.pop(key, None)
            if system is not None:
                to_stop.append(system)

    if not to_stop:
        return 0

    stopped = 0
    for system in to_stop:
        stop_fn = getattr(system, "stop", None)
        if callable(stop_fn):
            try:
                stop_fn()
            except Exception:  # noqa: BLE001 - best-effort cleanup in test teardown
                pass
        stopped += 1
    return stopped


def _snapshot_chroma_system_keys() -> set:
    """惰性读取已导入的 SharedSystemClient 缓存键，绝不主动 import chromadb。"""
    mod = sys.modules.get("chromadb.api.shared_system_client")
    if mod is None:
        return set()
    cls = getattr(mod, "SharedSystemClient", None)
    systems_map = getattr(cls, "_identifier_to_system", None)
    if not isinstance(systems_map, dict):
        return set()
    return set(systems_map.keys())


@pytest.fixture(autouse=True)
def _isolate_systemd_delegation(monkeypatch):
    """默认禁用 Linux systemd 自动委托，防止单测误触宿主机在线 jfox-daemon.service（#744）。

    专门验证 systemd 委托行为的用例应显式删除 JFOX_DAEMON_NO_SYSTEMD 并全程 mock systemctl。
    """
    monkeypatch.setenv("JFOX_DAEMON_NO_SYSTEMD", "1")


@pytest.fixture(autouse=True)
def _cleanup_chroma_handles():
    """测试结束后释放全局 VectorStore 单例与本次测试新增的未关闭 Chroma 系统（#683）。"""
    before_keys = _snapshot_chroma_system_keys()
    yield

    # 1. 若测试期间已导入 jfox.vector_store，先通过正常路径关闭全局单例
    vs_mod = sys.modules.get("jfox.vector_store")
    if vs_mod is not None:
        reset_fn = getattr(vs_mod, "reset_vector_store", None)
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

    # 2. 兜底回收直接构造 VectorStore / PersistentClient 但未显式 close() 的新增系统
    chroma_mod = sys.modules.get("chromadb.api.shared_system_client")
    if chroma_mod is None:
        return
    cls = getattr(chroma_mod, "SharedSystemClient", None)
    systems_map = getattr(cls, "_identifier_to_system", None)
    refcount_map = getattr(cls, "_identifier_to_refcount", None)
    refcount_lock = getattr(cls, "_refcount_lock", None)
    if isinstance(systems_map, dict) and isinstance(refcount_map, dict):
        _release_leaked_chroma_systems(systems_map, refcount_map, refcount_lock, before_keys)


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_root(request):
    """会话结束时清理测试 KB 根目录和全局配置中的残留注册"""
    yield
    keep_data = request.config.getoption("--keep-data", default=False)

    # 清理全局配置中的 test_* KB 注册（防止残留）
    # 使用新实例而非单例，避免缓存过期导致读到旧数据
    if not keep_data:
        try:
            from jfox.global_config import GlobalConfigManager

            manager = GlobalConfigManager()
            kbs = manager.list_knowledge_bases()
            for kb in kbs:
                if kb.name.startswith("test_") or kb.name.startswith("zk_test_"):
                    try:
                        manager.remove_knowledge_base(kb.name)
                    except Exception:
                        pass
        except Exception:
            pass

    # 清理测试 KB 根目录
    if not keep_data:
        test_root = Path(os.environ.get("ZK_KB_ROOT", ""))
        if test_root.exists() and "zk_test" in test_root.name:
            shutil.rmtree(test_root, ignore_errors=True)
