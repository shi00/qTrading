# Flet API 核验记录模板

> 用途：每次 Flet 版本升级或新增/变更 API 使用时，按本模板沉淀核验记录，作为升级证据。配合 [upgrade-checklist.md](./upgrade-checklist.md) 使用。
>
> 每条记录必须保存**观察时的精确版本（含补丁号）、核验日期与观察摘要**，使历史证据可复现；禁止以当前 `pyproject.toml` pin 补填历史观察版本。旧版本的核验记录**不免除**新目标版本的核验义务（目标版本变化须重新核验，见 [mcp-usage.md §2](./mcp-usage.md#2-何时使用-flet-mcp触发条件)）。
>
> 文档入口：[Flet 开发文档入口](./README.md)

> Owner: UI 维护者
> 复核触发器: Flet 版本升级、新增高风险 API 使用、API 行为异常排查

## 模板字段

每次核验按以下字段记录：

| 字段 | 说明 |
|------|------|
| **API** | 受核验的 Flet API（如 `ft.use_dialog`、`ft.Dropdown.on_select`、`use_viewmodel(factory=)`） |
| **锁定版本** | 核验时**实际观察**的 Flet 精确版本（含补丁号，从核验环境实测读取，如 `pip list`）。本模板为 API 核验历史快照（按定义需记录具体补丁版本号），豁免 GDR-06 版本漂移检查；历史证据必须可复现，**禁止以当前 pin 补填** |
| **核验来源** | 官方文档链接 / Flet issue / 项目运行期验证 / 项目单元测试 |
| **项目结论** | 在项目中的契约判定（继续使用 / 调整契约 / 暂禁用 / 待评估） |
| **需更新文件** | 核验结果波及的文件清单（`v1-api-constraints.md` / `project-differences.md` / `upgrade-checklist.md` / `ui/hooks.py` / `tests/unit/ui/*_contract.py` 等）。仅当新增、删除或改变专题职责时更新 [docs/flet/README.md](./README.md)。 |
| **核验日期** | YYYY-MM-DD |
| **核验人** | 核验执行者（GitHub 用户名或团队角色） |

## 核验记录

> 按「最新在上」顺序追加记录。每条记录使用以下子模板：

### 核验记录模板

```markdown
### <API 名> @ <精确观察版本（含补丁号）> (<核验日期>)

- **API**: <API 签名/行为>
- **锁定版本**: Flet <精确版本，含补丁号>（核验环境实测，如 `pip list`；禁止以当前 pyproject.toml pin 补填）
- **观察摘要**: <一句话概括本版观察到的关键行为/差异，供后续版本比对>
- **核验来源**:
  - 官方文档: <URL>
  - Flet issue / PR: <URL 或 N/A>
  - 项目运行期验证: <验证步骤或测试名>
  - 项目单元测试: <测试文件::测试方法>
- **项目结论**: <继续使用 / 调整契约 / 暂禁用 / 待评估>
  - 理由: <为何得出此结论>
- **需更新文件**:
  - [ ] <文件路径>
  - [ ] <文件路径>
- **核验人**: <GitHub 用户名 / 团队角色>
```

## 历史核验记录

### Flet 1.1.4 → 1.2.2 minor 升级核验 @ 1.2 系列 (2026-12-28)

- **API**: ① 表格面：核心 `ft.DataTable(scroll=)` / `DataColumn(width=)` / `DataRow` 取代 `flet-datatable2` 的 `DataTable2` / `DataColumn2` / `DataRow2`，含 `min_content_width` / `data_row_min_height` / `data_row_max_height` / `fixed_top_rows` / `build_rows_on_demand` / `fixed_left_columns`；② `ft.SegmentedButton.selected` 类型收窄；③ 既有 V1 声明式面（`use_dialog` / `Dropdown.on_select` / `use_effect(cleanup=)` / `use_viewmodel` / `Router` / `DialogControl` 子类）回归；④ E2E 离线资源契约（canvaskit / skwasm / wimp / webparagraph，rive 已移除）
- **锁定版本**: Flet 1.2.2（worktree 隔离 venv 实测：`flet` / `flet-desktop` / `flet-charts` / `flet-code-editor` / `flet-mcp` / `flet-web` 六包均为 1.2.2；`flet-datatable2` 已卸载）
- **观察摘要**: 1.1 → 1.2 跨四个上游发布（内置 Flutter 3.47.9 → 3.50.4），滚动表格引擎并入核心 `ft.DataTable` 且 `flet-datatable2` 弃用移除；`SegmentedButton.selected` 由 `list[str]` 收窄为 `set[str]`；`DataTable` 行高拆为 `data_row_min_height` / `data_row_max_height`，内容宽度参数为 `min_content_width`；`main.dart.js` 不再引用 `@rive-app/flutter-native-wasm`（命中 0）。
- **核验来源**:
  - flet-mcp 1.2.2 运行期：`flet_mcp.mcp.name == "flet-mcp"`；`ApiStore.module_exports('flet')` 含 `DataTable` 且**不含** `DataTable2`；`ApiStore.init_params('flet','DataTable')` 命中 `scroll` / `min_content_width` / `data_row_min_height` / `data_row_max_height` / `fixed_top_rows` / `build_rows_on_demand` / `fixed_left_columns`
  - 运行期 dataclass 取证：`ft.SegmentedButton.selected` 注解为 `Annotated[set[str], ClientPolicy.WRITABLE, ClientPolicy.ENABLED_ONLY]`，`ft.SegmentedButton(segments=[]).selected` 实测 `set()`
  - 项目单元测试（1.2.2 实跑，`-p no:randomly`）：表格迁移组 `test_datatable2_table` / `test_backtest_result_panel` / `test_data_view_contract` / `test_verify_versions` / `test_ci_flet_pin_consistency` **373 passed**；E2E 资产组 `test_e2e_asset_manifest` / `test_anchor_page_identifier_locator` / `test_anchor` / `test_flet_type_helpers` + 前两组 **404 passed**；`test_e2e_asset_manifest` 复跑 **11 passed**
  - 静态门禁：`ruff check ui tests scripts` All checks passed；`pyright --pythonpath <worktree>/.venv/Scripts/python.exe` **0 errors / 16 warnings**（均为既有告警）
  - E2E 资源取证：engineRevision `89c39edf…` → `9cd60c2018612c4602571f959abc20236181c996`，`tests/e2e/mock_assets/canvaskit/` 全量重同步（18 文件）；`manifest.json` 重建为 `flet_web_version=1.2.2` + 新 revision + 18 条 `sha256`/`size`；`rive/` 子树与拦截分支移除，`MANAGED_TREES=("canvaskit",)`；字体由 `sync_e2e_fonts.py` 同步（新增 1 片 CJK 分片 / 跳过 103 / 失败 0 / 总计 117）
  - **本地未运行（不得视为已通过）**: E2E 冒烟（Playwright + 浏览器）、PyInstaller 打包实测、Windows 中文拼音 IME 真机冒烟、暗/亮双主题视觉基线、远端 CI 门禁、「`rows=[]` + `scroll` + `fixed_top_rows=1` + `empty=`」组合的真实引擎空态渲染（5 处固定高度表格的默认形态，仅单测覆盖；已由 CI `e2e-tests-windows` 的设置类分片间接跑通非空态路径）
- **项目结论**: 继续使用
  - 理由: 表格迁移为行为等价迁移（公开参数契约不变，行 anchor / hover / 列宽拖拽 / sticky header 契约逐项保留并有单测守护）；分段按钮按集合语义改造后类型收窄通过；既有 V1 声明式面签名无漂移；资源层按新 engineRevision 重同步且 manifest 重建完成。
- **需更新文件**:
  - [x] `docs/flet/api-verification-template.md`（本核验记录）
  - [x] `docs/flet/v1-api-constraints.md`（新增「V1 系列内 minor 升级即爆项（1.1 → 1.2）」表）
  - [x] `docs/flet/project-differences.md`（§4.12 重写为原生 `ft.DataTable` 适配层、新增 §4.13、最后验证日期 → 2026-12-28）
  - [x] `docs/flet/upgrade-checklist.md`（§1 表格/分段按钮/子包清单检查项、§1.1 锁步包自检、§3.6 Rive 结论）
  - [x] `docs/flet/mcp-usage.md` §6（复验记录与日期）
  - [x] `pyproject.toml` + `requirements*.txt` + `AStockScreener.spec` + `scripts/verify_versions.py` + CI `flet-web` pin
  - [x] `ui/components/datatable2_table.py` / `ui/components/backtest/backtest_result_panel.py` / `ui/views/screener_view.py`
  - [x] `docs/debt/known-technical-debt.md`（E2E 离线资产条目按新资产构成复核）
- **核验人**: UI 维护者（Flet 1.2 升级批次）

### Flet 1.1.4 patch 升级核验 @ 1.1 系列 (2026-11-29)

- **API**: 本项目实际使用的 V1 面逐项核验——`use_dialog` / `Dropdown.on_select` / `use_effect(cleanup=)` / `use_viewmodel(factory=, vm=)` / `Router` / `Route` / `DialogControl` 子类（`AlertDialog` / `DatePicker` / `TimePicker` / `SnackBar` / `Banner` / `BottomSheet`）
- **锁定版本**: Flet 1.1.4（`importlib.metadata` 实测 `flet` / `flet-desktop` / `flet-charts` / `flet-code-editor` / `flet-mcp` / `flet-web` 六包均为 1.1.4）
- **观察摘要**: 1.1 系列内 patch 升级，六项核验面签名/事件/导出与 1.1.0 一致，无破坏性变更；`Session.__event_loop()` 改为读取 `conn.loop`（私有实现变化，测试桩 `_NoopConnection` 需补 `loop` 属性）。
- **核验来源**:
  - 项目运行期静态取证（1.1.4 实跑）: `use_dialog(dialog: DialogControl | None = None)`；`use_effect(setup, dependencies=None, cleanup=None)` 显式 `cleanup=` 关键字；`ft.Dropdown` 事件含 `on_select` 且无 `on_change`；`Router` / `Route` 导出；`DialogControl` 六个子类均导出；`ui.hooks.use_viewmodel(factory, *, vm=None, dispose_on_unmount=True)` 签名不变（项目自实现，非 flet 导出）
  - 项目运行期验证（flet-mcp 1.1.4）: `flet_mcp.mcp.name == "flet-mcp"` 可加载；`ApiStore.get('Dropdown', query='on_select')` 的 events 仅含 `on_select`；`enum_member_names('Icons')` 含 `DELETE` / `ARROW_BACK`
  - E2E 资源验证: `python scripts/sync_e2e_fonts.py` 输出 `[OK] 字体缓存完整`（下载 0 / 跳过 103 / 失败 0 / 总计 116）
  - 升级后视觉对比（报告模式，不更新基线）: `pytest tests/e2e/visual -m visual -p no:randomly -n 0` **3 passed**（screener / backtest / settings），逐像素差异均 **0.000000%**，无 `[visual] ... 差异 x%` 报告行，未生成 `*.diff.png`
  - 变更相关门禁（1.1.4 实跑）: `ruff check .` All checks passed；`ruff format --check .` 1470 files already formatted；`python scripts/check_docs_consistency.py` PASS。`pyright` 报 175 errors / 1223 warnings，全部为 `reportMissingImports`（`dbos` / `psycopg` / `pydantic_ai` / `pydantic_ai_harness` / `pypdf` 主依赖未安装于本次核验环境），非本次升级引入；`tests/unit/` 受同一缺包影响（上述导入失败）。Flet 契约专项 `test_flet_0_86_private_api_compat.py` 补 `_NoopConnection.loop` 后 **19 passed**
  - 打包验证（本地 Windows，未启动 GUI）: `python -m PyInstaller AStockScreener.spec --noconfirm` 构建成功，产物 `dist/AStockScreener/AStockScreener.exe`（约 546.3 MB）；5 个 hidden import 因环境缺包未收集（`pydantic_ai_harness.memory` / `memory._postgres` / `conversation_search` / `step_persistence` / `json_repair`），非代码缺陷
- **项目结论**: 通过（继续使用）
  - 理由: 六项核验 API 签名与事件名在 1.1.4 下与既有契约一致；字体缓存完整、视觉对比零差异；打包成功；`ui/hooks.py` 的显式 `cleanup=`、订阅后补快照、代次隔离契约保持不变。唯一私有实现差异为 `Session.__event_loop()` 读取 `conn.loop`，已在测试桩最小适配。
- **需更新文件**:
  - [x] `docs/flet/api-verification-template.md`（本核验记录）
  - [x] `docs/flet/upgrade-checklist.md` §1.1（pin 同步表述去版本号，改为「与 `pyproject.toml` 锁定版本一致」）
  - [x] `docs/flet/mcp-usage.md` §6（表述改为「flet-mcp 与 flet 主包锁步」）
  - [x] `docs/flet/project-differences.md`（最后验证日期 → 2026-11-29）
  - [x] `tests/unit/ui/test_flet_0_86_private_api_compat.py`（`_NoopConnection` 补 `loop` 属性，适配 `Session.__event_loop()` 读取 `conn.loop`）
- **核验人**: UI 维护者（Flet 1.1.4 升级批次）

### Flet 1.1.0 minor 升级核验 @ 1.1 系列 (2026-11-06)

- **API**: 本项目实际使用的 V1 面（`use_effect(setup, dependencies, cleanup=)` / `use_state` / `use_ref` / `use_viewmodel` / `ft.Router` / `Dropdown.on_select` / `DialogControl` 子类 / `page.run_task`）+ E2E 资源契约（canvaskit / skwasm / wimp / webparagraph / rive）
- **锁定版本**: Flet 1.1.0（六包同版本；`fastapi<0.145` 上界已解除，0.144.0 / 0.145.0 / 0.162.0 三组全量 E2E 均全绿）
- **核验来源**:
  - 目标 venv 静态取证: `use_effect` 签名保持 `(setup, dependencies=None, *, cleanup=None)`，内部新增 `_cleanup_task` 以等待异步 cleanup 完成（与项目 `ui/hooks.py` 显式 `cleanup=` 契约方向一致）；`use_state` / `use_ref` / `Router` / `Route` 未变
  - 项目单元测试（1.1.0 实跑）: `tests/unit/ui/test_hooks.py` + `tests/unit/ui/test_toast_manager.py` **103 passed**；`tests/unit/test_e2e_asset_manifest.py` + `tests/unit/test_e2e_font_urls.py` **74 passed**
  - effect 生命周期行为变化（私有 API 探针 `tests/unit/ui/test_flet_0_86_private_api_compat.py` 实跑发现，19 passed）: ① 同步 setup 的返回值改存 `hook._returned_cleanup`，不再被后续无关渲染清空（升级前会被清空）；② 卸载路径无条件 `hook.cancel_setup()`，在途 async setup 即使没有 `cleanup=` 也会被取消（升级前不会）。二者均为框架缺陷修复，项目仍统一使用显式 `cleanup=`，不依赖上述内部字段
  - 静态检查: `pyright` **0 errors / 745 warnings**（1.0.5 基线 3 errors / 745 warnings，无新增 error）
  - E2E 资源取证: engineRevision 由 `0cd610717bde95fd88343c64f81c11ba4e5c0010` 变为 `89c39edfdfae2949f6806e4a315c0c08522238b7` → canvaskit 必须重新同步；`canvaskit/experimental_webparagraph/` 更名为 `canvaskit/webparagraph/`；root 新增 `skwasm_heavy.*`；字体所需清单与 1.0.5 一致（`sync_e2e_fonts.py` 退出 0，下载 0）
  - 全量 E2E（与 `ci_cd.yml` 同参数顺序执行，5 个矩阵组）: **59 passed / 2 skipped**，fastapi 0.144.0 / 0.145.0 / 0.162.0 三组环境结果一致。注：本机以 xdist 并行跑时向导冷启动（实测 28–30s）会超出 8s/45s 等待阈值产生假失败，且 worker 崩溃后 xdist 会话挂起，故并行轮次不作为判定依据；向导首等待已改 `TIMEOUTS.PAGE_OPEN`（既有冷启动竞态，非 1.1.0 回归，取证见 `.worktrees/_evidence-flet-110/fup-005-wizard-risk-ack.md`）
- **项目结论**: 继续使用（`ui/hooks.py` 的显式 `cleanup=`、订阅后补快照、代次隔离**保留**，不因 1.1.0 内部修复而删除；删除需单独等价证明）
- **需更新文件**:
  - [x] `tests/e2e/mock_assets/manifest.json`（新增，含 engineRevision/摘要/来源）
  - [x] `tests/e2e/_font_urls.py`（`webparagraph` 子目录）
  - [x] `docs/flet/upgrade-checklist.md` §3.5
  - [x] `pyproject.toml` + `.github/workflows/ci_cd.yml` ×4 / `flet-nightly.yml` ×1（解除 `fastapi<0.145` 上界，依据 0.144.0 / 0.145.0 / 0.162.0 三组全量 E2E 全绿）
  - [x] `tests/e2e/pages.py`（`WizardPage.accept_risk_disclaimer` 首等待改 `TIMEOUTS.PAGE_OPEN`，修复既有冷启动竞态）
  - [x] `tests/unit/ui/test_flet_0_86_private_api_compat.py`（两个 effect 生命周期探针按 1.1.0 新行为更新断言）+ `docs/flet/v1-api-constraints.md` §3、`docs/flet/project-differences.md` §4.3（机制描述同步）
- **核验人**: 架构维护者

### Flet 1.0.4/1.0.5 patch 升级核验 @ 1.0 系列 (2026-10-29)

- **API**: V1 声明式 API（`use_dialog` / `Dropdown.on_select` / `use_effect(cleanup=)` / `Router`/`Route` / `DialogControl` 子类族）+ flet_charts / flet_code_editor / flet-mcp（同版本锁定）+ E2E 离线资源与语义树契约
- **锁定版本**: Flet 1.0.5（pyproject.toml 实际锁定；flet/flet-desktop/flet-charts/flet-code-editor/flet-mcp 五包同版本 1.0.3 → 1.0.5，flet-web CI pin 同步）
- **核验来源**:
  - 官方 CHANGELOG（GitHub Release `v1.0.4` / `v1.0.5`）: 均为 patch 升级，无 Python API 面破坏性变更。v1.0.5 唯一改动为修复 Flet Web 在 FastAPI 0.145+ 下无法启动（`openapi_prefix` 参数被移除，flet-dev/flet#6984、PR #6988）——与本批次 D6.2 取证一致（该版本 `flet_web/fastapi/flet_fastapi.py` 已改为 `root_path=root_path or openapi_prefix`，不再向 `FastAPI.__init__` 传该参数）。v1.0.4 要点全部为构建/PWA/平台修复（`--pwa-short-name`、ARM64 Flutter SDK、Linux 透明窗口、Windows HDR/外接显示器、`flet run` inotify 上限告警、Windows-on-ARM 的 `flet-web` 不再拉 `uvicorn[standard]`），不触及本项目使用的 API 面。
  - 1.0.5 wheel 静态取证（§1 清单逐项）: `use_dialog(dialog: DialogControl | None = None)` 签名与 1.0.3 一致；`Dropdown.on_select` 存在且 `on_change` 不存在；`use_effect(setup, dependencies=None, cleanup=None)` 显式 `cleanup=` 关键字；`Router`/`Route` 导出；`DialogControl` 及 `AlertDialog`/`DatePicker`/`TimePicker`/`SnackBar`/`Banner`/`BottomSheet` 均导出；`use_viewmodel` 非 flet 导出（项目 `ui/hooks.py` 自实现，不受升级影响）
  - 项目运行期验证（flet-mcp 1.0.5）: `flet_mcp.mcp.name == "flet-mcp"` 可加载；`ApiStore.get('Dropdown', query='on_select')` 的 events 仅含 `on_select`；`enum_member_names('Icons')` 含 `DELETE`/`ARROW_BACK`；`pip list` 实测 `flet` / `flet-desktop` / `flet-charts` / `flet-code-editor` / `flet-mcp` / `flet-web` 六包均为 1.0.5
  - 项目单元测试（Flet 1.0.5 实跑）: Flet 契约专项 `test_flet_0_86_v1_api_compat.py` + `test_flet_0_86_private_api_compat.py` + `test_flet_0_86_charts_compat.py` **53 passed**；`tests/unit/ui/test_anchor.py` **60 passed**；`tests/unit/test_anchor_page_identifier_locator.py` **38 passed**（三组分别串行执行）
  - PyInstaller 打包验证（本地 Windows）: `pyinstaller AStockScreener.spec` 构建成功；`dist\AStockScreener\AStockScreener.exe --smoke-test` 退出码 0、耗时 8.5s、输出 `AStockScreener smoke check OK`；产物 `_internal/flet/` 内含 `icons.json` + `cupertino_icons.json`，证明 `collect_data_files("flet")` 覆盖新版本懒加载图标资源。同批实测 `collect_data_files("flet_code_editor")` 返回 0 文件（包内仅 `.py`），`AStockScreener.spec` 该行注释已按实测更正为防御性收集
  - E2E 资源验证（承接 D6.2）: engineRevision 升级前后一致（`0cd610717bde95fd88343c64f81c11ba4e5c0010`），canvaskit 无需重新同步；`main.dart.js` 仍引用 `@rive-app/flutter-native-wasm` 且 4 个 rive 本地资源齐全；字体缓存 `sync_e2e_fonts.py` 输出 `[OK] 字体缓存完整`（下载 0 / 跳过 103 / 总计 116）；flet-web 仍设置 `Cross-Origin-Embedder-Policy: require-corp` → `e2e_browser` 启动参数不变
  - **本地未运行（交由 CI 与后续 UI 回归批次验证，不得视为已通过）**: `ruff`/`ruff format`/`pyright`、`tests/unit/` 全量、E2E 全量
- **项目结论**: 继续使用
  - 理由: 1.0.4/1.0.5 为 patch 升级且官方 changelog 确认零 Python API 面变更；§1 静态取证逐项通过；契约与锚点专项单测全绿；E2E 离线资源零漂移（engineRevision 未变）；打包产物可启动。1.0.3 核验结论在 1.0.5 下保持成立。
- **需更新文件**:
  - [x] pyproject.toml (flet 五包 1.0.3 → 1.0.5)
  - [x] .github/workflows/ci_cd.yml / flet-nightly.yml (flet-web pin ×5)
  - [x] pyproject.toml + requirements*.txt (`fastapi<0.145` 上界落库)
  - [x] AStockScreener.spec (flet_code_editor 数据收集注释按实测更正)
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/flet/project-differences.md (最后验证日期 → 2026-10-29)
  - [x] docs/flet/mcp-usage.md (§6 验证日期 → 2026-10-29)
  - [x] docs/guides/dependency-management.md + docs/guides/how-to.md (本地安装改为 CI 顺序逐份安装)
- **核验人**: AI 助手 (Flet 1.0.5 升级批次)

### Flet 1.0.3 patch 升级核验 @ 1.0 系列 (2026-10-02)

- **API**: V1 声明式 API + 私有 API + flet_charts API + flet-mcp（同版本锁定）+ `Semantics.identifier`（延续 1.0.2 引入的锚点通道，本次不改生产渲染）
- **锁定版本**: Flet 1.0.3（pyproject.toml 实际锁定；flet/flet-desktop/flet-charts/flet-code-editor/flet-mcp 五包同版本升级，flet-web CI pin 同步）
- **核验来源**:
  - 官方 CHANGELOG（GitHub Release `v1.0.3`）: patch 升级，无破坏性 API 变更。要点：新增（additive）`FletApp.wait_idle()`、`TextField.on_paste_files`；修复 `Dropdown.expanded_insets` 在 `expand` 下失效、`Tabs` 同时改 `selected_index` 与 `length` 时忽略新值、**多子控件子项匹配由「按位置」改为「按 control id」**、`FilePicker.upload()` 多文件错配、`FletApp.on_error` 崩溃不触发。
  - 项目影响面（grep 实测）: `expanded_insets` / `FilePicker.upload()` / `FletApp` 全仓零调用 → 三项判 **N/A**；最高回归面为 `ui/components/virtual_table.py`（`TableRow` 刻意不设显式 key、依赖「按列表位置复用实例」）与 `ft.Tabs(selected_index=...)`（`ui/views/data_view.py`、`ui/components/backtest/backtest_result_panel.py`）。
  - 项目运行期验证（flet-mcp 1.0.3）: `flet_mcp.mcp.name == "flet-mcp"`，server 可加载；`pip list` 实测 `flet` / `flet-charts` / `flet-code-editor` / `flet-desktop` / `flet-mcp` / `flet-web` 六包均为 `1.0.3`
  - E2E 资源验证: 升级前后 engineRevision 一致（`0cd610717bde95fd88343c64f81c11ba4e5c0010`，Flutter 引擎未变），`tests/e2e/mock_assets/canvaskit/` 无需重新同步；字体缓存 `sync_e2e_fonts.py` 输出 `[OK] 字体缓存完整`
  - **本地未运行（按用户指示交由 CI 流水线验证，不得视为已通过）**: 全量单元测试、Flet 契约专项、E2E 全量回归、`ruff`/`ruff format`/`pre-commit`/`pyright`/`check_docs_consistency.py`
- **项目结论**: 继续使用（最终以 CI 门禁结果为准）
  - 理由: 1.0.3 为 patch 升级、无破坏性 API 变更；Flutter 引擎与 E2E 离线资源零变化。需重点回归的「子项按 control id 匹配」语义作用于 `virtual_table` 位置复用路径，已交由 CI 单测/E2E 覆盖。1.0.2 核验结论（2026-09-29）在 1.0.3 下预期保持成立，以 CI 结果为准。
- **需更新文件**:
  - [x] pyproject.toml (flet 五包 1.0.2 → 1.0.3)
  - [x] .github/workflows/ci_cd.yml / flet-nightly.yml (flet-web==1.0.3 pin ×5)
  - [x] requirements*.txt (pip-compile 再生成)
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/flet/project-differences.md (最后验证日期 → 2026-10-02)
  - [x] docs/flet/mcp-usage.md (§6 验证日期 → 2026-10-02)
- **核验人**: AI 助手 (Flet 1.0.3 升级批次)

### Flet 1.0.2 patch 升级核验 @ 1.0 系列 (2026-09-29)

- **API**: V1 声明式 API + 私有 API + flet_charts API + flet-mcp（同版本锁定）+ `Semantics.identifier`（本版本新增，本项目启用归 PR-2）
- **锁定版本**: Flet 1.0.2（pyproject.toml 实际锁定；flet/flet-desktop/flet-charts/flet-code-editor/flet-mcp 五包同版本升级，flet-web CI pin 同步）
- **核验来源**:
  - 官方 CHANGELOG（GitHub Release `v1.0.2`，发布于 2026-09-28）: patch 升级，无破坏性 API 变更。要点：新增 `Semantics.identifier`（落为 Android `resource-id` / iOS `accessibilityIdentifier` / web `flt-semantics-identifier`）与 `Tester.find_by_semantics_identifier()`（flet-dev/flet#6832）；`flet build`/`debug`/`pack`/`test` 支持 `--` 后透传参数（#6879）；`serious_python` 升至 `5.0.0` 并修正含逗号路径 / brace glob 的排除项（#6890）；`flet build` 默认排除 app 根下隐藏项、`pyvenv.cfg` 检出的虚拟环境与 `__pycache__`（#6839/#6890）；修复 `Button(icon=...)` 无 `content` 时的错误框（仅图标居中，#6886/#6889）、CLI 在 Python 3.10–3.13.0 下拒绝选项后位置参数（#6840/#6875）、`--flutter-build-args`/`--pyinstaller-build-args` 以 `-` 开头取值（#6879）、`InteractiveViewer.alignment` 不渲染（#6744/#6887）、flet-charts `ScatterChart` 的 `x_error`/`y_error`（改用新 `ChartErrorRange` 类型，#6885）、Android SDK 自动安装于 Windows（#6522/#6892）、iOS 经 Xcode 运行 `sqlite3` 断言（#5480/#6882）
  - 项目单元测试（Flet 1.0.2 实跑）: `tests/unit/` 全目录 **14781 passed / 1 skipped / 1 failed**；唯一失败为 `tests/unit/test_utils_config_lock.py::TestConfigThreadSafety::test_config_thread_safety`（`Writer success rate: 19/20`），单测 5 次复跑 **2 通过 / 3 失败**，根因为 Windows 原子重命名竞争（日志 `[WinError 5] 拒绝访问`，`utils/config_handler/storage.py` 的 `os.replace`），属既有 flaky；本次升级 diff 未触及 `utils/config_handler/**`，无因果关系
  - 项目运行期验证（flet-mcp 1.0.2）: `flet_mcp.mcp.name == "flet-mcp"`，server 可加载；`pip list` 实测 `flet` / `flet-charts` / `flet-code-editor` / `flet-desktop` / `flet-mcp` / `flet-web` 六包均为 `1.0.2`
  - E2E 资源验证: 升级前后 engineRevision 一致（`0cd610717bde95fd88343c64f81c11ba4e5c0010`），CanvasKit mock 资源无需更新；字体缓存 `sync_e2e_fonts.py` `[OK] 字体缓存完整`（下载 0 / 跳过 103 / 失败 0 / 总计 116）；`tests/e2e/mock_assets/canvaskit/` 与 `site-packages/flet_web/web/canvaskit/` 结构差异项数 == 0（本地 18 = site 18）；site 侧 18 个文件名全部被 `tests/e2e/conftest.py::intercept_external` 的渲染器关键字 `("canvaskit", "skwasm", "wimp")` 覆盖（含 `skwasm_heavy` 子串），**无新渲染器名**
- **项目结论**: 继续使用
  - 理由: 1.0.2 为 patch 升级、无破坏性 API 变更，项目切入点（声明式 API、`use_viewmodel`、锚点语义树）无漂移；E2E 资源三层（engineRevision / 字体缓存 / canvaskit 结构）零变化。本版本新增的 `Semantics.identifier` 正是本项目 E2E 定位改造的目标 API（P0 PoC 已在 1.0.2 上实测落地为 DOM 属性 `flt-semantics-identifier`，结论「成立」），但其**启用与旧路径收敛归 Phase 2（PR-2）**，本次 PR-1 不写入 `identifier=`、不改生产渲染行为。1.0.1 核验结论（2026-09-23）在 1.0.2 下保持成立。
- **需更新文件**:
  - [x] pyproject.toml (flet 五包 1.0.1 → 1.0.2)
  - [x] .github/workflows/ci_cd.yml / flet-nightly.yml (flet-web==1.0.2 pin ×5)
  - [x] .github/renovate.json / .github/ISSUE_TEMPLATE/bug_report.yml (版本描述同步)
  - [x] requirements*.txt (pip-compile 再生成)
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/flet/project-differences.md (最后验证日期 → 2026-09-29)
  - [x] docs/flet/upgrade-checklist.md (§1.1 `flet-web` pin 处数 4 → 5)
- **核验人**: AI 助手 (Flet 1.0.2 升级批次)

### Flet 1.0.1 patch 升级核验 @ 1.0 系列 (2026-09-23)

- **API**: V1 声明式 API + 私有 API + flet_charts API + flet-mcp（同版本锁定）
- **锁定版本**: Flet 1.0.1（pyproject.toml 实际锁定；flet/flet-desktop/flet-charts/flet-code-editor/flet-mcp 同版本升级，flet-web CI pin 同步）
- **核验来源**:
  - 官方 CHANGELOG: 1.0.1 为 patch 升级（python-build/serious_python 更新 + macOS 科学导入崩溃修复 + Service `init()` 注册修复 + ListTile 无限宽布局修复 + RawImage Windows stall 修复），无破坏性 API 变更
  - 项目单元测试（Flet 1.0.1 实跑，全绿）: `tests/unit/ui/` 全目录 4769 passed；Flet 契约专项 166 passed（test_flet_0_86_v1_api_compat / private_api_compat / charts_compat / test_mock_flet_contract / test_hooks / test_anchor）
  - 项目运行期验证（flet-mcp 1.0.1）: `mcp.name == flet-mcp`，server 可加载
  - E2E 资源验证: 升级前后 engineRevision 一致（`0cd610717bde95fd88343c64f81c11ba4e5c0010`），CanvasKit mock 资源无需更新；字体缓存 `sync_e2e_fonts.py` `[OK] 缓存完整`（116 文件）；canvaskit chromium/experimental_webparagraph/rive 目录结构与 1.0.1 一致
- **项目结论**: 继续使用
  - 理由: 1.0.1 为 patch 升级且变更均为 bug fix/内嵌运行时更新，项目切入点（声明式 API、use_viewmodel、锚点语义树）无漂移；全量 UI 单测 + Flet 契约专项全部通过；E2E 资源无变化。1.0.0 核验结论（2026-09-19）在 1.0.1 下保持成立。
- **需更新文件**:
  - [x] pyproject.toml (flet 五包 1.0.0 → 1.0.1)
  - [x] .github/workflows/ci_cd.yml / flet-nightly.yml (flet-web==1.0.1 pin ×5)
  - [x] .github/renovate.json / .github/ISSUE_TEMPLATE/bug_report.yml (版本描述同步)
  - [x] requirements*.txt (pip-compile 再生成)
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/flet/project-differences.md (最后验证日期 → 2026-09-23)
- **核验人**: AI 助手 (Flet 1.0.1 升级批次)

### Flet 1.0 升级核验 @ 1.0 系列 (2026-09-19)

- **API**: 全量 V1 声明式 API + 私有 API + flet_charts API + TextField error 属性
- **锁定版本**: Flet 1.0.0（同批 2026-09-23 记录回溯确认：该记录称「1.0.0 核验结论（2026-09-19）」，且升级清单为 flet 五包 1.0.0 → 1.0.1；flet/flet-desktop/flet-charts/flet-code-editor 四包与 flet-mcp 同版本锁定）
- **核验来源**:
  - 项目单元测试（在 Flet 1.0 实际锁定版本下实跑，42 项全部通过）:
    - tests/unit/ui/test_flet_0_86_v1_api_compat.py
    - tests/unit/ui/test_flet_0_86_private_api_compat.py
    - tests/unit/ui/test_flet_0_86_charts_compat.py
  - 项目运行期验证（flet-mcp，与主包同版本锁定）: server 可加载（`mcp.name == flet-mcp`）；`get_api(Dropdown)` 的 `on_select` 事件存在；`enum_has_member(Icons.DELETE/ARROW_BACK)` True
  - flet-mcp `api.json` 属性核验: `TextField` 无 `error_text`（`error`/`error_style`/`error_max_lines` 继承自 `FormFieldControl`）；`Dropdown.error_text` 存在
- **项目结论**: 继续使用
  - 理由: 三套兼容测试 42 项在 Flet 1.0 实际锁定版本下全部通过（与 0.86 系列的 42 项口径一致）；flet-mcp 与主包同版本发布，API 覆盖度验证通过；TextField/Dropdown 错误状态属性沿用 V1 语义（`TextField.error` / `Dropdown.error_text`），无障碍基线断言在 1.0 系列下仍成立。本次核验确立 1.0 版本基线，0.86 系列历史记录不再适用。
- **需更新文件**:
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/flet/upgrade-checklist.md (版本范围标记 0.86.x+ → V1 系列)
  - [x] docs/flet/accessibility-baseline.md (TextField error_text 版本 pin 去化)
  - [x] docs/flet/mcp-usage.md (§6 验证记录更新至 1.0)
  - [x] README.md (UI 徽章对齐 Flet >=1.0)
- **核验人**: AI 助手 (文档复检批次1)

### engineRevision 修正 @ 0.86 最新补丁 (2026-08-07)

- **API**: CanvasKit engineRevision（非 Flet API，但影响 E2E 测试基础设施）
- **锁定版本**: Flet 0.86.3（本记录实测 engineRevision `0cd610717bde95fd88343c64f81c11ba4e5c0010`，据同记录「0.86.2 → 0.86.3 跨越一次 Flutter engine 升级」回溯确认；适用范围为 E2E CanvasKit 资源，非 Flet Python API 面）
- **核验来源**:
  - 项目运行期验证: 读取 `site-packages/flet_web/web/flutter_bootstrap.js` 的 `_flutter.buildConfig.engineRevision`，实际值为 `0cd610717bde95fd88343c64f81c11ba4e5c0010`
- **项目结论**: 需追加复验
  - 理由: 下方 2026-07-27 记录声称"engineRevision 未变化（`a10d8ac38de835021c8d2f920dbf50a920ccc030`）"，该值是 0.86.2 的 engineRevision。0.86.3 升级后 engineRevision 已变更为 `0cd610717bde95fd88343c64f81c11ba4e5c0010`，表明 0.86.2→0.86.3 跨越了一次 Flutter engine 升级。需按 [upgrade-checklist.md §3.9](./upgrade-checklist.md#39-canvaskit-语义树行为验证flet-升级必查) 验证 CanvasKit 语义树行为是否漂移。
- **需更新文件**:
  - [x] docs/flet/canvaskit-rendering-e2e-guide.md（去除版本硬编码，改为以 pyproject.toml 为准）
  - [x] docs/flet/upgrade-checklist.md（新增 §3.9 CanvasKit 语义树行为验证）
  - [x] docs/debt/known-technical-debt.md（Windows E2E skipif 相关条目追加 engineRevision 变更说明；该条目已在 review07 清理归档删除）
- **核验人**: AI 助手 (GLM-5.2)

### Flet 0.86 升级核验 @ 0.86 最新补丁 (2026-07-27)

- **API**: 全量 V1 声明式 API + 私有 API + flet_charts API
- **锁定版本**: Flet 0.86.2（据 2026-08-07 engineRevision 修正记录回溯：本记录实测 engineRevision `a10d8ac38de835021c8d2f920dbf50a920ccc030` 即 0.86.2 的 engineRevision；该 patch 于 2026-07-26 发布，为本记录观察时点的系列最新补丁）
- **核验来源**:
  - 官方文档: https://github.com/flet-dev/flet/releases + PyPI JSON API（2026-07-26 发布最新补丁）
  - Flet issue / PR: #6709/#6710 (MatplotlibChart 切 tab 冻结修复，本项目未用 MatplotlibChart 故不相关)
  - 项目运行期验证: engineRevision 比对（前一补丁→最新补丁均为 `a10d8ac38de835021c8d2f920dbf50a920ccc030`，未变化）；`python scripts/sync_e2e_fonts.py` 输出 `[OK] 字体缓存完整`（103 字体，0 失败）；flet-mcp（与主包同步锁定版本）`get_api` 查询 `CandlestickChart`/`AlertDialog`/`use_dialog` 均返回完整 API
  - 项目单元测试:
    - tests/unit/ui/test_flet_0_86_v1_api_compat.py (42 tests passed in 20.25s)
    - tests/unit/ui/test_flet_0_86_private_api_compat.py
    - tests/unit/ui/test_flet_0_86_charts_compat.py
- **项目结论**: 继续使用
  - 理由: 0.86 系列内 patch 升级（无 breaking change，Flutter 引擎 3.44.7 未变，engineRevision 未变化），CanvasKit/字体资源无需更新；三套兼容性测试 42 项全部通过；flet-mcp 与主包同步发布，API 覆盖度验证通过；6 个 bug fix 中仅模态同帧关闭修复（#6 "setState() called during build"）与项目 AlertDialog+use_dialog 路径理论相关，E2E 冒烟待 CI 验证；ruff/pyright 0 errors
- **需更新文件**:
  - [x] pyproject.toml (四包版本号同步升级至 0.86 系列最新补丁: flet/flet-desktop/flet-charts/flet-code-editor)
  - [x] requirements.txt / requirements-optional.txt / requirements-dev.txt (uv pip compile 重新生成)
  - [x] .github/workflows/ci_cd.yml (flet-web 同步升级至 0.86 系列最新补丁, 3 处)
  - [x] README.md (徽章同步更新)
  - [x] docs/flet/project-differences.md (最后验证日期 2026-07-23→2026-07-27)
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/debt/known-technical-debt.md (engineRevision 未变，CanvasKit 行为预期不变，无需追加复验)
- **核验人**: AI 助手 (GLM-5.2)

### Flet 0.86 升级核验 @ 0.86 (2026-07-23)

- **API**: 全量 V1 声明式 API + 私有 API + flet_charts API
- **锁定版本**: Flet 0.86 系列内版本未知（观察版本未知，不得用于匹配免查；原记录仅实测 engineRevision `a10d8ac38de835021c8d2f920dbf50a920ccc030`，不足以唯一定位补丁号，禁止按当前 pin 补填）
- **核验来源**:
  - 官方文档: https://github.com/flet-dev/flet/blob/main/CHANGELOG.md
  - 项目运行期验证: engineRevision 比对（升级前后均为 `a10d8ac38de835021c8d2f920dbf50a920ccc030`，未变化）；字体 URL 版本 `notosanssc/v37/` 未变化
  - 项目单元测试:
    - tests/unit/ui/test_flet_0_86_v1_api_compat.py (42 tests passed)
    - tests/unit/ui/test_flet_0_86_private_api_compat.py
    - tests/unit/ui/test_flet_0_86_charts_compat.py
- **项目结论**: 继续使用
  - 理由: 本次为 patch 升级（Flutter bugfix），engineRevision 未变化，CanvasKit/字体资源无需更新；三套兼容性测试 42 项全部通过；无破坏性 API 变更
- **需更新文件**:
  - [x] pyproject.toml (三包版本号同步升级)
  - [x] requirements.txt / requirements-optional.txt / requirements-dev.txt (uv pip compile 重新生成)
  - [x] README.md (徽章同步更新)
  - [x] ui/views/screener_view.py (注释泛化为 0.86+)
  - [x] docs/flet/project-differences.md (最后验证日期 2026-07-20→2026-07-23)
  - [x] docs/flet/api-verification-template.md (本核验记录)
  - [x] docs/debt/known-technical-debt.md (3 项技术债复验状态更新)
- **核验人**: AI 助手 (GLM-5.2)

### Flet 0.86 升级核验 @ 0.86 (2026-07-20)

- **API**: 全量 V1 声明式 API + 私有 API + flet_charts API
- **锁定版本**: Flet 0.86 系列内版本未知（观察版本未知，不得用于匹配免查；原记录未保存可复现的补丁号证据，禁止按当前 pin 补填）
- **核验来源**:
  - 官方文档: https://github.com/flet-dev/flet/blob/main/CHANGELOG.md
  - Flet issue / PR: #6680, #6606, #6684, #6686
  - 项目运行期验证: 启动应用 + Dialog/Dropdown/use_effect/use_viewmodel 关键路径
  - 项目单元测试:
    - tests/unit/ui/test_flet_0_86_v1_api_compat.py
    - tests/unit/ui/test_flet_0_86_private_api_compat.py
    - tests/unit/ui/test_flet_0_86_charts_compat.py
- **项目结论**: 继续使用
  - 理由: 0.86 系列最新补丁版本是纯 bugfix，无破坏性 API 变更；三套兼容性测试全部通过；项目无 BasePage / allowed_devices 使用，bugfix 不影响现有代码
- **需更新文件**:
  - [x] pyproject.toml (三包版本号同步升级至最新补丁)
  - [x] requirements.txt / requirements-optional.txt / requirements-dev.txt (pre-commit 自动重新生成)
  - [x] docs/flet/project-differences.md (最后验证日期)
  - [x] docs/flet/api-verification-template.md (本核验记录)
- **核验人**: AI 助手 (GLM-5.2) + 项目维护者

## 引用关系

- [v1-api-constraints.md](./v1-api-constraints.md): 声明式组件内 API 契约与 V0→V1 迁移表（契约定义源）
- [project-differences.md](./project-differences.md): 项目验证过的高风险 API（历史验证结果沉淀）
- [upgrade-checklist.md](./upgrade-checklist.md): 升级时的验证步骤（本模板的触发场景）
- [CLAUDE.md §3.1 R16](../../CLAUDE.md#31--绝对禁止): UI 阻塞红线（涉及 async API 时必查）
