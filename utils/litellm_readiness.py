"""litellm 顶层模块就绪判据（R2-08）。

``litellm`` 是惰性加载的重库（首次 import 数秒级）。在运行中的事件循环线程（Flet UI
主线程）内同步触发 import 会冻结 UI；若后台预热正在导入，主线程还会阻塞在 Python
模块导入锁上。因此「事件循环线程内 litellm 是否已就绪」必须由单一判据回答，避免
``token_budget`` / ``pricing`` / ``error_classifier`` 各写一份导致漂移。

就绪 = ① ``litellm`` 已进入 ``sys.modules``；② 未处于顶层初始化中
（``__spec__._initializing`` 为 False，覆盖「导入进行中的半初始化模块」）；
③ 调用方所需符号均已挂出为可调用对象。

放置于 ``utils`` 而非 ``services/ai_service``：``utils.error_classifier`` 亦是消费方，
而 utils 为横切叶子层，不得反向依赖 services（CLAUDE.md §4.1 / import-linter
"R1: utils must not import business layers"）。本模块只依赖标准库，可被任意层引用。
"""

from __future__ import annotations

import asyncio
import sys

__all__ = ["litellm_module_ready", "litellm_unavailable_in_event_loop"]


def litellm_module_ready(*required_symbols: str) -> bool:
    """``litellm`` 顶层模块是否已加载完成且 ``required_symbols`` 均可用。

    ``required_symbols`` 为空时仅判定「已加载且非半初始化」（异常类惰性加载场景）。
    """
    module = sys.modules.get("litellm")
    if module is None:
        return False
    if getattr(getattr(module, "__spec__", None), "_initializing", False):
        return False
    return all(callable(getattr(module, name, None)) for name in required_symbols)


def litellm_unavailable_in_event_loop(*required_symbols: str) -> bool:
    """是否处于运行中的事件循环线程且 litellm 尚未就绪（返回 True 时调用方须降级）。

    返回 True 表示此刻禁止同步 ``import litellm``（R16）：调用方应走字符估算 /
    不可计价 / 不加载异常类等降级路径。非事件循环线程（如 ThreadPoolManager 工作
    线程）一律返回 False，允许按需同步导入。
    """
    if litellm_module_ready(*required_symbols):
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True
