"""E2E 测试 anchor ID 命名空间常量。

每个 EID 是 `(id_string, AnchorKind)` 二元组：
- `id_string` 是稳定 ASCII 标识符（与 i18n key、控件文案、控件类型解耦），也是
  CanvasKit 上的 DOM 属性 `flt-semantics-identifier`（由 `anchored()` 注入）；
  `AnchorPage` 以精确选择器 `flt-semantics[flt-semantics-identifier="<EID>"]` 定位。
- `AnchorKind` 现仅承载「kind 特定行为」（见 `AnchorKind` docstring），不影响
  `anchored()` 生成逻辑

命名规范（附录 A）：`e2e.<view>.<role>[.<qualifier>]`
- 全 ASCII 小写，仅字母数字下划线 + `.` 分隔
- 禁用：中文、空格、破折号 `-`（Flutter Web 解析冲突）
- EID 全局唯一（按 identifier 精确选择器，无前缀/后缀匹配，故不要求互不为前缀/后缀）
- 动态生成必须走静态方法，禁止调用方字符串拼接

稳定性策略（附录 12A）：append-only。新增随意；删除/重命名 = 破坏性变更，
需走弃用流程（新旧并存 → 迁移 → 1 release cycle 后删除）。
"""

from enum import Enum


class AnchorKind(Enum):
    """承载 anchor 的「kind 特定行为」，不再决定定位通道。

    identifier 是唯一定位通道：`anchored()` 注入 `Semantics(identifier=EID)`，CanvasKit
    落为 DOM 属性 `flt-semantics-identifier`，`AnchorPage` 以精确选择器
    `flt-semantics[flt-semantics-identifier="<EID>"]` 定位。该节点存在性与 AnchorKind
    无关（P0-2 矩阵：四类 kind 共用同一选择器）。

    AnchorKind 现仅承载 kind 特定行为：
    - `INPUT`：identifier 节点 bbox 与真实输入面不一致（边框/内边距差异），需下潜
      后代 `input`/`textarea` 取真实 bbox。
    - `LABEL`：display-only，`click` / `scroll_into_view` 显式拒绝（无点击语义）。
    - `INTERACTIVE` / `COMPLEX`：在 identifier 路径下定位行为一致（均取 identifier
      节点自身 bbox + 物理鼠标点击）。

    `anchored()` 统一以 `Semantics(container=True)` 包裹，并对 `INTERACTIVE` 设
    `button=True`：保留独立无障碍语义节点（非定位必需，定位已由 identifier 承担）。
    """

    INTERACTIVE = "interactive"  # Button 系列（无障碍语义标注；identifier 定位）
    INPUT = "input"  # TextField/TextArea（identifier 定位需下潜后代 input）
    LABEL = "label"  # Text (纯展示, 无点击；click/scroll 拒绝)
    COMPLEX = "complex"  # Dropdown / GestureDetector / Container(on_click)


# EID 类型别名：(id_string, AnchorKind) 二元组
Eid = tuple[str, AnchorKind]


class _ScreenerIds:
    """选股页 anchor 命名空间。

    PR-1 启用 STRATEGY_DROPDOWN + RUN_BUTTON；PR-2 补齐 EXPORT_CSV_BUTTON +
    EXPORT_EXCEL_BUTTON + result_row/column_header 动态 anchor；其余位点在
    PR-3 按改造进度补齐（append-only，禁止提前声明未使用常量）。
    """

    STRATEGY_DROPDOWN: Eid = ("e2e.screener.strategy_dropdown", AnchorKind.COMPLEX)
    # MAJOR-07：策略参数区「高级设置」ExpansionTile 入口 anchor。E2E 在最小视口
    # (1280×672) 下展开它以验证控制区不被裁切且结果表首行仍可见（DoD）。
    ADVANCED_SETTINGS: Eid = ("e2e.screener.advanced_settings", AnchorKind.COMPLEX)
    RUN_BUTTON: Eid = ("e2e.screener.run_button", AnchorKind.INTERACTIVE)
    EXPORT_CSV_BUTTON: Eid = ("e2e.screener.export_csv_button", AnchorKind.INTERACTIVE)
    EXPORT_EXCEL_BUTTON: Eid = ("e2e.screener.export_excel_button", AnchorKind.INTERACTIVE)
    # F07 full-mount：选股→回测跳转按钮 anchor。文本「回测」与左导航 nav label 同名，
    # click_button 文本定位存在歧义/吞点风险，full-mount E2E 须 anchor 精确点击。
    RUN_BACKTEST_BUTTON: Eid = ("e2e.screener.run_backtest_button", AnchorKind.INTERACTIVE)
    # F07 full-mount：股票代码过滤输入框 anchor。无 anchor 时 E2E 只能按 label 定位
    # （fill_textbox → locator.click），而 CanvasKit 下该点击被 TextField 的
    # flt-semantics 语义包裹节点拦截（intercepts pointer events），输入从不写入。
    # 走 INPUT anchor 改由 AnchorPage.fill 物理点击，绕开 actionability 遮挡检查。
    STOCK_FILTER_FIELD: Eid = ("e2e.screener.stock_filter", AnchorKind.INPUT)

    # 动态 anchor 前缀（静态方法生成，禁止调用方字符串拼接）
    _RESULT_ROW_PREFIX = "e2e.screener.result_row"
    _COLUMN_HEADER_PREFIX = "e2e.screener.column_header"
    _DETAIL_BUTTON_PREFIX = "e2e.screener.detail_button"

    @staticmethod
    def result_row(ts_code: str) -> Eid:
        """生成单行 anchor（GestureDetector-based，AnchorKind=COMPLEX）。

        ts_code 格式: 6位数字 + .SZ/.SH（ASCII）。
        行用 GestureDetector(on_tap) 包裹；identifier 路径不区分节点形态，统一以
        `flt-semantics[flt-semantics-identifier="<EID>"]` 精确定位（AnchorKind=COMPLEX
        不改变定位方式，仅标注可交互语义）。

        Precondition: ts_code 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        调用方负责确保输入合法，本方法不做运行时校验（YAGNI）。
        """
        return (f"{_ScreenerIds._RESULT_ROW_PREFIX}.{ts_code}", AnchorKind.COMPLEX)

    @staticmethod
    def column_header(col_id: str) -> Eid:
        """生成列头 anchor（GestureDetector-based，AnchorKind=COMPLEX）。

        col_id 是数据列名（ASCII，如 pct_chg/close/name）。
        列头用 GestureDetector(on_tap) 包裹；identifier 路径统一精确定位（与
        result_row 同策略，AnchorKind 仅做语义标注）。

        Precondition: col_id 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        调用方负责确保输入合法，本方法不做运行时校验（YAGNI）。
        """
        return (f"{_ScreenerIds._COLUMN_HEADER_PREFIX}.{col_id}", AnchorKind.COMPLEX)

    @staticmethod
    def detail_button(ts_code: str) -> Eid:
        """生成行内「详情」按钮 anchor（ft.TextButton，AnchorKind=INTERACTIVE）。

        「详情」动作列入口作为**独立** anchor：与行 anchor（``result_row``）语义分离，
        位于行 anchor 子树之外（兄弟节点，见 datatable2_table 模块 docstring），
        使行 anchor 与行内交互控件的语义/命中区域互不覆盖。
        TextButton 为 Flet 原生 Button 系列，AnchorKind 取 INTERACTIVE 以标注可交互语义
        （identifier 路径下与 COMPLEX 定位方式一致：identifier 节点自身 bbox）。

        Precondition: ts_code 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        调用方负责确保输入合法，本方法不做运行时校验（YAGNI）。
        """
        return (f"{_ScreenerIds._DETAIL_BUTTON_PREFIX}.{ts_code}", AnchorKind.INTERACTIVE)


class _DetailDialogIds:
    """股票详情对话框 anchor 命名空间。"""

    CLOSE_BUTTON: Eid = ("e2e.detail_dialog.close_button", AnchorKind.INTERACTIVE)


class _NewsRiskIds:
    """新闻风险解读面板 anchor 命名空间（Phase E3, e2e.news_risk.*）。

    对应 ``ui/components/news_insight_panel.py`` 按 phase 渲染的各区块：
    - loading/analyzing 阶段用 ``LOADING_EVIDENCE`` / ``ANALYZING``（LABEL, 存在性探测）
    - evidence_ready 阶段 ``GENERATE_BUTTON``（INTERACTIVE 触发生成）
    - degraded/error 阶段 ``RETRY_BUTTON``（INTERACTIVE 触发重试）；error 语义
      ``ERROR``（LABEL）与说明文本同节点
    - ready 阶段 ``RISK_LEVEL`` / ``SUMMARY`` / ``EVENT_EMPTY`` / ``COVERAGE``（LABEL）
      及动态 ``event_card(idx)``（LABEL, 卡片可点展开但 AnchorPage 断言定位即可）
    """

    LOADING_EVIDENCE: Eid = ("e2e.news_risk.loading_evidence", AnchorKind.LABEL)
    ANALYZING: Eid = ("e2e.news_risk.analyzing", AnchorKind.LABEL)
    GENERATE_BUTTON: Eid = ("e2e.news_risk.generate_button", AnchorKind.INTERACTIVE)
    RETRY_BUTTON: Eid = ("e2e.news_risk.retry_button", AnchorKind.INTERACTIVE)
    RISK_LEVEL: Eid = ("e2e.news_risk.risk_level", AnchorKind.LABEL)
    SUMMARY: Eid = ("e2e.news_risk.summary", AnchorKind.LABEL)
    EVENT_EMPTY: Eid = ("e2e.news_risk.event_empty", AnchorKind.LABEL)
    COVERAGE: Eid = ("e2e.news_risk.coverage", AnchorKind.LABEL)
    ERROR: Eid = ("e2e.news_risk.error", AnchorKind.LABEL)

    _EVENT_CARD_PREFIX = "e2e.news_risk.event_card"

    @staticmethod
    def event_card(idx: int) -> Eid:
        """生成第 idx 张风险事件卡片 anchor（LABEL, 定位/断言用）。"""
        return (f"{_NewsRiskIds._EVENT_CARD_PREFIX}.{idx}", AnchorKind.LABEL)


class _SettingsIds:
    """设置页 anchor 命名空间。"""

    LANGUAGE_DROPDOWN: Eid = ("e2e.settings.language_dropdown", AnchorKind.COMPLEX)
    THEME_DROPDOWN: Eid = ("e2e.settings.theme_dropdown", AnchorKind.COMPLEX)
    LOG_LEVEL_DROPDOWN: Eid = ("e2e.settings.log_level_dropdown", AnchorKind.COMPLEX)
    # FUP-014: 数据同步数值型进度条 (LABEL, 纯展示, 无点击)。仅包裹 value 为
    # 0..1 数值的 ProgressBar；cache_clear 的 indeterminate 分支不挂同一 EID。
    DATA_SOURCE_PROGRESS: Eid = ("e2e.settings.data_source_progress", AnchorKind.LABEL)

    _TAB_PREFIX = "e2e.settings.tab"

    @staticmethod
    def tab(role: str) -> Eid:
        """生成 Tab 按钮 anchor（ft.Button，AnchorKind=INTERACTIVE）。

        role 是 tab 角色名（ASCII，如 data/database/ai/mcp/tasks/notify/system），
        从 _TAB_CONFIG 的 i18n_key 去掉 ``settings_tab_`` 前缀派生。

        Precondition: role 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        """
        return (f"{_SettingsIds._TAB_PREFIX}.{role}", AnchorKind.INTERACTIVE)


class _DataIds:
    """数据浏览器页 anchor 命名空间。"""

    TABLE_DROPDOWN: Eid = ("e2e.data.dropdown.table", AnchorKind.COMPLEX)
    FILTER_COL_DROPDOWN: Eid = ("e2e.data.dropdown.filter_col", AnchorKind.COMPLEX)
    FILTER_OP_DROPDOWN: Eid = ("e2e.data.dropdown.filter_op", AnchorKind.COMPLEX)
    FILTER_VALUE_INPUT: Eid = ("e2e.data.filter_value_input", AnchorKind.INPUT)
    QUERY_BUTTON: Eid = ("e2e.data.query_button", AnchorKind.INTERACTIVE)
    FILTER_CLEAR_BUTTON: Eid = ("e2e.data.clear_filter_button", AnchorKind.INTERACTIVE)
    # PR-478 修复: 表格就绪信号 (LABEL, 仅做存在性探测). 仅在
    # tables_loaded=True + table_columns 非空 + is_loading=False 时渲染.
    # 切表时 reset_table_state 清空 table_columns → 信号先消失, 加载完成后再现,
    # 让 E2E 可以等待真实加载完成而非固定 sleep.
    # D21-OTHER-006: 本通用信号只证明「某张表已加载」，切表未生效时旧 ready 仍可见，
    # 不能证明「当前加载的是目标表」；需身份确认时用 ``table_ready(table_name)``。
    TABLE_READY: Eid = ("e2e.data.table_ready", AnchorKind.LABEL)

    _TABLE_READY_PREFIX = "e2e.data.table_ready"

    @staticmethod
    def table_ready(table_name: str) -> Eid:
        """生成「指定表 schema 已就绪」anchor (LABEL, 仅做存在性探测)。

        D21-OTHER-006: identifier 携带表名，只有该表 schema 真正加载完成才会渲染。
        `DataPage.select_table` 等待它，从而在「切表未生效、上一张表的通用 ready
        仍可见」时超时失败，而非静默假成功。

        Precondition: table_name 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        """
        return (f"{_DataIds._TABLE_READY_PREFIX}.{table_name}", AnchorKind.LABEL)


class _BacktestIds:
    """回测页 anchor 命名空间。"""

    STRATEGY_DROPDOWN: Eid = ("e2e.backtest.strategy_dropdown", AnchorKind.COMPLEX)
    CANCEL_BUTTON: Eid = ("e2e.backtest.cancel_button", AnchorKind.INTERACTIVE)
    RUN_BUTTON: Eid = ("e2e.backtest.run_button", AnchorKind.INTERACTIVE)
    INITIAL_CAPITAL_INPUT: Eid = ("e2e.backtest.initial_capital_input", AnchorKind.INPUT)


class _WizardIds:
    """向导页 anchor 命名空间。"""

    NEXT_BUTTON: Eid = ("e2e.wizard.next_button", AnchorKind.INTERACTIVE)
    PREV_BUTTON: Eid = ("e2e.wizard.prev_button", AnchorKind.INTERACTIVE)
    SKIP_BUTTON: Eid = ("e2e.wizard.skip_button", AnchorKind.INTERACTIVE)
    TOKEN_INPUT: Eid = ("e2e.wizard.token_input", AnchorKind.INPUT)
    # UX-09 / MAJOR-01: 欢迎步投资风险提示确认勾选框（未勾选时 NEXT_BUTTON 禁用）。
    RISK_ACK: Eid = ("e2e.wizard.risk_ack", AnchorKind.COMPLEX)


class _ModelIds:
    """模型管理（S5「模型与场景配置」双入口）anchor 命名空间 (e2e.model.*)。

    承载两条入口共用组件的 anchor：
    - 设置页 AI 大脑「模型管理」三页签（``tab(role)``, role ∈ connection/routes/usage）
      及各页关键交互：连接表单 / 场景编辑器 / 使用记录；
    - 场景编辑器三场景导航（``scenario_tab(scenario_id)``）与候选行排序 / 移除
      动态 anchor（``move_up`` / ``move_down`` / ``remove``）；
    - 向导模型阶段三子步骤指示器（``substep(index)``）与末子步骤「保存并继续」按钮。

    Tab / 场景导航按钮的 identifier 挂在 ``ft.Tab`` 的 label 控件上（对齐 nav label
    以 ``anchored`` 包裹 label 的既有模式），``AnchorKind=INTERACTIVE`` 走 identifier
    节点自身 bbox 的物理鼠标点击。
    """

    _TAB_PREFIX = "e2e.model.tab"
    _SCENARIO_TAB_PREFIX = "e2e.model.scenario_tab"
    _SUBSTEP_PREFIX = "e2e.model.substep"
    _MOVE_UP_PREFIX = "e2e.model.move_up"
    _MOVE_DOWN_PREFIX = "e2e.model.move_down"
    _REMOVE_PREFIX = "e2e.model.remove"
    _EGRESS_GRANT_PREFIX = "e2e.model.egress_grant"
    _EGRESS_REVOKE_PREFIX = "e2e.model.egress_revoke"
    _CONNECTION_EDIT_PREFIX = "e2e.model.connection_edit"

    # --- 设置页三页签页头 / 页内关键交互 ---
    ADD_CONNECTION: Eid = ("e2e.model.add_connection", AnchorKind.INTERACTIVE)
    SEARCH_INPUT: Eid = ("e2e.model.search_input", AnchorKind.INPUT)
    STATUS_FILTER: Eid = ("e2e.model.status_filter", AnchorKind.COMPLEX)
    # F30：面板头部「刷新快照」按钮（显式重基入口，保留未提交草稿）
    PANEL_REFRESH: Eid = ("e2e.model.panel_refresh", AnchorKind.INTERACTIVE)
    EDITOR_PREV: Eid = ("e2e.model.editor_prev", AnchorKind.INTERACTIVE)
    EDITOR_NEXT: Eid = ("e2e.model.editor_next", AnchorKind.INTERACTIVE)
    EDITOR_TEST: Eid = ("e2e.model.editor_test", AnchorKind.INTERACTIVE)
    EDITOR_SAVE: Eid = ("e2e.model.editor_save", AnchorKind.INTERACTIVE)
    EDITOR_RESOLVE: Eid = ("e2e.model.editor_resolve", AnchorKind.INTERACTIVE)
    # 连接表单关键字段（创建三步与编辑入口共用组件；向导内嵌复用同一 anchor）。
    NAME_INPUT: Eid = ("e2e.model.name_input", AnchorKind.INPUT)
    ADAPTER_DROPDOWN: Eid = ("e2e.model.adapter_dropdown", AnchorKind.COMPLEX)
    MODEL_INPUT: Eid = ("e2e.model.model_input", AnchorKind.INPUT)
    CREDENTIAL_INPUT: Eid = ("e2e.model.credential_input", AnchorKind.INPUT)
    API_BASE_INPUT: Eid = ("e2e.model.api_base_input", AnchorKind.INPUT)

    # --- 场景编辑器关键交互 ---
    ROUTES_SAVE_CURRENT: Eid = ("e2e.model.routes_save_current", AnchorKind.INTERACTIVE)
    ADD_CANDIDATE: Eid = ("e2e.model.add_candidate", AnchorKind.INTERACTIVE)
    UNDO: Eid = ("e2e.model.undo", AnchorKind.INTERACTIVE)
    ADVANCED_TOGGLE: Eid = ("e2e.model.advanced_toggle", AnchorKind.INTERACTIVE)
    PICKER_SEARCH: Eid = ("e2e.model.picker_search", AnchorKind.INPUT)
    PICKER_CLOSE: Eid = ("e2e.model.picker_close", AnchorKind.INTERACTIVE)

    # --- 使用记录关键交互 ---
    USE_START_FILTER: Eid = ("e2e.model.use_start_filter", AnchorKind.INPUT)
    USE_END_FILTER: Eid = ("e2e.model.use_end_filter", AnchorKind.INPUT)
    USE_SCENARIO_FILTER: Eid = ("e2e.model.use_scenario_filter", AnchorKind.COMPLEX)
    USE_TASK_FILTER: Eid = ("e2e.model.use_task_filter", AnchorKind.COMPLEX)
    USE_CONNECTION_FILTER: Eid = ("e2e.model.use_connection_filter", AnchorKind.COMPLEX)
    USE_TERMINAL_FILTER: Eid = ("e2e.model.use_terminal_filter", AnchorKind.COMPLEX)
    USE_COST_FILTER: Eid = ("e2e.model.use_cost_filter", AnchorKind.COMPLEX)
    USE_ORIGIN_FILTER: Eid = ("e2e.model.use_origin_filter", AnchorKind.COMPLEX)
    USE_ENTER_MONTHLY: Eid = ("e2e.model.use_enter_monthly", AnchorKind.INTERACTIVE)
    USE_EXPORT: Eid = ("e2e.model.use_export", AnchorKind.INTERACTIVE)
    USE_EXPORT_SCOPE: Eid = ("e2e.model.use_export_scope", AnchorKind.COMPLEX)
    USE_BUDGET_INPUT: Eid = ("e2e.model.use_budget_input", AnchorKind.INPUT)
    USE_BUDGET_SAVE: Eid = ("e2e.model.use_budget_save", AnchorKind.INTERACTIVE)
    USE_MONTH_PICK: Eid = ("e2e.model.use_month_pick", AnchorKind.INPUT)
    USE_MONTH_QUERY: Eid = ("e2e.model.use_month_query", AnchorKind.INTERACTIVE)
    USE_EXIT_MONTHLY: Eid = ("e2e.model.use_exit_monthly", AnchorKind.INTERACTIVE)
    USE_PREV_PAGE: Eid = ("e2e.model.use_prev_page", AnchorKind.INTERACTIVE)
    USE_NEXT_PAGE: Eid = ("e2e.model.use_next_page", AnchorKind.INTERACTIVE)

    # --- 向导模型阶段 ---
    # 末子步骤(3)由「保存并继续」原子提交本阶段全部差异；前两子步骤仍为 WIZARD.NEXT_BUTTON。
    SAVE_AND_CONTINUE: Eid = ("e2e.model.save_and_continue", AnchorKind.INTERACTIVE)

    @staticmethod
    def tab(role: str) -> Eid:
        """生成「模型管理」页签 label anchor（role ∈ connection/routes/usage）。

        identifier 挂在 ``ft.Tab(label=anchored(...))`` 的 label 控件上；点击 label
        中心触发 Flutter Tab 切换（对齐 nav label 的事件冒泡模式）。

        Precondition: role 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        """
        return (f"{_ModelIds._TAB_PREFIX}.{role}", AnchorKind.INTERACTIVE)

    @staticmethod
    def scenario_tab(scenario_id: str) -> Eid:
        """生成场景编辑器场景导航按钮 anchor（scenario_id ∈ news_annotation/stock_analysis/news_risk）。

        Precondition: scenario_id 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        """
        return (f"{_ModelIds._SCENARIO_TAB_PREFIX}.{scenario_id}", AnchorKind.INTERACTIVE)

    @staticmethod
    def substep(index: int) -> Eid:
        """生成向导模型阶段第 index 子步骤指示器 anchor（LABEL, 存在性 / 高亮探测）。

        Precondition: index ∈ {1, 2, 3}。
        """
        return (f"{_ModelIds._SUBSTEP_PREFIX}.{index}", AnchorKind.LABEL)

    @staticmethod
    def move_up(connection_id: str) -> Eid:
        """生成候选行「上移」按钮 anchor（INTERACTIVE）。"""
        return (f"{_ModelIds._MOVE_UP_PREFIX}.{connection_id}", AnchorKind.INTERACTIVE)

    @staticmethod
    def move_down(connection_id: str) -> Eid:
        """生成候选行「下移」按钮 anchor（INTERACTIVE）。"""
        return (f"{_ModelIds._MOVE_DOWN_PREFIX}.{connection_id}", AnchorKind.INTERACTIVE)

    @staticmethod
    def remove(connection_id: str) -> Eid:
        """生成候选行「移除」按钮 anchor（INTERACTIVE）。"""
        return (f"{_ModelIds._REMOVE_PREFIX}.{connection_id}", AnchorKind.INTERACTIVE)

    @staticmethod
    def egress_grant(connection_id: str) -> Eid:
        """生成场景检查区「授权外发」按钮 anchor（INTERACTIVE）。

        授权摘要区按候选连接逐条渲染；identifier 含 connection_id 以区分同场景多候选。
        Precondition: connection_id 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        """
        return (f"{_ModelIds._EGRESS_GRANT_PREFIX}.{connection_id}", AnchorKind.INTERACTIVE)

    @staticmethod
    def egress_revoke(connection_id: str) -> Eid:
        """生成场景检查区「撤销授权」按钮 anchor（INTERACTIVE）。"""
        return (f"{_ModelIds._EGRESS_REVOKE_PREFIX}.{connection_id}", AnchorKind.INTERACTIVE)

    @staticmethod
    def connection_edit(connection_id: str) -> Eid:
        """生成连接列表行「编辑」按钮 anchor（INTERACTIVE，F12 编辑入口）。

        连接列表每行一个编辑按钮，进入既有连接编辑器；identifier 含 connection_id
        以区分多行（选择与详情状态一致性由 ``vm.edit`` 保证）。
        Precondition: connection_id 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        """
        return (f"{_ModelIds._CONNECTION_EDIT_PREFIX}.{connection_id}", AnchorKind.INTERACTIVE)

    # --- F13 场景启用 / 情绪模式 / 一键激活 ---
    # ROUTE_ENABLE 为 Switch 复合控件（对齐 STATUS_FILTER 先例，AnchorKind=COMPLEX）。
    ROUTE_ENABLE: Eid = ("e2e.model.routes_enable", AnchorKind.COMPLEX)
    SENTIMENT_MODE_BUNDLED: Eid = ("e2e.model.sentiment_mode_bundled", AnchorKind.INTERACTIVE)
    SENTIMENT_MODE_DEDICATED: Eid = ("e2e.model.sentiment_mode_dedicated", AnchorKind.INTERACTIVE)
    ACTIVATE_BUTTON: Eid = ("e2e.model.activate_button", AnchorKind.INTERACTIVE)


class _TushareIds:
    """Tushare 配置面板 anchor 命名空间（设置 data tab 与 onboarding wizard 复用）。

    VERIFY_BUTTON: ``ft.Button`` 标准交互控件（AnchorKind.INTERACTIVE）。
    identifier 路径下 AnchorPage 以 `flt-semantics-identifier` 精确定位该节点，取
    bbox 中心做稳定的物理鼠标点击（PR669 E2E 修复：非 anchor 的 click_button
    fallback 点击偶发不触发 Flutter 回调）。
    """

    VERIFY_BUTTON: Eid = ("e2e.tushare.verify_button", AnchorKind.INTERACTIVE)


class _NavIds:
    """导航栏 anchor 命名空间 (PR-4 Task 4.0/4.1)。

    NavigationRailDestination.label 用 ``anchored()`` 包裹 ``ft.Text``。
    AnchorKind=LABEL（纯展示，无点击）；identifier 路径下以
    `flt-semantics[flt-semantics-identifier="<EID>"]` 精确定位。

    Task 4.0 PoC 验证 T-3 不确定性：``NavigationRail(extended=False)`` 折叠态下
    ``Semantics(container=True)`` 包裹的 label 是否仍暴露到 DOM。PASS 则 4.1 P2-1
    nav 迁移维持 LABEL 策略；FAIL 则改用 icon ``tooltip`` 或 ``IconButton`` wrap。
    """

    MARKET: Eid = ("e2e.nav.market", AnchorKind.LABEL)
    SCREENER: Eid = ("e2e.nav.screener", AnchorKind.LABEL)
    BACKTEST: Eid = ("e2e.nav.backtest", AnchorKind.LABEL)
    DATA: Eid = ("e2e.nav.data", AnchorKind.LABEL)
    TASKS: Eid = ("e2e.nav.tasks", AnchorKind.LABEL)
    SETTINGS: Eid = ("e2e.nav.settings", AnchorKind.LABEL)
    WATCHLIST: Eid = ("e2e.nav.watchlist", AnchorKind.LABEL)


class _HomeIds:
    """首页 KPI 卡片 anchor 命名空间 (PR-4 Task 4.1, P2-2)。

    ``MarketDashboard`` 组件的 KPI 卡片标题用 ``anchored()`` 包裹 ``ft.Text``。
    AnchorKind=LABEL（纯展示，无点击）；identifier 路径下以
    `flt-semantics[flt-semantics-identifier="<EID>"]` 精确定位。
    """

    KPI_SH: Eid = ("e2e.home.kpi.sh", AnchorKind.LABEL)
    KPI_SZ: Eid = ("e2e.home.kpi.sz", AnchorKind.LABEL)
    KPI_CYB: Eid = ("e2e.home.kpi.cyb", AnchorKind.LABEL)
    KPI_NORTHBOUND: Eid = ("e2e.home.kpi.northbound", AnchorKind.LABEL)


class _TaskCenterIds:
    """任务中心 anchor 命名空间 (PR-4 Task 4.1, P2-3)。

    任务行卡片整体用 ``anchored()`` 包裹（``ft.Container`` 无 ``on_click``）。
    AnchorKind=LABEL（卡片整体纯展示）；identifier 路径下以
    `flt-semantics[flt-semantics-identifier="<EID>"]` 精确定位。

    task_id 来自 ``TaskRow.id``（UUID 前 12 字符，ASCII）。
    """

    TASK_LIST: Eid = ("e2e.task_center.task_list", AnchorKind.LABEL)

    _TASK_ROW_PREFIX = "e2e.task_center.task_row"
    _TASK_PROGRESS_PREFIX = "e2e.task_center.task_progress"

    @staticmethod
    def task_row(task_id: str) -> Eid:
        """生成单个任务行 anchor (LABEL, 卡片整体无 on_click)。

        Precondition: task_id 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        调用方负责确保输入合法，本方法不做运行时校验（YAGNI）。
        """
        return (f"{_TaskCenterIds._TASK_ROW_PREFIX}.{task_id}", AnchorKind.LABEL)

    @staticmethod
    def task_progress(task_id: str) -> Eid:
        """生成任务行内数值型进度条 anchor (LABEL, 纯展示)。

        仅用于 value 为 0..1 数值的 ``ft.ProgressBar``；QUEUED 等 indeterminate
        分支（value=None）不挂该 anchor，避免把「未知」伪装成数值语义（R21）。

        Precondition: task_id 必须为 ASCII 且不含空格/破折号（附录 A 命名规范）。
        调用方负责确保输入合法，本方法不做运行时校验（YAGNI）。
        """
        return (f"{_TaskCenterIds._TASK_PROGRESS_PREFIX}.{task_id}", AnchorKind.LABEL)


class _WatchlistIds:
    """关注列表 anchor 命名空间 (FUP-013 手动重新加载入口)。

    ``OutlinedButton`` 用 ``anchored()`` 包裹（INTERACTIVE，可点击），identifier
    路径下以 `flt-semantics[flt-semantics-identifier="<EID>"]` 定位。
    """

    RELOAD_BUTTON: Eid = ("e2e.watchlist.reload_button", AnchorKind.INTERACTIVE)


class EIDS:
    """E2E anchor ID 命名空间根。

    使用：`anchored(EIDS.SCREENER.RUN_BUTTON, ft.Button(...))`
    """

    SCREENER = _ScreenerIds
    DETAIL_DIALOG = _DetailDialogIds
    NEWS_RISK = _NewsRiskIds
    SETTINGS = _SettingsIds
    DATA = _DataIds
    BACKTEST = _BacktestIds
    WIZARD = _WizardIds
    MODEL = _ModelIds
    TUSHARE = _TushareIds
    NAV = _NavIds
    HOME = _HomeIds
    TASK_CENTER = _TaskCenterIds
    WATCHLIST = _WatchlistIds
