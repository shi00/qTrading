# Flet V1 API 关键约束

> 来源：从 CONTRIBUTING.md §Flet V1 API 关键约束迁移
> canonical_for: Flet 声明式渲染与 V1 API 约束（P3-02 链接语义正本）

> 相关：[CLAUDE.md §2](../../CLAUDE.md#2-项目概览) 技术栈表、[CLAUDE.md §3.1 R16](../../CLAUDE.md#31--绝对禁止)（V1 单线程 async 模型对 UI 阻塞更敏感）。Flet 锁定版本见 [`pyproject.toml`](../../pyproject.toml)。

> 配套文档：通过 [docs/flet/README.md](./README.md) 进入。
> 直接相关：[项目差异与高风险 API](./project-differences.md)（V0→V1 迁移表中标注的静默回归项）。

## 演进方向

项目已从 Flet V0 升级到 V1（版本见 [`pyproject.toml`](../../pyproject.toml)）。**项目策略：全面拥抱 V1 声明式，新代码禁止命令式 UI 范式，不保留兼容垫片**。遵循以下原则：

- **新代码禁止引入任何 V0 兼容垫片**（如 `hasattr(page, "open")` 双路径、`getattr(e, "delta_x", 0)` 兼容取值等）。**存量垫片已全部清除**（原 3 处登记垫片 + 6 处同型守卫，清除对账见本文末「例外清单」）：生产代码不再有 `hasattr`/`getattr` 双路径取值回退与动态挂载属性存在性守卫，亦不再有 `ui/components/` 下拖拽增量与 toast 取值回退；若新增依赖必须引入兼容垫片，需在本文末「例外清单」登记并给出可判定的移除条件。
- **全面采用 V1 原生机制**：通过挂载到 `page.controls` 后由 `parent` 链访问 `page`，而非 `PageRefMixin` 覆写
- **全面使用 V1 API 形态**：`ft.Button` 而非 `ElevatedButton`；声明式组件内对话框统一用 `ft.use_dialog()`（V0→V1 迁移入口 `page.show_dialog()`/`page.pop_dialog()` 仅迁移旧代码参考，声明式组件内禁用，见 [V0→V1 迁移 API 表](#v0v1-迁移-api-表) 与 [声明式组件内 API 契约](#声明式组件内-api-契约)）
- **历史命令式代码已重写为声明式**：所有 `class X(ft.Container)` + `did_mount`/`will_unmount` + `self.update()` + `PageRefMixin` + `on_update`/`on_log` 回调注入的代码，已重写为 `@ft.component` + `use_viewmodel` 声明式范式。新代码禁止新增命令式控件（当前受契约测试守护，覆盖 `tests/unit/ui/test_data_source_tab_contract.py`、`test_data_view_contract.py`、`test_onboarding_wizard_contract.py`、`test_task_center_view.py` 等通过 `_ViewModelProtocol` 校验 VM 契约）；例外清单见本文末。
- **兼容垫片新代码禁止使用**：`PageRefMixin` 与 `hasattr`/`getattr` 双路径取值回退垫片均已从生产代码删除，当前无残留；`mock_flet` 测试桩仅保留在 `tests/unit/ui/mock_flet.py` 供 UI 单测使用，生产代码不得引入（见下文「兼容垫片使用规则」）；新代码禁止 reintroduce `PageRefMixin` 及任何兼容垫片，例外清单见本文末。

## V0→V1 迁移 API 表

V1 引入的 breaking changes 已通过 `pyright` 与运行期 TypeError/AttributeError 兜底，但部分项为**静默回归**（无异常），开发时必须主动遵守。本表为 V0→V1 迁移参考（迁移旧代码时使用），**不用于新代码**。声明式组件内 API 契约见 [下方「声明式组件内 API 契约」](#声明式组件内-api-契约)。

| # | 类别 | V0（禁止） | V1（必须） | 检测方式 |
|---|------|----------|----------|---------|
| 1 | 应用入口 | `ft.app(target=main)` | `ft.run(main=main)` | 运行期 |
| 2 | 窗口 resize | `page.on_resized = ...` | `page.on_resize = ...`（仅 V0→V1 迁移旧代码参考；声明式组件内改用 `ft.use_page_size(selector)`） | 运行期（静默失效） |
| 3 | 对话框显示（V0→V1 迁移入口） | `page.open(x)` / `page.dialog = x` | `page.show_dialog(x)`（仅 V0→V1 迁移参考，**声明式组件内禁用**，改用 `ft.use_dialog()`） | AttributeError |
| 4 | 对话框关闭（V0→V1 迁移入口） | `page.close(x)` | `page.pop_dialog()`（仅 V0→V1 迁移参考，**声明式组件内禁用**，改用 `ft.use_dialog()`） | AttributeError |
| 5 | FilePicker | `FilePicker(on_result=...)` + `overlay.append` | `page.services.append(picker)` + `await picker.pick_files()` | 运行期 |
| 6 | 图表控件 | `ft.LineChart(...)` | `import flet_charts as fch` → `fch.LineChart(...)` | ImportError |
| 7 | 图像 fit 枚举 | `ft.ImageFit.CONTAIN` | `ft.BoxFit.CONTAIN` | AttributeError |
| 8 | 图像 src | `ft.Image(src_base64=...)` | `ft.Image(src=b64_str)`（直接 base64） | TypeError |
| 9 | 按钮文本 | `Button(text="x")` / `btn.text = ...` | `Button(content="x")` / `btn.content = ...`（位置参数仍可） | TypeError |
| 10 | 弃用按钮 | `ft.ElevatedButton(...)` | `ft.Button(...)` | AttributeError |
| 11 | 滚动间隔 | `on_scroll_interval=100` | `scroll_interval=100` | 运行期（静默失效） |
| 12 | 样式 helper | `ft.padding.only(...)` / `ft.alignment.center` | `ft.Padding.only(...)` / `ft.Alignment.CENTER` | AttributeError |
| 13 | Dropdown 事件 | `Dropdown(on_change=...)` | `Dropdown(on_select=...)` | TypeError |
| 14 | TextField 字段 | `focus_border_color=...` | `focused_border_color=...` | TypeError |
| 15 | Tabs 构造 | `ft.Tabs(tabs=[ft.Tab(text=..., content=...)])` | `ft.Tabs(length=N, content=ft.Column([ft.TabBar(tabs=[ft.Tab(label=...)]), ft.TabBarView(controls=[...])]))` | TypeError |
| 16 | 拖拽增量 | `e.delta_x` | `e.primary_delta` | **静默回归**（恒 0） |
| 17 | 窗口图标 | `page.window_icon` | `page.window.icon` | AttributeError |
| 18 | 控件 page 属性 | `self.page = page` 直接赋值 | 通过 `parent` 链访问；声明式组件内经 `ft.context.page` 或事件 `e.page` 获取（`PageRefMixin` 已删除，新代码禁用） | AttributeError |
| 19 | 本地存储 | `page.client_storage.get(key)` / `page.client_storage.set(key, value)` | `prefs = ft.SharedPreferences(); page.services.append(prefs)` 后 `await prefs.get(key)` / `await prefs.set(key, value)` | AttributeError |
| 20 | 控件 update | 未挂载时 `control.update()` 静默返回 | 未挂载抛 `RuntimeError`（测试不得调用未挂载控件的 `update()`；声明式测试通过状态更新触发重渲染） | RuntimeError |
| 21 | 窗口方法 | `page.window.destroy()`（同步） | `await page.window.destroy()`（V1 协程） | 运行期（RuntimeWarning: coroutine never awaited） |

> **⚠️ 桌面关闭事件不可用 `page.on_close`**：`page.on_close` 在会话关闭/超时断开时触发，**非**用户点击窗口关闭按钮。桌面端关闭拦截必须用 `page.window.prevent_close = True` + `page.window.on_event`（监听 `ft.WindowEventType.CLOSE`），见 `app/application.py` 的窗口事件处理器。此为 V1 正确实现，非 V0 遗留。

> **来源说明**：第 8 项（`src_base64` → `src`）与第 16 项（`delta_x` → `primary_delta`）来自 Flet 官方 issue #5238（V1 breaking changes 汇总）。

> **第 3、4 项 Dialog 迁移入口**：`page.show_dialog()` / `page.pop_dialog()` 是 V0→V1 迁移入口，仅用于迁移命令式旧代码；声明式组件内统一使用 `ft.use_dialog()`（见下表）。

## V1 系列内 minor 升级即爆项（1.1 → 1.2）

V1 系列内的 minor 升级同样带破坏性变更，且多数为**静默回归**（不抛异常，只是行为/类型变了）。项目已在 1.2 升级时按本表完成迁移，后续跨 minor 升级须重新逐项核对。

| # | 类别 | 1.1（旧，禁止） | 1.2（必须） | 检测方式 |
|---|------|----------------|-------------|---------|
| 1 | 表格控件 | `flet-datatable2` 的 `DataTable2` / `DataColumn2` / `DataRow2` | 核心 `ft.DataTable` + `ft.DataColumn(width=)` + `ft.DataRow` | ImportError（依赖已移除） |
| 2 | 表格滚动 | 依赖 `flet-datatable2` 自带滚动 + `visible_horizontal_scroll_bar` | `scroll=ft.ScrollMode.AUTO`，且表格须处于有界高度容器（`expand=True`） | 静默回归（行不构建 / 只有表头） |
| 3 | 表格内容宽度 | `min_width` | `min_content_width` | 静默回归（约束落在表格外框，列被压缩） |
| 4 | 表格行高 | `data_row_height` | `data_row_min_height` + `data_row_max_height` | 静默回归（行高随内容浮动） |
| 5 | 分段按钮 | `selected=[...]`（`list[str]`） | `selected={...}`（`set[str]`） | 类型收窄（pyright）+ 语义不一致 |
| 6 | 依赖包 | `flet-datatable2` 与主包锁步 | 该包已弃用并移除，锁步包清单为四包 + `flet-mcp` | 依赖清单 / `scripts/verify_versions.py` |

- 表格布局与 hover/锚点契约见 [project-differences.md §4.12](./project-differences.md#412-原生-ftdatatable-表格适配层datatable2table)；分段按钮契约见 [§4.13](./project-differences.md#413-segmentedbutton-的-selected-为-setstr12-收窄)。
- 独立包被移除时，须同步 `pyproject.toml`、由 pre-commit 重新生成的 `requirements*.txt`、`AStockScreener.spec` 的 `hiddenimports` / `collect_data_files` 与 `scripts/verify_versions.py` 的包清单，四者缺一即产生打包或启动期 ImportError。

## 声明式组件内 API 契约

新代码（声明式 `@ft.component` 组件）内必须使用的 API。与上方 V0→V1 迁移表互为补充：声明式组件内 API 优先，迁移表仅在迁移旧代码时参考。

| 类别 | API | 说明 |
|------|-----|------|
| Dialog 管理 | `ft.use_dialog(dialog)` | 声明式组件内唯一契约；自动挂载/卸载到 page overlay（由 `use_state(open)` 控制显隐） |
| ViewModel 消费 | `use_viewmodel(factory=...)` 或 `use_viewmodel(vm=...)` | 唯一桥接 hook；`factory` 与 `vm` 互斥，详见 [MVVM 表现层](../patterns/mvvm.md) 与 [ui/hooks.py](../../ui/hooks.py) |
| Dropdown 事件 | `Dropdown(on_select=...)` | 声明式组件内事件契约（与 V0→V1 迁移表第 13 项一致） |
| 视口断点 | `ft.use_page_size(selector)` | 需要 Python 侧断点状态时唯一入口：**必须传 `selector`** 离散化（返回断点布尔或档位值，如 `lambda size: size.width >= 1200` / `lambda size: _compute_list_height(float(size.width or 0))`），禁止无 selector 或直传连续宽度导致逐像素重渲染；多组件并存、卸载自动退订。**新代码禁止**手写 `page.on_resize` 链式挂载（见 [§4 响应式](#4-i18n--响应式声明式实现)） |
| 滚动表格 | `ft.DataTable(scroll=ft.ScrollMode.AUTO, fixed_top_rows=1, min_content_width=..., data_row_min_height=H, data_row_max_height=H)` + `ft.DataColumn(width=/size=)` + `empty=` | 吸顶表头 / 双向滚动 / 空态保留列结构的唯一形态；`scroll` 必须处于有界高度容器（`expand=True` 或显式 `height=`），`DataColumn.size` 与吸顶仅在 `scroll` 非空时生效；不再使用独立包 `flet-datatable2`（契约见 [project-differences.md §4.12](./project-differences.md#412-原生-ftdatatable-表格适配层datatable2table)） |
| 分段选择 | `ft.SegmentedButton(selected={...})` | `selected` 为严格 `set[str]`；读取用 `next(iter(selected))`，空集合（取消选择）忽略；见 [project-differences.md §4.13](./project-differences.md#413-segmentedbutton-的-selected-为-setstr12-收窄) |
| 键盘快捷键 | `ft.KeyboardKey` 枚举匹配 | 快捷键与键盘事件统一用枚举值（`DIGIT_1`..`DIGIT_7` / `NUMPAD_1`..`NUMPAD_7` / `F`），禁止手拼 `"Digit"` / `"Numpad"` 前缀字符串（小键盘键名含空格，手拼易漏匹配） |
| 表单交互 | `TextField(multiline=True, shift_enter=True, on_submit=...)`；`await ctrl.clear()` / `blur()`；纵向 `STRETCH` 内 `Dropdown` 省略 `width` | 对话输入 Enter 提交 / Shift+Enter 换行（IME 组合态安全），提交门控见 `research_observer_composer._build_composer_input`；非受控清空/失焦用原生协程方法，禁止递增 `key` 销毁重建；纵向表单由 Flutter 撑满，不再估宽（`AppStyles.calc_dropdown_width` 仅用于横向工具栏） |
| use_effect cleanup | `ft.use_effect(setup, dependencies=[...], cleanup=fn)` | cleanup 通过显式 `cleanup=` 参数传入（项目约定：不用 setup 返回值，统一用 `cleanup=` 参数）。锁定版本 `use_effect` 每次渲染重写 `hook.cleanup`；setup 返回值自 Flet 1.1 起单独存放、不被清空，但项目不依赖该行为（详见 [§3](#3-use_state--use_effect-api)） |
| page 引用 | `ft.context.page` 或事件 `e.page` | 不直接赋值 `self.page = page`（`PageRefMixin` 已删除） |

## 兼容垫片使用规则

V0→V1 兼容垫片（`PageRefMixin` / 旧 mock 全局桩 / `hasattr`/`getattr` 双路径取值回退）**新代码禁止使用**；上述垫片均已从生产代码与测试代码删除，当前无残留。测试侧不得再引入 `Control.update()` 静默返回或可写 `control.page` 兼容桩；声明式测试的 page 访问统一经 `tests/unit/ui/component_renderer.py` 的 `attach_fake_page` 注入 `ft.context.page`（该注入不改变未挂载 `update()` 的 RuntimeError 语义）。例外清单见本文末。

> **`refresh_dropdown_options()` 状态**：已在 Phase R.4.1 删除。声明式 UI 下 options 由 state 派生，`use_state` 触发重建即自动绕过 V1 `Prop.__set__` 值相等优化，该函数不再需要。

## V1 声明式 UI 开发规范

> Flet 声明式渲染与 API 正本（MVVM 架构与 ViewModel 生命周期 SSOT 见 [MVVM 表现层](../patterns/mvvm.md)）。
> 命令式存量（`class X(ft.Container)` + `did_mount`/`will_unmount` + 手动 `self.update()`）已重写为声明式范式（新代码禁止新增命令式控件，当前受契约测试守护，见 [MVVM 表现层](../patterns/mvvm.md) 与 `tests/unit/ui/*_contract.py`；下方「关注点对照」列出当前允许/禁止形态）。

切到 Flet V1 后，新增 View/Panel/Component 必须采用声明式 `@ft.component` + 官方 hooks 写法。API 签名见 [下方](#3-use_state--use_effect-api) 与 [项目差异与高风险 API](./project-differences.md)。

### 1. 关注点对照（命令式作废 → 声明式要求）

| 关注点 | 命令式旧写法（新代码禁止） | 声明式要求（宪法标准） |
|--------|------|------|
| 组件定义 | `class X(ft.Container): __init__/super()` | `@ft.component` 函数返回控件树 |
| 状态 | 实例属性 + 手动 `self.update()` | `use_state` 状态变更自动重渲染 |
| 生命周期/副作用 | `did_mount`/`will_unmount` | `use_effect(setup, dependencies, cleanup)` |
| i18n 热切换 | `I18n.subscribe`/`unsubscribe` + `refresh_locale` + 手动刷新 | locale 作为声明式状态源，切换自动重渲染（不再手动订阅/刷新） |
| 下拉刷新 | ~~`refresh_dropdown_options` 两步 update 绕过~~（已删除） | 状态驱动重建 options，自动绕过 |
| 响应式 | `handle_resize` 鸭子分发 + 断点手算 | `ResponsiveRow` + `AppStyles.COL_*` 预置配置，客户端断点驱动布局；需要 Python 侧断点状态时用 `ft.use_page_size(selector)`（selector 必须离散，见 §4） |
| page 引用 | `PageRefMixin` 覆写只读 `control.page` | 组件内经官方上下文机制或事件 `e.page` 获取，垫片已删除 |
| ViewModel 消费 | `on_update`/`on_log` 回调注入 + View 持有 VM | `use_viewmodel(factory) -> (state, vm)`，View 只读 state + 调 vm（vm 即 commands，见 [MVVM 表现层](../patterns/mvvm.md)） |

### 2. `@ft.component` 标准模板

```python
import flet as ft


@ft.component
def MetricCard(label: str):
    # 声明式状态：值变更自动重渲染，无需手动 update()
    value, set_value = ft.use_state(0)

    # 副作用：挂载/卸载/依赖变更时执行；cleanup 通过显式 cleanup= 参数传入
    def setup() -> None:
        set_value(42)  # 示例：挂载后初始化值

    def cleanup() -> None:
        pass  # 卸载或依赖变更时清理资源（如关闭句柄、退订外部源）

    ft.use_effect(setup, dependencies=[label], cleanup=cleanup)

    return ft.Container(
        content=ft.Column(
            [
                ft.Text(label),
                ft.Text(str(value)),
            ]
        ),
    )
```

> **i18n 不在此处手动订阅**：locale 由独立状态源驱动（见 [§4](#4-i18n--响应式声明式实现)），声明式组件内禁止调用 `I18n.subscribe()`。

### 3. `use_state` / `use_effect` API

- `ft.use_state(initial) -> (value, setter)`：类似 React `useState`。`setter` 接受新值，或接受接收前值返回新值的函数。
- `ft.use_effect(setup, dependencies=None, cleanup=None)`：
  - `dependencies` 三态语义（锁定版本源码为准）：
    - `None`（缺省）：**每次重渲染都重跑**；
    - `[]`（空列表）：仅挂载时运行一次，重渲染不重跑；
    - 非空列表：仅当列表内任一依赖变化时重跑。
  - `setup` 为普通函数，项目约定不用返回值传递 cleanup，统一用显式 `cleanup=` 参数（与 [声明式组件内 API 契约](#声明式组件内-api-契约) 一致）。**锁定版本限制**：`use_effect` 每次渲染都会把 `hook.cleanup` 重写为传入的 `cleanup=` 参数；setup 返回值自 Flet 1.1 起由调度器单独存入 `hook._returned_cleanup`，不再被后续渲染清空（升级前会被清空，靠返回值传 cleanup 不可靠）。项目仍统一用显式 `cleanup=`，不依赖该行为。
  - cleanup 只在两个时机执行：**重跑前清理**（依赖变化导致 effect 重跑前）与**卸载清理**（组件卸载时），二者是不同调度路径。框架在两条路径上都会取消由该 effect 调度的**在途 async setup 协程任务**（Flet 1.1 起不要求存在 cleanup），但不对 setup 内部另起的后台任务给予取消保证；需要时须在显式 `cleanup=` 中自行处理。
  - hooks 必须在 `@ft.component` 渲染上下文内调用，独立调用抛 `RuntimeError: No current renderer`。
- `ft.component(fn)` 装饰器：把函数标记为组件，返回值即控件树根节点。

### 4. i18n / 响应式声明式实现

- **i18n（canonical 模式）**：
  - **不手动订阅**：声明式组件内禁止调用 `I18n.subscribe()` / `I18n.unsubscribe()` / `refresh_locale`。locale 由 View 层独立状态源（通常在根组件由 `use_state` 持有，通过 props/context 下发）驱动重渲染。
  - **VM 不感知 locale**：ViewModel state 不含 locale 字段；VM 只产出 i18n key 与 params（封装为 `Message(key, params)`），View 渲染时按当前 locale 解析：`I18n.get(msg.key, **msg.params)`。
  - **唯一 canonical 示例**见 [§5 ViewModel 消费](#5-viewmodel-消费mvvm-桥接) 中的 `ScreenerView`（`state.status_message` 为 `Message | None`，View 渲染时调用 `I18n.get(state.status_message.key, **state.status_message.params)`，None 时渲染空字符串）。
- **响应式**：视图栅格经 `ResponsiveRow` + `AppStyles.COL_*` 预置配置统一消费（沿用 Flet 默认断点），客户端断点驱动布局。**不再**实现 `handle_resize` 鸭子分发。需要 Python 侧断点状态时统一用 `ft.use_page_size(selector)`（Flet 1.2 起提供，声明式尺寸 hook：内部经 `page._add_resize_listener` 订阅，多组件可并存，卸载时自动退订）。**`selector` 必须离散化**——返回断点布尔（如 `lambda size: size.width >= 1200`）或档位值（如 `lambda size: _compute_list_height(float(size.width or 0))`），仅当映射值变化才重渲染；**禁止**无 selector 或直传连续宽度（拖动窗口会逐像素重建整壳）。**新代码禁止**再手写 `use_effect` + `page.on_resize` 链式挂载/恢复（单槽订阅，多组件会相互覆盖）；既有 `ui/app_layout.py`（双抽屉许可布尔）与 `ui/views/settings_tabs/tier_api_panel.py`（列表高度档位）已按此迁移。渲染期不能改状态：依赖尺寸的收拢/收起等副作用须放进 `use_effect(..., dependencies=[selector值])`。**读取像素值做布局分档**（如抽屉宽度 440/600 档）允许在渲染期读实时 `page.width`（`ui/app_layout.py::_effective_viewport_width` 即此用法）：它只影响本次渲染的尺寸计算，不构成重渲染触发源；**重渲染触发必须且只能来自 selector 的离散值变化**——即「读像素」与「以像素作为 selector 返回值」是两回事，后者违规。
- **下拉刷新**：options 由 state 派生，`use_state` 触发重建即自动绕过 V1 `Prop.__set__` 值相等优化。`refresh_dropdown_options()` 工具函数已在 Phase R.4.1 删除（声明式下不再需要）。

### 5. ViewModel 消费（MVVM 桥接）

View 消费 ViewModel 必须经 `use_viewmodel(factory) -> (state, vm)` hook，**不得**直接 `vm = SomeViewModel()` 实例化或注入回调。完整契约与形态见 [MVVM 表现层](../patterns/mvvm.md)。

```python
import flet as ft
from core.i18n import I18n
from ui.hooks import use_viewmodel  # 已实现，见 ui/hooks.py
from ui.viewmodels.screener_view_model import ScreenerViewModel


@ft.component
def ScreenerView():
    # ScreenerViewModel 为无参构造；state 不可变 snapshot，vm 即 commands
    state, vm = use_viewmodel(factory=lambda: ScreenerViewModel())

    async def on_run(e):
        strategy_key = state.selected_strategy  # ScreenerState.selected_strategy: str | None
        if not strategy_key:  # 未选策略（None / 空串）不发起运行，与生产 _on_run_click 一致
            return
        await vm.run_strategy(  # command -> _notify -> state 更新 -> 自动重渲染
            strategy_key,
            params=dict(vm.state.strategy_params),
            exclude_st=state.exclude_st,
        )

    # ScreenerState.status_message: Message | None；None 表示当前无状态消息
    status = (
        I18n.get(state.status_message.key, **state.status_message.params) if state.status_message is not None else ""
    )

    # View 只做两件事：读 state 渲染、事件调 commands
    return ft.Column(
        [
            ft.Text(status),  # Message 渲染
            ft.Button(I18n.get("run"), on_click=on_run),
        ]
    )
```

> 示例与生产 View 对齐（[`ui/views/screener_view.py`](../../ui/views/screener_view.py) 的 `_on_run_click` 与 `_render_status_message`）：`run_strategy(strategy_key, save_results=True, params=None, exclude_st=True)`，`status_message` 可空；生产视图经 `_render_status_message(msg: Message | None)` 额外翻译 params 中的 `*_key` 后缀值。

要点：

- View 只做两件事：读 `state` 渲染控件树、事件调 `vm.command()`
- VM 仅经 `use_viewmodel` hook 桥接消费：禁止绕过 hook 手动实例化或管理 VM 生命周期、直接改 VM 私有业务态（`_state`/`_set_state`）、在渲染期执行副作用；事件处理器调用 hook 返回的公开 command（含 `await vm.run_strategy(...)`，见上方 `ScreenerView` 示例）合法
- `use_viewmodel` hook 已实现（见 [ui/hooks.py](../../ui/hooks.py)），新 UI 必须通过本 hook 消费 ViewModel
- 所有 ViewModel 必须满足 [`_ViewModelProtocol`](../../ui/hooks.py)（`state` / `subscribe` / `dispose` 三方法）；已知例外清单见 `ui/viewmodels/` 审查记录

### 6. 迁移约束

- **命令式 UI 代码新代码禁止**：所有 `class X(ft.Container)` + `did_mount`/`will_unmount` + `self.update()` + `PageRefMixin` + `on_update`/`on_log` 回调注入的代码，已重写为 `@ft.component` + `use_viewmodel` 声明式范式。新代码禁止新增命令式控件（契约测试守护 `tests/unit/ui/*_contract.py` 通过 `_ViewModelProtocol` 校验）；活动规范只允许声明式形态，例外清单见本文末。
- `ft.run(before_main=...)` 属可选优化，YAGNI，暂不强制。
- async 窗口/控件方法必须 `await`。
- 命令式 `@ft.control`/`@dataclass` + `did_mount`/`will_unmount` 写法新代码禁止（已重写为 `@ft.component` + `use_effect(setup, dependencies, cleanup)`，命令式控件已删除）；例外清单见本文末。
- **`ft.TabBarView` 禁止置于 scrollable 容器（无界主轴约束）内**：TabBarView 的 Flutter 侧是 page-view viewport，要求有界主轴约束；作为 `Column(scroll=AUTO)` / `ListView` 等可滚动容器的直接子级时布局崩溃产生 NaN 并沿父链传染，整层不绘制且 hit test 失效（语义树仍完整，E2E 语义断言无法拦截；桌面客户端 release 模式吞掉布局异常，仅 UIA 呈现 Infinity 矩形）。需要页签内容切换时用 `ft.TabBar` + 条件渲染（仅渲染当前选中页）替代，见 `ui/components/model_management_panel.py` 的 `tab_pages[selected_tab]` 模式（契约测试：`tests/unit/ui/components/test_model_management_panel.py` 的 `TestTabsStructureGuard`）。

### 7. 样式 Token 使用规范（字号 / 图标 / 间距 / 宽度）

> 单一权威来源：**[`ui/theme.py`](../../ui/theme.py) 的 `AppStyles` 类**。以下为使用语义速查，一切以 `AppStyles` 实际定义为最终依据。

**强制规则：**

1. **一律使用 `AppStyles.FONT_SIZE_*` token，禁止在 `ft.Text(size=...)` / `ft.TextStyle(size=...)` 处硬编码 int 字面数值**（如 `size=13`）。此规则由 `scripts/check_redlines.py` 的 `R_no_bare_font_size_in_ui` 检查自动守护（pre-commit `redline-check` hook）。
   > **覆盖边界（非全量守护）**：该检查仅匹配 `ft.Text` / `ft.TextStyle` 的 `size=` int 字面量，**不覆盖** `ft.Icon(size=...)` 及其他控件的尺寸字面量；这些仍须按下方第 3 条人工评审，门禁通过不等于全量合规。
2. **严格按语义选择 token**，不得用数值相近的 token 顶替功能层级。尤须区分：
   - **页面主标题**（各视图顶部标题）→ `FONT_SIZE_XL` (24)
   - **区块/卡片标题** → `FONT_SIZE_HEADLINE` (20)
   - 常见错误：把页面主标题写成 `FONT_SIZE_HEADLINE`（历史 Issue #445 根因）。
3. 图标尺寸、间距、控件宽度同理使用 `AppStyles.ICON_SIZE_*` / `SPACING_*` / `CONTROL_WIDTH_*` / `COL_*` token，禁止裸数值。此规则暂为人工评审，尚未自动化守护。

**字号 token × 语义对照表：**

| Token | 值 | 语义场景 |
|-------|-----|---------|
| `FONT_SIZE_CAPTION` | 12 | 辅助说明 / 注释文字（辅助文字不低于 12px，P2-07） |
| `FONT_SIZE_BODY_SM` | 13 | 小号正文（表格 / 卡片内容） |
| `FONT_SIZE_BODY` | 14 | 默认正文（基准 14px，P2-07；与 LG 同值退阶） |
| `FONT_SIZE_LG` | 14 | 强调性正文 |
| `FONT_SIZE_TITLE` | 16 | 标题 |
| `FONT_SIZE_HEADLINE` | 20 | 大标题（区块 / 卡片标题） |
| `FONT_SIZE_XL` | 24 | **页面主标题** |
| `FONT_SIZE_DISPLAY` | 28 | 展示级（仪表盘大数字） |

> 映射关系（11→CAPTION … 28→DISPLAY）与每个 token 的用途注释均维护在 [`ui/theme.py`](../../ui/theme.py) `AppStyles` 中；新增粒度时只改 `theme.py`，勿在视图内直接写数值。

## 依赖管理

> 本节已迁移到 [../guides/dependency-management.md](../guides/dependency-management.md)。

## PyInstaller 打包

> 本节已迁移到 [../guides/dependency-management.md](../guides/dependency-management.md)。

## Flet 版本升级文档协同机制

- `CLAUDE.md` 不记录具体 Flet API 细节，只记录升级时必须遵守的验证原则、红线与架构边界。
- `CONTRIBUTING.md` 是 Flet API 约束、UI 开发范式、兼容垫片与测试模板的入口索引，必须随 `pyproject.toml` 中锁定的 Flet 版本同步更新。
- `docs/flet/` 下子文档是 Flet API 约束的详细实现细则源（完整清单见 [README.md](./README.md)「文档职责清单」）。
- 每次升级 Flet 小版本或大版本，必须完成：
  1. 核对官方 breaking changes / deprecations；
  2. 运行最小 UI 验证：启动、窗口关闭、dialog、resize、i18n 热重载、一个 V1 控件样例；
  3. 更新 `docs/flet/` 的 Flet 章节与对应验证清单；
  4. 仅当升级影响红线、架构边界或 AI 行为规则时，才同步修改 `CLAUDE.md`。
- 禁止在多份文档中重复维护同一 Flet API 细节；长期规范引用用符号锚点，不用硬编码行号。

## Flet V1 项目差异与升级清单

> 宪法依据：CLAUDE.md §5 索引指向 `docs/flet/`；本节不重复 API 细节，仅声明引用关系与优先级。

项目规范的 Flet 知识聚焦于**项目专属约束**（V0→V1 迁移 API 表、声明式组件内 API 表、V1 声明式 UI 规范、兼容垫片、依赖管理、PyInstaller、升级协同）。通用 Flet v1 概念（路由 `ft.Router`、Services 用法、`SharedPreferences`/`Clipboard`/`StoragePaths`/`FilePicker`、`use_state`/`use_effect`/`use_ref`/`use_dialog`/`create_context` 基础 Hooks、`yield` 中间进度反馈、资源管理、构建打包、性能与错误处理通用模式等）见 [Flet 官方文档](https://docs.flet.dev/)，本项目不再复制，避免与上游漂移。

**文档权威（按主题正本，P1-05）**：文档权威不按目录层级全局覆盖，而按主题确定正本（见 [CLAUDE.md](../../CLAUDE.md) §1「文档权威性（按主题正本）」）：

1. 红线 R1~R24、架构边界、交互准则 → [CLAUDE.md](../../CLAUDE.md)
2. 项目实现规范入口索引 → [CONTRIBUTING.md](../../CONTRIBUTING.md)
3. Flet 项目约束与 API → 本文件（`v1-api-constraints.md` 为 Flet 声明式渲染与 V1 API 约束正本）

**项目专属约束覆盖通用手册的 8 处分叉**（查阅通用手册时须以下表项目规范为准）：

| 维度 | 通用手册 | 项目规范（优先） |
|------|---------|----------------|
| 适用范围 | Web/移动/桌面通用 | 仅桌面端（`page.window.min_width=1024`） |
| UI 模型 | 裸 `use_state`/`use_effect` 组件 | MVVM + `use_viewmodel` hook（CLAUDE.md §3.2 强制；`use_viewmodel` 已实现，见 [ui/hooks.py](../../ui/hooks.py)） |
| 异步线程 | `asyncio.to_thread` / `page.run_thread` | `ThreadPoolManager.run_async(TaskType.IO/CPU)`（CLAUDE.md §3.1 R16 红线） |
| API 约束表 | 通用手册 §17 迁移表 | 本节 [V0→V1 迁移 API 表](#v0v1-迁移-api-表) + [声明式组件内 API 契约](#声明式组件内-api-契约)（含检测方式，与 [`pyproject.toml`](../../pyproject.toml) 锁定版本对齐） |
| 版本锁定 | 通用手册示例值 | `flet` / `flet-desktop` / `flet-charts` / `flet-code-editor` 四包均以 `==` 精确锁定（锁定值见 [`pyproject.toml`](../../pyproject.toml)，见 [依赖管理](../guides/dependency-management.md)） |
| 响应式断点 | xs/sm/md/lg/xl/xxl 576~1400 | 沿用 Flet `ResponsiveRow` 默认断点，视图栅格经 [`ui/theme.py`](../../ui/theme.py) `AppStyles.COL_*` 预置配置统一消费；Python 侧断点状态用 `ft.use_page_size(selector)`（selector 离散，见 §4）；桌面端 `page.window.min_width=1024` |
| 桌面打包 | `flet pack`（通用手册 §13.5） | PyInstaller（[`AStockScreener.spec`](../../AStockScreener.spec)，见 [PyInstaller 打包](../guides/dependency-management.md)） |
| Dialog 管理 | `ft.use_dialog()` Hook（通用手册 §10.1，声明式唯一推荐） | 项目规范一致：声明式组件内唯一契约为 `ft.use_dialog()`；`page.show_dialog()`/`page.pop_dialog()` 仅作为 V0→V1 迁移入口，声明式组件内禁用（见 [声明式组件内 API 契约](#声明式组件内-api-契约)） |

通用手册中 Web/移动专属内容（WASM/CDN、APK/IPA 构建、`SafeArea`、Cupertino `adaptive`、移动端 `NavigationBar` 等）项目桌面端不适用，仅作背景知识。

## 例外清单

> P1-3 绝对化表述分层：本节集中登记「新代码禁止 / 当前受契约测试守护」规则的例外情况。新增例外需在此登记并说明理由。

**当前无登记例外**。原 3 处存量受控垫片与 6 处同型守卫已全部清除（新代码禁止新增，新增须在此登记）：

- 原 3 处存量受控垫片（均为 `hasattr`/`getattr` 双路径取值回退）：
  - `ui/components/datatable2_table.py::_make_drag_update_handler`、`ui/components/resizable_splitter.py::_on_drag_update` — 拖拽增量回退 `local_delta.x`，已随 R13 拖拽增量收敛删除（`DragUpdateEvent.primary_delta` 为 `Optional[float]`，仅保留 `is not None else 0.0` 空值保护）。
  - `ui/components/_markdown_safe.py::_show_blocked_toast` — `page.show_toast` 动态挂载守卫，已随 `page.show_toast` → `ToastManager.show()` 迁移删除。
- 原 6 处同型守卫：`hasattr(page, ...)` 4 处（`ui/views/settings_view.py::_show_snack_impl`、`ui/views/onboarding_wizard.py::_show_snack`、`ui/components/config_panels/backup_restore_panel.py::_pick_and_restore`、`ui/components/_markdown_safe.py::safe_open_url`）与 `getattr(page, "show_toast", None)` 2 处（`ui/views/watchlist_view.py`、`ui/views/screener_view.py` 的 `_safe_show_toast`，已改名为 `_show_toast`）均已删除。
- 清除后对账（在 `ui/` 下复跑 `grep -rn` 可自证）：`grep -rn 'getattr(page, "show_toast"' ui/` 0 命中；`grep -rn "hasattr(page" ui/` 仅 1 处、`grep -rn "getattr(page" ui/` 仅 2 处，且这 3 处**均不属于**本节定义的 V0→V1 兼容垫片（非 `hasattr`/`getattr` 双路径取值回退，故不登记为例外）：
  - `ui/views/task_center_view.py::_setup_ticker` — `hasattr(page, "run_task")`：单测 FakePage 缺少 `run_task` 时跳过 ticker 的测试上下文容错（`page.run_task` 是 `ft.Page` 正式方法，非动态挂载属性，故不属「动态挂载属性存在性守卫」）。
  - `ui/views/onboarding_wizard.py::_do_language_change` — `getattr(page, "locale_configuration", None)`：`ft.Page` 已声明属性的取值守卫。
  - `ui/views/task_center_view.py::_navigate_to_data_source` — `getattr(page, "pubsub", None)`：`_get_page()` 可能返回 `None` 时的空值容错，非双路径回退。

若新增依赖或重构必须引入兼容垫片、命令式控件、V0 API 形态，需在此处登记：

- 例外项: `<项名>`
  - 理由: `<为何无法遵守默认规则>`
  - 守护机制: `<对应的契约测试 / 手动验证步骤>`
  - 移除条件: `<何时可移除例外>`
