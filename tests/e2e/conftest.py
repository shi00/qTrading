# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import datetime
import io
import json
import logging
import os
import random
import subprocess
import sys
import tarfile
import time
import typing
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import unquote_plus, urlparse

import pytest
import pytest_asyncio

# Session 级 keyring mock — 隔离 E2E 测试对宿主机 keyring 的污染
# 必须在任何可能 import keyring 的项目模块之前生效（参考 tests/conftest.py 的 _MOCK_KEYRING）
# utils/config_handler.py 在模块顶层 import keyring，而本文件通过 strategies/data 间接导入它，
# 故必须在项目 import 之前完成 sys.modules["keyring"] 替换
_E2E_KEYRING_STORE: dict[str, str] = {}
_E2E_ORIGINAL_KEYRING = sys.modules.get("keyring")


def _create_e2e_mock_keyring() -> MagicMock:
    """创建内存 mock keyring，提供 get/set/delete_password 接口。"""

    def get_password(service_name: str, username: str) -> str | None:
        return _E2E_KEYRING_STORE.get(f"{service_name}:{username}")

    def set_password(service_name: str, username: str, password: str) -> None:
        _E2E_KEYRING_STORE[f"{service_name}:{username}"] = password

    def delete_password(service_name: str, username: str) -> None:
        _E2E_KEYRING_STORE.pop(f"{service_name}:{username}", None)

    mock_kr = MagicMock()
    mock_kr.get_password = get_password
    mock_kr.set_password = set_password
    mock_kr.delete_password = delete_password
    mock_kr.errors = MagicMock()
    mock_kr.errors.NoKeyringError = type("NoKeyringError", (Exception,), {})
    mock_kr.errors.PasswordDeleteError = type("PasswordDeleteError", (Exception,), {})
    return mock_kr


_E2E_MOCK_KEYRING = _create_e2e_mock_keyring()
sys.modules["keyring"] = _E2E_MOCK_KEYRING

from tests.e2e._windows_skip import add_windows_skip_option, strip_windows_skipif
from tests.e2e.helpers.anchor_page import AnchorPage
from tests.e2e.helpers.app_launcher import (
    PROJECT_ROOT,
    AppLogPaths,
    _read_log_tail,
    iter_run_log_paths,
    start_flet_app,
)
from tests.e2e.helpers.flet_page import FletPage
from tests.e2e.helpers.seeding_probe import require_seeding_page_ready
from tests.e2e.timeouts import CATEGORY_MARKERS, OVERRIDES, PER_TEST_BUDGET_MS, TIMEOUTS, scale_timeout
from ui.testing.e2e_ids import EIDS

from tests.conftest import _get_test_db_url

logger = logging.getLogger(__name__)

TEST_DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get(
    "E2E_DATABASE_URL",
    _get_test_db_url(),
)


def _extract_db_password_from_url(url: str) -> str:
    """从 DATABASE_URL 中解析密码，用于 E2E 子进程环境变量注入。

    ConfigHandler.save_db_password 在 DB_PASSWORD 环境变量存在时会跳过 keyring 写入，
    避免子进程（独立 Python 进程，不受测试进程 mock 影响）污染宿主机 keyring。
    """
    parsed = urlparse(url)
    if parsed.password:
        return unquote_plus(parsed.password)
    return ""


_E2E_DB_PASSWORD = _extract_db_password_from_url(TEST_DATABASE_URL)
BROWSER_CHANNEL = os.environ.get("E2E_BROWSER_CHANNEL", "chromium")
if not BROWSER_CHANNEL:
    BROWSER_CHANNEL = None

ARTIFACT_DIR = Path(os.environ.get("E2E_ARTIFACT_DIR", "e2e-artifacts"))

TIMEOUT_MULTIPLIER = float(os.environ.get("E2E_TIMEOUT_MULTIPLIER", "1.0"))

# MAJOR-07: E2E 最小视口基线（单一正本）。1280×672 = 1920×1080 @150% 缩放笔记本
# 扣除任务栏后的可用逻辑区域（对齐 app/window_lifecycle.py 的 min_height=640）。
MIN_VIEWPORT: tuple[int, int] = (1280, 672)

from core.i18n import I18n

I18n.initialize("zh")

# A1: 种子数据阈值从被测策略参数派生，消除隐式契约
# 策略改阈值时种子自动跟随，契约由代码强制而非注释维持
from strategies.market import VolumeBreakoutStrategy

_vb_params = {p["name"]: p["default"] for p in VolumeBreakoutStrategy().get_parameters()}
# 必过样本（平安银行）：显式高于 VolumeBreakoutStrategy 阈值
_PA_PCT_CHG_RANGE = (_vb_params["pct_chg_min"] + 1.0, _vb_params["pct_chg_max"] - 1.0)
_PA_TURNOVER_RANGE = (
    _vb_params["turnover_min"] + 0.5,
    _vb_params["turnover_min"] + 3.0,
)
# 必不过样本（贵州茅台）：显式低于 pct_chg_min 阈值
_MT_PCT_CHG_RANGE = (
    max(0.0, _vb_params["pct_chg_min"] - 1.8),
    max(0.0, _vb_params["pct_chg_min"] - 0.5),
)

# A8: 裸 SQL 列清单常量化 — 与 ORM 模型对齐校验
# INSERT 仅写入业务列（省略 updated_at/created_at 等 server_default 列及可空列），
# 故常量是 ORM 列的子集；此处断言子集关系以捕获 schema 漂移/列名拼写错误。
from data.persistence.models import (
    DailyIndicators,
    DailyQuotes,
    IndexDaily,
    StockBasic,
    SyncStatus,
    TradeCal,
)

STOCK_BASIC_COLUMNS = (
    "ts_code",
    "symbol",
    "name",
    "area",
    "industry",
    "market",
    "list_date",
    "list_status",
)
TRADE_CAL_COLUMNS = ("cal_date", "exchange", "is_open", "pretrade_date")
DAILY_QUOTES_COLUMNS = (
    "ts_code",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "change",
    "pct_chg",
    "vol",
    "amount",
    "adj_factor",
)
DAILY_INDICATORS_COLUMNS = (
    "ts_code",
    "trade_date",
    "pe_ttm",
    "pb",
    "ps_ttm",
    "total_mv",
    "circ_mv",
    "turnover_rate",
    "turnover_rate_f",
    "volume_ratio",
)
INDEX_DAILY_COLUMNS = (
    "ts_code",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "change",
    "pct_chg",
    "vol",
    "amount",
)
SYNC_STATUS_COLUMNS = (
    "table_name",
    "last_sync_date",
    "last_data_date",
    "record_count",
    "status",
    "last_result_status",
    "error_count",
)


def _assert_columns_subset(name: str, cols: tuple[str, ...], orm_cls: type) -> None:
    orm_cols = {c.name for c in orm_cls.__table__.columns}
    extra = set(cols) - orm_cols
    assert not extra, f"{name} 含 {orm_cls.__name__} ORM 不存在的列: {extra}"


_assert_columns_subset("STOCK_BASIC_COLUMNS", STOCK_BASIC_COLUMNS, StockBasic)
_assert_columns_subset("TRADE_CAL_COLUMNS", TRADE_CAL_COLUMNS, TradeCal)
_assert_columns_subset("DAILY_QUOTES_COLUMNS", DAILY_QUOTES_COLUMNS, DailyQuotes)
_assert_columns_subset("DAILY_INDICATORS_COLUMNS", DAILY_INDICATORS_COLUMNS, DailyIndicators)
_assert_columns_subset("INDEX_DAILY_COLUMNS", INDEX_DAILY_COLUMNS, IndexDaily)
_assert_columns_subset("SYNC_STATUS_COLUMNS", SYNC_STATUS_COLUMNS, SyncStatus)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def e2e_playwright():
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        yield p


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def e2e_browser(e2e_playwright):
    # 启动期断言 mock 资产与 manifest 一致（引擎 revision / 文件存在 / 摘要）
    mock_root = Path(__file__).resolve().parent / "mock_assets"
    from tests.e2e._asset_manifest import verify_assets

    asset_problems = verify_assets(mock_root)
    if asset_problems:
        preview = "；".join(asset_problems[:5])
        # R9: 不在错误信息中泄露绝对路径（含用户名/工作区路径）
        raise RuntimeError(
            f"E2E mock 资产与 manifest 不一致（共 {len(asset_problems)} 项，前 5 项: {preview}）。"
            "canvaskit 版本由 Flutter engineRevision 决定；升级 flet 后必须重新同步 "
            "tests/e2e/mock_assets/ 并运行 `python -m tests.e2e._asset_manifest` 重新生成清单。"
        )
    # 启动期断言字体缓存完整覆盖 main.dart.js 中所有需缓存字体分片
    # CanvasKit 按需加载，缓存缺失 → route handler abort → CJK 文本节点不生成 → E2E 超时
    fonts_dir = mock_root / "fonts"
    from tests.e2e._font_urls import find_missing_fonts

    missing_fonts = find_missing_fonts(fonts_dir)
    if missing_fonts:
        preview = ", ".join(missing_fonts[:5])
        # R9: 不在错误信息中泄露绝对路径（含用户名/工作区路径）
        raise RuntimeError(
            f"E2E 字体缓存不完整，缺失 {len(missing_fonts)} 个分片（前 5 个: {preview}）。"
            "E2E 离线化要求 tests/e2e/mock_assets/fonts/ 覆盖 main.dart.js 中所有需缓存字体分片"
            "（notosanssc + roboto + notosans）。"
            "请在本地运行 `python scripts/sync_e2e_fonts.py` 同步字体分片，"
            "将 tests/e2e/mock_assets/fonts/ 下新增文件提交后推送。"
        )
    # 禁用 Web 安全：Flet 0.86.3 设置 Cross-Origin-Embedder-Policy: require-corp，
    # 导致跨域 CanvasKit 资源加载被阻止（webglContexts=0）；
    # 用 Playwright route.fulfill() 移除 COEP 头又会触发 Private Network Access 检查，
    # 阻止 Flet WebSocket 连接（ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS）。
    # 直接禁用 Web 安全是 E2E 测试环境下最简洁的解决方案。
    browser = await e2e_playwright.chromium.launch(
        channel=BROWSER_CHANNEL,
        headless=os.environ.get("E2E_HEADED", "0") != "1",
        args=[
            "--disable-web-security",
            "--disable-features=PrivateNetworkAccess,CrossOriginEmbedderPolicy",
        ],
    )
    yield browser
    await browser.close()


def pytest_asyncio_loop_factories() -> dict[str, typing.Callable[[], asyncio.AbstractEventLoop]]:
    """Pytest-asyncio 1.4.0 hook for E2E tests: use ProactorEventLoop on Windows.

    覆盖 tests/conftest.py 中的 pytest_asyncio_loop_factories hook（使用 SelectorEventLoop）。
    E2E 测试需要 ProactorEventLoop：Flet 子进程启动 (subprocess.Popen) 与
    Playwright 异步驱动在 Windows 上依赖 Proactor 事件循环，Selector 不支持子进程。
    """
    if sys.platform == "win32":
        return {"proactor": asyncio.ProactorEventLoop}
    return {"default": asyncio.SelectorEventLoop}


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)


def pytest_addoption(parser: pytest.Parser) -> None:
    """注册 E2E 自定义 CLI 选项."""
    add_windows_skip_option(parser)


def _is_e2e_test_path(config: pytest.Config, path: Path | None) -> bool:
    """判断用例文件是否位于 ``tests/e2e/`` 目录下。"""
    if path is None:
        return False
    e2e_root = (config.rootpath / "tests" / "e2e").resolve()
    try:
        Path(str(path)).resolve().relative_to(e2e_root)
    except ValueError:
        return False
    return True


# E2E 全组测试共享的 session loop scope marker：两个 hook 复用同一实例，
# 避免 loop_scope 值在两处构造时漂移（Mark 为不可变值对象，跨 item 共享安全）
_E2E_SESSION_LOOP_MARKER = pytest.mark.asyncio(loop_scope="session")

# ``slow`` 用例的步骤超时倍率下限（与 _e2e_page_with_viewport 的放大口径一致）
_E2E_SLOW_TIMEOUT_MULTIPLIER_FLOOR = 2.5


def _e2e_category_kind(item: pytest.Item) -> str:
    """取用例的 ``timeout_e2e_*`` 类别键；缺失或重复即收集期失败。

    类别 marker 是整例预算的唯一入口（预算表见 ``tests/e2e/timeouts.py``）。
    静默回退到某个默认类别会把「漏声明」变成不可见的口径漂移，故直接失败。
    """
    declared = [marker.name for marker in item.iter_markers() if marker.name in CATEGORY_MARKERS]
    if len(declared) != 1:
        raise pytest.UsageError(
            f"{Path(str(item.path)).name} 必须且只能声明一个 timeout_e2e_* 类别 marker，"
            f"实际声明 {len(declared)} 个（{sorted(set(declared))}）；"
            "口径见 docs/guides/testing.md「E2E 超时预算（单一口径）」"
        )
    return CATEGORY_MARKERS[declared[0]]


def _inject_per_test_timeout(item: pytest.Item) -> None:
    """按「类别预算 / OVERRIDES → × 倍率」注入整例墙钟预算 ``pytest.mark.timeout``。

    **为什么单一口径（run 52459384473 core-a 实证）**：用例内每一步等待都经
    ``FletPage._tm()`` / ``AnchorPage._tm()`` 乘 ``E2E_TIMEOUT_MULTIPLIER``
    （CI=2.0，``slow`` 用例 2.5），而 ``pytest.mark.timeout(...)`` 若是未缩放的
    静态常量（60/180/600），两者口径不同即出现预算倒挂：单个
    ``expect_visible(15000)`` 在 CI 实际等 30s，一个 60s 的 smoke 用例只要有一次
    点击重试（``retry_until_triggered`` 3 次 × 步骤预算）就撞满 marker，被
    pytest-timeout 的 thread 模式**硬杀**——不写 junit、不落 trace/截图、没有失败
    断言，只剩裸 ``exit code 1``。实证：
    ``test_screener_anchor_click_run_button_triggers_callback`` 在同一 commit
    的前一次运行 call 仅 4.35s 通过，本次却在无任何日志的空转后被 60s marker 杀掉。

    故整例预算不再由测试文件手写，而是与步骤预算共用同一张表和同一倍率：
    整例预算始终等于「设计值 × CI 放缓系数」，任一慢步骤都还能在自己的（已缩放）
    预算内给出**真实失败原因**（``AnchorPage.expect_visible`` 超时还会注入客户端
    失步诊断）。

    ``func_only=True``：pytest-timeout 默认（``func_only=False``）把**整个 runtest
    协议**计入同一计时窗口，于是首个用例的 setup（session 级 ``seed_e2e_data`` 播种，
    deadline 见 ``TIMEOUTS.SEEDING_DEADLINE_S``，实证耗时可达 294s）会吃掉 smoke 的
    60~120s 预算并被硬杀——与上述失效模式同源。改后整例预算只约束**调用阶段**，
    setup / teardown 各自受内部预算约束：播种 ``SEEDING_DEADLINE_S``、应用启动
    ``APP_STARTUP_S``、页面打开 ``TIMEOUTS.PAGE_OPEN``、Playwright 隐式默认
    ``TIMEOUTS.PW_DEFAULT``（均带诊断日志，失败可定位）。
    """
    file_name = Path(str(item.path)).name
    kind = _e2e_category_kind(item)
    override_ms = OVERRIDES.get(file_name)
    base_ms = override_ms if override_ms is not None else PER_TEST_BUDGET_MS[kind]
    multiplier = (
        max(TIMEOUT_MULTIPLIER, _E2E_SLOW_TIMEOUT_MULTIPLIER_FLOOR)
        if item.get_closest_marker("slow") is not None
        else TIMEOUT_MULTIPLIER
    )
    # append=False：前置到 own_markers 首位，pytest-timeout 经
    # item.get_closest_marker("timeout") 取值，首位即生效。marker 单位是秒。
    item.add_marker(
        pytest.mark.timeout(scale_timeout(base_ms, multiplier) / 1000, func_only=True),
        append=False,
    )


@pytest.hookimpl(tryfirst=True)
def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """E2E 测试强制 session loop scope，避免 session fixture 被逐用例重建。

    本 hook 负责把 marker 写入 ``metafunc.definition``：pytest-asyncio 1.4 在其
    ``tryfirst`` 的 ``pytest_generate_tests`` 中按 marker 的 ``loop_scope``
    参数化 ``_asyncio_loop_factory``。marker 若在收集完成后才注入，
    pytest-asyncio 只能按 ``asyncio_default_test_loop_scope=function`` 参数化，
    导致 ``seed_e2e_data`` 等 session-scope async fixture 每个用例都被销毁重建，
    重复执行 ``TRUNCATE ... CASCADE`` 播种；播种与运行中的 Flet 应用并发写库时
    形成 PostgreSQL 死锁（``DeadlockDetectedError``）。

    ``pytest_collection_modifyitems`` 负责把同一 marker 补到实际 item 上：
    pytest 9 的 ``Function`` item 由 module collector 直接创建，definition 上的
    marker 不会自动落到 item，缺少 item marker 时 ``_loop_scope`` 退回 function，
    测试会跑在 function loop 而 session fixtures 在 session loop，跨 loop 访问
    Playwright 对象将永久 hang。

    另：``asyncio_default_test_loop_scope=function``（为 unit/integration 设置）
    也会让 E2E 测试在 function loop 上执行；``e2e_playwright``/``e2e_browser``
    是 session-scope async fixtures，因此 E2E 测试必须与它们共享 session loop。
    """
    definition = metafunc.definition
    if not _is_e2e_test_path(metafunc.config, definition.path):
        return
    # append=False 将 marker 插入 own_markers 列表开头，
    # 确保 pytest-asyncio 的 _resolve_asyncio_marker 返回带 loop_scope=session 的
    # marker，进而按 scope=session 参数化 _asyncio_loop_factory。
    definition.add_marker(_E2E_SESSION_LOOP_MARKER, append=False)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """E2E 用例补齐 session loop scope marker、放大 per-test 超时预算，并执行 Windows E2E skipif 复验。

    marker 虽已在 ``pytest_generate_tests`` 写入 definition（供 pytest-asyncio
    参数化 ``_asyncio_loop_factory``），但 pytest 9 的 ``Function`` item 由
    module collector 直接创建，definition 上的 marker 不会自动落到 item；
    item 的 ``_loop_scope`` 依赖自身 marker，故此处需再补一次。

    per-test 超时预算按类别 marker 从 ``tests/e2e/timeouts.py`` 查表注入
    （理由见 ``_inject_per_test_timeout``）。

    Windows E2E skipif 复验：当 ``--run-windows-skip`` 设置时，临时移除 8 个 Windows
    skipif 用例的 skipif markers，使其在 Windows runner 上实际运行以复验 Flet 0.86.2
    下问题是否仍存在。详见 ``tests/e2e/_windows_skip.py``.
    """
    # Windows E2E skipif 复验：--run-windows-skip 时移除 skipif markers
    unskipped = strip_windows_skipif(config, items)
    if unskipped > 0:
        logger.info("[E2E] --run-windows-skip: un-skipped %d Windows skipif items", unskipped)

    for item in items:
        if not _is_e2e_test_path(config, item.path):
            continue
        # append=False 将 marker 插入到 own_markers 列表开头，
        # 确保 get_closest_marker("asyncio") 返回此 marker（带 loop_scope=session），
        # 而非 pytest-asyncio AUTO 模式添加的无 loop_scope marker。
        # 注意：pytest-asyncio 的 item._loop_scope 是 functools.cached_property，
        # 若任何插件在本 hook 之前访问它，function 会被固化进缓存并使本注入失效；
        # 引入收集早期访问 _loop_scope 的插件时必须重新评估此方案。
        item.add_marker(_E2E_SESSION_LOOP_MARKER, append=False)
        _inject_per_test_timeout(item)


@pytest.fixture(autouse=True, scope="session")
def mock_keyring():
    """Session 级 keyring mock：隔离 E2E 测试对宿主机 keyring 的污染。

    模块加载时已替换 sys.modules["keyring"]，此处 reinforce 并在 session 结束时
    防御性清理 AStockScreener 服务下的凭证残留，避免 mock 失效场景下的污染扩散。
    """
    sys.modules["keyring"] = _E2E_MOCK_KEYRING
    yield
    # 防御性兜底：清理 AStockScreener 服务下的凭证残留
    # 直接操作 _E2E_KEYRING_STORE，避免 import keyring 间接引用可能操作到真实 keyring
    _service = "AStockScreener"
    for _username in ("ts_token", "db_password", "ai_api_key"):
        _E2E_KEYRING_STORE.pop(f"{_service}:{_username}", None)
    # 遍历清理 ai_api_key_* 形式的 provider 凭证（mock store 可枚举）
    for _key in list(_E2E_KEYRING_STORE):
        if _key.startswith(f"{_service}:ai_api_key_"):
            _E2E_KEYRING_STORE.pop(_key, None)
    # 恢复原始 keyring
    if _E2E_ORIGINAL_KEYRING is not None:
        sys.modules["keyring"] = _E2E_ORIGINAL_KEYRING
    else:
        sys.modules.pop("keyring", None)


def _spawn(
    tmp_path_factory,
    config: dict,
    env_overrides: dict,
    *,
    instance_label: str,
    startup_timeout_s: float = 60.0,
) -> tuple:
    cfg_dir = tmp_path_factory.mktemp("e2e_cfg")
    cfg_file = cfg_dir / "user_settings.json"
    cfg_file.write_text(json.dumps(config), encoding="utf-8")
    # tushare SDK set_token() 写入 ~/tk.csv，受限环境（TRAE Sandbox）会拒绝。
    # 将 USERPROFILE 重定向到 session 临时目录，隔离 tushare 文件写入。
    e2e_home = str(tmp_path_factory.mktemp("e2e_home"))

    # embedded 模式下，Flet 子进程应使用 sidecar 启动的 PG URL（config.DB_URL，
    # 由 main.py:157 设置），而非 tests/conftest.py pytest_configure 设置的
    # DATABASE_URL（指向外置 PG localhost:5432，embedded 模式下无服务）。
    # ConfigHandler.get_db_url() Priority 1 (DATABASE_URL env) 会覆盖 Priority 3
    # (config.DB_URL)，导致 Flet 子进程连接错误地址，DB 初始化失败后应用挂起
    # （PR #291 CI run 30193441926 卡死 19 分钟根因）。
    # subprocess.Popen 在调用时复制 env 快照，临时删除 + 恢复是安全的。
    is_embedded = env_overrides.get("QTRADING_DATABASE_MODE", "").lower() == "embedded"
    saved_db_url = os.environ.pop("DATABASE_URL", None) if is_embedded else None
    try:
        proc, url, logs = start_flet_app(
            cfg_file,
            {"USERPROFILE": e2e_home, **env_overrides},
            startup_timeout_s=startup_timeout_s,
            instance_label=instance_label,
        )
    finally:
        if saved_db_url is not None:
            os.environ["DATABASE_URL"] = saved_db_url
    return proc, url, cfg_file, logs


def _terminate(app: "AppServer") -> None:
    proc = app.proc
    proc.terminate()
    try:
        proc.wait(timeout=TIMEOUTS.PROC_TERMINATE_WAIT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=TIMEOUTS.PROC_KILL_WAIT_S)
        except subprocess.TimeoutExpired:
            logger.warning("[E2E] Flet app PID %s 未能在 kill 后回收", proc.pid)


class AppServer:
    def __init__(self, proc, url: str, config_file: Path | None = None, logs: AppLogPaths | None = None):
        self.proc = proc
        self.url = url
        self.config_file = config_file
        # 本实例专属诊断路径；缺失时仅在旧构造方式下回退到 run 级汇总日志。
        self.logs = logs

    @property
    def stdout_log_path(self) -> Path:
        return self.logs.stdout_path if self.logs is not None else PROJECT_ROOT / "logs" / "e2e-flet-app.log"

    @property
    def trace_log_path(self) -> Path:
        return self.logs.trace_path if self.logs is not None else PROJECT_ROOT / "logs" / "main_trace.log"

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def assert_alive(self) -> None:
        if not self.is_alive():
            retcode = self.proc.returncode
            raise RuntimeError(
                f"Flet app process (PID {self.proc.pid}) has exited with code {retcode}. "
                f"URL was {self.url}. Check {self.stdout_log_path} for details."
            )


def _spawn_app_session(
    tmp_path_factory,
    real_sidecar_binary_e2e: str,
    *,
    pool_name: str,
    embedded_url_file: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> AppServer:
    """启动一个 Flet app 实例（embedded 模式），供 session-scoped fixture 复用。

    pool_name: data_root 目录命名（ro/mut），隔离两个 pool 的 PG data 目录。
    embedded_url_file: 若提供，sidecar 启动后将 URL 写入该文件（供 seed_e2e_data 读取）。
                       None 时不设置 QTRADING_EMBEDDED_PG_URL_FILE（与 wizard_app 一致，"" mutates_config 用例不依赖种子数据）。
    extra_env: 附加注入子进程的环境变量（Phase E3 news-risk 场景池用于 NEWS_AISERVICE_MOCK）。
    """
    data_root = tmp_path_factory.mktemp(f"embedded_pg_data_{pool_name}")
    env_overrides: dict[str, str] = {
        "TS_TOKEN": "e2e-dummy-token",
        "AI_API_KEY": "e2e-dummy-key",
        "QTRADING_DATABASE_MODE": "embedded",
        "AUTO_MIGRATE": "true",
        # keyring 25.7.0 原生支持 PYTHON_KEYRING_BACKEND 指定后端。
        # null 后端：set/delete 为 no-op，get 返回 None。
        # 一劳永逸隔离子进程所有 keyring 操作，覆盖 save_provider_credential、
        # _migrate_custom_models_credentials 等无法用 AI_API_KEY 短路的 per-provider 路径。
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        # D21-OTHER-003：Flet 子进程是独立 Python 进程，Playwright page.route 无法
        # 拦截其 Tushare 请求。注入确定性假验证边界（network 失败），使设置页
        # Token 验证 E2E 不依赖真实网络与配额。
        "TUSHARE_VERIFY_FAKE": "network",
        **(extra_env or {}),
    }
    if embedded_url_file is not None:
        env_overrides["QTRADING_EMBEDDED_PG_URL_FILE"] = str(embedded_url_file)
    proc, url, cfg_file, logs = _spawn(
        tmp_path_factory,
        config={
            "onboarding_complete": True,
            "locale": "zh_CN",
            "embedded_pg_enabled": True,
            "embedded_pg_sidecar_path": str(real_sidecar_binary_e2e),
            "embedded_pg_data_root": str(data_root),
        },
        env_overrides=env_overrides,
        instance_label=pool_name,
        startup_timeout_s=TIMEOUTS.APP_STARTUP_S,
    )
    return AppServer(proc, url, cfg_file, logs)


async def _setup_canvaskit_intercept(page) -> None:
    """为 page 设置 CanvasKit + 字体本地化拦截，强制离线化 E2E 测试。

    提取为公共函数供 _make_page 和 _trigger_sidecar_startup_via_browser 复用。

    CRITICAL WORKAROUND for E2E Flakiness:
    Flet's web app downloads canvaskit.js and canvaskit.wasm from
    https://www.gstatic.com/flutter-canvaskit/<engineRevision>/ on startup.
    In CI and sometimes local environments, gstatic.com can be extremely slow or timeout,
    causing the entire Playwright test to fail with a TimeoutError waiting for the page to load.
    To fix this, we intercept canvaskit requests and serve them from local mock_assets.
    Other external requests (icons, etc.) are aborted to force offline mode.
    NOTE: canvaskit 版本由 Flutter engineRevision 决定（见 flutter_bootstrap.js 的 buildConfig）。
    升级 flet 时若 engineRevision 变化，必须同步更新 mock_assets/canvaskit/ 下的文件，
    可从 site-packages/flet_web/web/canvaskit/ 复制对应版本。

    [PITFALL FIX] 拦截外部资源请求，强制离线化 E2E 测试
    坑点：Flet (Flutter Web) 启动时会动态下载 canvaskit.js 和 canvaskit.wasm。
    Playwright E2E 测试如果在 CI 环境或者无头模式下，由于网络波动，加载这两个文件极慢。
    更糟糕的是，如果加载超时，页面渲染会直接卡死在白屏，导致所有元素（如标题、按钮）等待超时 (TimeoutError)。
    解决方案：拦截外部资源请求，canvaskit 命中本地缓存则 fulfill，其余外部请求强制 abort（离线）。
    内部请求（Flet app 本身、data/blob URI）继续放行。

    [PITFALL FIX 2] CJK 回退字体（Noto Sans SC / Roboto）必须本地化，不可依赖 CDN：
    Flutter Web CanvasKit 运行时按需从 fonts.gstatic.com 下载 CJK 回退字体分片 (woff2)。
    若字体请求被 abort 或网络超时，回退字体度量异常会使选股页结果表格布局高度塌陷
    (表头语义节点仅 ~4px)，PaginatedTable 虚拟化窗口构建 0 行 → 行语义节点 (如 "平安银行")
    永久缺失，所有依赖行文本的断言 (expect_result/expect_text) 超时失败。
    解决方案：字体请求按 URL 末尾文件名匹配 mock_assets/fonts/ 本地缓存，命中 fulfill，
    未命中 abort（与 canvaskit 同策略）。字体分片随 Flet 版本变化时需重新同步。

    维护验证（Flet 升级后跑一次即可，URL 没变就无需重下字体）：
      python scripts/sync_e2e_fonts.py
      - 输出 [OK] → 本地缓存继续有效
      - 输出 [ERROR] 缺失 → 自动下载缺失分片，提交 tests/e2e/mock_assets/fonts/ 后推送
    字体 URL 解析逻辑见 tests/e2e/_font_urls.py
    与 scripts/sync_e2e_fonts.py 共享 extract_font_filename，保证 path traversal 防御行为一致
    """

    from tests.e2e._font_urls import extract_canvaskit_relpath, extract_font_filename, is_font_cdn_url

    # 跨域资源 fulfill 时必须携带的 CORS/CORP 头。
    # 原因：Flet 服务器设置 Cross-Origin-Embedder-Policy: require-corp，
    # 即使浏览器禁用了 --disable-web-security，动态 import() 加载跨域
    # CanvasKit/skwasm WASM 仍需 CORS + CORP 头才能通过 COEP 检查。
    _CORS_CORP_HEADERS = {
        "Access-Control-Allow-Origin": "*",
        "Cross-Origin-Resource-Policy": "cross-origin",
    }

    async def intercept_external(route, request):
        url = request.url
        is_internal = url.startswith(("http://localhost", "http://127.0.0.1", "data:", "blob:"))
        path = urlparse(url).path

        # ===== 跨域 CDN 请求：从本地 mock_assets 提供，添加 CORS/CORP 头 =====
        if not is_internal:
            # canvaskit/skwasm/wimp
            if any(k in url for k in ("canvaskit", "skwasm", "wimp")):
                rel_path = extract_canvaskit_relpath(path)
                if rel_path is None:
                    logger.warning("[E2E Intercept] ck relpath None, abort: %s", url)
                    await route.abort()
                    return
                local_path = Path(__file__).resolve().parent / "mock_assets" / "canvaskit" / rel_path
                if local_path.exists():
                    content_type = "application/wasm" if rel_path.endswith(".wasm") else "application/javascript"
                    logger.info("[E2E Intercept] fulfill %s from %s", rel_path, url)
                    await route.fulfill(
                        status=200,
                        content_type=content_type,
                        path=str(local_path),
                        headers=_CORS_CORP_HEADERS,
                    )
                    return
                logger.warning("[E2E Intercept] ck not cached, abort: %s (rel=%s)", url, rel_path)
                await route.abort()
                return
            # 字体（CodeQL 修复：用 is_font_cdn_url 精确匹配 host 而非子串）
            if is_font_cdn_url(url):
                filename = extract_font_filename(path)
                if filename is None:
                    logger.warning("[E2E Intercept] font filename None, abort: %s", url)
                    await route.abort()
                    return
                local_path = Path(__file__).resolve().parent / "mock_assets" / "fonts" / filename
                if local_path.exists():
                    logger.info("[E2E Intercept] fulfill font %s from %s", filename, url)
                    await route.fulfill(
                        status=200,
                        content_type="font/woff2",
                        path=str(local_path),
                        headers=_CORS_CORP_HEADERS,
                    )
                    return
                # 未缓存字体（如 notosanshk/notosanskr/notocoloremoji 等回退字体族）：
                # CanvasKit 对 abort 的字体会无限重试（每帧重新请求），导致 CPU 耗尽
                # 和语义节点不生成 → E2E 卡死。返回 200 + 不匹配的有效字体（如 roboto）
                # 也会破坏回退链（CanvasKit 认为字体已加载，不再回退到 notosanssc）。
                # 解决方案：在 mock_assets/fonts/ 缓存所有被实际请求的回退字体分片。
                # flet 升级后若 CI 出现 "font not cached, abort" 警告并卡死，需从日志
                # 提取被 abort 的字体 URL，下载到 mock_assets/fonts/ 后提交。
                # 参考 PR 373 修复的字体列表（notocoloremoji/notosanshk/notosanskr/notosanssymbols）。
                logger.warning("[E2E Intercept] font not cached, abort: %s", url)
                await route.abort()
                return
            # 其他外部请求：强制离线
            logger.info("[E2E Intercept] abort external: %s", url)
            await route.abort()
            return

        # ===== 同源请求：直接放行 =====
        # COEP/COOP 已通过浏览器启动参数 --disable-web-security +
        # --disable-features=CrossOriginEmbedderPolicy 在浏览器层面禁用，
        # 无需在响应头层面移除。route.fetch() 会破坏 WebSocket 升级请求
        # （Flet main(page) 依赖 WebSocket 触发），必须 route.continue_() 放行。
        await route.continue_()

    await page.route("**/*", intercept_external)


async def _open_context(browser, *, viewport: tuple[int, int] | None = None):
    """E2E ``BrowserContext`` 唯一创建入口：统一注入 Playwright 隐式默认超时。

    ``BrowserContext.set_default_timeout`` 影响所有带 ``timeout`` 参数的方法，
    包括用例从不显式传参的 ``bounding_box()`` / ``ElementHandle.click(force=True)``。
    该默认值不随 ``E2E_TIMEOUT_MULTIPLIER`` 缩放（Playwright 内置 30s），与整例 /
    步骤两层时钟不同源，故在此统一下发 ``scale_timeout(TIMEOUTS.PW_DEFAULT, ·)``，
    保证三层预算同源（见 docs/guides/testing.md「E2E 超时预算（单一口径）」）。
    """
    kwargs = {} if viewport is None else {"viewport": {"width": viewport[0], "height": viewport[1]}}
    context = await browser.new_context(**kwargs)
    context.set_default_timeout(scale_timeout(TIMEOUTS.PW_DEFAULT, TIMEOUT_MULTIPLIER))
    return context


async def _make_page(
    browser,
    app: AppServer,
    request,
    *,
    check_db_error: bool = False,
    viewport: tuple[int, int] = (1400, 900),
) -> FletPage:
    app.assert_alive()
    logger.info("[E2E Page] creating new browser context for %s", request.node.name)

    context = await _open_context(browser, viewport=viewport)
    await context.tracing.start(screenshots=True, snapshots=True)
    page = await context.new_page()

    # 提高浏览器控制台日志级别：error/warning → INFO（CI 可见），log/debug → DEBUG
    def _on_console(msg):
        if msg.type in ("error", "warning"):
            logger.info("[BROWSER CONSOLE] %s: %s", msg.type, msg.text)
        else:
            logger.debug("[BROWSER CONSOLE] %s: %s", msg.type, msg.text)

    page.on("console", _on_console)
    page.on("pageerror", lambda err: logger.info("[BROWSER ERROR] %s", err))
    fp = FletPage(page, timeout_multiplier=TIMEOUT_MULTIPLIER)

    await _setup_canvaskit_intercept(page)

    try:
        logger.info("[E2E Page] opening %s", app.url)
        await fp.open(app.url)
        logger.info("[E2E Page] page opened successfully for %s", request.node.name)
    except Exception as exc:
        logger.warning("[E2E] fp.open(%s) failed: %s", app.url, exc)
        if not app.is_alive():
            logger.error(
                "[E2E] Flet app process died during page open. PID %d, exit code %s",
                app.proc.pid,
                app.proc.returncode,
            )
        await context.close()
        raise

    # Fail-fast: detect error UI (e.g. "数据库初始化失败") instead of
    # waiting for Playwright's 45s timeout on subsequent interactions.
    # Only enabled for flet_app (which calls initialize_services).
    if check_db_error:
        try:
            error_text = I18n.get("error_db_init_failed")
            # 轮询等待错误 UI 出现（fail-fast，替代固定 2s sleep）
            for _ in range(10):  # 最多 2s，每 200ms 检查一次
                if await fp.has_text(error_text):
                    # R9: 不内联日志原文（可能含 DB 连接串/密码），只引用已脱敏的日志工件路径
                    raise RuntimeError(f"Flet app shows DB initialization error UI. See log: {app.stdout_log_path}")
                await page.wait_for_timeout(200)
        except RuntimeError:
            await context.close()
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("[E2E] DB error UI check failed (non-fatal): %s", exc, exc_info=True)

    fp.bind_context((None, None, context, page, request))
    return fp


async def _teardown_page(fp: FletPage, request, *, failed: bool = False) -> None:
    """Function 级 teardown：失败时保存 trace + screenshot，防御性清理残留对话框，关闭 context。"""
    pw_context = fp.get_context()
    if not pw_context:
        return
    _, _, context, page, _request = pw_context
    try:
        if failed:
            name = request.node.name
            try:
                ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("[e2e_teardown] artifact dir creation failed: %s", e)
            # D15-F04: 截图与 trace 归档各自独立尝试，任一失败不得阻断另一个。
            # trace 是排障最关键的工件，不能被 screenshot 失败连坐丢弃。
            try:
                await page.screenshot(path=str(ARTIFACT_DIR / f"{name}.png"))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("[e2e_teardown] screenshot failed: %s", e)
            try:
                await context.tracing.stop(path=str(ARTIFACT_DIR / f"{name}-trace.zip"))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("[e2e_teardown] tracing stop failed: %s", e)
            # Phase 9.1: 失败时防御性清理残留 AlertDialog
            # 按 Escape 关闭可能残留的对话框，防止 Flet 子进程 session 级
            # dialog overlay state 跨用例污染（BrowserContext 隔离 DOM，
            # 但 Flet 子进程 session 级共享，overlay 引用残留可能影响后续用例渲染）
            try:
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(200)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("[e2e_teardown] Escape cleanup failed: %s", e)
        else:
            try:
                await context.tracing.stop()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("[e2e_teardown] tracing stop failed: %s", e)
    finally:
        await context.close()


async def _ensure_mut_locale_zh(fp: FletPage) -> None:
    """mut pool 语言污染兜底：确保 flet_app_mut 内存中的 I18n locale 为 zh_CN。

    语言还原的主路径是用例 finally 块（见 test_settings_language_switch）；UI 操作
    超时失败时 app 内存 locale 会停在 en_US，连坐后续 mutates_config 用例。本函数
    仅对 mutates_config 用例在 page 关闭前兜底，read-only 池不受影响。

    设计要点：
    - 快速检查 has_text(nav_settings_zh)：正常用例几乎无开销（中文存在则 early return）
    - 导航与下拉均走 anchor（EIDS 稳定 id），不依赖当前 locale 的英文/中文文本
    - 恢复失败只 warning 不抛出：避免掩盖原始测试失败
    - R2: asyncio.CancelledError 必须 raise
    """
    nav_settings_zh = I18n.get("nav_settings", locale="zh_CN")
    try:
        if await fp.has_text(nav_settings_zh):
            return
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001  # 兜底探测失败不应阻断 teardown
        logger.debug("[e2e_page] mut pool locale 兜底探测失败: %s", e, exc_info=True)
        return

    logger.warning("[e2e_page] mut pool 检测到语言污染（找不到中文导航文本），尝试通过 UI 恢复 zh_CN")
    try:
        # 延迟导入：conftest 收集期不依赖 pages 模块，避免循环导入
        from tests.e2e.pages import SettingsPage

        I18n.set_locale("zh")  # 恢复后断言用中文文案
        sp = SettingsPage(fp)
        await sp.open(timeout_ms=15000)
        # 直接点 tab anchor：不用 click_tab（其内部断言依赖当前 locale 的 tab 文案）
        await sp.ap.click(EIDS.SETTINGS.tab("system"), timeout_ms=10000)
        await sp.select_language(I18n.get("settings_lang_zh"), timeout_ms=10000)
        for _ in range(25):
            if await fp.has_text(nav_settings_zh):
                logger.info("[e2e_page] mut pool locale 兜底成功恢复 zh_CN")
                return
            await fp.page.wait_for_timeout(200)
        logger.warning("[e2e_page] mut pool locale 兜底未能确认中文恢复")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("[e2e_page] mut pool locale 兜底恢复失败: %s", e, exc_info=True)


def _parse_asyncpg_dsn(sqlalchemy_url: str) -> str:
    """将 SQLAlchemy asyncpg DSN 转换为 asyncpg 原生 DSN。

    postgresql+asyncpg://user:pass@host:port/db → postgresql://user:pass@host:port/db
    """
    return sqlalchemy_url.replace("+asyncpg", "")


def _generate_trade_dates(n_days: int = 60) -> list[date]:
    """生成最近 n_days 个交易日（排除周末），从最新到最旧排列。"""
    today = date.today()
    trading: list[date] = []
    current = today
    while len(trading) < n_days:
        if current.weekday() < 5:  # 周一至周五
            trading.append(current)
        current -= timedelta(days=1)
    trading.reverse()
    return trading


async def _seed_e2e_data(db_url: str) -> None:
    """向测试数据库播种 E2E 所需的基准数据。

    Args:
        db_url: 目标数据库 URL。embedded 模式下为 sidecar 启动后写入文件的 URL；
            external 模式下为 ``TEST_DATABASE_URL``（CI 提供的外置 PostgreSQL）。
    """
    import asyncpg
    from tests._helpers import create_test_engine
    from data.persistence.db_migrator import DatabaseMigrator
    from data.persistence.db_url_override import override_db_url

    # Ensure tables are migrated before seeding
    logger.info("[E2E Seeding] creating test engine")
    engine = create_test_engine(db_url, echo=False)
    try:
        with override_db_url(db_url):
            logger.info("[E2E Seeding] running DatabaseMigrator.init_db")
            await DatabaseMigrator.init_db(engine, auto_migrate=True)
            logger.info("[E2E Seeding] DatabaseMigrator.init_db completed")
    except Exception as e:
        # R9: 脱敏后抛出，用 from None 显式抑制异常链，防原始异常（可能含 DB 连接串）泄漏进 junit XML
        logger.warning("[E2E] DB migration failed during seed: %s", type(e).__name__)
        from utils.sanitizers import DataSanitizer

        raise RuntimeError(f"E2E seed aborted: DB migration failed: {DataSanitizer.sanitize_error(e)}") from None
    finally:
        await engine.dispose()
        logger.info("[E2E Seeding] engine disposed")

    dsn = _parse_asyncpg_dsn(db_url)
    logger.info("[E2E Seeding] connecting asyncpg to sidecar DB")
    conn = await asyncpg.connect(dsn)
    logger.info("[E2E Seeding] asyncpg connected, starting seed transaction")
    try:
        async with conn.transaction():
            # 清理
            await conn.execute(
                """
                TRUNCATE TABLE
                    daily_quotes,
                    daily_indicators,
                    financial_reports,
                    suspend_d,
                    index_daily,
                    sync_status,
                    stock_basic,
                    trade_cal,
                    market_news,
                    news_risk_brief
                CASCADE
                """
            )

            trade_dates = _generate_trade_dates(60)
            # 关键：让 "today" 始终等于种子数据中的最新交易日，而非自然日。
            # 否则在周末/节假日跑 CI 时，sync_status.last_data_date 会是自然日（如周日），
            # 但 daily_quotes.MAX(trade_date) 是上一个交易日（如周五），导致
            # ScreenerDao._get_latest_closed_trade_date 与种子数据不一致，策略查不到任何行。
            today = trade_dates[-1]

            # stock_basic
            await conn.execute(
                f"""
                INSERT INTO stock_basic ({", ".join(STOCK_BASIC_COLUMNS)})
                VALUES
                    ($1, $2, $3, $4, $5, $6, $7, $8),
                    ($9, $10, $11, $12, $13, $14, $15, $16)
                """,
                "000001.SZ",
                "000001",
                "平安银行",
                "深圳",
                "银行",
                "主板",
                date(1991, 4, 3),
                "L",
                "600519.SH",
                "600519",
                "贵州茅台",
                "贵州",
                "白酒",
                "主板",
                date(2001, 8, 27),
                "L",
            )

            # trade_cal — 最近 90 天内所有日期，工作日 is_open=1
            cal_rows = []
            d = date.today() - timedelta(days=90)
            end = date.today()
            while d <= end:
                is_open = 1 if d.weekday() < 5 else 0
                pretrade = d - timedelta(days=3) if d.weekday() == 0 else d - timedelta(days=1)
                cal_rows.append((d, "SSE", is_open, pretrade))
                d += timedelta(days=1)
            await conn.executemany(
                f"INSERT INTO trade_cal ({', '.join(TRADE_CAL_COLUMNS)}) VALUES ($1, $2, $3, $4)",
                cal_rows,
            )

            # daily_quotes — 平安银行 + 贵州茅台 × 60 个交易日
            rng = random.Random(42)
            quote_rows = []
            indicator_rows = []
            for i, td in enumerate(trade_dates):
                # 平安银行：pct_chg/turnover 显式高于 VolumeBreakoutStrategy 阈值（通过过滤）
                pa_close = 12.0 + i * 0.05
                pa_pct_chg = round(rng.uniform(*_PA_PCT_CHG_RANGE), 4)
                pa_pre_close = round(pa_close / (1 + pa_pct_chg / 100), 4)
                pa_change = round(pa_close - pa_pre_close, 4)
                pa_vol = rng.randint(500000, 1000000)
                pa_amount = round(pa_close * pa_vol / 100, 4)
                quote_rows.append(
                    (
                        "000001.SZ",
                        td,
                        round(pa_pre_close - 0.1, 4),
                        round(pa_close + 0.1, 4),
                        round(pa_pre_close - 0.2, 4),
                        pa_close,
                        pa_pre_close,
                        pa_change,
                        pa_pct_chg,
                        pa_vol,
                        pa_amount,
                        1.0,
                    )
                )
                # 贵州茅台：pct_chg 显式低于 pct_chg_min 阈值（不通过过滤）
                mt_close = 1800.0 + i * 0.3
                mt_pct_chg = round(rng.uniform(*_MT_PCT_CHG_RANGE), 4)
                mt_pre_close = round(mt_close / (1 + mt_pct_chg / 100), 4)
                mt_change = round(mt_close - mt_pre_close, 4)
                mt_vol = rng.randint(20000, 40000)
                mt_amount = round(mt_close * mt_vol / 100, 4)
                quote_rows.append(
                    (
                        "600519.SH",
                        td,
                        round(mt_pre_close - 2, 4),
                        round(mt_close + 2, 4),
                        round(mt_pre_close - 5, 4),
                        mt_close,
                        mt_pre_close,
                        mt_change,
                        mt_pct_chg,
                        mt_vol,
                        mt_amount,
                        1.0,
                    )
                )

                # daily_indicators
                pa_turnover = round(rng.uniform(*_PA_TURNOVER_RANGE), 4)
                indicator_rows.append(
                    (
                        "000001.SZ",
                        td,
                        round(rng.uniform(5.0, 8.0), 4),
                        round(rng.uniform(0.5, 0.8), 4),
                        round(rng.uniform(1.5, 2.0), 4),
                        25000000 + i * 10000,
                        25000000 + i * 10000,
                        pa_turnover,
                        round(pa_turnover * 1.1, 4),
                        round(rng.uniform(0.8, 1.5), 4),
                    )
                )
                mt_turnover = round(rng.uniform(0.2, 0.8), 4)
                indicator_rows.append(
                    (
                        "600519.SH",
                        td,
                        round(rng.uniform(30.0, 40.0), 4),
                        round(rng.uniform(10.0, 14.0), 4),
                        round(rng.uniform(13.0, 17.0), 4),
                        220000000 + i * 50000,
                        220000000 + i * 50000,
                        mt_turnover,
                        round(mt_turnover * 1.1, 4),
                        round(rng.uniform(0.5, 1.0), 4),
                    )
                )

            await conn.executemany(
                f"""
                INSERT INTO daily_quotes
                    ({", ".join(DAILY_QUOTES_COLUMNS)})
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                """,
                quote_rows,
            )
            await conn.executemany(
                f"""
                INSERT INTO daily_indicators
                    ({", ".join(DAILY_INDICATORS_COLUMNS)})
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                """,
                indicator_rows,
            )

            # index_daily — 沪深300 × 60 个交易日
            index_rows = []
            idx_close = 3900.0
            for td in trade_dates:
                idx_pct = round(rng.uniform(-0.5, 0.5), 4)
                idx_pre_close = round(idx_close, 4)
                idx_close = round(idx_close * (1 + idx_pct / 100), 4)
                idx_change = round(idx_close - idx_pre_close, 4)
                index_rows.append(
                    (
                        "000300.SH",
                        td,
                        round(idx_close - 5, 4),
                        round(idx_close + 10, 4),
                        round(idx_close - 10, 4),
                        round(idx_close, 4),
                        idx_pre_close,
                        idx_change,
                        idx_pct,
                        rng.randint(50000000, 80000000),
                        round(rng.uniform(3000000, 5000000), 4),
                    )
                )
            await conn.executemany(
                f"""
                INSERT INTO index_daily
                    ({", ".join(INDEX_DAILY_COLUMNS)})
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """,
                index_rows,
            )

            # market_news — 平安银行 30 天窗口内的证据文档（新闻风险解读 E3）。
            # 证据加载落在 market_news 表（get_market_news_documents 按 ts_code 读取），
            # 使打开详情进入证据模式时有材料可展示；publish_time 用 naive UTC（DB 存 UTC）。
            _nr_now_utc = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
            _nr_news_rows = [
                (
                    "平安银行发布2026年度中期权益分派预案 每股派现0.28元",
                    "平安银行披露2026年度中期利润分配方案，拟向全体股东每10股派发现金红利2.8元，"
                    "合计拟派发现金股利总额约54亿元，分红比例较上年同期有所提升。",
                    "a" * 64,
                    _nr_now_utc - datetime.timedelta(days=2, hours=3),
                    "巨潮资讯",
                    "000001.SZ",
                    "announcement",
                    "neutral",
                ),
                (
                    "平安银行召开2026年半年度业绩说明会",
                    "平安银行管理层在业绩说明会上表示，将有序压降高风险资产占比，零售转型进入深水区，"
                    "全年资产质量有望维持稳定。",
                    "b" * 64,
                    _nr_now_utc - datetime.timedelta(days=5, hours=1),
                    "巨潮资讯",
                    "000001.SZ",
                    "announcement",
                    "neutral",
                ),
                (
                    "市场关注平安银行净息差与资产质量走势",
                    "多家券商发布研报关注平安银行净息差收窄压力，认为其拨备覆盖率充足，风险抵补能力稳健，维持评级。",
                    "c" * 64,
                    _nr_now_utc - datetime.timedelta(days=1, hours=6),
                    "新浪财经",
                    "000001.SZ",
                    "news",
                    "neutral",
                ),
            ]
            await conn.executemany(
                """
                INSERT INTO market_news
                    (title, content, content_hash, publish_time, source, ts_code, source_kind, sentiment)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                _nr_news_rows,
            )

            # sync_status — 质量门控评级依据
            sync_rows = [
                ("daily_quotes", today, today, 120, "success", "success", 0),
                ("daily_indicators", today, today, 120, "success", "success", 0),
                ("financial_reports", today, today, 0, "success", "empty", 0),
                ("stock_basic", today, today, 2, "success", "success", 0),
                ("trade_cal", today, today, len(cal_rows), "success", "success", 0),
                ("index_daily", today, today, 60, "success", "success", 0),
            ]
            await conn.executemany(
                f"""
                INSERT INTO sync_status
                    ({", ".join(SYNC_STATUS_COLUMNS)})
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                sync_rows,
            )

            # suspend_d — 空表（无停牌记录，确保 is_tradable=TRUE）
            # financial_reports — 空表（volume_breakout 不依赖此数据）

            # A8: 关键表计数断言 — 期望计数从播种数据派生，计数不符抛 RuntimeError
            # 表名为硬编码字面量（非用户输入），无 SQL 注入风险
            _expected_counts = {
                "stock_basic": 2,
                "daily_quotes": len(quote_rows),
                "daily_indicators": len(indicator_rows),
                "trade_cal": len(cal_rows),
                "index_daily": len(index_rows),
            }
            for _table, _expected in _expected_counts.items():
                _actual = await conn.fetchval(f"SELECT count(*) FROM {_table}")
                if _actual != _expected:
                    raise RuntimeError(f"E2E seed 计数不符: table={_table}, expected={_expected}, actual={_actual}")

            # A9: 业务不变量自检 — 用与 ScreenerDao 完全相同的查询逻辑，验证
            # volume_breakout 策略默认参数下能命中"平安银行"。这是防御性契约：
            # 一旦未来有人改动阈值/表结构/seed 逻辑导致策略查不到数据，
            # 在 seed 阶段就报错，而不是让 5 个 E2E 测试在 30s 超时后才失败。
            _latest_td = await conn.fetchval("SELECT MAX(trade_date) FROM daily_quotes")
            if _latest_td != today:
                raise RuntimeError(
                    f"E2E seed 日期不一致: daily_quotes.MAX(trade_date)={_latest_td} 应等于最新交易日 today={today}"
                )

            _hit_count = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM daily_quotes q
                JOIN daily_indicators i ON q.ts_code = i.ts_code AND q.trade_date = i.trade_date
                WHERE q.ts_code = '000001.SZ'
                  AND q.trade_date = $1
                  AND q.pct_chg BETWEEN $2 AND $3
                  AND i.turnover_rate > $4
                """,
                today,
                _vb_params["pct_chg_min"],
                _vb_params["pct_chg_max"],
                _vb_params["turnover_min"],
            )
            if _hit_count == 0:
                raise RuntimeError(
                    "E2E seed 业务不变量失败: 平安银行在最新交易日 "
                    f"{today} 未满足 volume_breakout 默认参数 "
                    f"(pct_chg ∈ [{_vb_params['pct_chg_min']}, {_vb_params['pct_chg_max']}], "
                    f"turnover_rate > {_vb_params['turnover_min']})"
                )

        logger.info("[E2E Seeding] Database seeded successfully.")
    finally:
        await conn.close()


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def _ensure_e2e_db() -> None:
    """确保 E2E worker 的 ``test_astock_<worker>`` DB 存在。

    等价 ``tests/integration/conftest.py`` 的 ``_ensure_test_db``，
    因 conftest 作用域规则不对 ``tests/e2e/`` 生效（integration 的
    ``_ensure_test_db`` + ``db_schema_ready`` autouse fixture 仅对
    ``tests/integration/`` 子目录生效），此处显式调用以补齐 E2E 路径。

    根因 1（主因）：E2E 强制用 ProactorEventLoop（``pytest_asyncio_loop_factories``
    hook，subprocess.Popen + Playwright 需要），但 asyncpg 的 socket I/O 与
    Proactor 的 IOCP 模型不兼容，抛 ``ConnectionDoesNotExistError``。

    根因 2（协同因）：``_seed_e2e_data`` 只调 ``DatabaseMigrator.init_db``（建 schema），
    不创建 DB 本身。worker 若只跑 E2E，``test_astock_<worker>`` DB 永远不会被创建。

    修复：在独立线程中用 ``SelectorEventLoop`` 跑 ``_ensure_test_db``，避开
    ProactorEventLoop + asyncpg 兼容性问题。``asyncio.to_thread`` 在当前
    ProactorEventLoop 中调度，函数体在 default executor 线程中执行；新线程
    显式创建 ``SelectorEventLoop``（不修改全局 event_loop_policy，避免污染主线程）。

    embedded 模式跳过：``QTRADING_DATABASE_MODE=embedded`` 时，app 内部
    ``prepare_database_runtime()`` + ``TaskManager.init_db`` 管理 sidecar PG
    的 DB 创建与迁移（``flet_app`` / ``wizard_app`` 通过 ``env_overrides`` 显式
    设置 ``QTRADING_DATABASE_MODE=embedded`` + ``QTRADING_EMBEDDED_PG_URL_FILE``，
    sidecar 启动后 URL 写入文件供主进程读取播种）。此 fixture 无需也不应预创建
    外置 ``test_astock`` DB（sidecar 由 Flet 子进程启动，端口随机+密码在文件中）。

    默认值 ``"embedded"``：与生产代码默认值一致（spec.md §3 不变量 1）。
    external 模式（CI 显式设置 ``QTRADING_DATABASE_MODE=external``）下创建外置 DB。
    """
    if os.environ.get("QTRADING_DATABASE_MODE", "embedded").lower() == "embedded":
        return
    from tests.integration.conftest import _ensure_test_db

    def _run_in_selector_loop() -> None:
        # NOTE(lazy): Uses asyncio.SelectorEventLoop()/asyncio.new_event_loop() to run _ensure_test_db in a dedicated selector loop on a worker thread (avoids ProactorEventLoop+asyncpg incompatibility on Windows). ceiling: asyncio.new_event_loop 在 Python 3.13 仍可用, 未来版本可能 deprecate (暂无明确版本). upgrade: 项目升级 Python 3.16 前改用 asyncio.Runner.
        loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        try:
            loop.run_until_complete(_ensure_test_db())
        finally:
            loop.close()

    await asyncio.to_thread(_run_in_selector_loop)


async def _trigger_sidecar_startup_via_browser(
    flet_app: AppServer,
    e2e_browser,
    embedded_url_file: Path,
    *,
    timeout_s: float = TIMEOUTS.SEEDING_DEADLINE_S,
):
    """创建临时浏览器 page 连接 Flet app，触发 main(page)，等待 sidecar 启动 + 页面初始化完成。

    根因：Flet Web 模式下 ``main(page)`` 仅在浏览器 page 连接（WebSocket）时才执行。
    ``flet_app`` fixture 启动 Flet web server 后无浏览器连接，``prepare_database_runtime``
    未被调用，sidecar 未启动，URL 文件未写入。本函数创建临时 page 触发 ``main(page)``，
    等待 URL 文件出现 + 页面完全初始化成功后**保持 page 打开**（不关闭），返回 context 给调用方。

    保持 page 打开的原因：关闭 page 会触发 Flet 取消第一次 ``main(page)`` 协程，
    可能导致 CacheManager 等单例资源被清理，第二次 ``main(page)``（e2e_page fixture）
    的 DB 初始化失败。保持 page 打开让第一次 ``main(page)`` 持续运行，单例资源保持有效，
    第二次 ``main(page)`` 复用已初始化的单例。context 由 ``seed_e2e_data`` fixture
    在 teardown 时关闭；失败/取消路径由本函数的 ``finally`` 回收（恰好关闭一次）。

    为什么必须等页面初始化完成再播种数据：
    - 第一次 main(page) 会执行完整初始化（sidecar 启动 + DB 迁移 + 服务初始化）
    - 如果 sidecar 刚启动就播种数据，会与 main(page) 的 alembic upgrade 产生竞态
    - 等导航栏文本出现（说明初始化完成）再播种，确保单例完全就绪

    timeout_s=600：PR #291 CI run 30197078577 在 300s timeout 时被取消（sidecar URL
    6s 出现，但 main(page) 后续流程：CacheManager.init_db → alembic upgrade head →
    TaskManager.init_db → UI 渲染在 294s 内未完成）。alembic upgrade head 首次迁移
    需创建 15+ 张表，Windows CI runner 上磁盘 IO 慢导致超时。600s 为播种等待上界
    （整例预算由 tests/e2e/timeouts.py 的 real 类别按倍率注入），留余量。E2E 已按 4 组矩阵拆分（见 ci_cd.yml 的 e2e-tests-windows），单组实测
    wall clock ≤ 11 分钟。
    """
    logger.info("[E2E Seeding] triggering main(page) via temp browser page to start sidecar")
    context = await _open_context(e2e_browser)
    page = await context.new_page()

    # 捕获浏览器 console/error 日志：error/warning → INFO（CI 可见），log/debug → DEBUG
    def _on_seeding_console(msg):
        if msg.type in ("error", "warning"):
            logger.info("[E2E Seeding BROWSER CONSOLE] %s: %s", msg.type, msg.text)
        else:
            logger.debug("[E2E Seeding BROWSER CONSOLE] %s: %s", msg.type, msg.text)

    page.on("console", _on_seeding_console)
    page.on("pageerror", lambda err: logger.info("[E2E Seeding BROWSER ERROR] %s", err))
    await _setup_canvaskit_intercept(page)

    try:
        # wait_until="domcontentloaded"：networkidle 因 WebSocket 持久连接永远不满足，
        # 60s 超时后 Playwright 取消导航，中断 flutter_bootstrap.js 执行。
        # domcontentloaded 在 DOM 解析完成后立即返回，不等待网络空闲，
        # 让 Flutter Web 的异步脚本（flutter_bootstrap.js）继续执行。
        await page.goto(
            flet_app.url,
            wait_until="domcontentloaded",
            timeout=scale_timeout(TIMEOUTS.PAGE_GOTO, TIMEOUT_MULTIPLIER),
        )
    except Exception as e:
        logger.warning("[E2E Seeding] goto %s failed (non-fatal): %s", flet_app.url, e)

    # 触发 Flutter Web 语义节点初始化（与 FletPage.open 一致）。
    # 根因：Flutter Web 在某些浏览器/环境下需要用户交互（click flt-semantics-placeholder）
    # 才会初始化语义节点（flt-semantic）。不做这步，导航栏文本不会出现在 DOM 中，
    # _trigger_sidecar_startup_via_browser 会一直等待 nav_screener 文本超时
    # （PR #291 CI run 30349785480 卡死 554s 根因：DOM 诊断 fltSemanticsPlaceholder:True
    # 但 fltSemantic:False，main(page) 服务端已完成但浏览器端语义节点未初始化）。
    try:
        await page.wait_for_selector(
            "flutter-view, flt-glass-pane, flt-semantics-placeholder",
            timeout=scale_timeout(TIMEOUTS.PAGE_OPEN, TIMEOUT_MULTIPLIER),
        )
        ph = page.locator("flt-semantics-placeholder")
        if await ph.count() > 0:
            await ph.first.dispatch_event("click")
            await page.wait_for_selector("flt-semantics", timeout=scale_timeout(TIMEOUTS.PAGE_OPEN, TIMEOUT_MULTIPLIER))
        logger.info("[E2E Seeding] Flutter Web semantics initialized")
    except Exception as e:
        logger.warning("[E2E Seeding] Flutter Web semantics init failed (non-fatal): %s", e)

    from playwright.async_api import Error as PlaywrightError

    # 仅 Playwright 等待/定位类暂态失败可重试；错误 UI 等确定性失败由
    # require_seeding_page_ready 直接抛出，不得在此处被 except 捕获（D21-OTHER-004）。
    retryable_probe_errors: tuple[type[BaseException], ...] = (PlaywrightError, TimeoutError)

    deadline = time.monotonic() + timeout_s
    url_file_appeared = False
    last_diag_log = 0.0
    deliver_context = False
    try:
        while time.monotonic() < deadline:
            if not url_file_appeared and embedded_url_file.exists():
                elapsed = timeout_s - (deadline - time.monotonic())
                logger.info("[E2E Seeding] URL file appeared after %.1fs", elapsed)
                url_file_appeared = True
                last_diag_log = time.monotonic()
            if not flet_app.is_alive():
                # 退出码与 app 日志尾部内联进异常消息：app 子进程日志只落盘，CI job 日志默认
                # 看不到，仅提示「Check logs/...」会让 setup error 缺少根因证据
                # （2026-11-05 run 42008447714 的 3 个 setup error 即此形态）。
                log_tail = _read_log_tail(flet_app.stdout_log_path, max_chars=4000)
                raise RuntimeError(
                    f"Flet app process (PID {flet_app.proc.pid}) exited during sidecar startup "
                    f"with code {flet_app.proc.poll()}. Check {flet_app.stdout_log_path} for details. "
                    f"Log tail:\n{log_tail}"
                )
            if url_file_appeared:
                # 探测只吞暂态异常；命中错误 UI 时 helper 直接抛 SeedingProbeFailure，
                # 若包进 try/except 就会退化为 600s 通用超时（D21-OTHER-004）。
                if await require_seeding_page_ready(
                    page,
                    error_text=I18n.get("error_db_init_failed"),
                    ready_text=I18n.get("nav_screener"),
                    retryable_errors=retryable_probe_errors,
                ):
                    elapsed = timeout_s - (deadline - time.monotonic())
                    logger.info("[E2E Seeding] page initialized after %.1fs", elapsed)
                    deliver_context = True
                    return context
                # 每 30 秒输出一次页面状态诊断，便于定位 main(page) 卡死位置
                if time.monotonic() - last_diag_log >= 30.0:
                    elapsed = timeout_s - (deadline - time.monotonic())
                    try:
                        title = await page.title()
                        url = page.url
                        # 浏览器端 DOM 诊断：检查 Flutter Web 是否加载、文本是否在 DOM 中
                        dom_diag = await page.evaluate(
                            """() => {
                                const diag = {};
                                diag.bodyLength = document.body ? document.body.innerHTML.length : 0;
                                diag.fltGlassPane = !!document.querySelector('flt-glass-pane');
                                diag.fltSemantic = !!document.querySelector('flt-semantic');
                                diag.fltSemanticsPlaceholder = !!document.querySelector('flt-semantics-placeholder');
                                diag.canvases = document.querySelectorAll('canvas').length;
                                // 检查 flt-glass-pane 的 shadow DOM（Flutter Web 可能把 canvas 放在 shadow DOM 里）
                                const glassPane = document.querySelector('flt-glass-pane');
                                if (glassPane && glassPane.shadowRoot) {
                                    diag.shadowCanvases = glassPane.shadowRoot.querySelectorAll('canvas').length;
                                    diag.shadowSceneHost = !!glassPane.shadowRoot.querySelector('flt-scene-host');
                                    diag.shadowInnerHtmlLen = glassPane.shadowRoot.innerHTML.length;
                                } else {
                                    diag.shadowCanvases = 0;
                                    diag.shadowSceneHost = false;
                                    diag.shadowInnerHtmlLen = 0;
                                }
                                // 检查 WebGL 上下文
                                diag.webglContexts = 0;
                                const allCanvases = document.querySelectorAll('canvas');
                                for (const c of allCanvases) {
                                    try {
                                        if (c.getContext('webgl') || c.getContext('webgl2')) diag.webglContexts++;
                                    } catch(e) {}
                                }
                                // 检查 Flutter/Dart 全局变量
                                // Flutter Web 0.86.x: _flutter.loader（不是 _flutterLoader）
                                diag.hasFlutter = typeof _flutter !== 'undefined' && !!_flutter.loader;
                                diag.hasDart = typeof _flutter !== 'undefined' && !!_flutter.loader;
                                // 查找所有文本节点（去除空白）
                                const walker = document.createTreeWalker(
                                    document.body,
                                    NodeFilter.SHOW_TEXT,
                                    { acceptNode: (node) => node.textContent.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT }
                                );
                                const texts = [];
                                let node;
                                while (node = walker.nextNode()) {
                                    texts.push(node.textContent.trim());
                                    if (texts.length >= 10) break;
                                }
                                diag.textSamples = texts;
                                diag.navScreenerInDom = document.body.innerHTML.includes('智能选股');
                                return diag;
                            }"""
                        )
                        logger.info(
                            "[E2E Seeding] still waiting for page init after %.1fs (title=%r, url=%r, dom_diag=%s)",
                            elapsed,
                            title,
                            url,
                            dom_diag,
                        )
                    except Exception as diag_err:  # 仅诊断输出，不参与等待/失败判定
                        logger.info(
                            "[E2E Seeding] still waiting for page init after %.1fs (diag failed: %s)",
                            elapsed,
                            diag_err,
                        )
                    # 读取本实例 Flet app 日志 tail 输出到 CI 日志，定位 main(page) 服务端卡死位置。
                    # 根因：浏览器端 DOM 诊断只能看到 Flutter Web 框架状态，无法看到 Python
                    # 服务端 main(page) 执行进度。main(page) 卡在 CacheManager/init_services
                    # 时，浏览器端会一直等待渲染指令，DOM 诊断始终相同。读取本实例 stdout
                    # 日志能直接看到 main(page) 执行到了哪一步。
                    try:
                        log_tail = _read_log_tail(flet_app.stdout_log_path, max_chars=4000)
                        logger.info("[E2E Seeding] Flet app log tail:\n%s", log_tail)
                        # 额外读取本实例 main_trace.log（绕过 logging/stdout 的直接文件日志），
                        # 用于定位 page.render 是否阻塞、阻塞在哪一步。
                        trace_tail = _read_log_tail(flet_app.trace_log_path, max_chars=4000)
                        logger.info("[E2E Seeding] main_trace.log tail:\n%s", trace_tail)
                    except Exception as log_err:  # noqa: BLE001
                        logger.debug("[E2E Seeding] Flet app log read failed: %s", log_err)
                    last_diag_log = time.monotonic()
            await asyncio.sleep(2.0)
        # 超时前保存截图和页面内容，便于诊断
        try:
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(ARTIFACT_DIR / "seed-timeout.png"))
            content = await page.content()
            (ARTIFACT_DIR / "seed-timeout.html").write_text(content, encoding="utf-8")
            title = await page.title()
            logger.error(
                "[E2E Seeding] timeout after %.1fs: title=%r, url=%r, screenshot+html saved to %s",
                timeout_s,
                title,
                page.url,
                ARTIFACT_DIR,
            )
            # 超时时也读取本实例 main_trace.log，定位 page.render 阻塞点
            try:
                trace_tail = _read_log_tail(flet_app.trace_log_path, max_chars=8000)
                logger.error("[E2E Seeding] main_trace.log tail on timeout:\n%s", trace_tail)
            except Exception as trace_err:  # noqa: BLE001
                logger.error("[E2E Seeding] main_trace.log read failed: %s", trace_err)
        except Exception as diag_err:  # 仅诊断输出，不覆盖下面的超时异常
            logger.error("[E2E Seeding] timeout diag failed: %s", diag_err)
        raise RuntimeError(
            f"Timeout waiting for sidecar + page init within {timeout_s}s. "
            "Sidecar may have failed to start or page init failed. "
            f"Check {flet_app.stdout_log_path} for details."
        )
    finally:
        # 未交付给调用方时必须回收 context（成功路径由 seed_e2e_data /
        # warmup_flet_app_mut 的 teardown 关闭，保持第一次 main(page) 继续运行）。
        # 清理失败只记录，不得覆盖主异常及其异常链。
        if not deliver_context:
            try:
                await context.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("[E2E Seeding] context.close() failed during cleanup: %s", exc, exc_info=True)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def seed_e2e_data(
    _ensure_e2e_db: None,
    flet_app: AppServer,
    embedded_url_file: Path,
    e2e_browser,
):
    """Session 级数据库播种：在所有 E2E 测试之前注入基准数据。

    显式依赖 ``_ensure_e2e_db`` 保证 DB 已创建（避免隐式时序脆弱性）。
    显式依赖 ``flet_app`` 保证 Flet web server 已启动。
    显式依赖 ``e2e_browser``：embedded 模式下需创建临时 page 触发 ``main(page)``，
    使 ``prepare_database_runtime`` 启动 sidecar 并写入 URL 文件。

    与 ``_ensure_e2e_db`` 同样在独立线程中用 ``SelectorEventLoop`` 跑：
    ``_seed_e2e_data`` 内部调用 ``DatabaseMigrator.init_db``（SQLAlchemy async
    engine + asyncpg driver）和 ``asyncpg.connect``，均受根因 1（ProactorEventLoop
    + asyncpg 不兼容）影响，必须在 ``SelectorEventLoop`` 中执行。

    embedded 模式下（默认，与生产代码默认值一致，spec.md §3 不变量 1）：
    1. Flet Web 模式下 ``main(page)`` 仅在浏览器连接时才执行，``flet_app`` fixture
       启动 Flet web server 后无浏览器连接，sidecar 不会启动。
    2. 本 fixture 创建临时浏览器 page 连接 Flet app，触发 ``main(page)``，
       等待 sidecar 启动 + URL 文件写入。
    3. 读取 URL 文件获取 sidecar URL，播种数据。
    4. 保持临时 page 打开直到 fixture teardown（防止第一次 ``main(page)`` 被取消
       导致单例资源被清理，影响后续 ``e2e_page`` 的 DB 初始化）。
    external 模式下用 ``TEST_DATABASE_URL``（CI 提供的外置 PostgreSQL，向后兼容路径）。
    """
    # embedded 模式从文件读取 sidecar URL；external 模式用 TEST_DATABASE_URL
    # keep_alive_context: 保持临时 page 打开，防止第一次 main(page) 被取消
    keep_alive_context = None
    if os.environ.get("QTRADING_DATABASE_MODE", "embedded").lower() == "embedded":
        # Flet Web 模式下 main(page) 仅在浏览器连接时才执行。
        # flet_app fixture 启动 Flet web server 后无浏览器连接，sidecar 未启动。
        # 需创建临时 page 触发 main(page)，等待 URL 文件出现。
        logger.info("[E2E Seeding] checking embedded_url_file: %s", embedded_url_file)
        if not embedded_url_file.exists():
            logger.info("[E2E Seeding] embedded_url_file not found, triggering sidecar via browser")
            keep_alive_context = await _trigger_sidecar_startup_via_browser(
                flet_app, e2e_browser, embedded_url_file, timeout_s=TIMEOUTS.SEEDING_DEADLINE_S
            )
        else:
            logger.info("[E2E Seeding] embedded_url_file already exists, sidecar auto-started")
        if not embedded_url_file.exists():
            raise RuntimeError(
                f"embedded_url_file not found at {embedded_url_file}; "
                "sidecar may have failed to start or QTRADING_EMBEDDED_PG_URL_FILE not set"
            )
        db_url = embedded_url_file.read_text(encoding="utf-8").strip()
        if not db_url:
            raise RuntimeError(f"embedded_url_file is empty: {embedded_url_file}")
        logger.info("[E2E Seeding] using embedded sidecar URL from %s", embedded_url_file)
    else:
        db_url = TEST_DATABASE_URL
        logger.info("[E2E Seeding] using external TEST_DATABASE_URL")

    logger.info("[E2E Seeding] start _seed_e2e_data in SelectorEventLoop thread")

    def _run_in_selector_loop() -> None:
        # NOTE(lazy): Uses asyncio.SelectorEventLoop()/asyncio.new_event_loop() to run _seed_e2e_data in a dedicated selector loop on a worker thread (avoids ProactorEventLoop+asyncpg incompatibility on Windows). ceiling: asyncio.new_event_loop 在 Python 3.13 仍可用, 未来版本可能 deprecate (暂无明确版本). upgrade: 项目升级 Python 3.16 前改用 asyncio.Runner.
        loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        try:
            loop.run_until_complete(_seed_e2e_data(db_url))
        finally:
            loop.close()

    await asyncio.to_thread(_run_in_selector_loop)
    yield
    # teardown: 关闭临时 page（所有测试完成后，不再需要保持第一次 main(page) 运行）
    if keep_alive_context is not None:
        await keep_alive_context.close()
        logger.info("[E2E Seeding] keep-alive context closed")


@pytest.fixture(scope="session")
def embedded_url_file(tmp_path_factory):
    """提供 sidecar URL 文件路径（E2E 主进程与 Flet 子进程共享）。

    Flet 子进程启动 sidecar 后，由 ``prepare_database_runtime`` 把 sidecar URL
    写入此文件（路径通过 ``QTRADING_EMBEDDED_PG_URL_FILE`` 环境变量传递）。
    E2E 主进程读取此文件获取 sidecar URL，用于连接 sidecar DB 播种数据。

    生产代码默认不设置 ``QTRADING_EMBEDDED_PG_URL_FILE``，此文件仅 E2E 测试使用。
    """
    return tmp_path_factory.mktemp("embedded_url") / "sidecar.url"


@pytest.fixture(scope="session")
def flet_app_ro(tmp_path_factory, real_sidecar_binary_e2e, embedded_url_file):
    """Read-only session pool：read-only 用例共享，永不被 mutating 用例访问。

    双 pool 隔离（方案 §4.3 Level 2）：消除 read-only 池被 mutating 池连坐污染。
    sidecar URL 写入 embedded_url_file 供 seed_e2e_data 读取播种。
    """
    print("[E2E DIAG] flet_app_ro: spawning (pool=ro)", flush=True)
    app = _spawn_app_session(
        tmp_path_factory,
        real_sidecar_binary_e2e,
        pool_name="ro",
        embedded_url_file=embedded_url_file,
    )
    print(
        f"[E2E DIAG] flet_app_ro: ready, proc.pid={app.proc.pid}, url={app.url}",
        flush=True,
    )
    yield app
    print(f"[E2E DIAG] flet_app_ro: teardown, terminating proc {app.proc.pid}", flush=True)
    _terminate(app)


@pytest.fixture(scope="session")
def embedded_url_file_mut(tmp_path_factory):
    """提供 flet_app_mut 预热使用的 sidecar URL 文件路径。"""
    return tmp_path_factory.mktemp("embedded_url_mut") / "sidecar.url"


@pytest.fixture(scope="session")
def flet_app_mut(tmp_path_factory, real_sidecar_binary_e2e, embedded_url_file_mut):
    """Mutating session pool：mutates_config 用例独立共享，与 read-only 池隔离。

    pristine_config 只在此池内还原；提供 embedded_url_file_mut 供 warmup_flet_app_mut
    预热 sidecar PG + main(page) 初始化。
    """
    print("[E2E DIAG] flet_app_mut: spawning (pool=mut)", flush=True)
    app = _spawn_app_session(
        tmp_path_factory,
        real_sidecar_binary_e2e,
        pool_name="mut",
        embedded_url_file=embedded_url_file_mut,
    )
    print(
        f"[E2E DIAG] flet_app_mut: ready, proc.pid={app.proc.pid}, url={app.url}",
        flush=True,
    )
    yield app
    print(f"[E2E DIAG] flet_app_mut: teardown, terminating proc {app.proc.pid}", flush=True)
    _terminate(app)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def warmup_flet_app_mut(e2e_browser, flet_app_mut: AppServer, embedded_url_file_mut: Path):
    """预热 flet_app_mut：启动 Flet 子进程后触发 main(page) 连接，等待 sidecar + DB 初始化完成。

    与 seed_e2e_data 预热 flet_app_ro 机制一致：保持 keep-alive 浏览器页面打开，
    确保 flet_app_mut 的单例资源与 sidecar PG 在测试执行前完全就绪。
    """
    keep_alive_context = None
    if not embedded_url_file_mut.exists():
        logger.info("[E2E Warmup] triggering main(page) via browser to warm up flet_app_mut")
        keep_alive_context = await _trigger_sidecar_startup_via_browser(
            flet_app_mut, e2e_browser, embedded_url_file_mut, timeout_s=TIMEOUTS.SEEDING_DEADLINE_S
        )
    else:
        logger.info("[E2E Warmup] embedded_url_file_mut already exists, flet_app_mut auto-started")
    yield
    if keep_alive_context is not None:
        await keep_alive_context.close()
        logger.info("[E2E Warmup] keep-alive context for flet_app_mut closed")


@pytest.fixture(scope="session")
def flet_app(flet_app_ro: AppServer) -> AppServer:
    """Backward-compat alias → flet_app_ro。

    保留以兼容 seed_e2e_data（仍依赖 flet_app 名字）。新代码应直接用 flet_app_ro。
    """
    return flet_app_ro


@pytest.fixture(scope="session")
def wizard_app(tmp_path_factory, real_sidecar_binary_e2e):
    """Onboarding wizard app（embedded 模式，与生产代码默认值一致）。

    不设置 ``QTRADING_EMBEDDED_PG_URL_FILE``：onboarding 测试不依赖种子数据，
    sidecar URL 无需写入文件供主进程读取。``flet_app`` fixture 才需要 URL 文件
    （``seed_e2e_data`` 通过它连接 sidecar DB 播种）。
    """
    data_root = tmp_path_factory.mktemp("embedded_pg_data_wizard")
    proc, url, cfg_file, logs = _spawn(
        tmp_path_factory,
        config={
            "locale": "zh_CN",
            "embedded_pg_enabled": True,
            "embedded_pg_sidecar_path": str(real_sidecar_binary_e2e),
            "embedded_pg_data_root": str(data_root),
        },
        env_overrides={
            "TS_TOKEN": "e2e-dummy-token",
            "AI_API_KEY": "e2e-dummy-key",
            "QTRADING_DATABASE_MODE": "embedded",
            "AUTO_MIGRATE": "true",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        },
        instance_label="wizard",
        startup_timeout_s=TIMEOUTS.APP_STARTUP_S,
    )
    app = AppServer(proc, url, cfg_file, logs)
    yield app
    _terminate(app)


@pytest.fixture(scope="session")
def external_wizard_app(tmp_path_factory):
    """Onboarding wizard app（external 模式，不依赖 Rust sidecar）。

    用于验证 external DB 表单「填写 → 校验 → 前进」路径：子进程显式
    ``QTRADING_DATABASE_MODE=external`` 且 ``embedded_pg_enabled=False``，
    既不启动 embedded sidecar，也不依赖 ``real_sidecar_binary_e2e``。
    外置 DB 连接串沿用测试进程的 ``DATABASE_URL`` / ``E2E_DATABASE_URL``
    （CI 由 job 提供真实 PG）。
    """
    proc, url, cfg_file, logs = _spawn(
        tmp_path_factory,
        config={
            "locale": "zh_CN",
            "embedded_pg_enabled": False,
        },
        env_overrides={
            "TS_TOKEN": "e2e-dummy-token",
            "AI_API_KEY": "e2e-dummy-key",
            "QTRADING_DATABASE_MODE": "external",
            "AUTO_MIGRATE": "true",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        },
        instance_label="external-wizard",
    )
    app = AppServer(proc, url, cfg_file, logs)
    yield app
    _terminate(app)


@pytest_asyncio.fixture(loop_scope="session")
async def external_wizard_page(e2e_browser, external_wizard_app: AppServer, request):
    """Function 级 Page（external 模式向导测试）：渲染外部 DB 表单。"""
    fp = await _make_page(e2e_browser, external_wizard_app, request)
    yield fp
    failed = any(
        getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
        for when in ("setup", "call")
    )
    await _teardown_page(fp, request, failed=failed)


@pytest.fixture
def _e2e_app_dep(request) -> AppServer:
    """同步解析 e2e_page 依赖的 AppServer 实例（依 mutates_config 路由）。

    避免在 async fixture (e2e_page) 内直接调用 request.getfixturevalue 触发
    ``Runner.run() cannot be called from a running event loop`` 错误。

    - mutates_config 用例 → flet_app_mut + warmup_flet_app_mut（独立 mutating pool）
    - 其他用例 → flet_app_ro + seed_e2e_data（read-only pool，播种）
    """
    if request.node.get_closest_marker("mutates_config"):
        request.getfixturevalue("warmup_flet_app_mut")
        return typing.cast(AppServer, request.getfixturevalue("flet_app_mut"))
    else:
        request.getfixturevalue("seed_e2e_data")
        return typing.cast(AppServer, request.getfixturevalue("flet_app_ro"))


@asynccontextmanager
async def _e2e_page_with_viewport(
    e2e_browser, app: AppServer, request, *, viewport: tuple[int, int]
) -> typing.AsyncGenerator[FletPage]:
    """e2e_page 生命周期（指定视口）：_make_page + slow 放大 + canary + teardown。

    C5-5 (UIX-13): 最小视口用例复用同一生命周期，仅视口不同（对照
    docs/flet/accessibility-baseline.md §2.5 与 ``MIN_VIEWPORT``）。
    """
    fp = await _make_page(e2e_browser, app, request, check_db_error=True, viewport=viewport)
    if request.node.get_closest_marker("slow"):
        fp._timeout_multiplier = max(TIMEOUT_MULTIPLIER, _E2E_SLOW_TIMEOUT_MULTIPLIER_FLOOR)  # noqa: SLF001

    # PR-4 Task 4.6: Fail-fast canary — probe EIDS.NAV.SCREENER (5s timeout).
    # If nav anchor 不渲染，说明 app anchor 基础设施损坏（Semantics/anchored 未生效），
    # 必须 fail-closed 让当前用例失败，避免锚点回归被 skip 掩盖成 CI 绿色。
    # 环境不可用（如 sidecar binary 缺失）已由 real_sidecar_binary_e2e fixture 显式 skip。
    # 正常路径：nav anchor 在页面加载时已渲染，探测 <100ms，无附加延迟。
    try:
        ap = AnchorPage(fp.page, fp)
        await ap.expect_visible(EIDS.NAV.SCREENER, timeout_ms=5000)
    except Exception as canary_exc:
        await _teardown_page(fp, request, failed=True)
        pytest.fail(
            f"E2E canary failed: EIDS.NAV.SCREENER not visible within 5s after page load. "
            f"App anchor infrastructure may be broken (Semantics/anchored not effective). "
            f"Failing this test instead of skipping. Error: {canary_exc}",
            pytrace=False,
        )

    try:
        yield fp
    finally:
        failed = any(
            getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
            for when in ("setup", "call")
        )
        await _teardown_page(fp, request, failed=failed)


@pytest_asyncio.fixture(loop_scope="session")
async def e2e_page(e2e_browser, _e2e_app_dep: AppServer, request):
    """Function 级 Page：依 mutates_config marker 路由到对应 session pool。

    - mutates_config 用例 → flet_app_mut（独立 mutating pool，不播种）
    - 其他用例 → flet_app_ro + seed_e2e_data（read-only pool，播种）

    契约：mutates_config 用例不依赖种子数据（flet_app_mut 不播种）。
    如需种子数据，移除 mutates_config marker 改用 read-only pool。

    双 pool 隔离消除 read-only 池被 mutating 池连坐污染（方案 §4.3 Level 2）。
    CanvasKit 加载 (~8.5s) 每用例发生，但可靠性优先于速度。

    loop_scope=session：与 PR #179 强制测试用 session loop 对齐，避免 function-loop
    fixture 访问 session-loop-bound e2e_browser 时跨 loop hang。
    """
    async with _e2e_page_with_viewport(e2e_browser, _e2e_app_dep, request, viewport=(1400, 900)) as fp:
        yield fp
        # 用例 finally 还原失败时兜底，避免 en_US 连坐 mut pool 后续用例
        # （read-only 池由 pool 隔离，无需兜底）。
        if request.node.get_closest_marker("mutates_config") is not None:
            await _ensure_mut_locale_zh(fp)


@pytest_asyncio.fixture(loop_scope="session")
async def e2e_page_min_viewport(e2e_browser, _e2e_app_dep: AppServer, request):
    """MAJOR-07: 最小视口 (``MIN_VIEWPORT`` = 1280×672) Page。

    对照 docs/flet/accessibility-baseline.md §2.5 与 app/window_lifecycle.py 的
    min_width=1024 / min_height=640：与 e2e_page 共用生命周期（read-only pool + 播种），
    仅视口不同；用于断言最小视口下主要视图无塌陷（PR373 视口塌陷回归防护）。
    """
    async with _e2e_page_with_viewport(e2e_browser, _e2e_app_dep, request, viewport=MIN_VIEWPORT) as fp:
        yield fp


# ============================================================================
# 新闻风险解读 E2E 场景池（Phase E3）
#
# 由 env 驱动 fake AI（services.news_insight_e2e_fake，仅在 E2E_TESTING + env 下启用）。
# 每个场景用独立 app 进程（独立 embedded PG data 目录），否则 env 在子进程内不可变、
# 无法在单会话内切换场景。success 池带 1500ms 分析延迟，供「取消恢复」用例在 analyzing
# 阶段可捕获地取消；noevents 池用于「AI 成功但无事件」验收点。
# 页面经 _e2e_page_with_viewport 复用统一生命周期（canary + teardown + 视口）。
# ============================================================================


async def _seed_app_database(app: AppServer, embedded_url_file: Path, e2e_browser):
    """触发场景 app 的 sidecar 启动并按共享逻辑播种（复用 _seed_e2e_data）。

    与 seed_e2e_data 同机制：保持临时 page 打开（keep-alive），防止第一次
    main(page) 被取消导致单例资源被清理，影响后续测试 page 的 DB 初始化。
    """
    keep_alive_context = None
    if os.environ.get("QTRADING_DATABASE_MODE", "embedded").lower() == "embedded":
        if not embedded_url_file.exists():
            logger.info("[E2E Seeding] triggering sidecar via browser for scenario pool")
            keep_alive_context = await _trigger_sidecar_startup_via_browser(
                app, e2e_browser, embedded_url_file, timeout_s=TIMEOUTS.SEEDING_DEADLINE_S
            )
        if not embedded_url_file.exists():
            raise RuntimeError(f"embedded_url_file not found at {embedded_url_file}")
        db_url = embedded_url_file.read_text(encoding="utf-8").strip()
        if not db_url:
            raise RuntimeError(f"embedded_url_file is empty: {embedded_url_file}")
    else:
        db_url = TEST_DATABASE_URL

    def _run_in_selector_loop() -> None:
        loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        try:
            loop.run_until_complete(_seed_e2e_data(db_url))
        finally:
            loop.close()

    await asyncio.to_thread(_run_in_selector_loop)
    return keep_alive_context


@pytest.fixture(scope="session")
def embedded_url_file_nr_success(tmp_path_factory):
    return tmp_path_factory.mktemp("embedded_url_nr_success") / "sidecar.url"


@pytest.fixture(scope="session")
def embedded_url_file_nr_noevents(tmp_path_factory):
    return tmp_path_factory.mktemp("embedded_url_nr_noevents") / "sidecar.url"


@pytest.fixture(scope="session")
def news_risk_app_success(
    tmp_path_factory, real_sidecar_binary_e2e, embedded_url_file_nr_success
) -> Iterator[AppServer]:
    """News-risk success_events 场景池：AI 成功且有风险事件；1500ms 延迟供取消用。"""
    app = _spawn_app_session(
        tmp_path_factory,
        real_sidecar_binary_e2e,
        pool_name="nr_success",
        embedded_url_file=embedded_url_file_nr_success,
        extra_env={
            "NEWS_AISERVICE_MOCK": "success_events",
            "NEWS_AISERVICE_MOCK_DELAY_MS": "1500",
        },
    )
    yield app
    _terminate(app)


@pytest.fixture(scope="session")
def news_risk_app_noevents(
    tmp_path_factory, real_sidecar_binary_e2e, embedded_url_file_nr_noevents
) -> Iterator[AppServer]:
    """News-risk success_no_events 场景池：AI 成功但未识别到风险事件。"""
    app = _spawn_app_session(
        tmp_path_factory,
        real_sidecar_binary_e2e,
        pool_name="nr_noevents",
        embedded_url_file=embedded_url_file_nr_noevents,
        extra_env={"NEWS_AISERVICE_MOCK": "success_no_events"},
    )
    yield app
    _terminate(app)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def seed_nr_success(e2e_browser, news_risk_app_success, embedded_url_file_nr_success):
    keep_alive = await _seed_app_database(news_risk_app_success, embedded_url_file_nr_success, e2e_browser)
    yield
    if keep_alive is not None:
        await keep_alive.close()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def seed_nr_noevents(e2e_browser, news_risk_app_noevents, embedded_url_file_nr_noevents):
    keep_alive = await _seed_app_database(news_risk_app_noevents, embedded_url_file_nr_noevents, e2e_browser)
    yield
    if keep_alive is not None:
        await keep_alive.close()


@pytest_asyncio.fixture(loop_scope="session")
async def news_risk_page_success(e2e_browser, seed_nr_success, news_risk_app_success, request):
    async with _e2e_page_with_viewport(e2e_browser, news_risk_app_success, request, viewport=(1400, 900)) as fp:
        yield fp


@pytest_asyncio.fixture(loop_scope="session")
async def news_risk_page_noevents(e2e_browser, seed_nr_noevents, news_risk_app_noevents, request):
    async with _e2e_page_with_viewport(e2e_browser, news_risk_app_noevents, request, viewport=(1400, 900)) as fp:
        yield fp


# ============================================================================
# F07 生产挂载场景池（full-mount）
#
# E2E_FULL_MOUNT=true：app_layout._build_pages_stack 按生产模型常驻构造全部视图
# （非激活视图不再空占位），覆盖「切页不销毁组件 / use_state 跨页保持 / use_dialog
# overlay 跨页存活」的生产挂载行为（tests/e2e/test_production_mount.py）。
# 与快速 smoke 池（按页挂载，启动优化）互补，覆盖边界见 ui/app_layout.py
# _make_content docstring。独立 session 池 + 播种（对齐 news_risk 场景池机制），
# 与 ro/mut 池互不污染。
# ============================================================================


@pytest.fixture(scope="session")
def embedded_url_file_fullmount(tmp_path_factory):
    return tmp_path_factory.mktemp("embedded_url_fullmount") / "sidecar.url"


@pytest.fixture(scope="session")
def flet_app_full_mount(tmp_path_factory, real_sidecar_binary_e2e, embedded_url_file_fullmount) -> Iterator[AppServer]:
    """F07 full-mount 场景池：E2E_FULL_MOUNT=true 的独立 session app 进程。"""
    print("[E2E DIAG] flet_app_full_mount: spawning (pool=fullmount)", flush=True)
    app = _spawn_app_session(
        tmp_path_factory,
        real_sidecar_binary_e2e,
        pool_name="fullmount",
        embedded_url_file=embedded_url_file_fullmount,
        extra_env={"E2E_FULL_MOUNT": "true"},
    )
    print(
        f"[E2E DIAG] flet_app_full_mount: ready, proc.pid={app.proc.pid}, url={app.url}",
        flush=True,
    )
    yield app
    print(f"[E2E DIAG] flet_app_full_mount: teardown, terminating proc {app.proc.pid}", flush=True)
    _terminate(app)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def seed_full_mount(e2e_browser, flet_app_full_mount, embedded_url_file_fullmount):
    """播种 full-mount 池（复用共享播种逻辑，keep-alive 防 main(page) 被取消）。"""
    keep_alive = await _seed_app_database(flet_app_full_mount, embedded_url_file_fullmount, e2e_browser)
    yield
    if keep_alive is not None:
        await keep_alive.close()


@pytest_asyncio.fixture(loop_scope="session")
async def full_mount_page(e2e_browser, seed_full_mount, flet_app_full_mount, request):
    """F07 full-mount 场景 Page：复用统一生命周期（canary + teardown + 视口）。"""
    async with _e2e_page_with_viewport(e2e_browser, flet_app_full_mount, request, viewport=(1400, 900)) as fp:
        yield fp


@pytest.fixture(scope="session")
def embedded_url_file_research(tmp_path_factory):
    """研究运行时池的 sidecar URL 文件路径。"""
    return tmp_path_factory.mktemp("embedded_url_research") / "sidecar.url"


@pytest.fixture(scope="session")
def flet_app_research(tmp_path_factory, real_sidecar_binary_e2e, embedded_url_file_research):
    """研究运行时池：唯一注入 Agent 运行库补齐开关的 app 实例。

    研究旅程需要真实就绪的研究运行时（宿主组装 + 启动隔离），其前置是 Agent 运行库
    ``qtrading_agent_runtime`` 与运行角色 ``agent_runtime`` 可用。DBOS 系统库迁移含
    ``CREATE INDEX CONCURRENTLY``，多实例共享同一系统库并并发迁移会互相等待/阻塞；
    因此把「补齐运行库 + 接线就绪」限定在本池，其余池不设置该开关（wiring 早退为
    零派发，与本改动前行为一致），不承担 DBOS 初始化成本。
    """
    print("[E2E DIAG] flet_app_research: spawning (pool=research)", flush=True)
    app = _spawn_app_session(
        tmp_path_factory,
        real_sidecar_binary_e2e,
        pool_name="research",
        embedded_url_file=embedded_url_file_research,
        extra_env={"QTRADING_E2E_AGENT_RUNTIME_PROVISION": "1"},
    )
    print(
        f"[E2E DIAG] flet_app_research: ready, proc.pid={app.proc.pid}, url={app.url}",
        flush=True,
    )
    yield app
    print(f"[E2E DIAG] flet_app_research: teardown, terminating proc {app.proc.pid}", flush=True)
    _terminate(app)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def startup_research_app(e2e_browser, flet_app_research, embedded_url_file_research):
    """触发研究池 sidecar 启动 + 首次 ``main(page)`` 初始化完成（keep-alive 防单例被清理）。

    不播种业务数据：研究旅程只验证面板运行时主体与首问输入行为，不依赖演示数据。
    """
    keep_alive_context = None
    if os.environ.get("QTRADING_DATABASE_MODE", "embedded").lower() == "embedded":
        if not embedded_url_file_research.exists():
            logger.info("[E2E Seeding] triggering sidecar via browser for research pool")
            keep_alive_context = await _trigger_sidecar_startup_via_browser(
                flet_app_research, e2e_browser, embedded_url_file_research, timeout_s=TIMEOUTS.SEEDING_DEADLINE_S
            )
    yield
    if keep_alive_context is not None:
        await keep_alive_context.close()


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def research_page(e2e_browser, startup_research_app, flet_app_research, request):
    """研究旅程专用 Page（module 级复用同一会话，减少该池的启动与 CanvasKit 开销）。"""
    async with _e2e_page_with_viewport(e2e_browser, flet_app_research, request, viewport=(1400, 900)) as fp:
        yield fp


@pytest.fixture(autouse=True)
def _collect_e2e_artifacts(request):
    """PR-4 Task 4.7: 集中化 artifact 收集。

    失败时打包 trace + screenshot + 本 run 每个 app 实例的 stdout/trace tail 到单 tar.gz，
    CI artifact upload 只需 1 个入口（``ARTIFACT_DIR/*.tar.gz``）；日志文件按用例名分组。

    autouse + function scope：setup 先于 ``e2e_page``/``wizard_page``，teardown 后于
    它们（pytest teardown 逆序），确保 ``_teardown_page`` 已保存 trace + screenshot。
    仅在测试失败时收集，正常路径无 IO 开销。
    """
    yield
    failed = any(
        getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
        for when in ("setup", "call")
    )
    if not failed:
        return

    name = request.node.name
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

    # 收集已由 _teardown_page 保存的 screenshot + trace
    png = ARTIFACT_DIR / f"{name}.png"
    trace = ARTIFACT_DIR / f"{name}-trace.zip"

    # 收集本 run 每个 app 实例的 stdout/trace tail（按实例分文件，取尾部避免 tar.gz 膨胀）
    log_files: list[tuple[Path, str]] = []
    for paths in iter_run_log_paths():
        if paths.stdout_path.exists():
            log_files.append((paths.stdout_path, f"{paths.instance_id}-stdout.log.tail"))
        if paths.trace_path.exists():
            log_files.append((paths.trace_path, f"{paths.instance_id}-main_trace.log.tail"))

    if not png.exists() and not trace.exists() and not log_files:
        return

    tar_path = ARTIFACT_DIR / f"{name}.tar.gz"
    try:
        with tarfile.open(tar_path, "w:gz") as tar:
            if png.exists():
                tar.add(png, arcname=png.name)
            if trace.exists():
                tar.add(trace, arcname=trace.name)
            for src, arcname in log_files:
                # 写入 log tail 而非全量，控制 tar.gz 大小
                tail = _read_log_tail(src, max_chars=8000)
                data = tail.encode("utf-8")
                info = tarfile.TarInfo(name=arcname)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[e2e_artifacts] failed to collect tar.gz for %s: %s", name, exc)


@pytest_asyncio.fixture(loop_scope="session")
async def wizard_page(e2e_browser, wizard_app: AppServer, request):
    """Function 级 Page（向导测试）：每用例独立 context，无状态污染。"""
    fp = await _make_page(e2e_browser, wizard_app, request)
    yield fp
    failed = any(
        getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
        for when in ("setup", "call")
    )
    await _teardown_page(fp, request, failed=failed)


@pytest.fixture(scope="session")
def embedded_wizard_app(tmp_path_factory, mock_keyring):
    """Embedded 模式 wizard app fixture (P3-18)。

    与 wizard_app 区别：注入 QTRADING_DATABASE_MODE=embedded + fake_sidecar 路径，
    使 app 内部 EmbeddedPostgresService 启动时 Popen fake_sidecar 而非真实 sidecar。

    三个 embedded PG 根目录必须显式指向 tmp（D21-OTHER-001）：未配置时服务与
    maintenance 服务回退 platformdirs 用户目录，会读写真实用户数据并可能覆写
    ``runtime/password`` 凭据。每个 worker session 独立一份，天然隔离。
    """
    from tests.e2e._embedded_roots import create_isolated_embedded_roots
    from tests.e2e.fixtures.fake_sidecar import create_fake_sidecar

    fake_sidecar_path = create_fake_sidecar(tmp_path_factory.mktemp("fake_sidecar"))
    embedded_roots = create_isolated_embedded_roots(tmp_path_factory.mktemp("embedded_pg_roots"))
    proc, url, cfg_file, logs = _spawn(
        tmp_path_factory,
        config={
            "locale": "zh_CN",
            "embedded_pg_enabled": True,
            "embedded_pg_sidecar_path": str(fake_sidecar_path),
            **embedded_roots,
        },
        env_overrides={
            "TS_TOKEN": "e2e-dummy-token",
            "AI_API_KEY": "e2e-dummy-key",
            "QTRADING_DATABASE_MODE": "embedded",
            "AUTO_MIGRATE": "true",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        },
        instance_label="embedded-wizard",
    )
    app = AppServer(proc, url, cfg_file, logs)
    yield app
    _terminate(app)


@pytest_asyncio.fixture(loop_scope="session")
async def embedded_wizard_page(e2e_browser, embedded_wizard_app: AppServer, request):
    """Function 级 Page（embedded 模式向导测试, P3-18）。"""
    fp = await _make_page(e2e_browser, embedded_wizard_app, request)
    yield fp
    failed = any(
        getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
        for when in ("setup", "call")
    )
    await _teardown_page(fp, request, failed=failed)


# =============================================================================
# 真实 sidecar binary + 真实 embedded PG E2E fixture（embedded_real marker）
# =============================================================================


@pytest.fixture(scope="session")
def real_sidecar_binary_e2e(tmp_path_factory):
    """定位真实 sidecar binary，缺失则 skip（E2E 版本）。

    与 ``tests/integration/conftest.py::real_sidecar_binary`` 同语义，
    但 E2E conftest 是独立的，需重新定义。
    """
    from tests._sidecar_binary import ensure_sidecar_sha256_file, find_sidecar_binary

    binary = find_sidecar_binary()
    if binary is None:
        pytest.skip(
            "real sidecar binary not found; set SIDECAR_BINARY_PATH or build via "
            "'cargo build --release' in sidecars/qtrading-pg-sidecar/"
        )
    ensure_sidecar_sha256_file(binary)
    return binary


@pytest.fixture(scope="session")
def embedded_real_wizard_app(tmp_path_factory, mock_keyring, real_sidecar_binary_e2e):
    """真实 sidecar 版本的 embedded wizard app fixture。

    与 ``embedded_wizard_app`` 区别：用真实 sidecar binary 替代 fake_sidecar，
    使 app 内部 EmbeddedPostgresService 启动真实 Rust sidecar + 真实 PG 16。

    启动超时放宽到 300s（首次 initdb + PG binaries 下载可能较慢）。

    独立 data_root：pytest-xdist 多 worker 各自启动 Flet 子进程，若共用默认
    ``embedded_pg_data_root``（platformdirs ``~/.local/share/qTrading/postgres/16``），
    多个 sidecar 并发启动会因 PGDATA 锁冲突 exit=50。为每个 worker session 分配
    独立临时 data_root，避免跨 worker 冲突。
    """
    data_root = tmp_path_factory.mktemp("embedded_pg_data")
    proc, url, cfg_file, logs = _spawn(
        tmp_path_factory,
        config={
            "locale": "zh_CN",
            "embedded_pg_enabled": True,
            "embedded_pg_sidecar_path": str(real_sidecar_binary_e2e),
            "embedded_pg_data_root": str(data_root),
        },
        env_overrides={
            "TS_TOKEN": "e2e-dummy-token",
            "AI_API_KEY": "e2e-dummy-key",
            "QTRADING_DATABASE_MODE": "embedded",
            "AUTO_MIGRATE": "true",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        },
        instance_label="embedded-real-wizard",
        startup_timeout_s=TIMEOUTS.APP_STARTUP_S,
    )
    app = AppServer(proc, url, cfg_file, logs)
    yield app
    _terminate(app)


@pytest_asyncio.fixture(loop_scope="session")
async def embedded_real_wizard_page(e2e_browser, embedded_real_wizard_app: AppServer, request):
    """Function 级 Page（真实 sidecar embedded 模式向导测试）。"""
    fp = await _make_page(e2e_browser, embedded_real_wizard_app, request)
    yield fp
    failed = any(
        getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
        for when in ("setup", "call")
    )
    await _teardown_page(fp, request, failed=failed)


@pytest.fixture(scope="session")
def embedded_real_flet_app(tmp_path_factory, mock_keyring, real_sidecar_binary_e2e):
    """真实 sidecar + onboarding_complete=True 的主界面 fixture (P3-E2E-Sidecar-Ready-Path)。

    与 ``embedded_real_wizard_app`` 区别：config 含 ``onboarding_complete: True``，
    app 启动后直接进入主界面（执行 initialize_services → TaskManager.init_db → 渲染导航栏），
    覆盖真实 sidecar ready → Python 解析 → DB 迁移 → 主界面渲染的完整端到端路径。

    启动超时放宽到 300s（首次 initdb + PG binaries 下载可能较慢）。
    独立 data_root：避免跨 worker/session 的 PGDATA 锁冲突（同 ``embedded_real_wizard_app``）。
    """
    data_root = tmp_path_factory.mktemp("embedded_pg_data")
    proc, url, cfg_file, logs = _spawn(
        tmp_path_factory,
        config={
            "locale": "zh_CN",
            "onboarding_complete": True,
            "embedded_pg_enabled": True,
            "embedded_pg_sidecar_path": str(real_sidecar_binary_e2e),
            "embedded_pg_data_root": str(data_root),
        },
        env_overrides={
            "TS_TOKEN": "e2e-dummy-token",
            "AI_API_KEY": "e2e-dummy-key",
            "QTRADING_DATABASE_MODE": "embedded",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        },
        instance_label="embedded-real",
        startup_timeout_s=TIMEOUTS.APP_STARTUP_S,
    )
    app = AppServer(proc, url, cfg_file, logs)
    yield app
    _terminate(app)


@pytest_asyncio.fixture(loop_scope="session")
async def embedded_real_flet_page(e2e_browser, embedded_real_flet_app: AppServer, request):
    """Function 级 Page（真实 sidecar + 主界面模式, P3-E2E-Sidecar-Ready-Path）。

    与 ``embedded_real_wizard_page`` 区别：使用 ``embedded_real_flet_app``（onboarding_complete=True），
    app 进入主界面而非 wizard。``check_db_error=True`` 检测 DB 初始化错误 UI（同 ``e2e_page``）。
    """
    fp = await _make_page(e2e_browser, embedded_real_flet_app, request, check_db_error=True)
    if request.node.get_closest_marker("slow"):
        fp._timeout_multiplier = max(TIMEOUT_MULTIPLIER, _E2E_SLOW_TIMEOUT_MULTIPLIER_FLOOR)  # noqa: SLF001
    yield fp
    failed = any(
        getattr(request.node, f"rep_{when}", None) and getattr(request.node, f"rep_{when}").failed
        for when in ("setup", "call")
    )
    await _teardown_page(fp, request, failed=failed)


@pytest.fixture(autouse=True)
def pristine_config(request):
    """配置快照/还原：仅对标记 ``mutates_config`` 的用例激活。

    用例前快照磁盘配置文件，用例后还原。
    覆盖主题/语言两个维度（配置文件整体快照，含 DB 等所有键）。

    注意：Flet app 是 session 级单进程，其内存中的 ConfigHandler 缓存无法从测试进程
    直接清空。本 fixture 还原磁盘配置文件，确保下一次 app 重启读到干净配置。

    PR-3 改造：测试进程 I18n locale 还原由测试用例自身 finally 块负责（自治原则）。
    Session pool 分层后 read-only 池与 mutating 池隔离，_ensure_locale_zh 安全网
    已删除（方案 §4.3 Level 2）。
    """
    marker = request.node.get_closest_marker("mutates_config")
    if marker is None:
        yield
        return

    # 根据用例请求的 page fixture 推断对应的 app 配置文件
    # mutates_config 用例路由到 flet_app_mut（方案 §4.3 双 pool 隔离）
    config_file: Path | None = None
    if "e2e_page" in request.fixturenames:
        app: AppServer = request.getfixturevalue("flet_app_mut")
        config_file = app.config_file
    elif "wizard_page" in request.fixturenames:
        app = request.getfixturevalue("wizard_app")
        config_file = app.config_file

    # 快照磁盘配置文件
    file_snapshot: str | None = None
    if config_file and config_file.exists():
        file_snapshot = config_file.read_text(encoding="utf-8")

    yield

    # 还原磁盘配置文件
    if config_file and file_snapshot is not None:
        try:
            config_file.write_text(file_snapshot, encoding="utf-8")
        except OSError as e:
            logger.warning("[pristine_config] 还原配置文件失败 %s: %s", config_file, e)
