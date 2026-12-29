# Flet MCP 使用规范

> 来源：AI 编程时使用 flet-mcp 验证 Flet API 的操作指南
> 配套：[CLAUDE.md §1.10 反幻觉护栏](../../CLAUDE.md#110-反幻觉护栏-ai-特有红线)、[v1-api-constraints.md](./v1-api-constraints.md)、[api-verification-template.md](./api-verification-template.md)
> 文档入口：[Flet 开发文档入口](./README.md)
> 触发条件：使用不熟悉的 Flet API / API 是否存在不确定 / V0→V1 迁移 / 版本升级 / 静默回归排查。
> Owner: UI 维护者
> 复核触发器: flet-mcp 包版本变化、Flet 依赖版本变化、MCP 配置变化

## 1. 文档定位

本文件是 **AI 使用 flet-mcp 的操作指南**，解决 CLAUDE.md §1.10「禁止臆造 API」红线在 Flet 场景的落地问题。

flet-mcp 是 Flet 0.86+ 官方提供的独立 PyPI 包（非 `flet` CLI 子命令），通过 MCP 协议向 AI 暴露**版本特定的 Flet API 权威信息**。服务器对象为 `flet_mcp:mcp`（FastMCP 实例，`mcp.name == "flet-mcp"`），经 `python -c "from flet_mcp import mcp; mcp.run()"` 启动（直接调用 FastMCP 实例的 `run()` 方法，默认 stdio transport）。flet-mcp 自带预构建的 `api.json`，**不依赖 flet 运行时安装即可查询 API**（对 CI/纯审查场景友好）。

与现有 Flet 文档的关系：
- `v1-api-constraints.md`：项目内的 API 约束清单（**项目契约**）
- `project-differences.md`：项目相对官方默认的分叉点（**项目分叉**）
- `api-verification-template.md`：API 核验记录模板（**历史沉淀**）
- **本文件**：AI 如何用 flet-mcp 验证 API（**操作指南**）

## 2. 何时使用 flet-mcp（触发条件）

**强制使用**（违反即触犯 §1.10 红线）：
- 使用任何不熟悉的 **Flet 原生 API** 前（如 `ft.use_state`、`ft.use_effect`、`ft.use_dialog`、`ft.use_ref` 等 `ft.*` 原生 hooks、控件或服务）
- 不确定某 Flet 原生 API 在当前锁定版本（见 `pyproject.toml`）是否存在、签名是否变化
- V0→V1 迁移时验证迁移目标 Flet 原生 API 的当前签名
- 涉及 flet_charts / flet-desktop 等子包 API
- 使用枚举值前验证成员是否存在（`enum_has_member`）

**推荐使用**：
- 编写 UI 契约测试时验证控件属性枚举值
- 排查「AttributeError / TypeError 静默失效」类问题时确认 API 行为
- Flet 版本升级后批量核验高风险 API
- 查找图标时用 `find_icon`（支持同义词，如 "user"→"account_circle"）

**无需使用（含禁止误路由项）**：
- **项目自建 hook 与本地 UI 封装**（如 [`ui/hooks.py`](../../ui/hooks.py) 的 `use_viewmodel`，非 `flet` 原生符号）：**禁止**向官方 `flet-mcp` 查询，更**禁止**将官方 `get_api` 返回的 `"not found"` 当作删除或替换项目 API 的依据；应改查本地实现与项目契约（见下方分流表）
- 已在 [`v1-api-constraints.md`](./v1-api-constraints.md) V0→V1 迁移表中记录（**仅限迁移旧代码场景**）、且核验证据的**观察版本与当前目标版本（`pyproject.toml` 锁定版本）一致**、**适用范围（控件/平台/调用方式）匹配**的 API——仅此情形可免重复查询；证据无法追溯到匹配目标版本的记录时按未核验处理，**旧版本的观察证据不免除当前版本的核验义务**，目标版本/平台/适用范围变化时必须重新核验（见 [api-verification-template.md](./api-verification-template.md) 的精确版本记录要求）
- 已在 `api-verification-template.md` 历史核验记录中沉淀、且记录的**观察版本与当前目标版本一致**且**适用范围（控件/平台/调用方式）匹配**的 API——仅此情形可免重复查询；**旧版本的观察证据不免除当前版本的核验义务**，目标版本不同或适用范围变化时必须重新核验（见 [api-verification-template.md](./api-verification-template.md) 的精确版本记录要求）
- 纯业务逻辑代码（不涉及 Flet API 调用）

**核验来源分流（Flet 原生符号 vs 项目自建符号）**：

| 符号类别 | 判定特征与代表符号 | 唯一权威核验来源 | 明确禁止与边界说明 |
|---------|-------------------|-----------------|-------------------|
| **Flet 原生 API** | 位于 `flet`（`ft.*`）、`flet_charts`、`flet_desktop` 等官方包命名空间（如 `ft.use_state`、`ft.use_effect`、`ft.use_dialog`、`ft.use_ref`、`ft.Dropdown`） | 匹配版本的 `flet-mcp`（`get_api` / `get_enum` / `enum_has_member`）或 `pyproject.toml` 锁定版本 Flet 源码，并受 [`v1-api-constraints.md`](./v1-api-constraints.md) 项目契约约束 | 禁止凭记忆臆造签名；项目契约优先于官方默认用法（如 `ft.use_effect` 统一使用显式 `cleanup=` 参数而非 setup 返回值） |
| **项目自建 hook / 封装** | 位于仓库本地模块（如 [`ui/hooks.py`](../../ui/hooks.py) 的 `use_viewmodel`，不在 `ft.*` 原生命名空间） | 本地实现（[`ui/hooks.py`](../../ui/hooks.py) 的 `use_viewmodel`）、MVVM 契约正本（[`docs/patterns/mvvm.md`](../patterns/mvvm.md)）、UI 约束（[`v1-api-constraints.md`](./v1-api-constraints.md)）及契约测试（[`tests/unit/ui/test_flet_0_86_v1_api_compat.py`](../../tests/unit/ui/test_flet_0_86_v1_api_compat.py) 的 `test_use_viewmodel_is_project_custom_not_flet_native` 与 `test_use_viewmodel_signature_factory_vm_dispose`） | **禁止**向官方 `flet-mcp` 查询项目自建符号，**禁止**将官方 `"not found"` 当作项目符号不存在或应删除的依据；但其内部调用的底层 Flet 原生 hooks（`ft.use_ref`、`ft.use_state`、`ft.use_effect`）仍按「Flet 原生 API」路由核验 |

## 3. 如何使用 flet-mcp

### 3.1 配置（需用户在 IDE 中手动创建）

在所用 IDE 的 MCP 配置位置写入以下内容：

```json
{
  "mcpServers": {
    "flet": {
      "command": "venv/Scripts/python.exe",
      "args": ["-c", "from flet_mcp import mcp; mcp.run()"]
    }
  }
}
```

**配置要点**：
- `command` 需指向本机 venv 内的 `python.exe`（Windows: `venv/Scripts/python.exe`；Linux/macOS: `venv/bin/python`），根据自己环境调整路径
- `flet-mcp` 版本必须与项目使用的 `flet` 版本对齐（项目用 `==` 锁定，见 `pyproject.toml`），需先执行 `pip install -e ".[dev]"` 安装

配置成功后 IDE 会显示 MCP server 已连接（通常为绿色图标）。IDE 本地 MCP 配置不入版本控制，需用户手动创建。

### 3.2 核心工具清单

| 工具 | 签名 | 用途 | 典型场景 |
|------|------|------|---------|
| `get_api` | `(name, member?, query?, format="text")` | 获取任意 Flet 原生符号 API 参考 | 不确定 `ft.use_dialog` 签名时；"not found" 在 api.json 完整收录前提下仅对 Flet 原生符号为否定（项目自建 hook 如 `use_viewmodel` 不在此列，见 [§2](#2-何时使用-flet-mcp触发条件)） |
| `list_controls` | `(category?, kind?, limit=50)` | 列出控件/服务 | 浏览可用控件 |
| `get_enum` | `(name)` | 获取枚举定义 | 查看枚举全部成员（小枚举） |
| `search_enum_members` | `(name, query, limit=10)` | 搜索枚举成员 | 在 Icons 大枚举中查找特定图标名 |
| `enum_has_member` | `(name, member)` | 检查枚举成员是否存在 | 使用 `Icons.ARROW_BACK` 前验证 |
| `find_icon` | `(query, family?, limit=10)` | 按概念搜索图标（同义词感知） | "delete"/"user" 等概念查找 |

**可选工具组**（经 `FLET_MCP_ENABLE_*=1` 环境变量启用）：
- EXAMPLES：`search_examples` / `get_example`（示例代码搜索）
- DOCS：`search_docs` / `get_doc`（官方文档搜索）
- CLI：`get_cli_help`（Flet CLI 帮助）

### 3.3 使用示例

**场景 1**：不确定 `ft.Dropdown` 在 V1 中是 `on_change` 还是 `on_select` 事件。

**错误做法**（违反 §1.10）：凭记忆写 `on_change=...`，运行期 TypeError 才发现。

**正确做法**：
1. 调用 flet-mcp `get_api(name="Dropdown")` 获取当前签名
2. 确认事件属性名为 `on_select`
3. 与 `v1-api-constraints.md` V0→V1 迁移表交叉验证
4. 编写代码 `ft.Dropdown(on_select=...)`

**场景 2**：使用 `ft.Icons.DELETE` 前验证存在性。

```
调用 enum_has_member(name="Icons", member="DELETE") → {"exists": true}
```

**场景 3**：查找「删除」语义图标但不确定具体名。

```
调用 find_icon(query="delete") → 返回 Icons.DELETE / Icons.DELETE_OUTLINE / Icons.REMOVE 等
```

**场景 4**：确认 1.2 的响应式/滚动表格 API 是否可用（`use_page_size` 的 selector 契约、`DataTable` 滚动属性集）。

```
调用 内部 API：ApiStore().module_exports('flet') 是否含 use_page_size
调用 内部 API：ApiStore().init_params('flet','DataTable') 是否含 scroll / min_content_width / fixed_top_rows / empty
```

两者均为 True 时，才可按下述契约写代码：`ft.use_page_size(lambda size: size.width < 600)` 的 selector **必须返回离散值**（布尔/档位），且滚动 `ft.DataTable` 必须处于有界高度容器（见 [upgrade-checklist.md §1](./upgrade-checklist.md)）。

### 3.4 与项目契约的优先级

flet-mcp 返回的是 **api.json 中版本特定的 Flet 官方 API 信息**（构建时快照，非运行时反射，仅覆盖 Flet 官方包符号；[`ui/hooks.py`](../../ui/hooks.py) 的 `use_viewmodel` 等项目自建 hook 不在 `api.json` 收录范围内，其核验来源分流见 [§2](#2-何时使用-flet-mcp触发条件)），项目契约（`v1-api-constraints.md` / `project-differences.md`）可能在此基础上进一步约束用法（如 `ft.use_effect` 统一用显式 `cleanup=` 参数而非 setup 返回值）。**项目契约优先**，flet-mcp 用于验证 Flet 原生 API 存在性与签名，不用于覆盖项目契约。

**Flet API 核验主题内优先级**（主题正本，见 [CLAUDE.md](../../CLAUDE.md) §1「文档权威性（按主题正本）」）：
1. CLAUDE.md 红线（§3）
2. `v1-api-constraints.md` 项目契约（及 [`docs/patterns/mvvm.md`](../patterns/mvvm.md) MVVM 桥接契约）
3. `project-differences.md` 项目分叉
4. flet-mcp 返回的官方行为（仅限 Flet 原生符号）

### 3.5 `get_api` 返回格式说明

默认 `format="text"`（紧凑文本）：
- `?` 后缀表示可选属性
- `async ` 前缀表示须 await（调用事件处理器须为 `async def`）
- `package: <name>` 行表示该类位于独立 pip 包（需加入依赖才能 import）

`format="json"` 返回结构化字典（程序化消费用）。

### 3.6 内省工具（模块 / 类 / 枚举级存在性核验）

§3.2 的六个 MCP 工具以**单个符号**为中心（`get_api` 返回某符号的完整参考）。此外 `flet_mcp.api_store.ApiStore` 还提供四个**进程内内省方法**，以**模块 / 类 / 枚举**为中心回答「该模块导出什么、构造器接受哪些参数、哪些属性可设置、枚举有哪些成员」，用于 CLAUDE.md §1.10「禁止臆造 API」中 MCP 工具不便直接回答的结构性核验。

> **重要边界**：这四项**不是 MCP 工具**（当前 flet-mcp 经 MCP 协议暴露的工具仍为 §3.2 所列六项），只能在锁定版本的 Python 环境内直接调用 `ApiStore` 方法（与 §6 的 `ApiStore.get(...)` 同款方式）。它们与 `get_api` 同源（同一 `api.json` 快照）。

| 方法 | 签名 | 回答的问题 | 拦截的臆造类型 |
|------|------|-----------|---------------|
| `module_exports` | `(module) -> frozenset[str] \| None` | 模块（`flet` / `flet.canvas` / `flet_charts` …）导出的全部公开名（含子模块） | 写出该模块并不导出的 `ft.SomeWidget`，或误以为符号在本模块而非其他子包 |
| `init_params` | `(module, cls) -> frozenset[str] \| None` | `module.cls(...)` 接受的关键字参数；返回 `None` 表示还接受 `**kwargs` 或并非 `module` 导出的类 | 构造参数名臆造（如误传不存在的参数），运行期静默失效 |
| `settable_attrs` | `(module, cls) -> frozenset[str] \| None` | 控件 dataclass「赋值会生效」的属性：构造关键字 + `init=False` 字段 + 可写属性；非 dataclass 返回 `None` | 把「只能构造时传」的字段当可写属性在运行期赋值 |
| `module_enum_members` | `(module, enum) -> frozenset[str] \| None` | 枚举 `module.enum` 的成员名（含 `Icons` / `CupertinoIcons` 等图标集） | 臆造枚举成员（大枚举仍优先用 `search_enum_members` 按概念检索） |

**调用方式**（示例，实测于当前锁定版本）：

```python
python -c "from flet_mcp.api_store import ApiStore; s=ApiStore(); p=s.init_params('flet','DataTable') or set(); print('DataTable' in (s.module_exports('flet') or set())); print(sorted({'scroll','min_content_width','fixed_top_rows','build_rows_on_demand','empty'} - p) or 'all-present'); print('build_rows_on_demand' in (s.settable_attrs('flet','DataTable') or set()))"
# 输出: True / all-present / True
```

**与 §3.2 的分工**：`get_api` 回答「这个符号长什么样」（事件、方法、docstring）；四个内省方法回答「这个模块/类/枚举有没有这个名/参数/属性」。二者结论冲突时以 `get_api` 的完整条目为准，并按 §4 回写 `api-verification-template.md`。

**边界**：同 §2 分流表，这些方法只覆盖 Flet 官方包符号。项目自建 hook（如 [`ui/hooks.py`](../../ui/hooks.py) 的 `use_viewmodel`）不在 `exports` 记录中，`module_exports` 返回 `None` **不**意味着该符号应删除，仍须查本地实现与项目契约。

## 4. 验证记录沉淀

通过 flet-mcp 验证的 API，若属于以下情况，应按 [`api-verification-template.md`](./api-verification-template.md) 模板沉淀记录：
- 验证结果与项目契约不一致（需更新契约）
- 验证结果与先前记录冲突（需更新历史记录）
- Flet 版本升级后的批量核验

## 5. 故障排查

| 现象 | 原因 | 解决 |
|------|------|------|
| AI 调用 flet-mcp 报「command not found」 | venv 中未装 flet-mcp | `pip install -e ".[dev]"` 安装 dev 依赖 |
| `python -c "from flet_mcp import mcp; mcp.run()"` 报 ModuleNotFoundError | venv 中未装 flet-mcp | 同上 |
| AI 未自动加载 MCP server | IDE 的 MCP 配置未创建或路径/格式错误 | 按 §3.1 在所用 IDE 中手动创建 MCP 配置；重启 IDE；IDE 本地配置不入版本控制需手动维护 |
| worktree 内 python.exe 不存在 | worktree 未与主工作区共享 venv | 在该 worktree 内 `pip install -e ".[dev]"`，或改用主工作区 venv 绝对路径 |
| `get_api` 返回 "not found" | 误查项目自建符号（如 `use_viewmodel`），或 API 名错误，或当前版本已删除该 Flet 原生 API，或 flet-mcp 与 flet 版本漂移 | 先按 [§2 分流表](#2-何时使用-flet-mcp触发条件) 确认是否为项目自建 hook/封装（若是则改查本地实现 [`ui/hooks.py`](../../ui/hooks.py) 与项目契约，**严禁**将 `"not found"` 当作删除项目 API 的依据）；若确系 Flet 原生符号，检查拼写、确认 flet-mcp 与 flet 主包对齐（见 §1），确认已删除时按 V0→V1 迁移表寻找替代 |
| flet-mcp 工具与 flet 版本不匹配 | flet-mcp 包版本与 flet 主包版本差距过大 | 项目用 `==` 锁定 flet-mcp 与 flet 主包同步升级（版本见 `pyproject.toml`）；升级 flet 时必须同步升级 flet-mcp |
| flet 升级时 flet-mcp 无对应版本 | flet-mcp 滞后发布或停维 | 临时改用 flet-mcp 已有最高版本 + 在 `api-verification-template.md` 记录已知偏差；或暂缓 flet 升级并在 `docs/debt/known-technical-debt.md` 登记 |
| Linux 环境下 `python.exe` 不存在 | 路径平台差异 | Linux 路径为 `venv/bin/python`，需按 OS 调整 MCP 配置 |

## 6. 验证记录

本节记录 flet-mcp 工具签名与文档描述一致性的 smoke test 证据，作为 §3.2 工具清单与 §3.3 场景示例的可信度依据。

**当前目标版本**：flet-mcp 与 flet 主包锁步（`pyproject.toml` 中主包与 MCP 包以 `==` 同版本锁定，本机 `pip list` 实测各包一致；具体版本号以 `pyproject.toml` 为准）

**最近一次验证**：2026-12-28（flet / flet-mcp 的精确观察版本见 [api-verification-template.md](./api-verification-template.md) 的 2026-12-28 1.1 → 1.2 升级核验记录，该记录为同批次实测证据；fastmcp 为间接依赖未显式锁定）

**验证命令与结果**：

```python
# 1. 服务器对象可加载
venv/Scripts/python.exe -c "from flet_mcp import mcp; print(mcp.name)"
# 输出: flet-mcp

# 2. get_api 查询 Dropdown 的 on_select 事件（验证 §3.3 场景 1）
venv/Scripts/python.exe -c "from flet_mcp.api_store import ApiStore; store = ApiStore(); import json; print(json.dumps(store.get('Dropdown', query='on_select'), ensure_ascii=False, indent=2))"
# 输出（关键字段）:
# {
#   "name": "Dropdown",
#   "package": "flet",
#   "events": [
#     {
#       "name": "on_select",
#       "type": "Optional[ControlEventHandler[Dropdown]]",
#       "docstring": "Called when the selected item of this dropdown has changed."
#     }
#   ]
# }

# 3. enum_has_member 等价查询（验证 §3.3 场景 2）
venv/Scripts/python.exe -c "from flet_mcp.api_store import ApiStore; store = ApiStore(); print('Icons.DELETE:', 'DELETE' in store.enum_member_names('Icons')); print('Icons.ARROW_BACK:', 'ARROW_BACK' in store.enum_member_names('Icons'))"
# 输出:
# Icons.DELETE: True
# Icons.ARROW_BACK: True

# 4. 启动命令验证（验证 §3.1 启动命令能启动 stdio server）
#    进程应持续运行等待 stdin 输入（Ctrl+C 退出），不报错即通过
venv/Scripts/python.exe -c "from flet_mcp import mcp; mcp.run()"
# 预期：进程启动后阻塞等待 stdin 输入，不报错即通过（Ctrl+C 退出）
```

**结论**：§3.2 工具清单签名准确，§3.3 场景 1/2 示例返回值与文档描述一致。§3.1 启动命令 `python -c "from flet_mcp import mcp; mcp.run()"` 验证可用（2026-07-24 补充；2026-09-19 于 flet/flet-mcp 1.0 实际锁定版本下复验通过：服务器 `mcp.name == flet-mcp` 可加载、`Dropdown.on_select` 事件存在、`Icons.DELETE/ARROW_BACK` 成员存在；2026-09-23 于 flet/flet-mcp 最新锁定版本（见 `pyproject.toml`，1.0 系列 patch）下复验通过：`mcp.name == flet-mcp`、`ApiStore.get('Dropdown')` 的 events 含 `on_select`、`enum_has_member(Icons.DELETE/ARROW_BACK)` 均 True，patch 升级无 API 漂移；2026-10-29 于 flet/flet-mcp 1.0 系列下一 patch 版本（升级批次 D6.3，版本见 `pyproject.toml`）下复验通过：`mcp.name == flet-mcp`、`ApiStore.get('Dropdown', query='on_select')` 的 events 仅含 `on_select`、`enum_member_names('Icons')` 含 `DELETE`/`ARROW_BACK`，工具签名与本节描述一致；2026-11-29 于 flet/flet-mcp 1.1 系列 patch 版本（版本以 `pyproject.toml` 为准）下复验通过：`mcp.name == flet-mcp`、`ApiStore.get('Dropdown', query='on_select')` 的 events 仅含 `on_select`、`enum_member_names('Icons')` 含 `DELETE`/`ARROW_BACK`，工具签名与本节描述一致；2026-12-28 于 flet/flet-mcp 1.2 系列（版本以 `pyproject.toml` 为准）下复验通过：`mcp.name == flet-mcp`、`ApiStore.module_exports('flet')` 含 `DataTable` 且**不含** `DataTable2`（独立包 `flet-datatable2` 已弃用移除）、`ApiStore.init_params('flet','DataTable')` 含 `scroll` / `min_content_width` / `data_row_min_height` / `data_row_max_height` / `fixed_top_rows` / `build_rows_on_demand` / `fixed_left_columns`（§3.6 内省方法可用性同批复验），工具签名与本节描述一致）。

**复验触发器**：flet-mcp 包版本变化 / flet 主包版本变化 / fastmcp 版本变化（间接依赖，未显式锁定）/ mcp-usage.md §3.1、§3.2、§3.3、§3.6 或 §5 修改时，应按上述命令重新执行 smoke test 并更新本节记录。
