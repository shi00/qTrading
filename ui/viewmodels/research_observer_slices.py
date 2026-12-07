"""观察层高频切片兼容层（F-12）。

切片实现已内聚到状态定义模块 ``ui.viewmodels.research_observer_view_model``：
原先本模块与状态模块互相顶层导入 ``ResearchObserverState`` / ``ResearchObserverSlice``
形成模块级循环依赖（CodeQL 拦截）。现将实现随状态同模块定义，本模块仅做
单向再导出，既有 ``from ui.viewmodels.research_observer_slices import ...``
的导入路径与语义保持不变。

新代码可直接从 ``ui.viewmodels.research_observer_view_model`` 导入；本模块不再
持有独立实现，也不得反向导入自身实现来源以外的观察层模块。
"""

from __future__ import annotations

from ui.viewmodels.research_observer_view_model import (
    ARTIFACT_FIELDS as ARTIFACT_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    BASE_FIELDS as BASE_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    COMPOSER_FIELDS as COMPOSER_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    EXECUTION_FIELDS as EXECUTION_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    PANEL_EXCLUDED_FIELDS as PANEL_EXCLUDED_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    STREAM_FIELDS as STREAM_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    WORKBENCH_FIELDS as WORKBENCH_FIELDS,
)
from ui.viewmodels.research_observer_view_model import (
    ResearchObserverSlice as ResearchObserverSlice,
)
from ui.viewmodels.research_observer_view_model import (
    ResearchObserverSlices as ResearchObserverSlices,
)
from ui.viewmodels.research_observer_view_model import (
    all_state_fields as all_state_fields,
)
from ui.viewmodels.research_observer_view_model import (
    project_state as project_state,
)

__all__ = [
    "ARTIFACT_FIELDS",
    "BASE_FIELDS",
    "COMPOSER_FIELDS",
    "EXECUTION_FIELDS",
    "PANEL_EXCLUDED_FIELDS",
    "STREAM_FIELDS",
    "WORKBENCH_FIELDS",
    "ResearchObserverSlice",
    "ResearchObserverSlices",
    "all_state_fields",
    "project_state",
]
