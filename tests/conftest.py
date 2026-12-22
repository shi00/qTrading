# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import os
import shutil
import sys
import tempfile
import typing
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote_plus
from unittest.mock import MagicMock

try:
    from dotenv import load_dotenv

    _env_test = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env.test")
    if os.path.isfile(_env_test):
        load_dotenv(_env_test, override=False)
except ImportError:
    pass

# F-12：离线定价表 + tiktoken 捆绑缓存必须在任何 litellm 导入之前配置。
# config.py 是这两个取值的作者源，但 pytest_configure 中的 `import litellm.exceptions`
# 早于 config 导入；litellm 首次 import 会尝试从 GitHub 拉取
# model_prices_and_context_window.json（离线/受限网络下每个 worker 白等 7~10s 重试，
# xdist 并发拉起多个真实 litellm 进程时还可能 MemoryError）。
# 取值与 config.py 顶部一致：非 frozen 模式下 RESOURCE_ROOT 即 config.py 所在目录（仓库根）。
# 不在 conftest 顶层 import config：那会提前执行 load_dotenv / USER_DATA_ROOT 等副作用。
# 漂移由 tests/unit/test_conftest_offline_env.py 守护。
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tiktoken_cache = os.path.join(PROJECT_ROOT, "data", "tiktoken_cache")
if os.path.isdir(_tiktoken_cache):
    os.environ.setdefault("TIKTOKEN_CACHE_DIR", _tiktoken_cache)
    os.environ.setdefault("CUSTOM_TIKTOKEN_CACHE_DIR", _tiktoken_cache)
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import pytest


def pytest_asyncio_loop_factories() -> dict[str, typing.Callable[[], asyncio.AbstractEventLoop]]:
    """Pytest-asyncio 1.4.0 hook: return mapping of factory name -> loop factory callable.

    Replaces the deprecated event_loop_policy fixture. Returns a factory that creates
    a new event loop instance directly, bypassing the deprecated asyncio policy system.

    pytest-asyncio uses this hook to create event loops for async tests. When only one
    factory is returned, test names are unchanged (no parametrization).

    Windows 上强制 SelectorEventLoop（与原 WindowsSelectorEventLoopPolicy 等价）；
    非 Windows 平台 SelectorEventLoop 即默认 event loop。
    """
    return {"default": asyncio.SelectorEventLoop}


@contextmanager
def singleton_state(cls: type, extra_attrs: list[str] | None = None) -> Iterator[None]:
    """Context manager that saves and restores a singleton class's _instance.

    Usage:
        with singleton_state(TaskManager):
            mgr = TaskManager()
            ...

        with singleton_state(AIService, extra_attrs=["_initialized"]):
            svc = AIService()
            ...

    Note:
        This only saves/restores ``_instance`` and explicitly listed
        ``extra_attrs``. It does NOT reset the ``singleton_registry``
        registry nor trigger ``_atexit_cleanup``. In unit tests, this
        gap is covered by the ``_reset_all_singletons`` autouse fixture
        in ``tests/unit/conftest.py``. For full singleton isolation in
        unit tests, prefer ``_reset_all_singletons``.
    """
    saved = {"_instance": cls._instance}
    cls._instance = None
    if extra_attrs:
        for attr in extra_attrs:
            saved[attr] = getattr(cls, attr, None)
            if attr == "_initialized":
                setattr(cls, attr, False)
            else:
                setattr(cls, attr, None)
    try:
        yield
    finally:
        for attr, value in saved.items():
            setattr(cls, attr, value)


if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

PROJECT_ROOT_PATH = Path(PROJECT_ROOT)
SCRIPTS_DIR = str(PROJECT_ROOT_PATH / "scripts")

# env-pin-guard：本机已安装依赖落后/偏离 pyproject.toml `==` 精确锁定时，现场症状是一批
# 晦涩的 ImportError / TypeError（新 API 符号在旧版本里不存在），不是一条版本错误。
# 该检查由 scripts/check_env_pins.py 单一实现（与 `verify_versions.py --check-installed`
# 共用），会话开始即执行；纯文档/部分安装环境可用 QT_SKIP_ENV_PIN_CHECK=1 跳过。
ENV_PIN_SKIP_ENV = "QT_SKIP_ENV_PIN_CHECK"


def pytest_sessionstart(session: pytest.Session) -> None:
    """会话开始即校验本机已安装版本与 pyproject.toml `==` 锁定一致（env-pin-guard）。

    选择 hook 而不是 session 级 autouse fixture：fixture 失败会把整个会话膨胀成每个用例
    一条 error，而这里只需要一条结构化差异 + 退出码 1（`pytest.exit` 直写 stderr）。
    xdist 下只在 controller 执行一次（worker 各自 sessionstart 会重复执行且无法给出单条
    诊断）；匹配环境下只是若干次 importlib.metadata 读取，耗时 ≪ 1s。
    """
    if getattr(session.config, "workerinput", None) is not None:
        return
    if os.environ.get(ENV_PIN_SKIP_ENV) == "1":
        return
    pyproject = PROJECT_ROOT_PATH / "pyproject.toml"
    if not pyproject.is_file():
        # 非仓库工作区（无 pyproject.toml）：无锁定可核对，不虚构结论
        return
    if SCRIPTS_DIR not in sys.path:
        sys.path.append(SCRIPTS_DIR)
    import check_env_pins

    mismatches = check_env_pins.collect_env_pin_mismatches(pyproject)
    if mismatches:
        pytest.exit(check_env_pins.format_env_pin_report(mismatches), returncode=1)


_MOCK_KEYRING = None
_MOCK_LITELLM = None
_ORIGINAL_KEYRING = None
_ORIGINAL_LITELLM = None


def _create_mock_keyring() -> MagicMock:
    """Create a mock keyring module for CI environments."""
    _password_store: dict[str, str] = {}

    def get_password(service_name: str, username: str) -> str | None:
        return _password_store.get(f"{service_name}:{username}")

    def set_password(service_name: str, username: str, password: str) -> None:
        _password_store[f"{service_name}:{username}"] = password

    def delete_password(service_name: str, username: str) -> None:
        _password_store.pop(f"{service_name}:{username}", None)

    def clear() -> None:
        _password_store.clear()

    mock_kr = MagicMock()
    mock_kr.get_password = get_password
    mock_kr.set_password = set_password
    mock_kr.delete_password = delete_password
    mock_kr.clear = clear
    mock_kr.errors = MagicMock()
    mock_kr.errors.NoKeyringError = type("NoKeyringError", (Exception,), {})
    mock_kr.errors.PasswordDeleteError = type("PasswordDeleteError", (Exception,), {})
    return mock_kr


def _create_mock_litellm() -> MagicMock:
    from unittest.mock import AsyncMock

    # 预导入真实 litellm.exceptions（在 sys.modules["litellm"] 被 mock 替换之前），
    # 使 error_classifier 的 isinstance 检查能工作（litellm 异常类需为真实类型，非 MagicMock）
    import litellm.exceptions  # noqa: F401 -- 注册 sys.modules["litellm.exceptions"] 为真实模块

    mock_lt = MagicMock()
    mock_lt.suppress_debug_info = True
    mock_lt.set_verbose = False
    mock_lt.drop_params = True
    mock_lt.success_callback = []
    mock_lt.failure_callback = []
    mock_lt.modify_params = True
    mock_lt.acompletion = AsyncMock()
    mock_lt.utils = MagicMock()

    _REASONING_PATTERNS = ("deepseek-reasoner", "o3", "o4-mini")

    def _supports_reasoning(model: str = "") -> bool:
        m = model.lower()
        return any(p in m for p in _REASONING_PATTERNS)

    mock_lt.utils.supports_reasoning = MagicMock(side_effect=_supports_reasoning)
    return mock_lt


def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore original keyring/litellm modules and clean up temp config after test session."""
    if _ORIGINAL_KEYRING is not None:
        sys.modules["keyring"] = _ORIGINAL_KEYRING
    else:
        sys.modules.pop("keyring", None)

    if _ORIGINAL_LITELLM is not None:
        sys.modules["litellm"] = _ORIGINAL_LITELLM
    else:
        sys.modules.pop("litellm", None)

    if _MOCK_KEYRING is not None and hasattr(_MOCK_KEYRING, "clear"):
        _MOCK_KEYRING.clear()

    if os.path.exists(_temp_config_dir):
        shutil.rmtree(_temp_config_dir, ignore_errors=True)


_temp_config_dir = tempfile.mkdtemp(prefix="astock_test_config_")
_temp_config_file = os.path.join(_temp_config_dir, "test_user_settings.json")


def _get_test_db_url() -> str:
    try:
        from tests.integration.conftest import TEST_DB_URL

        return TEST_DB_URL
    except ImportError:
        _host = os.environ.get("TEST_DB_HOST", "localhost")
        _port = os.environ.get("TEST_DB_PORT", "5432")
        _user = os.environ.get("TEST_DB_USER", "postgres")
        _pwd = os.environ.get("TEST_DB_PASSWORD", os.environ.get("CI_PG_PASSWORD", ""))
        _name = os.environ.get("TEST_DB_NAME", "test_astock")
        # URL-encode password to handle special characters
        _encoded_pwd = quote_plus(_pwd) if _pwd else ""
        return f"postgresql+asyncpg://{_user}:{_encoded_pwd}@{_host}:{_port}/{_name}"


def pytest_configure(config: pytest.Config) -> None:
    global _MOCK_KEYRING, _MOCK_LITELLM, _ORIGINAL_KEYRING, _ORIGINAL_LITELLM

    _ORIGINAL_KEYRING = sys.modules.get("keyring")
    _MOCK_KEYRING = _create_mock_keyring()
    sys.modules["keyring"] = _MOCK_KEYRING

    _ORIGINAL_LITELLM = sys.modules.get("litellm")
    _MOCK_LITELLM = _create_mock_litellm()
    sys.modules["litellm"] = _MOCK_LITELLM

    os.environ["DATABASE_URL"] = _get_test_db_url()

    import utils.config_handler

    utils.config_handler.CONFIG_FILE = _temp_config_file


@pytest.fixture(autouse=True, scope="session")
def isolate_config_file() -> Iterator[str]:
    """
    Ensure config isolation is active throughout the test session.
    The actual patching is done in pytest_configure for early interception.
    """
    yield _temp_config_file


@pytest.fixture(autouse=True, scope="session")
def _restore_litellm_loaded_default() -> Iterator[None]:
    """
    R16: ai_service 将 litellm 改为惰性加载后，模块级 litellm 初始为 None。
    旧测试默认依赖 "litellm 已加载"（conftest 已将 sys.modules["litellm"] 替换为 mock，
    旧模块级 import 必然成功）。此 fixture 在会话开始时调用 _ensure_litellm_loaded()
    恢复该默认语义：litellm = mock、acompletion = mock.acompletion、
    _litellm_import_attempted = True、LITELLM_AVAILABLE = True。
    之后 _ensure_litellm_loaded() 为 no-op，不会覆盖测试对 acompletion/litellm 的 patch。
    """
    import services.ai_service as ai_service

    ai_service._ensure_litellm_loaded()
    yield


@pytest.fixture(autouse=True)
def reset_config_cache() -> Iterator[None]:
    """
    Reset ConfigHandler._config_cache and restore config.DB_URL / DATABASE_URL
    before each test to prevent cross-test pollution.
    """
    import config as config_mod
    from utils.config_handler import ConfigHandler

    saved_db_url = config_mod.DB_URL
    saved_env_db_url = os.environ.get("DATABASE_URL")

    ConfigHandler._clear_cache()
    ConfigHandler._reset_io_cap_warning()
    yield
    ConfigHandler._clear_cache()
    ConfigHandler._reset_io_cap_warning()

    # Restore global DB state that may have been mutated by tests
    # using direct assignment instead of monkeypatch.
    config_mod.DB_URL = saved_db_url
    if saved_env_db_url is not None:
        os.environ["DATABASE_URL"] = saved_env_db_url
    elif "DATABASE_URL" in os.environ:
        del os.environ["DATABASE_URL"]


@pytest.fixture(autouse=True)
def _reset_loop_local_fallback() -> Iterator[None]:
    """Clear loop_local fallback store before each test.

    function scope (asyncio_default_test_loop_scope=function) 下 _stores 通过
    WeakKeyDictionary 自动隔离——前一个测试的事件循环关闭后自动 GC，不跨测试残留。
    但 _fallback_store 是普通 dict，在同步上下文中调用 get_loop_local(strict=False)
    时写入的对象不会自动清理，会残留到后续测试。本 fixture 清理 _fallback_store
    以防止此残留（CON-02 已删除 fallback 迁移机制，fallback 与 loop store 隔离）。
    """
    from utils.loop_local import _fallback_store

    _fallback_store.clear()
    yield
    _fallback_store.clear()


@pytest.fixture(autouse=True)
def _reset_mock_keyring_store() -> Iterator[None]:
    """Clear mock keyring password store between tests to prevent leakage."""
    yield
    if _MOCK_KEYRING is not None and hasattr(_MOCK_KEYRING, "clear"):
        _MOCK_KEYRING.clear()
    if _MOCK_LITELLM is not None:
        _MOCK_LITELLM.success_callback.clear()
        _MOCK_LITELLM.failure_callback.clear()


@pytest.fixture(autouse=True)
def _reset_context_page() -> Iterator[None]:
    """每个测试前后均清理 _context_page ContextVar，防止 FakePage 跨测试泄漏。

    ``attach_fake_page``（见 ``tests/unit/ui/component_renderer.py``）调用
    ``_context_page.set(FakePage)`` 修改 ContextVar，若不清理会跨测试泄漏，
    导致后续测试中 ``ft.context.page`` 不抛 RuntimeError 而返回残留 FakePage。

    前置清理（yield 前）作为纵深防御：即使前序测试的后置清理因 Context 边界
    （如 asyncio.run 创建新 Context）未生效，本测试仍以干净状态启动。
    后置清理（yield 后）保持原有行为。

    提升到项目根 conftest：覆盖 ``tests/unit/`` 非_ui/ 目录下使用
    ``attach_fake_page`` 的测试（如 ``test_main_prepare_db_retry.py``）。
    """
    from flet.controls.context import _context_page

    _context_page.set(None)
    yield
    _context_page.set(None)


@pytest.fixture(autouse=True)
def mock_external_services(request: pytest.FixtureRequest) -> Iterator[None]:
    """
    Globally mock external network and DB calls for unit tests to prevent CI timeouts.
    Tests that manage their own mocks should use @pytest.mark.no_auto_mock.
    """
    from unittest.mock import patch, AsyncMock

    # Skip all auto-mocking when the test explicitly opts out
    if request.node.get_closest_marker("no_auto_mock"):
        yield
        return

    # Only apply to unit tests. Do not intercept integration or E2E tests.
    if hasattr(request, "path"):
        is_unit_test = "tests/unit" in str(request.path).replace("\\", "/")
    else:
        is_unit_test = "tests/unit" in str(request.fspath).replace("\\", "/")

    if not is_unit_test:
        yield
        return

    patches = []

    # review07-G9: mock 真实外部边界（而非业务方法），使 NewsFetcher/ReviewManager 自身
    # 逻辑（参数校验/错误处理/数据转换）在单元测试中真实执行。
    # - get_stock_news 真实边界 = akshare 同步函数（在 ThreadPool 中调用）
    # - get_us_major_moves 真实边界 = httpx.AsyncClient.get（JSONP 解析）
    # - get_learning_context 真实边界 = ScreenerDao.get_learning_context（DB 查询）
    import httpx
    import pandas as pd

    import akshare as ak

    # NewsFetcher.get_stock_news：patch akshare 数据源（返回空 DataFrame → 方法返回 []）
    patches.append(patch.object(ak, "stock_zh_a_disclosure_report_cninfo", return_value=pd.DataFrame()))
    patches.append(patch.object(ak, "stock_news_em", return_value=pd.DataFrame()))

    # NewsFetcher.get_us_major_moves：patch httpx.AsyncClient.get（返回空 JSONP → 解析为空 list）
    class _FakeHttpxResponse:
        def __init__(self, text: str = ""):
            self.text = text

        def raise_for_status(self):
            return None

    async def _fake_httpx_get(*args, **kwargs):
        return _FakeHttpxResponse(text="__cb([]);")

    patches.append(patch.object(httpx.AsyncClient, "get", new=_fake_httpx_get))

    # ReviewManager.get_learning_context：patch DAO 查询边界（返回空 DataFrame → 方法真实构建 XML）
    from data.persistence.daos.screener_dao import ScreenerDao

    patches.append(
        patch.object(ScreenerDao, "get_learning_context", new_callable=AsyncMock, return_value=pd.DataFrame())
    )

    for p in patches:
        p.start()

    yield

    for p in patches:
        p.stop()
