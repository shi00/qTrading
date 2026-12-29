# Flet V1 升级检查清单

> 来源：从 man/flet-best-practices.md 迁移
> 文档入口：[Flet 开发文档入口](./README.md)

> Owner: UI 维护者
> 复核触发器: Flet 依赖版本变化（pyproject.toml）、关键 API 变化、架构红线/边界变化或 ADR 决策（见 [../adr/](../adr/)）

Flet 版本升级时，按以下清单逐项验证。每项验证结果建议记录到 [api-verification-template.md](./api-verification-template.md) 模板中，作为升级证据沉淀。

## 1. API 兼容性检查

- [ ] `ft.use_dialog()` 签名与行为（声明式 Dialog 唯一契约，见 [project-differences.md §4.1](./project-differences.md#41-ftuse_dialog声明式组件内唯一-dialog-契约)）
- [ ] `ft.Dropdown.on_select` 事件名存在（V1 API 名称本身，非项目分叉；V0 名称 `on_change` 见 [v1-api-constraints.md §V0→V1 迁移 API 表](./v1-api-constraints.md#v0v1-迁移-api-表) 第 13 项，见 [project-differences.md §4.2](./project-differences.md#42-dropdown-on_select非-on_change)）
- [ ] `use_effect` 的 `cleanup=` 关键字参数（非 setup 返回值，见 [project-differences.md §4.3](./project-differences.md#43-use_effect-cleanup-显式参数)）
- [ ] `use_viewmodel(factory=)` / `use_viewmodel(vm=)` 双模式互斥（见 [`ui/hooks.py`](../../ui/hooks.py)）
- [ ] `ft.Router` / `ft.Route` 声明式路由
- [ ] `DialogControl` 子类清单（`AlertDialog`/`DatePicker`/`TimePicker`/`SnackBar`/`Banner`/`BottomSheet`）
- [ ] V0→V1 迁移 API 表全部 21 项（见 [v1-api-constraints.md §V0→V1 迁移 API 表](./v1-api-constraints.md#v0v1-迁移-api-表)）
- [ ] `flet-mcp` 可用性验证（`venv/Scripts/python.exe -c "from flet_mcp import mcp; mcp.run()"` 能启动，见 [mcp-usage.md](./mcp-usage.md)）；flet-mcp 版本与 flet 主包版本对齐
- [ ] 表格滚动契约（核心 `ft.DataTable`）：`scroll=ft.ScrollMode.AUTO` 必须处于有界高度容器（`expand=True`）；行高用双段 `data_row_min_height` / `data_row_max_height`；内容宽度用 `min_content_width` 而非 `min_width`；`build_rows_on_demand` 在 E2E 模式下关闭（见 [project-differences.md §4.12](./project-differences.md#412-原生-ftdatatable-表格适配层datatable2table)）
- [ ] `ft.SegmentedButton.selected` 为 `set[str]`：构造传集合、事件兜底默认 `set()`（见 [project-differences.md §4.13](./project-differences.md#413-segmentedbutton-的-selected-为-setstr12-收窄)）
- [ ] `ft.use_page_size(selector)`：selector 必须离散化（返回断点布尔/档位值，不得回传原始像素），多组件可并存订阅，禁止再手写 `page.on_resize` 链式挂载（见 [v1-api-constraints.md §4](./v1-api-constraints.md)）
- [ ] `ft.KeyboardKey` 枚举键名：数字键统一用 `DIGIT_*` / `NUMPAD_*` 枚举值，禁手拼 `"Digit1"` / `"Numpad 1"` 字面量；小键盘键经归一化映射到同一数字键，无需单列条目（见 [accessibility-baseline.md §2.4](./accessibility-baseline.md)）
- [ ] 独立 Flet 子包清单与 `pyproject.toml` 一致：升级可能弃用并移除独立子包（`flet-datatable2` 自 1.2 起弃用移除），须同步 `AStockScreener.spec` 的 `hiddenimports` / `collect_data_files` 与 `scripts/verify_versions.py` 的锁步包清单

### 1.1 版本一致性：`flet-web` 硬编码 pin 同步（必查）

> 背景：`.github/workflows/ci_cd.yml` 的多个 job（我们 CI 中目前是 5 处在 `install dependencies` 段：`ci_cd.yml` 4 处 + `flet-nightly.yml` 1 处）为规避 Flet 运行时自动安装 `flet-web` 引发的并发 pip install Windows 文件锁 / 无 venv 崩溃问题，硬编码了 `uv pip install --system flet-web==<version>`。`flet-web` 作为 `flet` 的 transitive dependency 与主包同版本发布（见 [canvaskit-rendering-e2e-guide.md](./canvaskit-rendering-e2e-guide.md)），若不与 `pyproject.toml` 锁定的 `flet` 主包同步升级，会在 CI 中残留旧版本 pin。虽然 Flet 启动时 `ensure_flet_web_package_installed()` 会把版本纠正到匹配主包，但这是靠运行时自愈掩盖，会造成每次启动额外重装，且在该自愈路径与并发安装并存时存在文件锁隐患——正是当初引入硬编码 pin 想避免的问题。

该 pin 不在 `pyproject.toml` 显式依赖内，`check_docs_consistency.py` 等脚本不会扫描它，属于**版本一致性检查盲区**，只能靠本清单人工同步。

同一盲区之二：`flet-web` 的 transitive dependency `fastapi` 亦为**无上界**声明（仅 `>=0.115`，未设上界），`uv pip install` 会解析到当时最新版。fastapi 0.145 起移除了 `FastAPI.__init__` 的 `openapi_prefix` 参数：当前锁定系列早期版本的 `flet_web` 仍在构造时传入该参数，启动即抛 `TypeError`，导致 E2E 全量 setup ERROR（PR 1402 run 39183228649 实例）。当前锁定版本的 `flet_web` 已改为 `root_path=root_path or openapi_prefix`，不再向 `FastAPI.__init__` 传该参数。**该上界已于 2026-11-06 解除**：全量 E2E（与 CI 同参数顺序执行）在 fastapi 0.144 / 0.145 / 0.162 三组环境均 59 passed / 2 skipped，故 CI 不再追加约束、`pyproject.toml` 已删除 `fastapi<0.145`。

- [ ] **同步 `flet-web==` pin**：CI 中所有 `uv pip install --system flet-web==` 的版本号与 `pyproject.toml` 锁定的 `flet` 主包一致
  - 检查命令：`grep -n "flet-web==" .github/workflows/ci_cd.yml`
  - 对照目标版本：`python -c "import flet; print(flet.__version__)"`（须与 `pyproject.toml` 中 `flet==X.Y.Z` 一致）
  - 若 ci_cd 的 pin 仍是旧版本号 → 逐处改为目标版本并提交
  - 当前目标：与 `pyproject.toml` 锁定版本一致（CI 5 处 pin 与 `requirements*.txt` 须同为该版本，具体版本号以 `pyproject.toml` 为准）
- [ ] **`fastapi` 上界已解除（2026-11-06）**：CI 5 处 `uv pip install --system flet-web==` 不再追加 `"fastapi<0.145"`，`pyproject.toml` 已删除同款上界；依据为 fastapi 0.144 / 0.145 / 0.162 三组全量 E2E 全绿
  - 检查命令：`grep -n 'flet-web==\|fastapi<' .github/workflows/ci_cd.yml .github/workflows/flet-nightly.yml pyproject.toml`（应仅命中 `flet-web==`，无 `fastapi<`）
  - 重新引入上界的条件：后续任一 fastapi 版本导致 `flet_web` 启动失败（E2E setup ERROR / TypeError），需在同 PR 内恢复约束并记录取证
- [ ] **锁步包清单一致性**：`python scripts/verify_versions.py --check-installed` 退出码 0（比对 `pyproject.toml` 锁步包与已安装版本；当前锁步为 `flet` / `flet-desktop` / `flet-charts` / `flet-code-editor` 四包 + `flet-mcp`，缺装或版本漂移即失败）
  - 仅在需要显式自检时运行（默认不并入 pre-commit，避免拖慢版本一致性 hook）；锁定包清单以 `pyproject.toml` 为准

> 升级后已按本清单复核（日期 2026-12-28；1.2 升级批次）。

## 2. 兼容性测试与文档检查

```bash
# Flet 兼容性测试（从项目根目录运行）
python -m pytest tests/unit/ui/test_flet_0_86_*.py -v

# 文档一致性检查
python scripts/check_docs_consistency.py
```

## 3. E2E 离线资源检查

Flet 升级时 `flet_web/web/main.dart.js` 中硬编码的字体 URL 可能随之变化，需验证 `tests/e2e/mock_assets/fonts/` 本地缓存是否继续有效。未验证会导致 E2E 测试确定性失败（字体分片不匹配 → CJK 文本节点不生成 → Playwright 等待中文文本超时 → 整批 E2E 失败）。

**背景**：`main.dart.js` 中硬编码了所有 Noto Sans 变体的字体注册（`A.m("FontName", "relpath")`），其中 `notosanssc` 有 ~100 个分片（按当前 flet 版本统计，跨版本可能变化，按 Unicode 范围切分），CanvasKit 按需加载应用实际渲染字符对应的分片。应用 locale=zh 只触发 `notosanssc`，但不同 UI 路径渲染不同字符 → 触发不同分片子集 → 缓存不完整时 CI 偶发失败。

### 3.1 字体缓存完整性验证（一键命令）

```bash
# 从项目根目录运行（需在 venv 中，且 flet_web 已安装）
python scripts/sync_e2e_fonts.py

# 强制重新下载所有字体分片（即使本地已存在），用于：
#   - 怀疑本地缓存文件损坏（如 git LFS/CRLF 误处理、磁盘错误）
#   - main.dart.js 中字体 hash 变化但旧文件名巧合相同（极罕见）
python scripts/sync_e2e_fonts.py --force
```

脚本行为：
1. 定位 `flet_web/web/main.dart.js`（自动搜索 venv site-packages 与 user site-packages）
2. 解析其中所有 `notosanssc` + `roboto` + `notosans` 字体分片相对路径
3. 批量下载缺失分片到 `tests/e2e/mock_assets/fonts/`（幂等：已存在跳过，`--force` 例外）
4. 原子写入：通过临时文件 + `os.replace` 保证 dest 不会半写入
5. 校验完整性：本地缓存文件名集合必须覆盖解析的全部 URL

判定：
- 输出 `[OK] 字体缓存完整` → 缓存有效，无需额外操作
- 输出 `[ERROR] 仍有 N 个字体分片缺失` → 网络问题导致部分下载失败，重试脚本
- 脚本异常报 `flet_web 包未安装` → 先运行任意 E2E 用例触发 flet 自动安装，或手动 `pip install flet-web==<flet-version>`

### 3.2 启动期断言（自动生效）

`tests/e2e/conftest.py` 的 `e2e_browser` fixture 在 session 启动时自动调用 `tests/e2e/_font_urls.py::find_missing_fonts()` 校验缓存完整性。若缺失任何分片，fixture fail-fast 并提示运行 `sync_e2e_fonts.py`，避免 E2E 测试因字体未命中而偶发超时。

### 3.3 何时需要重新同步字体

- **flet 主版本/次版本升级**（如 1.0.x → 1.1.x）：`main.dart.js` 中字体 URL hash 或版本号可能变化 → 必须重新运行 `sync_e2e_fonts.py`
- **flet patch 版本升级**（如 1.0.x → 1.0.x+1）：通常 `main.dart.js` 不变，但建议运行脚本验证（幂等，已存在文件跳过）
- **应用新增 locale 支持**（如增加日文/韩文）：需在 `tests/e2e/_font_urls.py::REQUIRED_FONT_FAMILIES` 中补充对应字体族（如 `notosansjp`），再运行 `python scripts/sync_e2e_fonts.py` 同步新字体分片，将 `tests/e2e/mock_assets/fonts/` 下新增文件提交后推送

> 注意：sync 脚本必须在 E2E 运行的同一 venv 中执行，确保解析到的 `flet_web` 与 E2E 实际使用的版本一致。

### 3.4 CanvasKit 版本验证

> 背景：Flet web app 启动时从 `https://www.gstatic.com/flutter-canvaskit/<engineRevision>/` 加载 `canvaskit.js` 与 `canvaskit.wasm`。E2E 测试通过 [tests/e2e/conftest.py](../../tests/e2e/conftest.py) 的 `intercept_external` 拦截该请求并从 `tests/e2e/mock_assets/canvaskit/` 提供本地文件。canvaskit 版本由 Flutter `engineRevision` 决定（见 `site-packages/flet_web/web/flutter_bootstrap.js` 的 `_flutter.buildConfig`），与 Flet Python 层版本无直接关系——同 minor 版本的不同 patch 可能共用相同 engineRevision，跨 minor 版本通常不同。

- [ ] **比较 engineRevision**：对比升级前后的 `flutter_bootstrap.js` 中 `_flutter.buildConfig.engineRevision` 字段
  - 升级前：从当前 `pyproject.toml` 锁定版本的 `flet_web` wheel 中读取
  - 升级后：从新安装的 `site-packages/flet_web/web/flutter_bootstrap.js` 读取
  - 命令示例：`python -c "import re,pathlib; p=pathlib.Path(__import__('flet_web').__file__).parent/'web/flutter_bootstrap.js'; print(re.findall(r'engineRevision\":\"([^\"]+)\"', p.read_text(encoding='utf-8')))"`（`flutter_bootstrap.js` 的 buildConfig 为普通 JSON，引号前无反斜杠；`\"` 仅用于让双引号在选中 shell 的引号上下文内合法转义，regex 匹配的是无转义的 `engineRevision":"..."`）
- [ ] **若 engineRevision 变化**：从新版本 `site-packages/flet_web/web/canvaskit/` 复制 `canvaskit.js` 和 `canvaskit.wasm` 到 `tests/e2e/mock_assets/canvaskit/`
  - 复制命令：`cp <site-packages>/flet_web/web/canvaskit/canvaskit.{js,wasm} tests/e2e/mock_assets/canvaskit/`
  - 验证文件大小变化（确认复制成功）
- [ ] **若 engineRevision 未变化**：跳过文件复制，但在升级 PR 描述中记录"engineRevision 未变，canvaskit 资源无需更新"
- [ ] **运行 E2E 冒烟测试**（若本地环境支持）：验证 canvaskit 加载无回归

### 3.5 CanvasKit 子目录变体与新渲染器资源（Flet V1 系列）

> 背景：当前锁定的 Flet V1 系列引入了 CanvasKit 子目录变体（`chromium/`、`webparagraph/`）与新渲染器资源（`skwasm`、`wimp`）。Windows 平台默认使用 `skwasm` 渲染器。E2E 拦截器需匹配这些新资源路径并从本地提供，否则请求被 abort → Flutter 引擎无法初始化 → E2E 卡死。

**升级 Flet 时需验证**：

- [ ] **检查 `site-packages/flet_web/web/canvaskit/` 目录结构**：确认是否存在 `chromium/` / `webparagraph/` 子目录（1.1.0 起由 `experimental_webparagraph` 更名），以及 `skwasm*.js/wasm` / `wimp.js/wasm` 文件
  - 命令：`ls <site-packages>/flet_web/web/canvaskit/`
- [ ] **同步新资源到 `tests/e2e/mock_assets/canvaskit/`**：保留子目录结构（如 `chromium/canvaskit.js`）
  - 复制命令：`cp -r <site-packages>/flet_web/web/canvaskit/* tests/e2e/mock_assets/canvaskit/`
- [ ] **确认 `tests/e2e/mock_assets/**` 不参与 EOL 转换**：`.gitattributes` 必须包含 `tests/e2e/mock_assets/** -text`。manifest 记录的是逐字节 SHA-256，若按 `text=auto` 处理，同一提交在 Windows（CRLF）与 Linux（LF）检出的摘要必有一端失配，表现为 E2E/嵌入式用例集体 setup ERROR（PR #2060 实例）
  - 校验：`git ls-files --eol tests/e2e/mock_assets/canvaskit/canvaskit.js` 应为 `i/lf w/lf attr/-text`；或运行 `pytest tests/unit/test_e2e_asset_manifest.py`（含 `.gitattributes` 守护用例）
- [ ] **验证拦截器逻辑**：[tests/e2e/_font_urls.py](../../tests/e2e/_font_urls.py) 的 `extract_canvaskit_relpath()` 函数支持子目录变体路径解析（含 path traversal 防御）；[tests/e2e/conftest.py](../../tests/e2e/conftest.py) 的 `intercept_external` 通过关键字 `canvaskit` / `skwasm` / `wimp` 匹配并路由到本地文件
- [ ] **若新版本引入其他渲染器**：在 `intercept_external` 的关键字列表中补充新渲染器名称

> 排查指南：E2E 启动卡死且日志显示 `canvases: 0` 或 `webglContexts=0`，通常是 CanvasKit 资源未命中本地缓存。检查 `tests/e2e/mock_assets/canvaskit/` 目录结构是否与新版本 `site-packages/flet_web/web/canvaskit/` 一致。

### 3.6 RiveNative 资源验证（Flet V1 系列；1.2 起已无引用）

> 背景：Flet V1 系列早期版本的 `main.dart.js` 硬编码了 `@rive-app/flutter-native-wasm` CDN 依赖（`rive_native.js` / `rive_native.wasm`），该请求被 E2E 拦截器 abort 后会阻塞 Flutter 引擎初始化，故曾需要预先缓存 RiveNative 资源到 `tests/e2e/mock_assets/rive/` 并按关键字拦截。
>
> **1.2 起结论**：`main.dart.js` 实测已无 `@rive-app/flutter-native-wasm` 外链（命中数 0），上游改由应用自身服务器提供该资源；因此 `tests/e2e/mock_assets/rive/` 已删除，[tests/e2e/conftest.py](../../tests/e2e/conftest.py) 的 Rive 拦截分支已移除，资产清单 `MANAGED_TREES` 收敛为 `("canvaskit",)`，`manifest.json` 的 `sources` / `licenses` 去掉了 rive 条目。

**升级 Flet 时需验证**：

- [ ] **检查 `main.dart.js` 是否仍引用 `@rive-app/flutter-native-wasm`**：`grep -c "rive-app/flutter-native-wasm" <site-packages>/flet_web/web/main.dart.js`
- [ ] **若不再引用**（当前状态）：无需 Rive 本地缓存与拦截分支，保持 `MANAGED_TREES` 只含 `canvaskit`
- [ ] **若重新引用**：恢复 `tests/e2e/mock_assets/rive/wasm/` 与 `rive/wasm_compatibility/` 下 `rive_native.{js,wasm}`，并在 `intercept_external` 恢复对应匹配分支、把 `rive` 重新纳入 `MANAGED_TREES` 与 manifest
- [ ] **若新版本引用了其他 CDN 依赖**：在 `intercept_external` 中新增对应拦截分支，预先缓存资源到 `tests/e2e/mock_assets/`

### 3.7 COEP + PNA 死锁与浏览器启动参数（Flet V1 系列）

> 背景：当前锁定的 Flet V1 系列设置 `Cross-Origin-Embedder-Policy: require-corp` 响应头，导致跨域 CanvasKit 资源加载被阻止（`webglContexts=0`）。尝试用 Playwright `route.fulfill()` 移除 COEP 头又会触发 Private Network Access（PNA）检查，阻止 Flet WebSocket 连接（`ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS`）。两者形成死锁。

**解决方案**：[tests/e2e/conftest.py](../../tests/e2e/conftest.py) 的 `e2e_browser` fixture 在 `chromium.launch()` 中传入启动参数：

```python
args = (
    [
        "--disable-web-security",
        "--disable-features=PrivateNetworkAccess,CrossOriginEmbedderPolicy",
    ],
)
```

**升级 Flet 时需验证**：

- [ ] **检查新版本是否仍设置 COEP 头**：`grep -i "Cross-Origin-Embedder-Policy" <site-packages>/flet_web/web/` 下文件
- [ ] **若仍设置**：确认 `e2e_browser` fixture 的 `args` 参数包含上述两个启动参数
- [ ] **若不再设置**：可移除 `--disable-features=CrossOriginEmbedderPolicy`，但 `--disable-web-security` 与 `--disable-features=PrivateNetworkAccess` 仍需保留（Flet WebSocket 走本地回环，PNA 检查可能仍触发）
- [ ] **若新版本引入其他安全头导致类似死锁**：在 `args` 中补充对应 `--disable-features` 参数，并在本节记录

> 注意：`--disable-web-security` 仅用于 E2E 测试环境，**禁止**用于生产。

### 3.8 字体 URL 拦截安全（CodeQL 合规）

> 背景：[tests/e2e/conftest.py](../../tests/e2e/conftest.py) 的 `intercept_external` 通过 `is_font_cdn_url(url)` 判断是否拦截字体 CDN 请求（`fonts.gstatic.com` / `fonts.googleapis.com`）。该函数用 `urlparse().hostname` 精确匹配 host，而非子串匹配，防止 CodeQL "Incomplete URL substring sanitization" 告警。

**升级 Flet 时需验证**：

- [ ] **若新增字体 CDN host**：在 [tests/e2e/_font_urls.py](../../tests/e2e/_font_urls.py) 的 `_FONT_CDN_HOSTS` frozenset 中补充新 host
- [ ] **CodeQL 检查通过**：升级 PR 的 CodeQL "Incomplete URL substring sanitization" 规则不应触发告警

### 3.9 CanvasKit 语义树行为验证（Flet 升级必查）

> 背景：CanvasKit 在 `<canvas>` 上绘图，并维护一层 `<flt-semantics>` HTML 语义 DOM 树供无障碍辅助技术和 Playwright 定位。本项目 [canvaskit-rendering-e2e-guide.md](./canvaskit-rendering-e2e-guide.md) §2-§3 记录了 `Semantics.identifier` → `flt-semantics-identifier` 精确定位机制与交互坑点，这些行为由 Flutter engine 的 SemanticsBinding 实现，**随 engineRevision 变化可能漂移**。§3.4-3.8 只验证资源层（engineRevision 是否变化、canvaskit.js/wasm 是否同步），本节验证**行为层**是否仍然成立。

**升级 Flet 时需验证**（engineRevision 变化时为必查项，未变化时为可选冒烟项）：

- [ ] **identifier 属性落点**：`ft.Semantics(identifier=EID)` 仍落为 DOM 属性 `flt-semantics-identifier`，且四类 AnchorKind（INTERACTIVE/INPUT/LABEL/COMPLEX）共用同一节点形态、与 kind 无关
  - 验证方法：运行 `python -m pytest tests/unit/test_anchor_page_identifier_locator.py tests/unit/ui/test_anchor.py -v`（断言 identifier 注入与精确定位契约）
  - 若失败：检查 [ui/testing/e2e_ids.py](../../ui/testing/e2e_ids.py) 的 AnchorKind 分类，及 [anchor_page.py](../../tests/e2e/helpers/anchor_page.py) 的 `_locator_by_identifier` / `_identifier_box` 定位策略是否需更新
- [ ] **语义树启用与应用内容渲染的时序**：`flt-semantics` 节点出现 ≠ 应用内容已渲染完成；等待条件须锚定 `document.body.innerText` 含应用文案，不得以语义节点数量作提前退出条件
  - 验证方法：运行 anchor smoke E2E（如 `test_screener_anchor_smoke.py`）确认定位不出现"节点恒为 0"的假阴性
  - 若失败：检查 [tests/e2e/helpers/anchor_page.py](../../tests/e2e/helpers/anchor_page.py) 的等待逻辑是否被回归为以节点数作提前退出
- [ ] **坑点2：合成 click 事件失效**：`flt-semantics` 节点仍不响应 Playwright `locator.click()` 合成事件，必须用 `page.mouse.click(bbox_center)` 物理鼠标点击
  - 验证方法：运行 1-2 个关键 E2E 用例（如 `test_run_screener_strategy`）确认 click 交互正常
  - 若失败：CanvasKit 开始响应合成事件，可评估简化 `anchor_page.py.click` 为 `locator.click()`（但需全量 E2E 验证）
- [ ] **坑点3：Dropdown actionability 不稳定**：选项面板 `flt-semantics` 节点的 Playwright actionability check 仍不稳定，需 `ElementHandle.click(force=True)` 跳过该检查——`force=True` 仅跳过 actionability 检查，点击本身仍是 Playwright 合成事件（**不是**物理点击；抛 `Element is not visible` 时回落 `page.mouse.click(bbox 中心)`）。术语正本见 [canvaskit-rendering-e2e-guide.md](./canvaskit-rendering-e2e-guide.md) §3「点击语义速查」
  - 验证方法：运行含 Dropdown 交互的 E2E 用例（如 `test_settings_language_switch` 中的语言下拉选项路径）
  - 若失败：CanvasKit 改进了 actionability 稳定性，可评估移除 `force=True`（但需 Dropdown 相关 E2E 全量验证）

> 排查指南：若升级后 E2E 测试大面积超时失败（等待 `flt-semantics` 节点或文本不出现），优先检查 `flt-semantics-identifier` 属性落点与语义树渲染时序是否漂移。DOM 诊断方法见 [conftest.py](../../tests/e2e/conftest.py) `_trigger_sidecar_startup_via_browser` 中的 `page.evaluate` DOM 诊断代码。

## 4. 项目验证步骤

- [ ] 运行 `ruff check .` → `ruff format --check .` → `pyright`
- [ ] 运行 `python -m pytest tests/unit/ -v --tb=short`
- [ ] 启动应用，验证 Dialog / Dropdown / use_effect / use_viewmodel 关键路径
- [ ] 更新 [project-differences.md](./project-differences.md) 「最后验证日期」
- [ ] 在 [api-verification-template.md](./api-verification-template.md) 中登记本次升级的核验记录

## 5. 文档同步

- [ ] 检查 [CLAUDE.md](../../CLAUDE.md) 中 Flet 版本引用
- [ ] 检查 [CONTRIBUTING.md](../../CONTRIBUTING.md) Flet V1 章节入口索引
- [ ] 检查 [v1-api-constraints.md](./v1-api-constraints.md) 中 API 约束
- [ ] 检查 [project-differences.md](./project-differences.md) 中项目分叉与高风险 API
- [ ] 更新 [project-differences.md](./project-differences.md) 「最后验证日期」

## 6. 官方文档链接

- Flet 官方文档：<https://docs.flet.dev/>
- Flet Changelog：<https://github.com/flet-dev/flet/blob/main/CHANGELOG.md>
- Flet GitHub 仓库：<https://github.com/flet-dev/flet>

> 通用 Flet v1 教程（路由、Services、存储、构建打包、移动/Web 适配、响应式布局、控件清单等）请直接查阅官方文档，本文件不再复制，避免与上游漂移。

