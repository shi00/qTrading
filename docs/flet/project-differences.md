# Flet V1 项目差异与高风险 API

> 来源：从 man/flet-best-practices.md 迁移（原文件改为薄 stub 指向 docs/flet/）

> 面向 AStockScreener 工程团队的项目 Flet 集成差异指南
>
> 文档入口：[Flet 开发文档入口](./README.md)
> 本文只记录项目相对官方的分叉与实际验证过的高风险行为。

> Owner: UI 维护者
> 复核触发器: Flet 依赖版本变化（pyproject.toml）、关键 API 变化、架构红线/边界变化或 ADR 决策（见 [../adr/](../adr/)）
> 最后验证日期: 2026-12-28

---

## 0. 文档定位

本文件是 **项目 Flet 差异与高风险 API 清单**，仅记录 AStockScreener 相对 Flet 官方默认的**分叉点**、**项目验证过的高风险 API** 与 **R16 UI 阻塞红线**。通用 Flet 教程（路由、Services、存储、构建打包、移动/Web 适配、响应式布局、控件清单等）请直接查阅 [Flet 官方文档](https://docs.flet.dev/)，本文件不再复制，避免与上游漂移。

API 约束表、声明式组件契约、V1 声明式 UI 开发规范见 [v1-api-constraints.md](./v1-api-constraints.md)；Flutter Web CanvasKit 渲染行为与 E2E 避坑指南见 [canvaskit-rendering-e2e-guide.md](./canvaskit-rendering-e2e-guide.md)；升级时的验证步骤见 [upgrade-checklist.md](./upgrade-checklist.md)。

**文档权威（按主题正本，P1-05）**：文档权威不按目录层级全局覆盖，而按主题确定正本（见 [CLAUDE.md](../../CLAUDE.md) §1「文档权威性（按主题正本）」）：

1. 红线 R1~R24、架构边界、交互准则 → [CLAUDE.md](../../CLAUDE.md)
2. 项目实现规范入口索引 → [CONTRIBUTING.md](../../CONTRIBUTING.md)
3. Flet V1 API 关键约束 → [v1-api-constraints.md](./v1-api-constraints.md)
4. 项目差异与高风险 API → **本文件**

---

## 1. 当前锁定版本

适用版本：**Flet V1**（版本号从 [`pyproject.toml`](../../pyproject.toml) 读取）。

项目锁定四个包：`flet` / `flet-desktop` / `flet-charts` / `flet-code-editor`，具体版本以 `pyproject.toml` 为准。本文件不写补丁版本号，避免与 `pyproject.toml` 漂移；升级时同步更新本文件「最后验证日期」与 [upgrade-checklist.md](./upgrade-checklist.md)。

---

## 2. 项目 MVVM + use_viewmodel 契约

项目采用 **MVVM + 声明式渲染** 复合范式。View = `@ft.component` 声明式组件，经项目统一的 `use_viewmodel` hook 消费 ViewModel。实现见 [`ui/hooks.py`](../../ui/hooks.py)。

### 2.1 use_viewmodel 双模式（互斥）

| 模式 | 签名 | 适用场景 |
|------|------|---------|
| **内部模式** | `use_viewmodel(factory=...)` | hook 实例化 VM，卸载时退订 + dispose（`dispose_on_unmount=True` 时） |
| **外部模式** | `use_viewmodel(vm=...)` | VM 由消费方持有，hook 仅订阅 state，**永远不 dispose** |

**契约**：`factory=` 与 `vm=` 互斥（同时传或都不传抛 `ValueError`）。

### 2.2 ViewModel 契约

VM 须满足 `_ViewModelProtocol`（结构性类型，见 [`ui/hooks.py`](../../ui/hooks.py)）：

- `state` 属性：返回**不可变 snapshot**（frozen dataclass），View 据此渲染
- `subscribe(callback) -> unsub`：注册 state 变化回调，返回退订函数
- `dispose()`：释放资源（订阅、定时器、任务等）

**禁止**：VM 内 import flet / 持有 Flet 控件 / 调 `page.update()` 或 `control.update()` / 感知 locale。

### 2.3 i18n 契约

- VM 只产出 **i18n key** 或 `Message(key, params)` 对象
- View 按当前 locale 渲染（i18n locale 由独立状态源驱动）
- **禁止** VM 内调用 `I18n.get()`（VM 须保持 locale-agnostic）
- **禁止** View 手动 subscribe locale 变化（应通过 state 驱动）

---

## 3. 相对官方默认的项目分叉

| 维度 | Flet 官方默认 | 项目规范（优先） | 依据 |
|------|-------------|----------------|------|
| UI 模型 | 裸 `use_state`/`use_effect` 组件 | **MVVM + `use_viewmodel` hook** | [CLAUDE.md](../../CLAUDE.md) §3.2 |
| 适用范围 | Web/移动/桌面通用 | **仅桌面端**（`page.window.min_width=1024`） | [ui-ux-best-practices.md §布局与响应式](./ui-ux-best-practices.md#3-布局与响应式) |
| 声明式 Dialog | `ft.use_dialog()` Hook | **`ft.use_dialog()` Hook**（声明式组件内唯一契约） | [v1-api-constraints.md §声明式组件内 API 契约](./v1-api-constraints.md#声明式组件内-api-契约) |
| `use_effect` cleanup | setup 返回 cleanup 函数 | **显式 `cleanup=` 参数传入** | [v1-api-constraints.md §声明式组件内 API 契约](./v1-api-constraints.md#声明式组件内-api-契约) |
| 异步阻塞段 | `asyncio.to_thread` / `page.run_thread` | **`ThreadPoolManager.run_async(TaskType.IO/CPU)`** | R16 红线（见 §5） |
| 响应式断点 | xs/sm/md/lg/xl/xxl 576~1400 | **沿用 Flet 默认断点**，视图栅格经 `AppStyles.COL_*` 预置配置统一消费；需要 Python 侧断点状态时 **`ft.use_page_size(selector)`**（必须传 selector），禁止手写 `page.on_resize` 链式挂载 | [`ui/theme.py`](../../ui/theme.py) `AppStyles`、[v1-api-constraints.md §响应式](./v1-api-constraints.md#4-i18n--响应式声明式实现) |
| 数据表格 | 裸 `DataTable` 外包 `Row(scroll=AUTO)` / 独立 `flet-datatable2` | **核心 `ft.DataTable(scroll=AUTO)` + `fixed_top_rows=1` + `min_content_width` + `DataColumn(size=/width=)` + `empty=`**，外层有界高度容器 | [§4.12](#412-原生-ftdatatable-表格适配层datatable2table) |
| 桌面打包 | `flet pack` | **PyInstaller**（[`AStockScreener.spec`](../../AStockScreener.spec)） | [依赖管理](../guides/dependency-management.md) |

---

## 4. 项目验证过的高风险 API

以下 API 是项目踩坑后验证的契约，**升级 Flet 时必须重新验证**。

### 4.1 `ft.use_dialog()`（声明式组件内唯一 Dialog 契约）

声明式 `@ft.component` 内一律用 `ft.use_dialog()`，**禁止** `page.show_dialog()` / `page.pop_dialog()`（命令式 API，会绕过状态驱动渲染）。

适用所有 `DialogControl` 子类：`AlertDialog` / `DatePicker` / `TimePicker` / `SnackBar` / `Banner` / `BottomSheet`。

```python
@ft.component
def DeleteButton():
    show, set_show = ft.use_state(False)
    ft.use_dialog(
        ft.AlertDialog(
            title=ft.Text("确认"),
            content=ft.Text("删除?"),
            actions=[ft.TextButton("取消", on_click=lambda e: set_show(False))],
        )
        if show
        else None
    )
    return ft.FilledButton("删除", on_click=lambda e: set_show(True))
```

机制：组件重渲染时 hook 逐字段 diff 前后 `DialogControl` 实例，只发增量；dialog 内 `TextField` 能跨重渲染保持焦点/选区。

### 4.2 Dropdown `on_select`（非 `on_change`）

`ft.Dropdown` 的事件参数在 V1 为 `on_select`（V0 名称 `on_change` 在本版本已不存在，仅列于 [V0→V1 迁移 API 表](./v1-api-constraints.md#v0v1-迁移-api-表) 第 13 项，供迁移旧代码参考）。这是 V1 API 名称本身，**不是**项目相对官方默认的分叉；项目新代码统一用 `on_select`：

```python
ft.Dropdown(
    label="策略",
    options=[ft.DropdownOption(key="macd", text="MACD")],
    value="macd",
    on_select=_on_select,
)
```

### 4.3 `use_effect` cleanup 显式参数

`use_effect` 的 cleanup 通过**显式 `cleanup=` 关键字参数**传入，**不**通过 setup 返回值：

```python
def setup() -> None:
    unsub_ref.current = vm.subscribe(lambda s: set_state(s))


def cleanup() -> None:
    if unsub_ref.current is not None:
        unsub_ref.current()
        unsub_ref.current = None


ft.use_effect(setup, dependencies=[], cleanup=cleanup)
```

**机制（锁定版本）**：`use_effect` 每次渲染都会把 `hook.cleanup` 重写为传入的 `cleanup=` 参数；显式 `cleanup=` 每次渲染传入同一函数引用，卸载时可靠执行。升级到 Flet 1.1 后，调度器已把 setup 返回值单独存入 `hook._returned_cleanup`（不再被后续渲染清空），两种写法均可靠——项目仍统一使用显式 `cleanup=`，以保持写法一致并明确给出「本次渲染所见值」的清理语义。机制细节与 `dependencies` 三态语义见 [v1-api-constraints.md §3](./v1-api-constraints.md#3-use_state--use_effect-api)。

### 4.4 `use_viewmodel` 双模式

见 §2.1。`factory=` 与 `vm=` 互斥。

### 4.5 ListView 视口高度为 0 时不生成子控件语义节点（E2E 杀手）

**背景**：PR #392 修复 `PaginatedTable` E2E 测试失败时定位的根因。

**现象**：`ft.ListView(build_controls_on_demand=False)` 在视口高度为 0（E2E 环境中父容器布局尚未稳定）时，Flutter 引擎仍可能跳过子控件语义节点生成，导致 Playwright `get_by_text` 找不到行内文本、`click_row` 定位失败。`build_controls_on_demand=True` 时更严重（视口为 0 时 Flutter 不构建任何子控件）。

**根因**：Flutter ListView 的虚拟化机制依赖视口高度计算可见区域，视口高度为 0 时 `build_sliver_list` 不构建任何 child，语义节点（`flt-semantics`）也不生成。

**解决方案**：单页 ≤100 行规模下，改用 `ft.Column(scroll=ft.ScrollMode.ALWAYS)` 替代 `ListView`。Column 不做窗口化，所有行立即参与布局并生成 `flt-semantics` 节点。

**适用场景**：单页行数有明确上限（如 `page_size=100`、`MAX_ROWS_UI=100`）的表格。无上限场景仍需用 `ListView` 虚拟化，但必须确保父容器有稳定非零高度。

**升级触发条件**：单页行数 ≥500 或构建耗时 > 50ms 时，评估切换回 `ListView(build_controls_on_demand=True)` 并解决 E2E 视口高度为 0 时的子控件不构建问题（等待布局稳定须用 `ft.use_page_size` 识别尺寸就绪，不得新写 `page.on_resize` 链式挂载）。

### 4.6 CanvasKit 点击需真实鼠标事件（语义细节见 E2E 指南）

**现象**：Playwright `locator.click(force=True)` 对 Flet CanvasKit 渲染的控件不可靠——报告 SUCCESS 但 `on_click`/`on_tap` 回调未触发。

**根因**：Flutter CanvasKit 在 canvas 层面做 hit-testing；`force=True` 只表示**跳过部分 actionability 检查**，不等于浏览器合成 `el.click()` 事件。

**当前规程**（正本）：点击方式选择、`force` 语义边界、坐标鼠标点击与 actionability 判定，统一以 [CanvasKit 渲染 E2E 指南 §3「点击语义速查」](./canvaskit-rendering-e2e-guide.md) 为准，本文不重复展开。

**历史说明**：PR #392 曾以「合成 DOM 事件」概括该现象；该表述已被上述正本术语取代，不作为当前定位依据。

### 4.7 `Container.on_click` 与 `flt-tappable`（历史定位假设）

**历史说明**：PR #392 曾在「`Container.on_click` 不生成 `flt-tappable`，需改用 `GestureDetector`」的前提下定位行点击。该 `flt-tappable` / `kind` 前提属于**历史定位假设**，不再是当前 E2E 定位契约。

**当前规程**：控件定位优先按 [CanvasKit 渲染 E2E 指南 §2 `Semantics.identifier` 精确定位](./canvaskit-rendering-e2e-guide.md) 与同指南「点击语义速查」执行；不得以 `flt-tappable` 必然存在为前提编写新定位。

**保留**：`GestureDetector` 包裹仍是可用的行点击实现选择，但其语义节点表现须按上述正本核对。

**E2E 行点击定位**（见 `tests/e2e/pages.py::click_row`）：`click_row` 经 `tests/e2e/helpers/anchor_page.py::AnchorPage.click` 按 anchor 的 `AnchorKind` 分派、定位 `bbox` 中心，并一律用 `page.mouse.click`（真实鼠标事件）触发；行 anchor `result_row` 为 `AnchorKind.COMPLEX`（GestureDetector 合并节点，标签落 textContent）。`locator.click(force=True)`（仅跳过部分 actionability 检查，不等于合成 `el.click()`）对 CanvasKit 不可靠，仅保留给 actionability 不稳定的 Dropdown 选项等场景。

### 4.8 Flet 布局嵌套中 expand=True 的传递性陷阱

**背景**：PR #392 修复表格区域被压扁、只有表头可见时定位的根因。

**现象**：`Column > Row(STRETCH) > inner_column(无 expand=True) > rows_clip_container(expand=True)` 嵌套中，`rows_clip_container.expand=True` 无效（父级 `inner_column` 无固定高度），行区域按内容高度撑开（100*30=3000px），超出视口被裁剪，只有表头可见。

**根因**：Flet 的 `expand=True` 只在直接父级有约束高度时生效。若父级是 `Column`/`Row` 但无 `expand=True`，父级本身按内容高度撑开，子级的 `expand=True` 无意义。

**解决方案**：扁平化布局，减少嵌套层级。直接用 `Column(controls=[header, rows_clip_container], expand=True)`，让 `rows_clip_container.expand=True` 在有 `expand=True` 的父级 `Column` 中生效。

```python
# 推荐：扁平化布局，expand 链路清晰
return ft.Column(
    controls=[header_container, rows_clip_container],
    expand=True,  # 父级 expand=True 占满可用高度
    spacing=0,
    width=total_w,
)

# 不推荐：嵌套过深，expand 传递断裂
return ft.Column(
    controls=[
        ft.Row(
            controls=[inner_column],  # inner_column 无 expand=True
            expand=True,
            scroll=ft.ScrollMode.ALWAYS,
        )
    ],
    expand=True,
)
```

**调试技巧**：E2E 失败时截图若显示表格只有表头无数据行，优先检查 `expand=True` 链路是否断裂。

### 4.9 增量变更触发边缘状态视口塌陷（PR #373）

**背景**：PR #373 修复 9 个 E2E 测试失败（`get_by_text("平安银行")` 超时）时定位的根因；前 7 次试错均误判为"语义树问题"，实际是布局视口塌陷。

**根因（边缘状态 + 增量传导）**：main 基线表体视口仅 **6px**（边缘状态，未塌陷）→ Task 8.3 新增 `backtest_btn` → `right_controls +109px` → `left_controls(expand=True)` 压缩 → 参数面板 `Row(wrap=True)` 换行 +78px → `table_card` 视口压到 **0px** → Column 行节点 `flt-semantics` 存在但 `text=''`（Column 在视口 0px 时节点存在但文本不渲染，与 §4.5 的 ListView 节点不生成机制不同）→ `get_by_text` 超时。

**修复**：`backtest_btn` 移入独立右对齐行 + `table_card expand=2`（行高 6px → 37px）。

**诊断要点**：7 次试错均使用了 DOM dump 但误读 `text=''` 为语义合并缺陷，实际是 0px 视口导致文本不渲染；应用日志"策略执行成功"是误导性证据（UI 渲染与业务逻辑独立）。该试错模式违反 [core-protocol.md §5](../bug-fix/core-protocol.md#5-反模式快速自查)「试错式补丁」反模式。

**同类风险闭环（2026-10-30 复核）**：main 视口 1400×900 下实测选股结果表滚动容器（`role=group`、`overflow-y: auto`）高 **391px**，首行 bbox `y=339 / h=32`，完整落在视口内（远离 6px 边缘状态）；最小视口（1280×672）由 `tests/e2e/test_screener_flow.py::test_screener_min_viewport_no_collapse` 断言首行完整可见，叠加 `ui/components/safe_wrap_row.py` 的 `Row(wrap=True)` 不含 `expand=True` 构造期护栏，`Row(wrap=True)` + `expand=True` 同类隐患已闭环（原技术债 `P3-PR373-Viewport-Collapse-Audit` 已删除）。

### 4.10 `Column.scroll_to` 对 Column 无效（PaginatedTable 用 key 重建重置滚动位置）

**背景**：分页表升级（方案 D）需在 rows 变化时重置垂直滚动到顶部。原命令式实现通过数据推送触发；声明式下尝试 `scroll_to`。

**flet-mcp 验证结论**：`ft.Column.scroll_to` 对 `scroll=ScrollMode.AUTO` 的 Column **ineffective**（`scroll_to` 依赖 ScrollController 显式 attach，声明式 Column 不保证）。改用 **`key` 重建**：`rows_column = ft.Column(..., key=f"vt_{id(rows)}")`，rows 引用变化时 Flet reconciliation 按 key 判定为不同实例 → 整仓重建 → 滚动位置自然归零。`id(rows)` 作为 token 在 E2E 下稳定（rows 列表对象引用变化即重建）。

**要点**：`Column` 的 `key` 由外层组件渲染时传入，reconciliation 比对 key 决定复用/重建；此机制与 ListView 虚拟化无关，单页 ≤100 行构建成本可接受（`# NOTE(lazy):` 记录）。

### 4.11 嵌套滚动布局链：外层 `Row(scroll=AUTO)` + `vertical_alignment=STRETCH`

**背景**：分页表需同时支持水平滚动（宽表）与垂直滚动（长表），方案采用「外层 `Row(scroll=AUTO)` 承载水平滚动 + 内层 `Column(scroll=AUTO)` 承载垂直滚动」嵌套结构。

**关键约束（三项缺一不可，否则布局链断裂）**：
1. 外层 `Row` 必须 `expand=True`（撑满父分配的视口高度）+ `vertical_alignment=ft.CrossAxisAlignment.STRETCH`（让 Inner Column 沿交叉轴被拉伸而非撑开 Row，保证 Row 高度 = 视口高度，水平 Scrollbar 位置稳定在视口底部）；
2. 内层 `Inner Column` **不设** `expand=True`，仅设 `width=total_w`（expand 沿主轴=水平方向 flex 分配，会覆盖 width，导致单列被视口挤压——即 PR #392 移除水平滚动的根因）；
3. 垂直滚动 `Column` 必须同时 `scroll=AUTO + expand=True`（expand 接受父 BodyClip 分配的 tight height，scroll=AUTO 让溢出转内部滚动，不撑开外层链）。

**已验证**：方案 D 在项目锁定 Flet 版本下 E2E 回归全绿（`test_screener_flow` / `test_data_explorer` / `test_screener_to_backtest`）。反例（Inner Column 误加 `expand=True` 曾导致主轴/交叉轴混淆，见 §4.8）。

### 4.12 原生 ft.DataTable 表格适配层（DataTable2Table）

自研 `PaginatedTable` 由 `ui/components/datatable2_table.py::DataTable2Table` 承接（公开参数契约保持不变，调用点以 `DataTable2Table as PaginatedTable` 别名迁移）。Flet 1.2 起滚动表格引擎并入核心 `ft.DataTable(scroll=...)`，独立包 `flet-datatable2` 已弃用并从依赖移除；适配层的文件名与导出名保留历史命名，仅为兼容既有调用点与覆盖率基线键，**不再依赖该包**。升级或改动表格时必须按下列契约核对：

- **滚动模式必须处于有界高度容器**：开启 `scroll` 后行只在有界高度内构建；适配层以 `expand=True` 提供约束，父链 `expand` 断裂会出现「只有表头、无数据行」的空表（同 §4.8 的 expand 传递陷阱）。
- **内容宽度用 `min_content_width`**：宽表内部滚动内容的最小宽度由 `min_content_width` 约束；误用 `LayoutControl.min_width` 只约束表格外框，列会被视口压缩并提前出现省略号。
- **行高改为双段 `data_row_min_height` / `data_row_max_height`**：单一 `data_row_height` 在 1.2 被拆分，只设一段会让行高随内容浮动，斑马底色与 hover 状态色错位。
- **sticky header 由 `fixed_top_rows=1` 原生实现**：不再自建 Header + BodyClip 分层。
- **宽表冻结首列**：`fixed_left_columns` 需配合 `fixed_columns_color` / `fixed_corner_color` 与表体同色，否则水平滚动时首列与表头交角出现色差。
- **`build_rows_on_demand` 在 E2E 下显式关闭**：按需构建让语义树中的行节点随视口动态增删，Playwright 定位不稳定；`is_e2e_mode()` 时全量构建，生产环境保持开启。
- **列宽拖拽把手渲染在 `DataColumn.label` 内**：表头 label 结构为 `Container > Row[排序区, 6px 把手]`，把手 `exclude_from_semantics=True`，不生成额外语义节点污染 E2E selector；拖拽回调内禁止调用 `page.update()`（会取消手势，后续 update/end 丢失）。
- **hover 由行级 `color` 状态色承载**：核心 `DataTable` 无行级 `on_hover` 回调，行级 `color` 会覆盖表级 `data_row_color`，故斑马底色与 hover 色须同时在行级声明（`ControlState.DEFAULT` / `ControlState.HOVERED` → `AppStyles.data_table_row`）。
- **行 anchor 落在首列 DataCell**：`ft.DataRow` 无整行 Control 包裹，行 anchor 只能包裹首列 `DataCell` 内容（bbox 为首列文本节点，点击仍命中行 `on_tap`）。
- **空列定义降级为空 Container**：无列定义的表在 Flutter 端不构成合法控件树（会让视图挂载失败），必须返回空 `Container` 而非 `DataTable`。

### 4.13 SegmentedButton 的 selected 为 set[str]（1.2 收窄）

Flet 1.2 起 `ft.SegmentedButton.selected` 及其事件回传值由 `list[str]` 收窄为 `set[str]`（上游视 `selected` 为可写集合字段，实例默认 `set()`）。项目内 `ui/views/screener_view.py` 的模式页签 / 分组页签按集合消费：

- 构造时传集合（`selected={...}`），事件兜底默认值为 `set()` 而非 `[]`；
- 取值统一 `next(iter(selected))` 取唯一元素；空集合（用户取消选择）直接忽略、保持当前状态；
- 传 list 不会立即抛错但语义不一致（成员判定、相等断言、类型收窄均按集合），单测断言须用集合相等而非列表相等。

---

## 5. R16 UI 阻塞红线

**R16**：Flet 事件处理器中**同步阻塞段**（同步 HTTP、文件 IO、CPU 密集计算）必须 `await ThreadPoolManager.run_async()` 提交到线程池，禁止同步阻塞主循环。

**澄清**：本条针对同步阻塞段。async-native IO（`httpx.AsyncClient`、SQLAlchemy async、asyncpg）按原生 `await` 模型执行，不额外包线程池。

### 5.1 自动化覆盖范围与人工评审范围

R16 的 pre-commit 自动化守护为**部分切面**，非全量，读者不得据此推断 R16 已被全量守护：

| 切面 | 覆盖状态 | 说明 |
|------|---------|------|
| ViewModel `__init__` 同步构造已注册单例 | **已覆盖**（pre-commit 阻断） | `scripts/check_redlines.py::check_R16_vm_init_singleton_construction` 扫描 `ui/viewmodels`、`ui/components` 下 `__init__` 内对白名单单例类（`_R16_SINGLETON_CLASSES`）的同步构造；命中即阻断，存量持有引用须显式 `# noqa: R16` 豁免 |
| Flet 事件处理器内同步 IO / CPU 密集段 | **未覆盖**（人工评审） | R16 定义的核心场景（同步 HTTP / 文件 IO / CPU 密集计算未经 `ThreadPoolManager.run_async()` 提交）；当前无自动化检测，pre-commit 不阻断，依赖代码评审与 `@log_async_operation` / `@track_performance` 慢操作告警发现 |

实现回指：`scripts/check_redlines.py::check_R16_vm_init_singleton_construction`（其 docstring 自述「事件处理器内同步 IO 等其他 R16 场景仍为人工评审」）。
