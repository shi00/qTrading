# ADR-0021: 动态列横评表的 AST 校验编译与 Excel 直出

- 状态：已接受（Accepted，2026-12-11 维护者验收）
- 验收证据：`AgentArtifactDelivery.export_custom_table` + `object_rows` 投影 + 成果区导出入口 + E3 覆盖确认落地，键规范化/整列类型/导出互斥均有测试（PR #2790）
- 日期：2026-12-09
- 决策人：架构维护者
- 关联：`reviews/pydantic-ai upgrade.md`（Phase 3 DynamicOutput 项）、`services/agent_service/dynamic_table.py`、`services/agent_service/delivery_render.py`、ADR-0017（版本单一来源）

## 背景与问题（Context）

方案原定叠加 pydantic-ai 2.79.0 的 `DynamicOutput`（PR #16098）来支撑「用户要求自定义列的多股横评表时，按需编译动态 Pydantic 表结构并直出 Excel」。已读锁定版本源码核实，官方 `DynamicOutput` 与当前架构存在三处硬冲突：

1. **运行上下文要求**：`DynamicOutput.before_run` / `prepare_output_tools` 强制 `_check_workspace`，要求运行 `workspace` 是本机可写的 `LocalWorkspace` 且对目标目录持有 `operator` 权限；叶 Agent 目前不向 `Agent.run(workspace=...)` 传工作区（仅 `Skills` 自建只读视图）。
2. **输出契约要求**：它通过 `placeholder_output_type()` 改写 Agent 的输出工具，要求把该占位槽加入 `output_type`；叶 Agent 输出契约为固定的 `LeafResearchReport`（`build_leaf_output_type`），直接替换会破坏既有成果结构化契约。
3. **安全与打包面**：它在进程内 `exec` 由 `datamodel-code-generator` 依据模型生成的 JSON Schema 产物，需新增 `datamodel-code-generator` 依赖；官方文档亦明确「in-process Python execution is not a sandbox」。

现有交付导出链路（`delivery_render.render_delivery` 的 `_render_xlsx`）已能把 `DeliveryField`（`record:pointer` + `value_type` + 文本）渲染为 xlsx，但它是固定 5 列的字段转储，**不是**「按用户自定义列组织的表」。对比面板（`research_comparison_panel` / `ComparisonLaneRow`）目前只做模型维度状态监控，没有「股票为行、自定义列为字段」的表数据源。

## 决策（Decision）

不采用官方 `DynamicOutput`，改为项目内实现一层**受约束的动态表编译与导出**服务（`services/agent_service/dynamic_table.py`）：

### 1. 列契约

- `TableColumn`：`key`（snake_case 标识符）、`label`（表头，可选）、`value_type`（白名单：`str/int/float/bool/date`）、`required`（是否必填）；
- `TableSpec`：类名 + 列集合。构造期校验：标识符合法（拒绝 Python 关键字、`_` 前缀、`model_` 前缀、数字/连字符开头）、键唯一、非空 label 不重复、列数 1..64。

### 2. 编译与 AST 校验

- 由 `TableSpec` 确定性生成极简 Python 源码（仅 `from pydantic import BaseModel` + 一个 `class <Name>(BaseModel)`，字段为 `AnnAssign`）；
- 编译前 `ast.parse` 后按**节点白名单**校验：只允许 `Module / ImportFrom(pydantic, BaseModel) / ClassDef / AnnAssign / Name / Constant / BinOp(BitOr) / Load / Store`；任何调用、属性访问、额外导入、lambda、下标、推导式等一律拒绝；类基类只能是 `BaseModel`，无装饰器；
- 白名单通过后才 `exec` 到受控命名空间得到 `type[BaseModel]`。因源码由白名单标识符确定性生成，`exec` 的输入面被压到最小，不引入代码生成器依赖。

### 3. 行校验与 Excel 直出

- `validate_table_rows`：逐行 `model_validate`，并对未知键显式拒绝（不静默丢弃）；必填缺失由 Pydantic 报错；
- 缺失可选字段保持 `None`（R21：不填 `0`/空串等业务合法值），导出时空单元格；
- `export_table_xlsx`：用 `openpyxl` 直接写表头（label 优先）与数据行，返回字节并可落盘；调用方在事件循环线程时须经 `ThreadPoolManager` 投递到 IO 池（R16）。

### 4. 与现有交付链路的关系

- 本模块只负责「自定义列 → 受校验的 Pydantic 表 → xlsx 字节」；不替换 `delivery_render` 的字段转储语义，也不改变叶 Agent 输出契约；
- 窄修订（2026-12-10，Phase 2B）：已接通 UI 触发点——成果保存载荷含 `output.object_rows` 时，观察层成果区出现「自定义列横评导出」入口；`AgentArtifactDelivery.export_custom_table` 按 `object_rows` 直接生成工作表（列键默认取全部出现键，缺失值保持空单元格，R21），目标已存在时沿用覆盖确认绑定 digest/volume/file 事实并以临时文件原子发布（E3）。数据来源限定为**已保存成果**，不引入新的研究动作，也不在 UI 侧重建事实。

## 后果（Consequences）

- 获得「自定义列动态表」的安全编译能力，无需 LocalWorkspace、无需进程内执行第三方生成代码、无新增重量级依赖；
- `exec` 面仍存在（由白名单 AST 与确定性源码收敛），代码注释与 ADR 如实声明「非沙箱」，禁止把外部不可信内容直接拼进类名/列名（构造期已拒绝）；
- 与官方 `DynamicOutput` 的 `manifest.json` 版本化、跨运行复用等能力不对齐；若未来确需跨运行持久化表结构，另立 ADR；
- 新增模块与单测，需按服务层最小验证子集纳入 CI。

## 备选方案（否决理由）

- **直接采用官方 `DynamicOutput`**：需为叶 Agent 引入可写 `LocalWorkspace`、改固定输出契约、新增 `datamodel-code-generator` 并允许进程内执行模型生成代码，安全与打包面过大，否决。
- **复用 `delivery_render._render_xlsx` 的固定 5 列转储**：无法表达用户自定义列，否决。
- **把动态表实现放进 UI 层**：AST 编译与校验属业务/安全逻辑，不属于表现层，且 UI 层不应承担 `exec` 语义，否决。
- **仅用 `pydantic.create_model` 不生成源码**：虽更安全，但不满足方案「受 AST 校验的动态 Pydantic 表结构」的显式要求，故仍采用「生成源码 + AST 白名单」并保持源码极简。
