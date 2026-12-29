"""Persistence layer - 持久化层"""

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from data.persistence.data_explorer_query_client import DataExplorerQueryClient
    from data.persistence.models import Base


def __getattr__(name):
    if name == "DataExplorerQueryClient":
        from data.persistence.data_explorer_query_client import DataExplorerQueryClient

        return DataExplorerQueryClient
    if name == "Base":
        from data.persistence.models import Base

        return Base
    if name == "models":
        globals()["models"] = None
        try:
            mod = importlib.import_module("data.persistence.models")
            globals()["models"] = mod
            return mod
        except Exception:
            del globals()["models"]
            raise
    # 任意子模块/子包按需导入：本包可能被测试用 ``del sys.modules[...]`` 重建，而子模块
    # 仍在 sys.modules 中不会重跑，父包属性因此丢失；字符串路径 patch（如
    # ``"data.persistence.agent_migrator.provision_runtime_database"``）经 getattr 解析时
    # 会撞上缺失属性。逐个枚举子模块名曾遗漏 agent_migrator，导致夜间 flaky 检测
    # （run 52485548854）按用例顺序偶发 AttributeError，故改为通用惰性导入。
    try:
        mod = importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        # 仅当缺失的正是本包该子模块时才降级为 AttributeError；子模块内部依赖缺失
        # 属真实导入错误，必须原样传播。
        if exc.name != f"{__name__}.{name}":
            raise
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    globals()[name] = mod
    return mod


__all__ = ["Base", "DataExplorerQueryClient"]
