"""Unit tests for HomeView declarative rewrite (Phase C.1).

契约守护测试: 验证 home_view.py 声明式范式合规性
(CLAUDE.md §3.2 MVVM, §3.3 use_viewmodel hook, §3 红线).

覆盖:
- @ft.component 函数组件 (非 class ft.Container 子类)
- 无命令式 API (did_mount/will_unmount/refresh_locale/handle_resize/set_visible/.update()/_vm_unsubscribe)
- use_viewmodel(HomeViewModel) 内部 VM 模式
- ft.use_state(*.get_observable_state) i18n/theme 订阅
- PubSub use_effect(setup, [], cleanup=cleanup) 模式 (Phase 3.0.3)
- 消费声明式 MarketDashboard(indices=..., hsgt=..., hot_concepts=...) / NewsFeed(news_rows=..., has_more=..., on_load_more_click=...)
- page 访问用 ft.context.page (非 PageRefMixin/_page_ref)
- R2: asyncio.CancelledError 传播

运行时测试: 用 FakeHomeViewModel + render_component 驱动组件渲染, 验证
- 挂载/卸载生命周期 (VM subscribe/dispose, PubSub 订阅/退订)
- 渲染输出结构 (header/dashboard/news_feed)
- 事件 handler 行为 (refresh_clicked/on_load_more_click/on_broadcast_message)
- 数据加载路径 (_load_data/_init_and_load/_on_market_update/_on_news_update)
- 错误路径 (CancelledError 传播, Exception 不抛出)
"""

# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import flet as ft
import pandas as pd
import pytest

from tests.unit.ui.component_renderer import (
    FakePage,
    attach_fake_page,
    make_component,
    render_once,
    run_mount_effects,
    run_render_effects,
    run_unmount_effects,
)
from ui.viewmodels.home_view_model import _market_data_to_state_fields

_HOME_VIEW_PATH = Path(__file__).parent.parent.parent.parent / "ui" / "views" / "home_view.py"

pytestmark = pytest.mark.unit


def _read_source() -> str:
    return _HOME_VIEW_PATH.read_text(encoding="utf-8")


def _collect_link_labels(control: Any) -> list[str]:
    """递归收集控件树中「查看个股」TextButton 标签 (宿主渲染级断言辅助)。

    嵌套 ``@ft.component`` 在同步渲染中只生成 Component 包装, 需再驱动一次
    函数体才能取得实际控件树。
    """
    from flet.components.component import Component

    if isinstance(control, Component):
        return _collect_link_labels(render_once(control))
    labels: list[str] = []
    if isinstance(control, ft.TextButton):
        content = control.content
        labels.append(content if isinstance(content, str) else "")
    for attr in ("content", "controls"):
        value = getattr(control, attr, None)
        if isinstance(value, ft.Control):
            labels.extend(_collect_link_labels(value))
        elif isinstance(value, list):
            for child in value:
                labels.extend(_collect_link_labels(child))
    return labels


class TestHomeViewDeclarativeContract:
    """验证 HomeView 声明式重写的契约合规性 (源码静态断言)."""

    def test_is_declarative_component(self) -> None:
        """验证使用 @ft.component 装饰器 + 函数组件 (非 class 子类)."""
        content = _read_source()
        assert "@ft.component" in content
        assert "def HomeView(" in content

    def test_no_imperative_class(self) -> None:
        """验证无命令式 class HomeView(ft.Container) 子类 (R1 架构边界)."""
        content = _read_source()
        assert "class HomeView(ft.Container)" not in content
        assert "class HomeView(" not in content

    def test_no_did_mount(self) -> None:
        """验证移除 did_mount 生命周期回调."""
        content = _read_source()
        assert "did_mount" not in content

    def test_no_will_unmount(self) -> None:
        """验证移除 will_unmount 生命周期回调."""
        content = _read_source()
        assert "will_unmount" not in content

    def test_no_refresh_locale(self) -> None:
        """验证移除 refresh_locale 命令式 i18n 刷新 (由 observable state 替代)."""
        content = _read_source()
        assert "refresh_locale" not in content

    def test_no_handle_resize(self) -> None:
        """验证移除 handle_resize 命令式响应式回调."""
        content = _read_source()
        assert "handle_resize" not in content

    def test_no_set_visible(self) -> None:
        """验证移除 set_visible 可见性优化命令式 API."""
        content = _read_source()
        assert "set_visible" not in content

    def test_no_self_update(self) -> None:
        """验证移除 .update() 手动刷新 (声明式由 state 驱动重渲染)."""
        content = _read_source()
        assert ".update()" not in content

    def test_no_vm_unsubscribe(self) -> None:
        """验证移除 _vm_unsubscribe 命令式 state diff 订阅 (由 use_viewmodel 替代)."""
        content = _read_source()
        assert "_vm_unsubscribe" not in content

    def test_no_page_ref_mixin(self) -> None:
        """验证无 PageRefMixin / _page_ref (声明式用 ft.context.page)."""
        content = _read_source()
        assert "PageRefMixin" not in content
        assert "_page_ref" not in content

    def test_no_use_ref_cache_imperative(self) -> None:
        """验证无 use_ref 缓存命令式控件实例 (声明式红线 4).

        UIX-01: home_view 引入 ``ft.use_ref(cache_state.seq)`` 缓存 CacheCleared
        信号序号 (非控件实例, 用于 seq 去重); 该用法允许. 移除该固定模式后仍不得
        出现任何其余 use_ref (守护不缓存命令式控件).
        """
        content = _read_source()
        stripped = content.replace("ft.use_ref(cache_state.seq)", "")
        assert "use_ref" not in stripped

    def test_uses_use_viewmodel(self) -> None:
        """验证通过 use_viewmodel(HomeViewModel) 消费 VM (内部 VM 模式)."""
        content = _read_source()
        assert "use_viewmodel(HomeViewModel)" in content

    def test_uses_observable_state_i18n(self) -> None:
        """验证通过 ft.use_state(get_observable_state) 订阅 i18n 自动重渲染."""
        content = _read_source()
        assert "ft.use_state(get_observable_state)" in content

    def test_uses_observable_state_theme(self) -> None:
        """验证通过 ft.use_state(AppColors.get_observable_state) 订阅 theme 自动重渲染."""
        content = _read_source()
        assert "ft.use_state(AppColors.get_observable_state)" in content

    def test_uses_context_page(self) -> None:
        """验证 page 访问用 ft.context.page (非 PageRefMixin/_page_ref)."""
        content = _read_source()
        assert "ft.context.page" in content

    def test_uses_cache_cleared_observable_effect(self) -> None:
        """UIX-01: cache_cleared 用 use_state(get_cache_cleared_state) Observable 订阅模式."""
        content = _read_source()
        assert "get_cache_cleared_state" in content
        assert "use_effect(_on_cache_seq_change" in content
        assert "CACHE_CLEARED_TOPIC" not in content

    def test_no_pubsub_cache_cleared_subscription(self) -> None:
        """UIX-01: 不再用 subscribe_topic 订阅 cache_cleared (pubsub 中介已移除)."""
        content = _read_source()
        # TOPIC_NAVIGATE 的 pubsub 发送保留 (app_layout 唯一订阅者), subscribe_topic 已全部移除
        assert "subscribe_topic" not in content
        assert "CACHE_CLEARED_TOPIC" not in content

    def test_consumes_declarative_market_dashboard(self) -> None:
        """验证消费声明式 MarketDashboard(indices=...) props 推送."""
        content = _read_source()
        assert "MarketDashboard(indices=" in content

    def test_consumes_declarative_news_feed(self) -> None:
        """验证消费声明式 NewsFeed(news_rows=..., has_more=..., on_load_more_click=...)."""
        content = _read_source()
        assert "NewsFeed(" in content
        assert "news_rows=" in content
        assert "has_more=" in content
        assert "on_load_more_click=" in content

    def test_cancelled_error_propagated(self) -> None:
        """验证 R2 红线: asyncio.CancelledError 必须 raise 传播."""
        content = _read_source()
        assert "asyncio.CancelledError" in content
        assert "raise" in content


class TestHomeViewR2Compliance:
    """R2 红线专项: 验证含 await 的 async 路径的 CancelledError 传播."""

    def test_await_paths_have_cancelled_error_guard(self) -> None:
        """验证每个含 await 的 async 函数都有 CancelledError raise 守卫.

        _setup_pubsub/_cleanup_pubsub 无 await (同步 pubsub 操作包在 async 签名中),
        不会触发 CancelledError, 无需守卫. 含 await 的数据加载路径必须守卫.
        """
        content = _read_source()
        # 含 await 的 async 函数: _on_load_more_click, _load_data, _init_and_load (3 个)
        # 每个都有 `except asyncio.CancelledError: raise` 守卫
        # (dual-track 移除后, _on_market_update/_on_news_update 已删除)
        cancelled_raise_count = content.count("raise  # R2")
        assert cancelled_raise_count >= 3, (
            f"R2 违规: 含 await 的 async 函数应至少 3 处 CancelledError raise, 实际 {cancelled_raise_count}"
        )

    def test_no_bare_exception_swallows_cancelled_error(self) -> None:
        """验证 except Exception 之前都有 CancelledError raise 守卫 (R2 不吞没)."""
        content = _read_source()
        # 每处 `except Exception` 前应有 `except asyncio.CancelledError: raise`
        except_exception_count = content.count("except Exception")
        cancelled_guard_count = content.count("except asyncio.CancelledError")
        assert except_exception_count > 0
        assert cancelled_guard_count >= except_exception_count, (
            f"R2 违规: {except_exception_count} 处 except Exception 但仅 {cancelled_guard_count} 处 CancelledError 守卫"
        )


# ============================================================================
# 运行时测试: 用 FakeHomeViewModel + render_component 驱动组件渲染
# ============================================================================


@dataclass(frozen=True)
class _FakeHomeState:
    """模拟 HomeState 的最小字段集 (对齐 HomeState 全字段)."""

    news_page: int = 0
    has_more_news: bool = False
    is_loading_more: bool = False
    news_update_version: int = 0
    market_update_version: int = 0
    market_stale: bool = False
    market_date: str = "--"
    news_rows: tuple = ()
    # D5-02/D07-01: 快讯窗口覆盖状态 (对齐 HomeState), 供 NewsFeed 呈现未知/缺口
    news_window_coverage: Any = None
    # UX-09 MINOR-03: 有效股票代码集合 (对齐 HomeState), 供 NewsFeed 链接校验
    valid_stock_codes: Any = None
    # D18-005: 完整股票身份集合 (CODE.EXCHANGE, 对齐 HomeState), 供带前缀链接校验
    valid_stock_ts_codes: Any = None
    market_indices: tuple = ()
    market_hsgt: Any = None
    market_hot_concepts: tuple = ()
    # UIR-F03-002: 逐分量 as_of + 页头 key (对齐 HomeState 新增 3 字段)
    market_indices_date: Any = None
    market_hsgt_date: Any = None
    market_header_key: str = "home_data_date"
    # P1-3 批次 2: 三态字段 (对齐 HomeState 新增 4 字段)
    is_loading: bool = False
    has_market_data: bool = False
    has_news_data: bool = False
    load_error: Any = None


class _FakeHomeViewModel:
    """模拟 HomeViewModel, 记录所有方法调用.

    满足 use_viewmodel 契约 (state/subscribe/dispose) + HomeView 调用的所有方法.
    """

    def __init__(self) -> None:
        self._state: _FakeHomeState = _FakeHomeState()
        self._subscribers: list[Any] = []
        self.dispose_called: bool = False
        self.method_calls: list[str] = []
        self.last_market_data: dict = {}
        self.news_data: pd.DataFrame | None = None
        self._last_news_update: tuple[Any, Any] | None = None
        # 可被测试覆盖的返回值
        self.market_data_return: dict | None = {"date": "2025-01-01", "stale": False}
        self.news_return: tuple[pd.DataFrame | None, bool] = (pd.DataFrame(), False)
        self.next_page_return: tuple[pd.DataFrame | None, bool] = (None, False)
        self.cached_market_data_return: dict | None = {"date": "2025-01-01"}
        # D17-001: 与真实 VM 一致的全量加载所有权代次
        self._view_generation = 0
        # D5-06: 快讯 6 位码 → 权威 ts_code 解析结果（缺省 = 未匹配/非唯一）
        self.resolved_ts_codes: dict[str, str] = {}

    @property
    def state(self) -> _FakeHomeState:
        return self._state

    @property
    def last_news_update(self) -> tuple[Any, Any] | None:
        return self._last_news_update

    def subscribe(self, callback: Any) -> Any:
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return _unsubscribe

    def _notify(self) -> None:
        snapshot = self._state
        for cb in self._subscribers:
            cb(snapshot)

    def _set_state(self, **changes: Any) -> None:
        self._state = replace(self._state, **changes)
        self._notify()

    def dispose(self) -> None:
        self.dispose_called = True
        self.method_calls.append("dispose")
        self._subscribers.clear()

    # --- HomeView 调用的 VM 方法 ---

    def init(self) -> None:
        self.method_calls.append("init")

    def stop(self) -> None:
        """Task 1: Mock stop (active 失活经 effect cleanup 调 vm.stop() 退订)."""
        self.method_calls.append("stop")

    async def init_data(self) -> None:
        self.method_calls.append("init_data")

    async def load_market_data(self) -> dict | None:
        self.method_calls.append("load_market_data")
        data = self.market_data_return
        if data:
            # UIR-F03-002: 复用真实转换函数, 保证页头 key/分量 as_of 派生与真 VM 一致
            self._set_state(**_market_data_to_state_fields(data))
        return data

    async def get_cached_market_data(self) -> dict | None:
        self.method_calls.append("get_cached_market_data")
        data = self.cached_market_data_return
        if data:
            self._set_state(**_market_data_to_state_fields(data))
        return data

    def begin_load(self) -> tuple[int, int]:
        """UIR-F04-003: Mock 全量加载入口, 返回 (view 代次, news 代次)."""
        self.method_calls.append("begin_load")
        self._view_generation += 1
        self._set_state(is_loading=True, load_error=None, is_loading_more=False)
        return (self._view_generation, 1)

    def end_load(self, view_generation: int, error: Any = None) -> None:
        """UIR-F04-003: Mock 全量加载收尾 (旧代次收尾为 no-op, 同真实 VM)."""
        self.method_calls.append(f"end_load:{view_generation}")
        if view_generation != self._view_generation:
            return
        self._set_state(is_loading=False, load_error=error)

    async def refresh_news(self, generation: int | None = None) -> tuple[pd.DataFrame | None, bool]:
        self.method_calls.append("refresh_news")
        return self.news_return

    async def load_next_page(self) -> tuple[pd.DataFrame | None, bool]:
        self.method_calls.append("load_next_page")
        return self.next_page_return

    def clear_state(self) -> None:
        self.method_calls.append("clear_state")
        self.last_market_data = {}
        self.news_data = None

    def set_load_error(self, message: Any) -> None:
        """P1-3 批次 2: Mock set_load_error."""
        self.method_calls.append(f"set_load_error:{message}")
        self._set_state(load_error=message)

    def set_loading(self, is_loading: bool) -> None:
        """P1-3 批次 2: Mock set_loading."""
        self.method_calls.append(f"set_loading:{is_loading}")
        self._set_state(is_loading=is_loading)

    def resolve_stock_ts_code(self, code: str) -> str | None:
        """D5-06: Mock 6 位码 → 权威 ts_code（未配置即视为无法唯一映射）。"""
        self.method_calls.append(f"resolve_stock_ts_code:{code}")
        return self.resolved_ts_codes.get(code)


@pytest.fixture
def mock_home_vm(monkeypatch):
    """注入 _FakeHomeViewModel 替换 HomeViewModel 类."""
    import ui.views.home_view as home_view_module

    fake_vm = _FakeHomeViewModel()
    monkeypatch.setattr(home_view_module, "HomeViewModel", lambda: fake_vm)
    return fake_vm


def _make_fake_page() -> FakePage:
    """创建带 pubsub/run_task 的 fake page (用于 attach_fake_page).

    使用 component_renderer.FakePage 以获得真实执行 effect 的 FakeSession,
    再补 pubsub/run_task 以支持 HomeView 的 PubSub 订阅/退订 + run_task 调度.
    """
    page = FakePage()
    page.pubsub = MagicMock()  # type: ignore[attr-defined]
    page.pubsub.subscribe_topic = MagicMock()  # type: ignore[attr-defined]
    page.pubsub.unsubscribe_topic = MagicMock()  # type: ignore[attr-defined]
    page.run_task = MagicMock(return_value=MagicMock())  # type: ignore[attr-defined]
    # D5-06: 「未匹配标的」提示经 page.toast（application.py 动态挂载）
    page.toast = MagicMock()  # type: ignore[attr-defined]
    return page


class TestHomeViewRuntime:
    """HomeView 运行时测试: 验证挂载/卸载/渲染/handler 行为."""

    def test_mount_returns_container(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """挂载 HomeView 不抛异常, 返回 ft.Container."""

        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        assert isinstance(result, ft.Container)
        # content 是 Column
        assert isinstance(result.content, ft.Column)

    def test_mount_triggers_vm_subscribe_and_init(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """挂载后 VM.subscribe 被调用 + init/init_data 被调用 (mount effect)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        # VM subscribe 被调用 (use_viewmodel hook 注册)
        assert len(mock_home_vm._subscribers) > 0
        # init/init_data 被 mount effect 调用
        assert "init" in mock_home_vm.method_calls
        assert "init_data" in mock_home_vm.method_calls

    def test_mount_triggers_load_data(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """挂载后 _load_data 被调用 (load_market_data + refresh_news)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert "load_market_data" in mock_home_vm.method_calls
        assert "refresh_news" in mock_home_vm.method_calls

    def test_e2e_mode_skips_data_loading(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """E2E 模式下 _init_and_load 跳过 vm.init/init_data/_load_data, 直接 set_loading(False).

        覆盖 home_view.py L152-154 (E2E_TESTING 检查分支)。
        根因: vm.init() → NewsSubscriptionService → AIService → litellm import (18s+)
        阻塞 Flet patch 下发导致 E2E 浏览器超时。
        """
        from ui.views.home_view import HomeView

        monkeypatch.setenv("E2E_TESTING", "true")
        try:
            component = make_component(HomeView)
            page = _make_fake_page()
            run_mount_effects(component, page=page)

            # E2E 模式下不应调用 init/init_data/load_market_data/refresh_news
            assert "init" not in mock_home_vm.method_calls
            assert "init_data" not in mock_home_vm.method_calls
            assert "load_market_data" not in mock_home_vm.method_calls
            assert "refresh_news" not in mock_home_vm.method_calls
            # 应直接设置 loading=False (set_loading 记录格式为 "set_loading:False")
            assert "set_loading:False" in mock_home_vm.method_calls
        finally:
            monkeypatch.delenv("E2E_TESTING", raising=False)

    def test_unmount_triggers_dispose(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """卸载后 VM.dispose 被调用 (use_viewmodel cleanup)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        assert mock_home_vm.dispose_called is False

        run_unmount_effects(component)
        assert mock_home_vm.dispose_called is True

    def test_uses_observable_not_pubsub_for_cache_cleared(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """UIX-01: HomeView 经 get_cache_cleared_state Observable 订阅, 不再使用 pubsub 订阅 cache_cleared.

        发送方 直连 Observable (notify_cache_cleared) 后, HomeView 不再
        subscribe_topic CACHE_CLEARED_TOPIC。此测试断言: 挂载 后不触发 pubsub
        subscribe_topic (其影响视图退订连带 误伤已被消除)。
        """
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        page.pubsub.subscribe_topic.assert_not_called()
        # 源码级守护: 不再引用 CACHE_CLEARED_TOPIC / pubsub 订阅 cache_cleared
        source = Path(__file__).parent.parent.parent.parent / "ui" / "views" / "home_view.py"
        content = source.read_text(encoding="utf-8")
        assert "CACHE_CLEARED_TOPIC" not in content
        assert "subscribe_topic" not in content

    def test_unmount_does_not_unsubscribe_pubsub(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """UIX-01: 卸载 不再调用 pubsub.unsubscribe_topic (cache_cleared 已脱离 pubsub).

        unsubscribe_topic 移除 (topic, session_id) 整个 handler 集合, 是 UIX-01
        根因; 移除 pubsub 中介 后 卸载 无此副作用。
        """
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        run_unmount_effects(component)

        page.pubsub.unsubscribe_topic.assert_not_called()

    def test_render_header_contains_title_and_refresh_button(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """渲染输出 header 含 title Text + IconButton (refresh)."""

        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        col = result.content
        # 第 1 项是 header (Row)
        header = col.controls[0]
        assert isinstance(header, ft.Row)
        # header 至少含: title Text, spacer Container, date Text, refresh IconButton
        assert len(header.controls) >= 4
        assert isinstance(header.controls[0], ft.Text)  # title
        assert isinstance(header.controls[-1], ft.IconButton)  # refresh

    def test_refresh_button_disabled_while_loading(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """P-HOME-1: is_loading=True 时刷新按钮置灰, 防止连点触发并发全量加载。"""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        # 挂载 effect 的异步加载已同步完成 (is_loading 复位 False), 此处显式进入加载态
        mock_home_vm._set_state(is_loading=True)
        result = render_once(component)

        header = result.content.controls[0]
        refresh_btn = header.controls[-1]
        assert isinstance(refresh_btn, ft.IconButton)
        assert refresh_btn.disabled is True

    def test_refresh_button_enabled_when_idle(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """P-HOME-1: 空闲态刷新按钮可用。"""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        header = result.content.controls[0]
        refresh_btn = header.controls[-1]
        assert isinstance(refresh_btn, ft.IconButton)
        assert refresh_btn.disabled is False

    def test_newsfeed_receives_is_loading_more_prop(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """P-HOME-1: HomeView 将 state.is_loading_more 传递给 NewsFeed (源码契约)。

        NewsFeed 按钮忙碌态本身由 test_news_feed.py::TestBuildLoadMoreButton 覆盖;
        此处守护 View 侧的 props 传递接线, 防止回归断链。
        """
        source = Path(__file__).parent.parent.parent.parent / "ui" / "views" / "home_view.py"
        content = source.read_text(encoding="utf-8")
        assert "is_loading_more=state.is_loading_more" in content

    def test_newsfeed_receives_valid_stock_ts_codes_prop(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """D18-005: HomeView 将完整股票身份集合传给 NewsFeed (源码契约)."""
        assert "valid_stock_ts_codes=state.valid_stock_ts_codes" in _read_source()

    def test_host_render_links_prefixed_stock_but_not_index(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """D18-005: 宿主渲染中 SZ000001 唯一入口, SH000001 指数不冒充该股票."""
        from ui.viewmodels.home_view_model import NewsRow
        from ui.views.home_view import HomeView

        mock_home_vm._set_state(
            news_rows=(
                NewsRow(
                    content="平安银行 SZ000001 上涨，上证指数 SH000001 收涨",
                    publish_time="2024-06-15 10:30:00",
                ),
            ),
            valid_stock_codes=frozenset({"000001", "600519"}),
            valid_stock_ts_codes=frozenset({"000001.SZ", "600519.SH"}),
        )
        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        labels = _collect_link_labels(result)
        assert len(labels) == 1
        assert "000001" in labels[0]
        assert "SH000001" not in labels[0]

    def test_host_render_without_ts_identity_hides_prefixed_link(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """D18-005: 宿主未加载完整身份集合时, 带前缀引用降级为不展示 (R21)."""
        from ui.viewmodels.home_view_model import NewsRow
        from ui.views.home_view import HomeView

        mock_home_vm._set_state(
            news_rows=(NewsRow(content="平安银行 SZ000001 上涨", publish_time="2024-06-15 10:30:00"),),
            valid_stock_codes=frozenset({"000001"}),
            valid_stock_ts_codes=frozenset(),
        )
        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        assert _collect_link_labels(result) == []

    def test_render_includes_dashboard_and_news_section(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """渲染输出含 MarketDashboard 区域 + NewsFeed 区域 (5+ 控件)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        col = result.content
        # col 至少含: header, Divider, MarketDashboard, Text(home_live_news), NewsFeed
        assert len(col.controls) >= 5

    def test_render_stale_data_shows_updating_suffix(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """market_data.stale=True 时 date_text 含 updating 后缀."""

        from ui.views.home_view import HomeView

        # 配置 market_data 返回 stale=True
        mock_home_vm.market_data_return = {"date": "2025-01-01", "stale": True}
        # market_update_effect 也会读 cached_market_data, 保持一致
        mock_home_vm.cached_market_data_return = {"date": "2025-01-01", "stale": True}

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        col = result.content
        header = col.controls[0]
        # 找到 date Text (header 倒数第二个控件, 最后是 IconButton)
        date_text = header.controls[-2]
        assert isinstance(date_text, ft.Text)
        # Task 8.1: stale=True 时显示「数据缓存于」明确告知用户当前为缓存快照
        from ui.i18n import I18n

        assert I18n.get("market_data_cached_at").split("{")[0] in date_text.value

    def test_refresh_clicked_invokes_run_task(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """refresh button on_click 触发 page.run_task(统一加载入口 _init_and_load)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        # 渲染一次使 handlers 绑定
        result = render_once(component)

        # reset mock 以过滤 mount 时的调用
        page.run_task.reset_mock()

        # 找到 refresh IconButton 的 on_click 并触发
        header = result.content.controls[0]
        refresh_btn = header.controls[-1]
        # 触发 on_click (传入 mock event)
        refresh_btn.on_click(MagicMock())

        # run_task 被调用 (传入统一加载入口协程函数; D17-001: 刷新也覆盖初始化阶段)
        assert page.run_task.called
        assert getattr(page.run_task.call_args.args[0], "__name__", "") == "_init_and_load"

    def test_cache_cleared_notify_clears_state(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """UIX-01: notify_cache_cleared() 递增 seq → active 视图执行 vm.clear_state.

        发送方 直连 Observable 后, HomeView 经 get_cache_cleared_state 订阅,
        seq 变化触发 use_effect → active 时调用 clear_state。
        """
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        # 触发一次缓存清除通知 (seq 递增)
        notify_cache_cleared()
        run_render_effects(component)

        assert "clear_state" in mock_home_vm.method_calls

    def test_cache_cleared_seq_unchanged_does_not_clear(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """seq 未变化 (mount/active 翻转) 不重复执行 clear_state."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        # 仅 re-render (seq 不变) → 不触发 clear_state
        run_render_effects(component)
        assert "clear_state" not in mock_home_vm.method_calls

    def test_on_news_update_tag_update_no_throw(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """news_update_version 变化 + TAG_UPDATE 类型 → 更新已有 news_items 的 tags."""
        from services.news_subscription_service import NewsUpdateType

        from ui.views.home_view import HomeView

        # 设置 _last_news_update 为 TAG_UPDATE 类型
        mock_home_vm._last_news_update = (
            NewsUpdateType.TAG_UPDATE,
            {"content": "test content", "tags": "tag1,tag2"},
        )

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        # 触发 news_update_version 变化
        mock_home_vm._set_state(news_update_version=1)
        from tests.unit.ui.component_renderer import run_render_effects

        run_render_effects(component)

        # TAG_UPDATE 路径不调用 refresh_news (仅 NEW_ITEM/其他类型才调用)
        # 验证无异常抛出即可 (TAG_UPDATE 在 news_items 为空时静默处理)

    def test_on_news_update_none_returns_early(
        self,
        mock_i18n_state,
        mock_app_colors_state,
        mock_home_vm,
    ) -> None:
        """news_update_version 变化但 last_news_update=None 时早返回."""
        from ui.views.home_view import HomeView

        # 确保 _last_news_update 为 None
        mock_home_vm._last_news_update = None

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        # 重置 method_calls 以过滤 mount 时的调用
        mock_home_vm.method_calls.clear()

        # 触发 news_update_version 变化
        mock_home_vm._set_state(news_update_version=1)
        from tests.unit.ui.component_renderer import run_render_effects

        run_render_effects(component)

        # last_news_update=None 时早返回, 不调用 refresh_news
        assert "refresh_news" not in mock_home_vm.method_calls

    def test_load_data_handles_exception(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """_load_data 中 VM 方法抛 Exception 时不传播 (logger.error 降级)."""
        from ui.views.home_view import HomeView

        # 配置 load_market_data 抛 Exception
        mock_home_vm.market_data_return = None  # 先正常返回 None
        original_load = mock_home_vm.load_market_data

        async def raise_exc() -> None:
            raise RuntimeError("test error")

        mock_home_vm.load_market_data = raise_exc

        component = make_component(HomeView)
        page = _make_fake_page()
        # mount effect 会调 _init_and_load → _load_data, 异常被 except 捕获
        # 不抛出即测试通过
        run_mount_effects(component, page=page)
        # 恢复以避免影响其他测试
        mock_home_vm.load_market_data = original_load

    def test_load_data_propagates_vm_news_error_to_end_load(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """VMD-F02: VM 在 refresh_news 发布的新闻错误必须经 end_load 保留, 不得被清掉."""
        from ui.viewmodels import Message
        from ui.views.home_view import HomeView

        news_error = Message("home_load_failed_title")
        old_rows = ("old-news",)

        async def refresh_with_error(generation: int | None = None) -> tuple[None, bool]:
            # 真实 VM 失败协议: 发布可见错误, 保留旧行/游标/has_more, 正常返回
            mock_home_vm._set_state(news_rows=old_rows, has_more_news=True, load_error=news_error)
            return None, True

        mock_home_vm.refresh_news = refresh_with_error

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert mock_home_vm.state.load_error is news_error
        assert mock_home_vm.state.news_rows == old_rows
        assert mock_home_vm.state.has_more_news is True
        assert mock_home_vm.state.is_loading is False

    def test_load_data_turns_refresh_exception_into_visible_error(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """VMD-F02: refresh_news 上抛异常时仍写回可见错误, 不以 load_error=None 收尾."""
        from ui.views.home_view import HomeView

        old_rows = ("old-news",)

        async def refresh_raises(generation: int | None = None) -> tuple[None, bool]:
            mock_home_vm._set_state(news_rows=old_rows, has_more_news=True)
            raise RuntimeError("news db down")

        mock_home_vm.refresh_news = refresh_raises

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert mock_home_vm.state.load_error is not None
        assert mock_home_vm.state.load_error.key == "home_load_failed_title"
        assert mock_home_vm.state.news_rows == old_rows
        assert mock_home_vm.state.has_more_news is True
        assert mock_home_vm.state.is_loading is False


# ============================================================================
# active prop 生命周期测试 (Phase 5.3): 验证 active=False 时不执行副作用
# ============================================================================


class TestHomeViewActiveProp:
    """HomeView active prop 生命周期测试 (Phase 5.3 P1-3).

    验证 active=False 时 use_effect setup 不执行副作用 (vm.init / vm.load_market_data / pubsub 订阅).
    幂等审计: cleanup 总是无条件执行 (退订总是安全), setup 在 active=False 时早返.
    """

    def test_inactive_mount_does_not_trigger_vm_init(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """active=False 时 vm.init 未被调用 (mount effect 早返)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=False)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert "init" not in mock_home_vm.method_calls
        assert "init_data" not in mock_home_vm.method_calls

    def test_inactive_mount_does_not_trigger_load_data(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """active=False 时 vm.load_market_data / vm.refresh_news 未被调用."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=False)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert "load_market_data" not in mock_home_vm.method_calls
        assert "refresh_news" not in mock_home_vm.method_calls

    def test_inactive_mount_does_not_clear_on_cache_cleared(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """UIX-01: active=False 时 notify_cache_cleared 不触发 vm.clear_state (active 门控)."""
        from ui.cache_cleared_state import notify_cache_cleared
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=False)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        notify_cache_cleared()
        run_render_effects(component)

        assert "clear_state" not in mock_home_vm.method_calls


# ============================================================================
# Task 1: active 失活/重激活的 service listener 退订/重订
# ============================================================================


class TestHomeViewActiveDeactivation:
    """Task 1: HomeView active 失活/重激活的 service listener 退订/重订.

    HomeView 常驻 app_layout ft.Stack 永不卸载, 失活时须经 _cleanup_service_listeners
    (use_effect cleanup) 调 vm.stop() 退订, 否则被新闻/行情 push 反复重渲染。

    驱动方式: 改 component.kwargs["active"] + run_render_effects() 触发 deps 变化
    (component_renderer._run_render_effects 先 cleanup 后 setup)。
    """

    def test_active_false_triggers_stop_not_dispose(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """active True→False: vm.stop() 被调用, vm.dispose() 未被调用 (非卸载)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=True)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        assert "init" in mock_home_vm.method_calls

        component.kwargs["active"] = False
        run_render_effects(component)

        assert "stop" in mock_home_vm.method_calls
        assert not mock_home_vm.dispose_called

    def test_reactivation_triggers_init_again(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """active True→False→True: vm.init() 被再次调用 (listener 重新注册)."""
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=True)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        component.kwargs["active"] = False
        run_render_effects(component)
        mock_home_vm.method_calls.clear()

        component.kwargs["active"] = True
        run_render_effects(component)

        assert "init" in mock_home_vm.method_calls

    def test_unchanged_active_no_listener_churn(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """active 不变的无关注册重渲染不触发 stop()/init() (防 listener 抖动).

        覆盖 i18n/theme 等无关 state 触发重渲染时, deps=[active] 未变化,
        不应退订/重订 service listener。
        """
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=True)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        mock_home_vm.method_calls.clear()
        run_render_effects(component)  # active 不变

        assert "stop" not in mock_home_vm.method_calls
        assert "init" not in mock_home_vm.method_calls

    def test_unmount_order_dispose_before_stop(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """unmount: dispose 先于 stop.

        use_viewmodel 内部 use_effect(setup, [], cleanup=dispose) 注册于
        _init_and_load effect 之前, _run_unmount_effects 按注册顺序执行 cleanup。
        """
        from ui.views.home_view import HomeView

        component = make_component(HomeView, active=True)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        mock_home_vm.method_calls.clear()

        run_unmount_effects(component)

        assert "dispose" in mock_home_vm.method_calls
        assert "stop" in mock_home_vm.method_calls
        assert mock_home_vm.method_calls.index("dispose") < mock_home_vm.method_calls.index("stop")

    def test_e2e_mode_cleanup_does_not_stop(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """E2E_TESTING=true: active True→False cleanup 不调 vm.stop() (E2E 守卫).

        对称 _init_and_load 顶部守卫。E2E 下未早返将实例化 NewsSubscriptionService
        → AIService → litellm import (同步阻塞 MainThread), 造成 E2E 回归。
        """
        from ui.views.home_view import HomeView

        monkeypatch.setenv("E2E_TESTING", "true")
        try:
            component = make_component(HomeView, active=True)
            page = _make_fake_page()
            run_mount_effects(component, page=page)

            component.kwargs["active"] = False
            run_render_effects(component)

            assert "stop" not in mock_home_vm.method_calls
        finally:
            monkeypatch.delenv("E2E_TESTING", raising=False)


# ============================================================================
# 异常路径测试 (Task 4.4): 覆盖 17 miss 到 80%+
# ============================================================================


class TestHomeViewExceptionPaths:
    """HomeView 异常路径测试 (Task 4.4): 覆盖 17 miss.

    覆盖路径:
    - _on_load_more_click 异常路径 (Exception + CancelledError + R9 守卫)
    - _init_and_load 异常路径 (vm.init/init_data 抛 Exception + CancelledError)
    - _load_data CancelledError 传播
    - _refresh_clicked page=None 路径
    - _setup_pubsub/_cleanup_pubsub page=None 路径
    """

    @staticmethod
    def _get_on_load_more_click(result: Any) -> Any:
        """从 HomeView 渲染结果中找到 NewsFeed 的 on_load_more_click 回调.

        NewsFeed 是 @ft.component, render_once 后作为 Component 对象存在 col.controls 中.
        """
        from flet.components.component import Component

        col = result.content
        for ctrl in col.controls:
            if isinstance(ctrl, Component) and "on_load_more_click" in ctrl.kwargs:
                return ctrl.kwargs["on_load_more_click"]
        raise AssertionError("NewsFeed on_load_more_click not found")

    @staticmethod
    def _find_error_state(result: Any) -> Any:
        """从渲染结果中找到 ErrorState 组件 (以 on_retry kwargs 识别)。"""
        from flet.components.component import Component

        for ctrl in result.content.controls:
            if isinstance(ctrl, Component) and "on_retry" in ctrl.kwargs:
                return ctrl
        return None

    def test_on_load_more_click_handles_exception(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """_on_load_more_click 中 vm.load_next_page 抛 Exception → logger.error + R9 守卫.

        覆盖 lines 81-86 (try/except Exception/sanitize_error/logger.error).
        R9 守卫: 验证 DataSanitizer.sanitize_error 被调用且参数为原始异常.
        """
        import asyncio
        from unittest.mock import patch

        from ui.views.home_view import HomeView

        async def raise_exc() -> None:
            raise RuntimeError("load more failed with token=secret")

        mock_home_vm.load_next_page = raise_exc

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        on_load_more = self._get_on_load_more_click(result)

        # R9 守卫: mock DataSanitizer.sanitize_error 返回脱敏字符串
        with patch("ui.views.home_view.DataSanitizer") as mock_sanitizer:
            mock_sanitizer.sanitize_error.return_value = "sanitized error"
            asyncio.run(on_load_more())

            # 验证 sanitize_error 被调用, 参数为原始异常 (R9 守卫)
            mock_sanitizer.sanitize_error.assert_called_once()
            exc_arg = mock_sanitizer.sanitize_error.call_args.args[0]
            assert isinstance(exc_arg, RuntimeError)

    def test_on_load_more_click_cancelled_error_propagates(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """R2: _on_load_more_click 中 CancelledError 必须传播.

        覆盖 lines 83-84 (except asyncio.CancelledError: raise).
        """
        import asyncio

        from ui.views.home_view import HomeView

        async def raise_cancelled() -> None:
            raise asyncio.CancelledError()

        mock_home_vm.load_next_page = raise_cancelled

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        on_load_more = self._get_on_load_more_click(result)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(on_load_more())

    def test_init_and_load_handles_init_exception(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """D17-001: vm.init 抛 Exception → 提交可见错误态 + 退出 busy + 渲染重试入口。

        原缺陷: 仅记日志, HomeState 保持 is_loading=False/load_error=None,
        View 继续渲染行情/新闻正常分支, 初始化失败被表现为"空内容"。
        """
        from flet.components.component import Component

        from ui.views.home_view import HomeView

        def raise_init() -> None:
            raise RuntimeError("init failed")

        mock_home_vm.init = raise_init

        component = make_component(HomeView)
        page = _make_fake_page()
        # mount effect 调 _init_and_load, vm.init 抛 Exception → 由 VM 公开命令收尾
        run_mount_effects(component, page=page)

        assert mock_home_vm.state.load_error is not None
        assert mock_home_vm.state.load_error.key == "home_load_failed_title"
        assert mock_home_vm.state.is_loading is False

        # 错误态渲染: ErrorState(含 on_retry) 出现, 正常内容分支不渲染
        result = render_once(component)
        controls = result.content.controls
        error_ctrl = self._find_error_state(result)
        assert error_ctrl is not None, "初始化失败必须渲染 ErrorState"
        assert error_ctrl.kwargs["retry_text"], "错误态必须提供重试按钮文案"
        assert not any(isinstance(c, Component) and "news_rows" in c.kwargs for c in controls), (
            "初始化失败不得同时渲染正常新闻/行情分支"
        )

    def test_init_and_load_handles_init_data_exception(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """D17-001: vm.init_data 抛 Exception → 同样收敛为可见错误态 (非空内容)。"""
        from ui.views.home_view import HomeView

        async def raise_init_data() -> None:
            raise RuntimeError("init_data failed")

        mock_home_vm.init_data = raise_init_data

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)

        assert mock_home_vm.state.load_error is not None
        assert mock_home_vm.state.load_error.key == "home_load_failed_title"
        assert mock_home_vm.state.is_loading is False
        assert "load_market_data" not in mock_home_vm.method_calls

        result = render_once(component)
        assert self._find_error_state(result) is not None

    def test_retry_after_init_failure_reruns_init_and_recovers(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """D17-001: 初始化失败后重试必须重跑初始化的失败阶段并恢复。

        反证点: 若重试只重跑 _load_data, processor 未就绪将永久不可恢复。
        """
        import asyncio

        from ui.views.home_view import HomeView

        attempts = {"count": 0}

        def flaky_init() -> None:
            attempts["count"] += 1
            mock_home_vm.method_calls.append("init")
            if attempts["count"] == 1:
                raise RuntimeError("init failed")

        mock_home_vm.init = flaky_init

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        assert mock_home_vm.state.load_error is not None

        result = render_once(component)
        error_ctrl = self._find_error_state(result)
        assert error_ctrl is not None

        page.run_task.reset_mock()
        error_ctrl.kwargs["on_retry"]()
        assert page.run_task.called
        # 重试经 run_task 调度统一入口协程函数; 测试中手动执行该协程
        scheduled = page.run_task.call_args.args[0]
        asyncio.run(scheduled())

        assert attempts["count"] == 2, "重试必须重新执行失败的初始化阶段"
        assert mock_home_vm.method_calls.count("init_data") == 1, "失败阶段未跑到的后续初始化在重试中补齐"
        assert "load_market_data" in mock_home_vm.method_calls
        assert mock_home_vm.state.load_error is None
        assert mock_home_vm.state.is_loading is False

    def test_old_init_completion_cannot_clear_newer_error_state(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """D17-001: 旧代次初始化晚到失败不得清掉/覆盖新一代的收尾状态.

        新加载经 begin_load 推进代次后, 旧初始化异常经 end_load 收尾必须为 no-op。
        """
        import asyncio

        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        attach_fake_page(component, page)
        result = render_once(component)
        header = result.content.controls[0]
        refresh_btn = header.controls[-1]

        gate = asyncio.Event()
        started = asyncio.Event()
        calls = {"count": 0}

        async def gated_init_data() -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                started.set()
                await gate.wait()
                raise RuntimeError("old init failed")

        mock_home_vm.init_data = gated_init_data

        page.run_task.reset_mock()
        refresh_btn.on_click(MagicMock())
        old_entry = page.run_task.call_args.args[0]
        page.run_task.reset_mock()
        refresh_btn.on_click(MagicMock())
        new_entry = page.run_task.call_args.args[0]

        async def scenario() -> None:
            old_task = asyncio.create_task(old_entry())
            await started.wait()  # 旧代次已进入 init_data 并阻塞
            await new_entry()  # 新代次成功收尾
            gate.set()
            await old_task  # 旧代次晚到失败

        asyncio.run(scenario())

        assert calls["count"] == 2
        assert mock_home_vm.state.load_error is None, "旧代次晚到错误不得覆盖新代次结果"
        assert mock_home_vm.state.is_loading is False

    def test_load_data_cancelled_error_propagates(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """R2: _load_data 中 CancelledError 必须传播 (经由 _init_and_load).

        覆盖 line 95 (raise in _load_data) + line 105 (raise in _init_and_load).
        """
        import asyncio

        from ui.views.home_view import HomeView

        async def raise_cancelled() -> None:
            raise asyncio.CancelledError()

        mock_home_vm.load_market_data = raise_cancelled

        component = make_component(HomeView)
        page = _make_fake_page()
        with pytest.raises(asyncio.CancelledError):
            run_mount_effects(component, page=page)

    def test_init_and_load_cancelled_error_propagates(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """R2: _init_and_load 中 vm.init_data 抛 CancelledError 必须传播.

        覆盖 lines 104-105 (except asyncio.CancelledError: raise).
        """
        import asyncio

        from ui.views.home_view import HomeView

        async def raise_cancelled() -> None:
            raise asyncio.CancelledError()

        mock_home_vm.init_data = raise_cancelled

        component = make_component(HomeView)
        page = _make_fake_page()
        with pytest.raises(asyncio.CancelledError):
            run_mount_effects(component, page=page)

    def test_refresh_clicked_page_none_logs_debug(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """page 不可用时 _refresh_clicked 进入 except RuntimeError 分支.

        覆盖 lines 75->exit (page is None branch) + 77-78 (except RuntimeError: logger.debug).
        """
        from flet.controls.context import _context_page

        from ui.views.home_view import HomeView

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        page.run_task.reset_mock()

        # 模拟 page 不可用 (ft.context.page 抛 RuntimeError)
        token = _context_page.set(None)
        try:
            header = result.content.controls[0]
            refresh_btn = header.controls[-1]
            refresh_btn.on_click(MagicMock())
        finally:
            _context_page.reset(token)

        # run_task 未被调用 (page 不可用, 早返回)
        assert not page.run_task.called

    # --- UIX-01: _setup_pubsub/_cleanup_pubsub 已删除 (CACHE_CLEARED 脱离 pubsub),
    #     原 test_setup_pubsub_page_none_no_throw / test_cleanup_pubsub_page_none_no_throw
    #     针对已不存在的逻辑, 随 UIX-01 移除。


# ============================================================================
# Task 8.1: _on_view_stock 测试 (新闻「查看个股」跳转)
# ============================================================================


class TestOnViewStockNavigation:
    """D5-06: 新闻「查看个股」按权威 ts_code 深链关注页个股详情.

    覆盖:
    - 6 位码经 VM（stock_basic）唯一解析为 ts_code → "watchlist:<ts_code>"
    - 无法唯一映射 → 不导航 + 「未匹配标的」提示（不得猜测市场后缀）
    - 空代码 → 不导航、不提示
    - page 不可用 (RuntimeError) → except 守卫, 不抛异常

    实现方式: mock NewsFeed 捕获 on_view_stock 回调 (子组件在渲染中被展开为 ft.Control,
    无法从渲染树提取 Component 描述符的 kwargs, 改用 mock 捕获调用契约).
    """

    @staticmethod
    def _mount_and_capture(monkeypatch: Any) -> tuple[Any, Any]:
        import ui.views.home_view as home_view_module
        from ui.views.home_view import HomeView

        captured_props: dict = {}

        def _fake_news_feed(**kwargs: Any) -> Any:
            captured_props.update(kwargs)
            return MagicMock(name="NewsFeed")

        monkeypatch.setattr(home_view_module, "NewsFeed", _fake_news_feed)

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        render_once(component)

        on_view_stock = captured_props.get("on_view_stock")
        assert on_view_stock is not None, "NewsFeed 应含 on_view_stock 回调"
        return page, on_view_stock

    def test_on_view_stock_routes_resolved_ts_code_to_watchlist(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """6 位码唯一映射为 000001.SZ → 深链 "watchlist:000001.SZ"（不改协议）。"""
        from ui.views.home_view import TOPIC_NAVIGATE

        mock_home_vm.resolved_ts_codes = {"000001": "000001.SZ"}
        page, on_view_stock = self._mount_and_capture(monkeypatch)

        page.pubsub.send_all_on_topic.reset_mock()
        on_view_stock("000001")

        page.pubsub.send_all_on_topic.assert_called_once_with(TOPIC_NAVIGATE, "watchlist:000001.SZ")

    def test_on_view_stock_unmatched_does_not_navigate_and_toasts(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """无法唯一映射 → 不导航、给出「未匹配标的」提示（不猜测交易所后缀）。"""
        from ui.i18n import I18n

        mock_home_vm.resolved_ts_codes = {}
        page, on_view_stock = self._mount_and_capture(monkeypatch)

        page.pubsub.send_all_on_topic.reset_mock()
        page.toast.show.reset_mock()
        on_view_stock("999999")

        assert not page.pubsub.send_all_on_topic.called, "未匹配标的不得到达关注页"
        page.toast.show.assert_called_once_with(I18n.get("news_stock_unmatched"), "warning")

    def test_on_view_stock_empty_code_is_ignored(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """空代码不产生导航与提示（链接仅对已校验代码渲染）。"""
        page, on_view_stock = self._mount_and_capture(monkeypatch)

        page.pubsub.send_all_on_topic.reset_mock()
        page.toast.show.reset_mock()
        on_view_stock("")

        assert not page.pubsub.send_all_on_topic.called
        page.toast.show.assert_not_called()

    def test_on_view_stock_page_none_logs_debug(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """page 不可用 (ft.context.page 抛 RuntimeError) → except 守卫, 不抛异常."""
        from flet.controls.context import _context_page

        mock_home_vm.resolved_ts_codes = {"600000": "600000.SH"}
        page, on_view_stock = self._mount_and_capture(monkeypatch)

        page.pubsub.send_all_on_topic.reset_mock()
        token = _context_page.set(None)
        try:
            on_view_stock("600000")  # 不应抛异常
        finally:
            _context_page.reset(token)

        assert not page.pubsub.send_all_on_topic.called

    def test_source_no_longer_routes_to_screener(self) -> None:
        """D5-06: 「查看个股」不再发 screener 深链（未运行选股时必落空表）。"""
        content = _read_source()
        assert "watchlist:" in content
        assert "screener:" not in content


class TestNavigateToDataSource:
    """L104-115: _navigate_to_data_source ErrorState CTA 跳转测试.

    覆盖:
    - L110-111: try: page = ft.context.page
    - L112-113: if page is not None: page.pubsub.send_all_on_topic(TOPIC_NAVIGATE, "settings:data")
    - L114-115: except RuntimeError: logger.debug

    UX-01: 消息从 "settings" 升级为深链 "settings:data",
    一次点击直达数据源子页 (非设置壳)。
    """

    def test_navigate_to_data_source_broadcasts_navigate_to_settings(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """L112-113: load_error 状态 + page 可用 → ErrorState CTA 广播深链 "settings:data"."""
        import ui.views.home_view as home_view_module
        from ui.views.home_view import TOPIC_NAVIGATE, HomeView

        # 设置 load_error 触发 ErrorState 渲染
        mock_home_vm._set_state(load_error="test error")

        # Mock ErrorState 捕获 on_cta 回调
        captured_props: dict = {}

        def _fake_error_state(**kwargs: Any) -> Any:
            captured_props.update(kwargs)
            return MagicMock(name="ErrorState")

        monkeypatch.setattr(home_view_module, "ErrorState", _fake_error_state)

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        render_once(component)

        on_cta = captured_props.get("on_cta")
        assert on_cta is not None, "ErrorState 应含 on_cta 回调"  # noqa: weak-assertion 后续 L1127 有 assert_called_once_with 强断言
        # UX-03 (P2-09): 前往数据源 CTA 图标语义匹配 (显式传 SETTINGS 保持现视觉)
        assert captured_props.get("cta_icon") == ft.Icons.SETTINGS

        # 触发 CTA 回调
        page.pubsub.send_all_on_topic.reset_mock()
        on_cta()

        # 验证: pubsub 广播深链导航到 settings 的 data 子页
        page.pubsub.send_all_on_topic.assert_called_once_with(TOPIC_NAVIGATE, "settings:data")

    def test_navigate_to_data_source_page_none_logs_debug(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm, monkeypatch
    ) -> None:
        """L114-115: page 不可用 → except RuntimeError 守卫, 不抛异常."""
        from flet.controls.context import _context_page

        import ui.views.home_view as home_view_module
        from ui.views.home_view import HomeView

        mock_home_vm._set_state(load_error="test error")

        captured_props: dict = {}

        def _fake_error_state(**kwargs: Any) -> Any:
            captured_props.update(kwargs)
            return MagicMock(name="ErrorState")

        monkeypatch.setattr(home_view_module, "ErrorState", _fake_error_state)

        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        render_once(component)

        on_cta = captured_props.get("on_cta")
        assert on_cta is not None

        # 模拟 page 不可用
        page.pubsub.send_all_on_topic.reset_mock()
        token = _context_page.set(None)
        try:
            on_cta()  # 不应抛异常
        finally:
            _context_page.reset(token)

        assert not page.pubsub.send_all_on_topic.called


def _collect_text_values(control: Any) -> list[str]:
    """递归收集渲染树中的 Text 文本（覆盖提示渲染级断言辅助）。"""
    from flet.components.component import Component

    if isinstance(control, Component):
        return _collect_text_values(render_once(control))
    values: list[str] = []
    if isinstance(control, ft.Text) and isinstance(control.value, str):
        values.append(control.value)
    for attr in ("content", "controls"):
        value = getattr(control, attr, None)
        if isinstance(value, ft.Control):
            values.extend(_collect_text_values(value))
        elif isinstance(value, list):
            for child in value:
                values.extend(_collect_text_values(child))
    return values


class TestHomeViewNewsWindowCoverage:
    """D5-02/D07-01: HomeView 把覆盖状态透传给 NewsFeed，未知/缺口必须可见（R21）。"""

    @staticmethod
    def _render_news_feed(result: Any) -> list[str]:
        """从 HomeView 渲染结果取 NewsFeed 组件并渲染其控件树文本。"""
        from flet.components.component import Component

        for ctrl in result.content.controls:
            if isinstance(ctrl, Component) and "coverage" in ctrl.kwargs:
                return _collect_text_values(ctrl)
        raise AssertionError("HomeView 未向 NewsFeed 传递 coverage prop")

    def test_unknown_coverage_is_rendered_as_unknown(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """truncated=None 时首页新闻区呈现「未知」，不得静默当作正常（R21）。"""
        from ui.i18n import I18n
        from ui.viewmodels.home_view_model import NewsWindowCoverage
        from ui.views.home_view import HomeView

        mock_home_vm._set_state(news_window_coverage=NewsWindowCoverage())
        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        texts = self._render_news_feed(result)
        assert I18n.get("news_window_coverage_unknown") in texts

    def test_confirmed_coverage_renders_no_notice(self, mock_i18n_state, mock_app_colors_state, mock_home_vm) -> None:
        """已确认连续（False、无缺口）时不渲染任何覆盖提示（正常态不占位）。"""
        from ui.i18n import I18n
        from ui.viewmodels.home_view_model import NewsRow, NewsWindowCoverage
        from ui.views.home_view import HomeView

        mock_home_vm._set_state(
            news_rows=(NewsRow(content="q", publish_time="2024-06-15 10:30:00"),),
            news_window_coverage=NewsWindowCoverage(truncated=False),
        )
        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        texts = self._render_news_feed(result)
        assert I18n.get("news_window_coverage_unknown") not in texts
        assert I18n.get("news_window_coverage_truncated") not in texts

    def test_unrecoverable_gap_visible_even_when_window_recovered(
        self, mock_i18n_state, mock_app_colors_state, mock_home_vm
    ) -> None:
        """水位越过缺口后 truncated=False，但永久缺失区间仍必须可见（BT-03）。"""
        from ui.i18n import I18n
        from ui.viewmodels.home_view_model import NewsWindowCoverage, NewsWindowGap
        from ui.views.home_view import HomeView

        mock_home_vm._set_state(
            news_window_coverage=NewsWindowCoverage(
                truncated=False,
                unrecoverable_gaps=(
                    NewsWindowGap(missing_before="2024-01-01 09:00:00", oldest_covered="2024-01-01 10:01:00"),
                ),
            )
        )
        component = make_component(HomeView)
        page = _make_fake_page()
        run_mount_effects(component, page=page)
        result = render_once(component)

        texts = self._render_news_feed(result)
        assert I18n.get("news_window_coverage_unrecoverable", count="1") in texts
        assert (
            I18n.get(
                "news_window_coverage_unrecoverable_span",
                missing_before="2024-01-01 09:00:00",
                oldest_covered="2024-01-01 10:01:00",
            )
            in texts
        )
