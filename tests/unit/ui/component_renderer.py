"""@ft.component 声明式组件渲染辅助（单元测试基础设施）。

提供在无真实 Flet Renderer 上下文下驱动有状态声明式组件的能力：
- ``FakeSession``：同步执行 ``schedule_effect``（setup/cleanup 真实执行）
- ``FakePage``：含 session 的轻量 page
- ``make_component``：创建 Component 实例
- ``render_once``：在 Renderer 上下文中驱动一次组件函数执行
- ``attach_fake_page``：注入 ``_context_page`` ContextVar
- ``run_mount_effects`` / ``run_render_effects`` / ``run_unmount_effects``：模拟生命周期

典型用法::

    from tests.unit.ui.component_renderer import (
        make_component, run_mount_effects, run_unmount_effects,
    )

    def test_xxx(mock_i18n_state, mock_app_colors_state):
        component = make_component(MyView, prop1=val1)
        run_mount_effects(component)
        # 验证控件树 / 事件处理器 / VM 交互
        run_unmount_effects(component)

注意：需配合 ``conftest.py`` 的 ``_reset_context_page`` autouse fixture
（清理 ``_context_page`` ContextVar，防止 FakePage 跨测试泄漏）。
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Any, cast
from unittest.mock import MagicMock

from flet.components.component import Component, Renderer


@dataclass
class FakeSession:
    """伪造的 page.session，捕获 schedule_update / schedule_effect 调用。

    ``schedule_effect`` 同步执行 hook.setup() 或 hook.cleanup()，
    使测试能验证 subscribe/dispose 等副作用的实际执行行为。
    """

    scheduled_updates: list[Component] = field(default_factory=list)
    scheduled_effects: list[tuple[Any, bool]] = field(default_factory=list)

    def schedule_update(self, component: Component) -> None:
        self.scheduled_updates.append(component)

    def schedule_effect(self, hook: Any, is_cleanup: bool) -> None:
        self.scheduled_effects.append((hook, is_cleanup))
        # 同步执行 effect（测试需验证 setup/cleanup 实际执行，而非仅调度）
        if is_cleanup:
            # 与真实调度器一致：先跑 setup 返回的 cleanup（如 use_page_size 的
            # 退订函数），再跑显式 cleanup= 参数。
            cleanups: list[Any] = []
            take_cleanups = getattr(hook, "take_cleanups", None)
            if callable(take_cleanups):
                cleanups = list(take_cleanups())
            elif hook.cleanup is not None:
                cleanups = [hook.cleanup]
            for cleanup in cleanups:
                result: Any = cleanup()
                if inspect.iscoroutine(result):
                    asyncio.run(result)
            return
        result = hook.setup()
        # async effect：在新事件循环中同步执行返回的 coroutine
        if inspect.iscoroutine(result):
            asyncio.run(result)
        elif callable(result):
            # 同步 setup 返回的 cleanup（1.1 起真实调度器存入 _returned_cleanup）
            hook._returned_cleanup = result

    def patch_control(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        pass


@dataclass(unsafe_hash=True)
class FakePage:
    """伪造的 page 对象，仅暴露 session 与 enable_components_mode 所需接口。

    含 ``unsafe_hash=True``：Flet 1.0.x 的客户端动作（``shared_service`` 内部）以
    ``WeakKeyDictionary`` 以 page 为键缓存服务实例，page 必须是可哈希的。

    含 ``_services`` 属性（``FakeServiceRegistry``），使 ``ft.FilePicker``
    等服务控件在 ``init()`` 时调用 ``context.page._services.register_service``
    不抛异常。

    含 ``_dialogs`` 属性与 ``_prepare_dialog`` 方法，支持 ``ft.use_dialog``
    声明式 dialog hook（dialog 控件追加到 ``_dialogs.controls`` 列表，
    ``_prepare_dialog`` 吸收 Flet 内部调用）。

    含 ``web`` 属性（默认 False），模拟桌面端环境，支持 screener_view 导出逻辑
    `page.web` 判断（Web 模式走 src_bytes 分支，桌面端走原逻辑）。

    含 ``width`` / ``height`` 与 ``_add_resize_listener``，支持 ``ft.use_page_size()``
    声明式尺寸 hook（listener 注册/退订，``emit_resize`` 模拟窗口尺寸变化）。
    """

    session: FakeSession = field(default_factory=FakeSession, compare=False, hash=False)
    web: bool = False
    width: float = 0.0
    height: float = 0.0
    # 记录 page.run_task 提交的任务（测试断言挂载期副作用只触发一次）
    scheduled_tasks: list[Any] = field(default_factory=list, compare=False, hash=False)
    # 是否同步驱动被调度协程至完成。默认只记录并关闭协程（同 mock_flet.MockFletPage 语义），
    # 避免把常驻任务（如 TaskCenterView 的 1s ticker 无限循环）用 asyncio.run 跑到死；
    # 需要断言挂载期一次性异步命令（如 refresh_status）副作用的测试显式开启。
    execute_tasks: bool = False

    def __post_init__(self) -> None:
        self.services: list[Any] = []
        self._services = FakeServiceRegistry(self.services)
        self._dialogs: _FakeDialogList = _FakeDialogList()
        self._resize_listeners: list[Any] = []

    def _add_resize_listener(self, listener: Any) -> Any:
        """模拟 ``Page._add_resize_listener``（ft.use_page_size 订阅入口）。

        返回退订函数，语义与真实 Page 一致（幂等移除）。
        """

        self._resize_listeners.append(listener)

        def remove() -> None:
            if listener in self._resize_listeners:
                self._resize_listeners.remove(listener)

        return remove

    def emit_resize(self, width: float, height: float | None = None) -> None:
        """模拟窗口尺寸变化：更新 width/height 并按序通知已注册 listener。"""

        from flet.controls.geometry import Size

        self.width = float(width)
        self.height = float(width if height is None else height)
        for listener in list(self._resize_listeners):
            listener(Size(self.width, self.height))

    def run_task(self, handler: Any, *args: Any, **kwargs: Any) -> Any:
        """模拟 ``Page.run_task``：记录任务并返回可 cancel 的桩任务。

        真实 ``Page.run_task`` 在页面事件循环中异步执行协程并返回 Task；测试桩默认
        不驱动协程（常驻任务会永久阻塞，触发 pytest 超时）。``execute_tasks=True``
        时同步跑完协程，供断言异步命令执行副作用。
        """
        self.scheduled_tasks.append(handler)
        result = handler(*args, **kwargs)
        if not inspect.iscoroutine(result):
            return None
        if self.execute_tasks:
            asyncio.run(result)
            return None
        task = MagicMock()
        result.close()
        return task

    def _prepare_dialog(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        """吸收 ft.use_dialog 的 _prepare_dialog 调用 (声明式 dialog 测试支持)。"""


class FakeServiceRegistry:
    """伪造的 ServiceRegistry，记录 Flet 自动注册的服务实例。

    Flet 1.1 的 ``Service._auto_register`` 在构造时把服务注册到
    ``page._services``；这里同步记录到 ``FakePage.services``，使测试能像
    真实页面一样通过 ``page.services`` 找到服务，而无需生产代码手动挂载。
    """

    def __init__(self, services: list[Any] | None = None) -> None:
        self._services: list[Any] = services if services is not None else []

    def register_service(self, service: Any) -> None:
        self._services.append(service)

    def unregister_services(self) -> None:
        pass


@dataclass
class _FakeDialogList:
    """FakePage._dialogs 容器, 支持 weakref (Flet use_dialog 内部弱引用)。"""

    controls: list[Any] = field(default_factory=list)


def make_component(fn: Any, *args: Any, **kwargs: Any) -> Component:
    """创建 @ft.component 装饰函数对应的 Component 实例。"""
    c = Component(fn=fn, args=args, kwargs=kwargs)
    c._state.mounted = True
    return c


def render_once(component: Component) -> Any:
    """在 Renderer 上下文中驱动一次组件函数执行，返回 fn 返回值。"""
    component._state.hook_cursor = 0
    component._detach_observable_subscriptions()
    component._subscribe_observable_args(component.args, component.kwargs)
    renderer = Renderer(component)
    fn = getattr(component.fn, "__component_impl__", component.fn)
    with renderer.with_context(), renderer._Frame(renderer, component):
        return fn(*component.args, **component.kwargs)


def attach_fake_page(component: Component, page: FakePage | None = None) -> FakePage:
    """为组件绑定伪造 page，使 effect 调度路径可走通。"""
    if page is None:
        page = FakePage()
    from flet.controls.context import _context_page

    # _context_page 期望 Page | None，测试注入 FakePage 驱动 effect 调度路径
    _context_page.set(cast(Any, page))
    return page


def run_mount_effects(component: Component, page: FakePage | None = None) -> FakePage:
    """模拟组件 mount：驱动首次渲染 + 触发 mount effects。"""
    page = attach_fake_page(component, page)
    render_once(component)
    component._state.mounted = True
    component._run_mount_effects()
    return page


def run_render_effects(component: Component) -> None:
    """模拟组件 re-render 后的 effect 调度（deps 变化检测）。"""
    render_once(component)
    component._run_render_effects()


def run_unmount_effects(component: Component) -> None:
    """模拟组件 unmount：触发 cleanup effects。"""
    component._state.mounted = False
    component._detach_observable_subscriptions()
    component._run_unmount_effects()
