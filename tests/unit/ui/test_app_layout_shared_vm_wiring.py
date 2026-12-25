"""D09-11 壳层共享 VM 接线守护（外部 VM 模式 + 接线变化重建）。

检视问题 D09-11：``AgentDrawersHost`` 曾用 ``use_viewmodel(factory=...)`` 消费跨页
共享 VM，带来两处缺陷：

1. 内部 VM 模式卸载即 ``dispose()``，把模块级共享单例
   （``shared_decision_center`` / ``shared_business_research``）连带销毁；
2. ``use_ref(factory)`` 只首帧求值一次，``agent_wiring`` 就绪/替换后三处 VM
   永久停在首帧的失效依赖上。

本文件守护四个验收点：

1. ``agent_wiring`` 变更后三处 VM（决定中心 / 业务准备 / 多模型对比）切换到新接线，
   旧共享实例由各自模块工厂销毁、旧订阅退订，新实例建立订阅；
2. 卸载壳层宿主只退订共享单例，**不**调用 ``dispose()``（会话级单例由模块工厂管理）；
3. 私有 ``ResearchComparisonViewModel`` 按服务键缓存：键变 dispose 旧实例并生效新实例，
   卸载时销毁当前实例；
4. 未接线挂载 → 接线就绪时共享 VM 必须刷新到就绪实例（不得停在首帧失效依赖）。
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from tests.unit.ui.component_renderer import (
    FakePage,
    make_component,
    render_once,
    run_mount_effects,
    run_render_effects,
    run_unmount_effects,
)
from ui import agent_decision_arbiter
from ui import app_layout as mod
from ui.viewmodels import business_research_view_model as business_mod
from ui.viewmodels import decision_center_view_model as decision_mod
from ui.viewmodels import research_observer_view_model as observer_mod
from ui.viewmodels.research_comparison_view_model import ResearchComparisonViewModel

pytestmark = pytest.mark.unit

_VIEW_NAMES = (
    "HomeView",
    "ScreenerView",
    "BacktestView",
    "DataExplorerView",
    "TaskCenterView",
    "SettingsView",
    "WatchlistView",
)


class _FakeService:
    """最小 facade 替身（挂载期只读查询不驱动协程，仅提供签名）。"""

    async def read_pending_answers(self, **kwargs: Any) -> Any:
        return SimpleNamespace(items=(), truncated=False)


def _wiring(service: Any) -> Any:
    """构造 agent_wiring 替身（服务就绪）。"""

    return SimpleNamespace(service=service, ready=True)


@pytest.fixture(autouse=True)
def _reset_shared_vms() -> Iterator[None]:
    """隔离模块级共享 VM 与决定仲裁器（R7）。"""

    observer_mod.reset_shared_research_observer()
    decision_mod.reset_shared_decision_center()
    business_mod.reset_shared_business_research()
    agent_decision_arbiter.get_decision_arbiter().reset()
    yield
    observer_mod.reset_shared_research_observer()
    decision_mod.reset_shared_decision_center()
    business_mod.reset_shared_business_research()
    agent_decision_arbiter.get_decision_arbiter().reset()


def _fake_page() -> FakePage:
    """构造带 run_task / schedule_update / pubsub 的假页面（Any 别名注入，免 type: ignore）。"""

    page: Any = FakePage()
    page.run_task = MagicMock(return_value=MagicMock())
    page.schedule_update = MagicMock()
    page.pubsub = MagicMock()
    return cast(FakePage, page)


def _mount(monkeypatch: Any, wiring: Any) -> dict[str, Any]:
    """挂载 AppLayout 并取其壳层宿主（只挂到 AgentDrawersHost，不展开业务页面）。"""

    for view_name in _VIEW_NAMES:
        monkeypatch.setattr(mod, view_name, MagicMock(return_value=MagicMock(name=view_name)))
    mock_i18n = MagicMock()
    mock_i18n.get.side_effect = lambda key, *a, **kw: key
    monkeypatch.setattr(mod, "I18n", mock_i18n)
    monkeypatch.setattr(mod, "UILogger", MagicMock())

    component = make_component(mod.AppLayout, agent_wiring=wiring)
    page = _fake_page()
    run_mount_effects(component, page=page)
    host = render_once(component).content
    assert type(host).__name__ == "Component", "AppLayout 应挂载 AgentDrawersHost 壳层宿主"
    run_mount_effects(host, page=page)
    render_once(host)
    return {"component": component, "host": host, "page": page, "wiring": wiring}


def _update_wiring(env: dict[str, Any], wiring: Any) -> None:
    """模拟父组件以新 ``agent_wiring`` 重渲染（等价 Flet diff 的状态迁移）。"""

    new_app = make_component(mod.AppLayout, agent_wiring=wiring)
    new_app._migrate_state(env["component"])
    host = render_once(new_app).content
    assert type(host).__name__ == "Component", "重渲染后仍应挂载 AgentDrawersHost 壳层宿主"
    host._migrate_state(env["host"])
    run_render_effects(host)
    env["component"] = new_app
    env["host"] = host
    env["wiring"] = wiring


def test_wiring_change_switches_shared_vms(monkeypatch: Any, mock_i18n_state: Any, mock_app_colors_state: Any) -> None:
    """agent_wiring 变更后决定中心/业务准备 VM 切到新服务，旧共享实例被工厂销毁。"""

    service_one = _FakeService()
    service_two = _FakeService()
    env = _mount(monkeypatch, _wiring(service_one))

    decision_vm = decision_mod._shared_vm
    business_vm = business_mod._shared_vm
    assert decision_vm is not None and decision_vm._service is service_one
    assert business_vm is not None and business_vm._service_key == id(service_one)
    assert decision_vm._subscribers, "壳层挂载后必须订阅共享决定 VM"
    assert business_vm._subscribers, "壳层挂载后必须订阅共享业务准备 VM"

    _update_wiring(env, _wiring(service_two))

    new_decision_vm = decision_mod._shared_vm
    new_business_vm = business_mod._shared_vm
    assert new_decision_vm is not None and new_decision_vm is not decision_vm, "接线变化必须重建决定 VM"
    assert new_decision_vm._service is service_two, "决定 VM 必须绑定新接线的服务"
    assert new_business_vm is not None and new_business_vm is not business_vm, "接线变化必须重建业务准备 VM"
    assert new_business_vm._service_key == id(service_two), "业务准备 VM 必须绑定新接线的服务"
    assert decision_vm.disposed is True, "旧共享决定实例应由模块工厂销毁"
    assert business_vm.disposed is True, "旧共享业务准备实例应由模块工厂销毁"
    assert decision_vm._subscribers == [], "旧实例不得残留宿主订阅"
    assert business_vm._subscribers == [], "旧实例不得残留宿主订阅"
    assert new_decision_vm._subscribers, "新接线实例必须建立订阅"
    assert new_business_vm._subscribers, "新接线实例必须建立订阅"


def test_unmount_releases_subscriptions_without_disposing_shared_vms(
    monkeypatch: Any, mock_i18n_state: Any, mock_app_colors_state: Any
) -> None:
    """卸载壳层只退订共享单例，不销毁（会话级实例由模块工厂管理）。"""

    env = _mount(monkeypatch, _wiring(_FakeService()))
    decision_vm = decision_mod._shared_vm
    business_vm = business_mod._shared_vm
    assert decision_vm is not None and business_vm is not None
    assert decision_vm._subscribers and business_vm._subscribers

    run_unmount_effects(env["host"])

    assert decision_vm.disposed is False, "卸载壳层不得销毁模块级共享决定单例"
    assert business_vm.disposed is False, "卸载壳层不得销毁模块级共享业务准备单例"
    assert decision_vm._subscribers == [], "卸载必须退订共享决定 VM（不泄漏订阅）"
    assert business_vm._subscribers == [], "卸载必须退订共享业务准备 VM（不泄漏订阅）"
    assert decision_mod._shared_vm is decision_vm, "共享决定单例必须可被后续挂载复用"
    assert business_mod._shared_vm is business_vm, "共享业务准备单例必须可被后续挂载复用"


def test_wiring_becoming_ready_refreshes_shared_vms(
    monkeypatch: Any, mock_i18n_state: Any, mock_app_colors_state: Any
) -> None:
    """未接线挂载 → 接线就绪：共享 VM 必须切到就绪实例（不得停留在首帧失效依赖）。"""

    env = _mount(monkeypatch, None)
    unwired_decision_vm = decision_mod._shared_vm
    unwired_business_vm = business_mod._shared_vm
    assert unwired_decision_vm is not None and unwired_decision_vm.state.available is False
    assert unwired_business_vm is not None and unwired_business_vm.state.available is False

    service = _FakeService()
    _update_wiring(env, _wiring(service))

    ready_decision_vm = decision_mod._shared_vm
    ready_business_vm = business_mod._shared_vm
    assert ready_decision_vm is not None and ready_decision_vm is not unwired_decision_vm
    assert ready_decision_vm.state.available is True, "接线就绪后决定 VM 必须可用"
    assert ready_decision_vm._service is service
    assert ready_business_vm is not None and ready_business_vm is not unwired_business_vm
    assert ready_business_vm.state.available is True, "接线就绪后业务准备 VM 必须可用"
    assert ready_decision_vm._subscribers, "就绪实例必须建立订阅"
    assert ready_business_vm._subscribers, "就绪实例必须建立订阅"
    assert unwired_decision_vm._subscribers == [], "未接线实例不得残留宿主订阅"
    assert unwired_business_vm._subscribers == [], "未接线实例不得残留宿主订阅"


class _TrackingComparisonVM(ResearchComparisonViewModel):
    """记录实例的对比 VM（仅测试用，验证私有 VM 重建/销毁时机）。"""

    instances: list[_TrackingComparisonVM] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        type(self).instances.append(self)


def test_private_comparison_vm_rebuilds_on_service_change_and_disposes_on_unmount(
    monkeypatch: Any, mock_i18n_state: Any, mock_app_colors_state: Any
) -> None:
    """私有对比 VM：服务键变化 dispose 旧实例并生效新实例；卸载销毁当前实例。"""

    _TrackingComparisonVM.instances = []
    monkeypatch.setattr(mod, "ResearchComparisonViewModel", _TrackingComparisonVM)
    service_one = _FakeService()
    service_two = _FakeService()
    env = _mount(monkeypatch, _wiring(service_one))

    assert len(_TrackingComparisonVM.instances) == 1, "首帧只应构造一个对比 VM"
    first = _TrackingComparisonVM.instances[0]
    assert first._service is service_one
    assert first.disposed is False

    _update_wiring(env, _wiring(service_two))

    assert len(_TrackingComparisonVM.instances) == 2, "服务键变化必须重建对比 VM"
    second = _TrackingComparisonVM.instances[1]
    assert second._service is service_two, "新对比 VM 必须绑定新接线的服务"
    assert first.disposed is True, "键变必须销毁旧对比 VM"
    assert second.disposed is False, "新对比 VM 必须存活"

    run_unmount_effects(env["host"])

    assert second.disposed is True, "卸载壳层必须销毁私有对比 VM"
