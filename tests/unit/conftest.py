from pathlib import Path

import pytest

from tests.unit._unit_test_sharding import parse_shard_env, shard_bucket

_UNIT_TEST_DIR = Path(__file__).resolve().parent


def pytest_ignore_collect(collection_path, config):
    """CI 分片：只收集属于当前分片的 ``tests/unit/test_*.py``。

    由环境变量 ``UNIT_TEST_SHARD_INDEX`` / ``UNIT_TEST_SHARD_COUNT`` 控制（见
    ``.github/workflows/ci_cd.yml`` 的 ``ci-checks`` matrix 与
    ``tests/unit/_unit_test_sharding.py``）；未设置时完全不干预收集。只过滤测试文件，
    ``conftest.py``、测试辅助模块与 ``tests/unit`` 之外的路径一律放行。
    """
    try:
        shard = parse_shard_env()
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc
    if shard is None:
        return None
    index, count = shard
    path = Path(collection_path)
    if path.suffix != ".py" or not path.name.startswith("test_"):
        return None
    try:
        relative = path.resolve().relative_to(_UNIT_TEST_DIR).as_posix()
    except ValueError:
        return None
    return shard_bucket(relative, count) != index


def pytest_collection_modifyitems(items):
    for item in items:
        if not any(marker.name in ("unit", "integration", "e2e") for marker in item.iter_markers()):
            item.add_marker(pytest.mark.unit)


def _reset_ui_shared_runtime_state() -> None:
    """复位进程级 UI 共享状态：决定仲裁器 + 共享研究观察 VM（R7 测试状态污染）。

    ``ui.agent_decision_arbiter.get_decision_arbiter()`` 与
    ``ui.viewmodels.research_observer_view_model.shared_research_observer()`` 都是
    模块级共享实例（非 ``@register_singleton`` 管理），其状态会跨用例泄漏：
    前者残留的 owner 会让后续提交被误判为 ``agent_decision_busy``；后者残留的
    VM（含订阅者/在途任务）会串会话。二者均有真实复位入口（``reset()`` /
    ``reset_shared_research_observer()``），此处统一调用。

    观察 VM 模块仅在测试已导入时才复位（``sys.modules`` 判定）：未导入即无共享
    状态可清，避免为无关用例引入 UI 重依赖导入。
    """
    import sys

    from ui.agent_decision_arbiter import get_decision_arbiter

    get_decision_arbiter().reset()
    vm_mod = sys.modules.get("ui.viewmodels.research_observer_view_model")
    if vm_mod is not None:
        vm_mod.reset_shared_research_observer()
    # 进程级 Agent 接线缓存同理（app 层模块级共享状态，宿主为进程级唯一实例）；
    # 仅模块已导入时复位，避免为无关用例引入 app 层导入。
    wiring_mod = sys.modules.get("app.agent_wiring")
    if wiring_mod is not None:
        wiring_mod.reset_process_agent_wiring()


@pytest.fixture(autouse=True)
def _reset_all_singletons():
    """Reset all registered singletons before and after each unit test.

    Uses singleton_registry.reset_all_singletons() to ensure clean state.
    Also resets ProxyManager (non-registered singleton per CLAUDE.md §4.3).
    review01-A9: bootstrap 模块级 _services_initialized flag 已移除（改为
    StartupController per-session 实例状态），不再需要此处重置。
    Complements reset_config_cache and _reset_loop_local_fallback in the
    root conftest.py (which handle non-singleton state).
    """
    from utils.loop_local import clear_all_loop_locals
    from utils.proxy_manager import ProxyManager
    from utils.singleton_registry import reset_all_singletons

    # B7: 彻底隔离 loop-local 外层键空间（_stores + _fallback_store）。
    # 根 conftest 只清 _fallback_store，此处补清 _stores，避免 get_loop_local 的
    # 外层 dict[str, WeakKeyDictionary] key 跨测试累积（key 数量 = 调用点数量）。
    clear_all_loop_locals()
    # B2+B10 修复: test_shutdown 完整清理成功路径会真实调用 mark_graceful_shutdown_completed(),
    # 置位模块级 _graceful_shutdown_completed 后无 autouse 重置会跨测试污染
    # test_task_manager 的 _atexit_cleanup 短路 (test_cancels_active_tasks 失败)。
    # 此处前后重置, 保证每个测试从"未优雅停机"基线开始。
    # 注意: 须以模块引用方式修改, 不能用 from-import 值绑定 (否则只改本模块局部变量)。
    import utils.singleton_registry as _sr

    _sr._graceful_shutdown_completed = False
    reset_all_singletons()
    ProxyManager._reset_singleton()
    # D7-12: 进程级共享 UI 状态（决定仲裁器 / 共享研究观察 VM）非注册单例，
    # 需在此统一复位，避免 owner 残留与共享 VM 跨用例泄漏（R7）。
    _reset_ui_shared_runtime_state()
    yield
    clear_all_loop_locals()
    _sr._graceful_shutdown_completed = False
    reset_all_singletons()
    ProxyManager._reset_singleton()
    _reset_ui_shared_runtime_state()


@pytest.fixture(autouse=True)
def _isolate_egress_audit_disk(tmp_path):
    """隔离 EgressAudit 落盘路径到测试临时目录（R7 测试状态隔离）。

    SEC-03: ai_service 云端分支测试（走真实 _chat_completion cloud 分支）会触发
    EgressAudit().record() 审计点，若落盘指向真实 USER_DATA_ROOT/logs/egress_audit.jsonl
    会污染真实审计文件。EgressAudit._reset_singleton 保留 _override_path（见
    utils/egress_audit.py），此 fixture 与 reset 顺序无关，始终指向本测试独立临时目录。
    """
    from utils.egress_audit import EgressAudit

    EgressAudit._configure_for_tests(str(tmp_path / "egress_audit.jsonl"))
    yield


@pytest.fixture(autouse=True)
def _reset_toast_manager_state():
    """重置 ToastManager 模块级可变状态（R7 测试状态污染）。

    ToastManager 已按 review05-E15 去单例化：状态（_state/_next_id/_is_stopping/
    _active_tasks）全部上提为模块级，实例为无状态薄壳，不被 @register_singleton
    管理（M12-030 评估结论：非事实单例，不再注册实例单例）。因此模块级可变状态
    需在此 autouse fixture 中手动重置，与 _reset_all_singletons 等互补，避免跨
    测试残留（并发 toast / 关闭状态泄漏到后续测试）。
    """
    from ui.components.toast_manager import _reset_state_for_test

    _reset_state_for_test()
    yield
    _reset_state_for_test()


@pytest.fixture(autouse=True)
def _reset_data_explorer_shared_engine():
    """Reset DataExplorerQueryClient class-level engines before and after each unit test.

    DataExplorerQueryClient uses two class-level engines (_shared_engine for
    browsing/export and _shared_explorer_engine for the SQL console read-only
    role, D02-01) that are NOT managed by singleton_registry. This fixture
    ensures clean state to prevent cross-test pollution (CLAUDE.md R7).
    """
    from data.persistence.data_explorer_query_client import DataExplorerQueryClient

    DataExplorerQueryClient._shared_engine = None
    DataExplorerQueryClient._shared_explorer_engine = None
    DataExplorerQueryClient._closed = False
    yield
    DataExplorerQueryClient._shared_engine = None
    DataExplorerQueryClient._shared_explorer_engine = None
    DataExplorerQueryClient._closed = False


@pytest.fixture(autouse=True)
def _reset_egress_status_state():
    """Reset EgressStatusState singleton before and after each unit test (R7).

    app_layout 组件经 ``ft.use_state(get_egress_status_state)`` 订阅该模块级
    Observable 单例；单元测试挂载组件后不卸载组件, 残留的 ObservableSubscription
    订阅者会随单例泄漏到后续测试, 使 ``notify_egress_count`` 在无 page 上下文时
    抛 ``RuntimeError: The context is not associated with any page``。此处重置为
    None（连同订阅者一起丢弃）, 与 _reset_toast_manager_state 等模块级状态隔离
    惯例一致。
    """
    from ui.egress_status_state import _reset_state_for_test

    _reset_state_for_test()
    yield
    _reset_state_for_test()


@pytest.fixture(autouse=True)
def _reset_embedded_db_url():
    """Reset ConfigHandler._embedded_db_url before and after each unit test.

    ConfigHandler._embedded_db_url is a module/class-level mutable override NOT
    managed by singleton_registry nor any existing reset fixture. Leaving it set
    would leak to later tests and shadow get_db_url()'s P2/P0 priority assertions
    (CLAUDE.md R7 测试状态污染).
    """
    from utils.config_handler import ConfigHandler

    ConfigHandler.clear_embedded_db_url()
    yield
    ConfigHandler.clear_embedded_db_url()


@pytest.fixture(autouse=True)
def _reset_scheduling_services_provider():
    """Reset 统一模型调度 provider 与 bootstrap 组装结果（R7 测试状态污染）。

    ``app.bootstrap.initialize_services`` 会真实调用 ``assemble_scheduling_services``，
    它把组装结果写入 ``app.bootstrap._scheduling_services`` 并把 provider 注册到
    ``services.ai_service.scenario_dispatch`` 的进程级模块全局（非 singleton_registry
    管理）。不隔离时，同 worker 后续依赖「新链未组装」基线的用例（如 news_insight
    的 ``resolve_executor`` 路径）会读到真实配置快照，在无配置文件环境抛
    ``ConfigFreshReadError``。此处前后复位，保证每个测试从「未组装」基线开始。
    """
    import sys

    from services.ai_service import scenario_dispatch

    bootstrap_module = sys.modules.get("app.bootstrap")

    def _reset() -> None:
        scenario_dispatch.set_scheduling_services_provider(None)
        if bootstrap_module is not None:
            bootstrap_module.__dict__["_scheduling_services"] = None

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _reset_metadata_manager_cache():
    """Reset MetaDataManager._alias_cache before and after each unit test.

    MetaDataManager uses a class-level mutable dict (_alias_cache) that is NOT
    managed by singleton_registry. This fixture ensures clean state to prevent
    cross-test pollution (CLAUDE.md R7), especially when I18n locale changes
    between tests would otherwise leave stale cached aliases.
    """
    from data.persistence.metadata_manager import MetaDataManager

    MetaDataManager.invalidate_cache()
    yield
    MetaDataManager.invalidate_cache()


@pytest.fixture(autouse=True)
def _reset_logging_state():
    """Reset logging state before and after each unit test to prevent cross-test pollution.

    Tests that call setup_logging() can leave residual state (modified named
    logger levels, non-zero logging.disable, or Logger.disabled=True) that
    causes caplog-based assertions to fail intermittently under random test
    ordering.

    Root logger level is reset to WARNING (pytest default) — catching_logs
    (configured via log_level=DEBUG in pyproject.toml) will override to DEBUG
    for tests that need it. logging.disable and named logger levels are also
    reset to prevent filter-level pollution.

    Logger.disabled (instance-level boolean) is reset because some code paths
    (including third-party libraries) may set it to True, which makes
    isEnabledFor() return False and silently drops log records — leaving
    caplog.records empty. The original _reset_logging_state only reset
    manager.disable, missing this attribute.
    """
    import logging

    root = logging.getLogger()
    saved_level = root.level
    saved_disable = root.manager.disable
    saved_named_levels: dict[str, int] = {}
    saved_named_disabled: dict[str, bool] = {}
    for name, logger in root.manager.loggerDict.items():
        if isinstance(logger, logging.Logger):
            if logger.level != logging.NOTSET:
                saved_named_levels[name] = logger.level
                logger.setLevel(logging.NOTSET)
            if logger.disabled:
                saved_named_disabled[name] = logger.disabled
                logger.disabled = False
    logging.disable(logging.NOTSET)
    root.setLevel(logging.WARNING)
    yield
    logging.disable(saved_disable)
    root.setLevel(saved_level)
    for name, level in saved_named_levels.items():
        logging.getLogger(name).setLevel(level)
    for name, disabled in saved_named_disabled.items():
        logging.getLogger(name).disabled = disabled
    # OSS G1：回收日志 QueueListener 后台线程与 QueueHandler，避免跨测试残留
    # listener 线程/队列任务（CLAUDE.md R7 测试隔离）。
    from utils.logger import stop_logging

    stop_logging()


@pytest.fixture(autouse=True)
def _reset_i18n_state():
    """Reset I18n class-level state before and after each unit test.

    I18n._locale is a class attribute (not a singleton) that persists across
    tests. Tests that call I18n.set_locale("en_US") can pollute subsequent
    tests asserting on localized text (e.g. test_review_manager,
    test_ai_mixin hard-coded Chinese assertions), causing cross-test locale
    pollution detected by test_pollution_detection.

    This fixture provides a baseline reset for all unit tests. Module-level
    fixtures in test_i18n.py / test_ui_i18n.py etc. layer on top (executed
    after this conftest fixture) and may override _initialized to False for
    auto-init testing; that is safe because module-level fixtures run inside
    this one.

    _initialized is set to True to avoid auto-init warning log noise in
    tests that don't explicitly call I18n.initialize().

    _listeners uses save-restore pattern (NOT clear-to-None) to preserve the
    ui/i18n.py _sync_i18n_state global subscription registered at module
    load time. Clearing _listeners would break set_locale/initialize → state
    sync → MetaDataManager.invalidate_cache chain, causing test_ui_i18n /
    test_ui_i18n_observable failures. The real pollution source is _locale
    (modified by set_locale), not _listeners (just a callback list, not
    modified by set_locale). Save-restore also cleans up leaky callbacks
    subscribed during test execution.
    """
    from core.i18n import DEFAULT_LOCALE, I18n

    saved_listeners = list(I18n._listeners) if I18n._listeners else None
    I18n._locale = DEFAULT_LOCALE
    I18n._initialized = True
    I18n._missing_keys = {}
    yield
    I18n._locale = DEFAULT_LOCALE
    I18n._initialized = True
    I18n._listeners = saved_listeners
    I18n._missing_keys = {}
