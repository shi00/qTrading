"""页面级共享 Flet 服务宿主（Clipboard / FilePicker / UrlLauncher）。

Flet 1.1 的 ``Service._auto_register`` 默认开启：在页面上下文中构造服务即会
自动注册到 ``page._services`` 并推送一次更新。因此每个页面只需各创建一个
实例并全程复用；点击时反复 ``ft.Clipboard()`` / ``ft.FilePicker()`` 再手动
``page.services.append/remove`` 会造成重复注册（ServiceRegistry 持有强引用直到
会话结束）与多余的 IPC 往返。

本模块按页面缓存这三个服务（页面被回收后缓存自然失效），供 UI 层共享：

- ``clipboard``：异步复制（``await clipboard.set(text)``），用于点击时才能确定文本的场景；
- ``file_picker``：打开/保存文件对话框；
- ``url_launcher``：白名单校验通过后打开外部链接（``await launch_url(url)``）。

静态文本/静态外链优先使用客户端动作 ``ft.CopyToClipboard`` / ``ft.OpenUrl``
（在用户手势内由客户端执行，无需 Python 往返）。
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import Any

import flet as ft

__all__ = ["AppServices", "get_app_services", "reset_app_services_for_test"]


@dataclass(frozen=True)
class AppServices:
    """单个页面共享的 Flet 服务实例集合。"""

    clipboard: ft.Clipboard
    file_picker: ft.FilePicker
    url_launcher: ft.UrlLauncher


_services_by_page: dict[int, tuple[weakref.ReferenceType[Any], AppServices]] = {}
"""页面 id → (页面弱引用, 共享服务)。弱引用用于识别 id 复用后的陈旧条目。"""


def _purge_dead_pages() -> None:
    for page_id, (page_ref, _services) in list(_services_by_page.items()):
        if page_ref() is None:
            del _services_by_page[page_id]


def get_app_services() -> AppServices | None:
    """返回当前页面的共享服务；无渲染上下文（如单元测试）时返回 ``None``。

    首次调用时在页面上下文中构造各一个服务实例，Flet 会按其
    ``_auto_register`` 语义自动注册，调用方不得再手动挂载/移除。
    """

    try:
        page = ft.context.page
    except RuntimeError:
        return None
    page_id = id(page)
    entry = _services_by_page.get(page_id)
    if entry is not None and entry[0]() is page:
        return entry[1]
    _purge_dead_pages()
    services = AppServices(
        clipboard=ft.Clipboard(),
        file_picker=ft.FilePicker(),
        url_launcher=ft.UrlLauncher(),
    )
    _services_by_page[page_id] = (weakref.ref(page), services)
    return services


def reset_app_services_for_test() -> None:
    """清空页面服务缓存（仅测试隔离用，生产代码不得调用）。"""

    _services_by_page.clear()
