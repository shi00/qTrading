# 已知架构技术债 (Known Technical Debt)

> 来源：从 CONTRIBUTING.md §已知架构技术债 迁移。CONTRIBUTING.md 原章节替换为指向本文的链接。

> Owner: 架构维护者
> 复核触发器: 排查深层问题 / upgrade 触发条件评估 / 红线违规频发 / 重构任务启动时

项目开发演进过程中产生了一些需要明确跟踪的技术债与设计限制，请在排查深层问题时参考。已解决事项（Windows 测试事件循环泄露、V0 兼容垫片删除、声明式迁移收官等）不再列入本表，仅在相关章节的活动规范中标注当前允许/禁止形态。


## 分级标准

> 级别用于回答「这条债现在到期了吗」——分级只看**影响面**，不看修复工作量。取值 P2 / P3（严重度词表对齐 [review-policy.yaml](../reviews/review-policy.yaml)：P2 重要 / P3 一般）。

| 级别 | 判定标准（影响面） | 覆盖维度 |
|------|--------------------|----------|
| **P2** | 不修复会让**用户看到的选股/回测结论、查询数据或安全/隐私边界出错**，且错误安静发生（不主动报错） | 结论可信度 / 数据正确性 / 数据完整性 / 隐私安全 |
| **P3** | 不修复**不影响当前产品结论正确性**，但会抬高维护成本或降低使用/开发体验 | 可维护性 / 一致性 / 性能余量 / 可访问性 / CI 稳定性 / 开发效率 |

> **upgrade 触发条件可判定约定**：触发条件必须含**可观测信号**（再次出现同类缺陷 / 量化阈值 / 依赖或版本事件 / 明确期限）。「等 X 重构时」类机会型描述**不得单独**作为触发条件，须附一条客观信号；确无客观信号的条目移入「已接受的权衡」章节。

> **结案条件与归属约定**：① 债目按归属（业务级全局 / 局部（单文件或单组件）/ locale（i18n））**逐状态定义结案条件**——局部条目的验收与 upgrade 只约束其登记的文件/组件，**不得解读为全局要求**（如某条目的「10 个业务态 use_state 迁移」仅指其登记文件，不构成 ui 层 use_state 归零/全迁 VM 的全局义务）；② 同一条债目含多个相互独立子项时（如「风险提示交付」与「加密能力」），各子项**分别记录状态、分别结案**，任一子项交付不等于整条债目关闭，残余子项保持显式未完成；③ 修复实现优先复用仓库**现成类型**（如 `ui/viewmodels/model_connections_view_model.py` 的 `ModelConnectionDraft`），不得为结案新造无调用方的草稿类，现成类型与目标终态分开记录；④ 已登记 R5 例外的条目，**标题标注当前例外状态**（EX-0017 / EX-0018，见 [exceptions.yml](../governance/exceptions.yml)），例外失效或移除即回到未结案状态。

> **结论可信度边界类条目不占本索引**：`DAT-07` / `DAT-08③`（回测不可复现 / 存量污染）为「无计划升级（文档化决策）」的已接受权衡；`DAT-08②`（行业快照前视）已随迁移 0020 与 `screener_dao` as-of 查询**解决**，仅残余「历史深度受 Tushare `index_member_all` 覆盖范围限制」。产品含义已迁入 [backtest-correctness.md](../patterns/backtest-correctness.md)「已知限制」，决策记录见本文件「已接受的权衡」章节；回测路径 `BT-05` 亦在该正本「已知限制」登记（其代码欠债条目仍在本索引，见 `P2-BT05-QualityGate-Bypass`）。

## 技术债索引

> 本索引用于「先扫索引再选读」：每行对应用一条完整债目（见下方分节三级标题）。级别见上「分级标准」；upgrade 触发条件摘录自该条目的「期望的最终解法」。

| ID | 一句话 | 级别 | upgrade 触发条件 |
|----|--------|------|------------------|
| P2-AgentCleanup-Residual-Risks | 清理后命令/轮次/执行摘要重放统一降级为 `INPUT_CONFLICT`、孤儿 `agent_body_payload` 行不回收、运行库引擎的 `is_disposed` 守卫语义失效、原生清理准入/预检的权威事实与逐 ID 核验提供器未装配（I81 已改契约：不再接受调用方布尔，unknown 交付阻断已入准入） | P2 | ① 需区分清理后幂等与异输入重放；② 清理后磁盘计量出现偏差；③ 运行库 handle 接入清理链路；④ 原生清理执行器接入生产装配 |
| P3-ExcStrategies-NoteLazy-Classify | strategies/ 层 except Exception 已标记 NOTE(lazy)（ceiling 动态化），待评估统一走 classify\_error | P3 | ① 策略层再次出现未分类 `except Exception` 的新实例时；② 或策略层异常处理被独立重构时 |
| P3-ExcUtils-NoteLazy-Classify | utils/ 层 except Exception 已标记 NOTE(lazy)，待评估统一走 classify\_error | P3 | ① utils 层再次出现未分类 `except Exception` 的新实例时；② 或 utils 层异常处理被统一改造时 |
| P3-RedlineAuto-Coverage-Partial | 红线自动化覆盖部分实现（R1/R4/R9/R12/R13/R14/R15 已落地；R20/R21/R24 为报告模式（warning 不阻断），R22/R23 为阻断式检查，五者均为部分自动化；R16 部分落地，事件处理器内同步 IO 暂缓） | P3 | ① pre-commit / CI 检出红线违规新实例时；② 或事件处理器识别逻辑（use\_viewmodel 工厂体 + Flet 事件回调精确 AST 定位）出现误报案例时 |
| P3-Rust-Coverage-D38 | Rust sidecar 行覆盖率 run.rs 25.50% 未达目标 85%（D38，maint.rs/pgbin.rs 已达标） | P3 | ① `cargo llvm-cov` 实测回归（run.rs 覆盖率下降或门禁失败）时；② 或 run.rs supervisor 可测路径被独立重构时 |
| P2-Fi25-Rust-Injection-Missing | 失败注入场景 #25（数据页 checksum 错误）缺 Rust 集成测试 | P2 | ① sidecar 引入运行期 postgres 日志监控需求时；② 或数据页损坏问题在生产环境报告时 |
| P3-App-SyncFunctions-In-Async-Bootstrap | `initialize_services` 中同步函数（preload\_aliases/validate\_failover/validate\_strategy\_tier）阻塞事件循环（合理设计决策） | P3 | ① 这些函数引入网络/磁盘 IO；② 或启动期 UI 响应延迟被用户感知时 |
| P3-M4-DbMigrator-OrphanHeal-SingleChain-Assumption | 孤儿/多行 `alembic_version` 已改为 fail-closed，拒绝自动 stamp（恢复脚本后再评估） | P3 | 恢复缺失迁移脚本后重新评估；或引入 Alembic 多分支（Multiple Heads）时 |
| P3-M4-AppStateService-BroadExcept | `app_state_service.py:21,38,63` broad except 未接入 classify\_error（合理降级，一致性建议） | P3 | ① app state 升级为关键路径时；② 或该文件再次出现未分类 broad except 的新实例时 |
| P3-M6-NewsFetcher-Lazy-ProxyManager-Import | `news_fetcher.py:618/:785/:951` 三处函数内部 import ProxyManager（合理避免循环依赖，建议保留） | P3 | ① `proxy_manager.py` 循环依赖被解除时；② 或该文件再次出现函数内 import 的新实例时 |
| P3-Windows-Unit-Test-Timeout-Tight | Windows 单测 step `timeout-minutes` 余量不足（main 成功 run 13 分 41 秒 / 原 15 分钟 = 91% 占用） | P3 | ① Windows 单测实际运行时间 ≥ 18 分钟（90% 占用 20 分钟 timeout）；② 或连续 3 次 PR 触发 Windows 单测超时；③ 或单测总数增长 ≥ 20%（如新增 2000 个测试） |
| P3-M9-NewsSubscription-EngineDisposed-Swallowed | #M9-010 R5: news\_subscription\_service.py L520/752/1059 EngineDisposedError 吞没（当前状态：已登记 R5 例外 EX-0017） | P3 | ① R5 红线适用范围扩展至应用服务层轮询循环时；② 或该文件再次出现 EngineDisposedError 吞没的新实例时 |
| P3-M9-Backtest-EngineDisposed-Warning-Return | #M9-011 R5: backtest\_service.py L132-158 EngineDisposedError 被捕获返回带警告结果（当前状态：已登记 R5 例外 EX-0018） | P3 | ① R5 红线适用范围扩展至回测持久化路径时；② 或该文件再次出现 system 级异常不 raise 的新实例时 |
| P3-CON04-Subprocess-Cancel | review02 CON-04：subprocess 不可取消长任务停机交互——terminate 仅终止 sidecar 包装 / dump 中断残留不自动清理 / restore 拒绝取消 / run\_async 无可中断变体 | P3 | ① 用户报告停机后 `.partial` 残留或孤儿 pg\_dump 占用磁盘/连接；② restore 取消成为产品需求；③ ThreadPoolManager 重构时 |
| P3-M11-StartupViews-HomeViewModel-Static-Call | #M11-002 MVVM 边界：startup\_views.py View 直接调用 HomeViewModel 静态方法 | P3 | ① 启动流程或 news alert 监听机制被独立重构时；② 或 ui 层再次出现 View 直调 VM 静态方法的新实例时 |
| P3-M12-StockDetailDialog-View-Holds-Page-DataProcessor | #M12-014 MVVM 边界：stock\_detail\_dialog.py View 直接持有 page/data\_processor 引用 | P3 | ① 该文件再次出现 View 越界持有 page/data\_processor 的新实例时；② 或 ui 层 MVVM 迁移完成（`ui/views` 与 `ui/components` 下无 View 直接持有 page/data\_processor）时 |
| P3-M12-BacktestConfigPanel-No-VM | #M12-015 MVVM 边界：backtest\_config\_panel.py 10 个业务态 use\_state 未建 VM（共 13 个，另 1 locale 订阅 + 2 局部 UI 显隐不迁移） | P3 | ① 该文件再次出现业务态 `use_state` 未建 VM 的新实例时；② 或 ui 层 MVVM 迁移完成时；③ 或该组件新增 IO/持久化/校验编排等业务职责时 |
| P3-M12-Views-Import-Complexity-High | #M12-019 可维护性：screener\_view\.py (35 import) / data\_view\.py (24 import) 导入复杂度过高 | P3 | ① 任一 View 文件 import 数 > 40 时；② 或该文件因其他任务被修改且 import 数继续增长时 |
| P3-M12-Views-Get-DataProcessor-Cross-Layer | #M12-025 MVVM 边界：data\_source\_tab.py View 经 VM 获取 data\_processor 传子组件（data\_view.py 已解决） | P3 | ① `ui/views` 或 `ui/components` 下再次出现 View 获取 data\_processor 传子组件的新实例时；② 或 ui 层 MVVM 迁移完成时 |
| P3-PR3-TextButton-Interactive-Unverified | PR-3 对抗性检视 M3：ft.TextButton + AnchorKind.INTERACTIVE 的 CanvasKit 行为未验证 | P3 | ① 新增使用 `click_skip` 的测试时；② 或 `ft.TextButton` 升级时 |
| P3-PR513-VersionCache-No-Prod-Invalidation | PR #513 检视：`_version_cache` 生产期不主动失效（合理设计，供未来评估） | P3 | ① 应用引入运行期 sidecar 升级/替换流程时；② 或 EmbeddedPostgresService 支持热切换时 |
| P3-DataExplorer-SyncEngine-Unification | DataExplorer 同步引擎游离于统一连接管理（举一反三登记，本期不实施） | P3 | ① DataExplorer 再次出现连接错口/引擎缓存跨模式复用问题；② 或统一连接管理重构时 |
| P3-UX06-Startup-SLA-E2E-Gap | 冷启动到导航可交互的端到端 SLA 未实测（UX-06 以 proxy 构成基线替代，如实记录缺位） | P3 | ① 真实端到端测量 > 8s（SLA 超阈）时触发 visited\_tabs 顶层推广（`test_consumes_all_seven_subviews_in_stack` 改写 + #438 范式推广）；② 或启动流程重构时 |
| P3-B12-Screener-Formatting-Logic-in-VM | #B12-2 review02 B12 第 2 步：格式化逻辑下沉 VM（`_format_cell_value`/`_COLUMN_WIDTHS`/`_HIDDEN_COLS` 从 View 迁到 VM） | P3 | ① report04 D9（AI 流式更新重建机制重构）合并时；② 或 `screener_view` 再次因格式化逻辑内联出现缺陷时 |
| P2-BT05-QualityGate-Bypass | 回测路径 _BacktestQualityProxy 硬编码 GOLD 绕过数据质量门控（review03 BT-05 第一步显式化；区间覆盖缺口评估已实现，区间质量等级映射待设计） | P2 | ① 回测结论被证伪且根因为数据质量未达策略声明等级时；② 或残余第二步实施（区间缺口/异常值/未复权段映射为质量等级并与 `required_quality_tier` 比较接入回测路径）时 |
| P3-TA-OSS05-DualImpl | 技术指标 pandas 薄委托层与 Polars 表达式正本的 OSS-05 等价性结论（等价域与镜像分叉）仅由测试断言守护，测试重构后决策依据将失传（原著 reviews/ 已丢失） | P3 | ① 技术指标测试文件（`test_technical_analysis_equivalence.py`）被重构或拆分时；② 或双实现面再次扩散（pandas 入口出现独立算法、或新增未经等价性断言覆盖的指标分支）时；③ 或指标语义变更时 |
| P3-N54-Model-File-Trust-Boundary | 情绪模型文件（GGUF/head.npz）加载期仅轻量校验（GGUF 4 字节魔数 / head 结构与数值），不构成对文件内容的信任，来源由用户自担 | P3 | ① App 引入模型下载/分发渠道（文件来源不再由用户自备）时；② 或 GGUF/head 解析器漏洞（如 llama.cpp/np.load CVE）公开披露时；③ 或安全审计要求文件内容级校验（哈希白名单/签名）时 |
| P3-RedlineAuto-Grimp-Namespace-Blindspot | import-linter/grimp 不建模命名空间包（`data/sync/` 无 `__init__.py`），指向该子包的 R1 违规处于门禁盲区（UTILS-A-01 实证） | P3 | ① grimp/import-linter 升级或补 `data/sync/__init__.py` 等建模手段使契约开始实际拦截时；② 或再次出现指向 `data.sync.*` 的未登记跨层 lazy import 新实例时 |
| P3-REV03-Dao-MaxRows | review03 C4：`_read_db`/`_read_db_select` 已提供 max_rows 安全阀，但多数全表扫描调用点未显式设置，数据增长后可能一次性载入全量 | P3 | ① `data/persistence/daos/` 再次新增未显式传 max_rows 的全表扫描调用点时；② 或出现因全量载入导致的内存/超时故障报告时；③ 或数据访问层重构时 |
| P3-REV03-ScreeningHistory-SQLCore | review03 C7：screener_dao 的 screening_history 查询已消除 f-string 拼列名/ORDER BY（选股 SQL 静态模板化），但 `get_history_tree`/`get_pending_predictions` 等仍为 raw SQL，待迁移 SQLAlchemy Core | P3 | ① `data/persistence/daos/` 再次出现 f-string 拼列名/ORDER BY 的新实例时；② 或 screening_history 查询被改造/扩展时 |
| P2-REV06-External-SchemaValidation | review06 F9：外部数据（Tushare/Akshare）入库前缺行级 schema 校验，脏数据可静默影响选股决策 | P2 | ① 外部数据脏数据导致选股/回测结论异常的事故报告时；② 或新增外部数据源接入取数→入库链时（新链路必须配套校验） |
| P3-REV06-Retry-CircuitBreaker | review06 F10：重试上限可配（默认 3）且已带退避/自适应降速，但缺跨调用连续失败短路计数，外部服务故障期仍可能多 API 独立重试放大压力 | P3 | ① 外部服务（Tushare/Akshare）故障期间出现限流/封禁或请求风暴告警日志时；② 或外部调用链新增高频重试点时 |
| P2-REV06-PromptGuard-StructuredBoundary | review06 F12：prompt 注入防御已落地结构化边界（不可信声明 + 平级容器隔离 + 尖括号中和，SEC-001/D5-2），剩余缺口为选股分析输出侧跨数据交叉校验（新闻风险场景已有引用子串校验；ADR-0008 执行权边界为兜底补偿控制） | P2 | ① 出现注入成功绕过 prompt_guard 的实例时；② 或新增外部文本进入 LLM 上下文的链路时 |
| P2-REV06-Backup-Encryption | review06 F19：数据库备份文件未加密，UI 缺「勿放共享目录」提示与可选加密备份 | P2 | ① 用户报告备份文件外泄或被第三方读取时；② 或备份功能被重构/导出链路扩展（如云同步）时 |
| P3-REV08-Akshare-Fallback | review08 C1：Tushare 积分不足直接 skip 功能，akshare 免费同类接口（涨跌停池/龙虎榜/两融/北向/个股资金流）闲置未用；报告已深化为「补足而非替换」，需 ADR 定夺 | P3 | ① 用户报告 Tushare 积分不足导致功能缺失时；② 或前置条件满足（P2-REV06-External-SchemaValidation 关闭 + 候选接口联网可用性验证 + D3 结论）时；③ 或数据源接入架构调整时 |
| P3-Deps-PandasStubs-Lag | pandas 长期锁定 `<3.1`：pandas-stubs 最新 3.0.5.260914 未覆盖 pandas 3.1.0 类型面，升级会造成 stubs 与运行时版本错位 | P3 | ① pandas-stubs 发布 3.1.x（或覆盖 pandas 3.1 类型面的版本）时；② 或 pyright 在 pandas 3.1 上出现必须升级 stubs 才能消除的错误时 |
| P3-Polars-Streaming-Order-Semantics | Polars 2.x 流式默认与严格化把错误从「显式异常」变为「结果不同」；行序仅在显式 `maintain_order` 处保证，当前靠各 lazy 管线末步显式 sort 兜底 | P3 | ① 新增 lazy 管线未在末步显式 sort，或新增依赖行序的断言/导出时；② 或 Polars 大版本升级再次调整流式/行序语义时；③ 或出现顺序相关的 Golden / 单测偶发不一致时 |
| P3-Sidecar-macOS26-SDK-Constraint | theseus 的 PG 16.15.0 macOS 归档构建于 macOS 26.0 SDK、引用 `_strchrnul`，仅 macOS 26+ 可运行；sidecar release workflow 的 macOS job 依赖 `macos-26` runner | P3 | ① sidecar release workflow 触发且 macOS 构建/运行失败时；② 或需支持 macOS 26 以下版本时；③ 或 GitHub Actions `macos-26` 镜像变更时 |
| P3-E2E-MockAssets-Provenance-Blocked | E2E 离线资产（`tests/e2e/mock_assets`，138 文件：117 woff2 / 18 canvaskit / 1 manifest.json / LICENSE / NOTICE）来源链部分闭合（manifest 已落 flet_web 版本、engineRevision、canvaskit 逐文件摘要与来源），字体分片上游许可文本与逐文件摘要仍 blocked | P3 | ① 新增/替换 mock_assets 资产时；② 或 Flet/CanvasKit 升级导致 engineRevision 变化时；③ 或合规审计启动时 |
| P2-AgentDelivery-Residual-Facts | Agent 交付残留在事实层不可定位/不可区分：终态 manifest 不含暂存路径、回执无残留字段；`publish_claimed` 后可确证失败不持久化 `error_code`；`unknown` 落库失败未转译；XLSX 坏 XML 与非法控制字符未映射为回执；`_read_complete` 无页数上限；无文件 ID 卷整体拒绝交付 | P2 | ① F-02/F-05 交付 UI 接线时须补「残留/未确证」可视字段；② 或出现用户报告「文件可能已保存」但无法核对原因时；③ 或交付接入非 NTFS/ReFS 目标卷时 |
| P2-AgentMCP-Residual-Risks | 共享 MCP 残余：HTTP/SSE 仅完成传输构造、未做真实往返实证；stdio 超限不保证以 `MCPBudgetExceeded` 原类型抵达调用方（诊断记录 `inbound_limit:<family>`）；`retention_bytes` 已接入计量但无释放/留存生命周期；remote 传输 `trust_limited` 须由 UI 如实标注 | P2 | ① E-02-5 剩余条目（HTTP/SSE 实证、retention 留存归属）在 F-04 接线前逐条收敛；② 或出现 remote 结果被呈现为「已验证」/留存累计误判超限时 |
| P3-AgentSource-Residual-Risks | E-01 残余：`_json_safe` 将 NaN→null/Decimal→字符串后求摘要（理论上与 None 同摘要） | P3 | 扩到新解析格式需复用 `_json_safe` 摘要时先补类型标签，或出现摘要碰撞事故时 |
| P3-AgentDelivery-Resume-NotImplemented | Agent 交付中断后的续接与残留清理未实现：中断后沿原 manifest 续接、认领前后目标身份/摘要查回与补存成功回执（HANDOFF §10.2 L581-583）、按成果维度查原 `unknown`、unknown/取消后残留清理 | P3 | ① 交付 UI（F-05）上线前须至少支持「按 `read_delivery` 查回 + 明确重导为新的 delivery」；② 或出现中断后用户重复导出/覆盖旧目标的事故时 |
| P3-AgentSearch-IndexPlan | 历史搜索/指纹在真实数据量下的执行计划与延迟未经隔离 PG 实测，GIN 表达式索引（`to_tsvector('simple')`）与 `ILIKE` 查询的匹配方式未验证 | P3 | 验收阶段以获准隔离 PG 在 D10 规模（1000 主会话/10 万公开消息/单会话 1 万条）实测计划/延迟/峰值，P95 超 2 秒或未走索引即升级 |
| P3-AgentSkill-VersionReadNoRehash | 已发布 Skill 版本的幂等匹配只比对 `.skill-manifest.json` 与入站 inspection，受管读取/服务侧不重算 digest（当前无正式 Harness loader 接入执行链） | P3 | ① 正式 Harness loader 接入执行链前；② 或出现已发布版本目录被就地篡改/链接替换的报告时 |
| P3-AgentResearchBoundary-Unwired | `ResearchAdmissionGuard`（原 `ResearchBoundary`）已接入叶 Agent（模型请求前）与 MCP 派发（授权冻结来源事实摘要、派发前新鲜重核、禁用源零派发）；剩余缺口为决定表无 schema/审核范围/边界摘要列，`DaoToolGrantPort` 仅能比对参数摘要，其余摘要不参与持久化 claim 比对 | P3 | ① 出现重启/跨进程后旧决定配合已变更边界仍被派发的实例时；② 或决定表新增摘要列迁移时 |
| P3-AgentSkill-InvocationFlags-Unwired | `SKILL.md` 的 `disable-model-invocation`/`user-invocable` 已解析进 `SkillManifest`，但全仓无消费方；原文件保版可重读 | P3 | ① 正式 Harness loader/技能选择器接入时；② 或出现禁用的 Skill 被模型自动调用的实例时 |
| P3-AgentAttachment-CsvHeader-AppConfirm | `csv_header_confirmed` 仅由 `AttachmentExtractionRequest` 透传，APP/UI 无「用户确认表头」入口，默认 `False` → 不扣首条（偏严格，不少算/不丢数据） | P3 | ① 附件确认 UI/服务编排落地时；② 或出现用户已确认表头却仍被少算/多扣的实例时 |
| P3-AgentAttachment-Openpyxl-PrivateSteps | XLSX 解析复刻 `load_workbook` 私有步骤，延迟导入 `openpyxl.reader.excel.ExcelReader` 与 `openpyxl.styles.stylesheet.apply_stylesheet`；已有容器前置预算保护 | P3 | ① openpyxl 主/次版本升级前；② 或出现受支持 XLSX 解析结构错乱/异常时 |
| P3-AgentClarification-RestoreFailure | `data/persistence/daos/agent_dao.py` 的 `restore_clarification_consumption` 在补偿写入本身失败时，答复的 `answer_consumed_at` 已落定且未注入下一轮，当前仅记录脱敏 warning；极低概率下用户答复丢失 | P3 | 真实环境出现一次答复丢失即升级（补偿失败改为标记需人工干预或转重试队列） |
| P3-Flet-GaugeChart-Deferred | Flet 1.2 升级方案「新能力蓝图」中的评分仪表盘项（`fch.GaugeChart` / `ScoreGaugeCard`）未落地：上游评分数据（`real_score_ratio` 等）缺失时回落为业务合法值（默认 1.0）而非 `None`，直接接仪表盘会把「未知」渲染成满格，违反 R21「缺失值伪装」；故本批只落净值渐变与 IC 极值直标两项 | P3 | ① 评分链路补齐可空语义（缺失 → `None`/哨兵）时；② 或明确定义「未知评分」的 UI 呈现规范（如 `--` 占位 + 说明文案）时 |
| P3-AgentClarification-CancelNoRestore | `services/agent_service/main_turn.py` 的 `CancelledError` 路径直接上抛、不调用 `restore_clarification_consumption` 补偿，已消费答复保持消费态并依赖上层重试边界；取消后未重试即答复丢失 | P3 | 真实环境出现一次取消后答复丢失即升级；或上层重试边界取消/变更时 |

## 技术债清单

### 异常处理与停机

#### P3-ExcStrategies-NoteLazy-Classify：strategies/ 层 except Exception 已标记 NOTE(lazy)（ceiling 动态化），待评估统一走 classify\_error

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-ExcStrategies-NoteLazy-Classify** | strategies/ 层 except Exception 已标记 NOTE(lazy)（ceiling 动态化），待评估统一走 classify\_error | ① 策略层再次出现未分类 `except Exception` 的新实例时；② 或策略层异常处理被独立重构时 |

**产生背景与现状**

strategies/ 层 except Exception 中 P0/P2 必修项已完成；现网 64 处 `except Exception` 中，36 处已附 `# NOTE(lazy):` 标记，22 处经 `log_classified` / `classify_error` / `classify_severity` 分类，另有 6 处未标记亦未分类（`strategies/ai_mixin.py` 5 处：stk_limit 预取、单卡失败兜底、名称区间查询 3 处经脱敏记录/回调，`_dataframe_sizeof` 与 prompt preview 2 处静默降级；`strategies/polars_base.py` 归因条件计数 1 处静默降级）。即除 36 处标记块外，22 处已分类但未标记、6 处未分类（含 3 处已合理日志、3 处静默降级），与「剩余已合理日志的 except Exception 用 NOTE(lazy) 标记保留」的原盘点口径不一致；若未分类块中含新增实例即触发升级条件 ①。Phase 6.1 杠杆评估决策"不引入 `_handle_strategy_exception(e, context)` 统一入口"（YAGNI：`classify_error` 调用稀少；过度抽象：5 正交维度需 7 字段 context；多处差异化状态修改无法覆盖）。Phase 6.3 完成 ceiling 动态化（按方法分组描述，不再硬编码数值）。R9 合规修复已完成（`str(e)` → `DataSanitizer.sanitize_error(e)`）。

**期望的最终解法**

策略层重构或新增策略时统一走 `classify_error` + `classify_severity`。upgrade 触发条件：① 策略层再次出现未分类 `except Exception` 的新实例时；② 或策略层异常处理被独立重构时。评审决策：保持现状（NOTE(lazy) 标记已记录 upgrade 条件），强行接入 classify\_error 会改变 system severity → raise 行为，违反 §1.4「不做无益重构」。

#### P3-ExcUtils-NoteLazy-Classify：utils/ 层 except Exception 已标记 NOTE(lazy)，待评估统一走 classify\_error

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-ExcUtils-NoteLazy-Classify** | utils/ 层 except Exception 已标记 NOTE(lazy)，待评估统一走 classify\_error | ① utils 层再次出现未分类 `except Exception` 的新实例时；② 或 utils 层异常处理被统一改造时 |

**产生背景与现状**

R3 场景遗漏检视发现：utils/ 层 except Exception（分布在 config\_handler / exception\_hooks / logger / singleton\_registry / diagnostics 等）。已统一标记 `# NOTE(lazy):`（三要素齐全：简化内容 + ceiling + upgrade），`time_utils.py` 中一处候选标记已剔除（无业务消费方语义，调查时判定不适合标记）。0 处适合走 `classify_error`（均无业务消费方，属基础设施兜底或合理降级）。

**期望的最终解法**

后续 utils 层异常处理统一改造时重新评估是否引入 `classify_error`。upgrade 触发条件：① utils 层再次出现未分类 `except Exception` 的新实例时；② 或 utils 层异常处理被统一改造时。

#### P3-M4-AppStateService-BroadExcept：`app_state_service.py:21,38,63` broad except 未接入 classify\_error（合理降级，一致性建议）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M4-AppStateService-BroadExcept** | `app_state_service.py:21,38,63` broad except 未接入 classify\_error（合理降级，一致性建议） | ① app state 升级为关键路径时；② 或该文件再次出现未分类 broad except 的新实例时 |

**产生背景与现状**

M4 模块化检视发现：`data/persistence/app_state_service.py:21,38,63` 共 3 处 `except Exception as e:` 吞没异常并降级（读路径返回默认值、写路径不阻断调用方）。app state 是非关键路径（用户偏好/窗口位置等），吞没降级是合理设计。但未接入 `classify_error`，与 #M4-002（review\_manager 已接入 classify\_error）一致性不符。本次 M4 未修复原因：① app state 非关键路径，容错优先；② 修复需引入 `classify_error` + `classify_severity` + system 级 raise 传播，改变现有降级语义，违反 §1.4「不做无益重构」。相关文件：`data/persistence/app_state_service.py:21,38,63`。

**期望的最终解法**

与 #M4-002 一致性评估：① 若 app state 升级为关键路径，接入 `classify_error` + `classify_severity`，system 级 raise 传播；② 或维持现状（合理降级）。验收标准：① 若改造，现有 `test_app_state_service.py` 全过；② 新增 system 级异常 raise 传播单测。upgrade 触发条件：① app state 升级为关键路径时；② 或该文件再次出现未分类 broad except 的新实例时。

#### P3-M9-NewsSubscription-EngineDisposed-Swallowed：#M9-010 R5: news\_subscription\_service.py L520/752/1059 EngineDisposedError 吞没（当前状态：已登记 R5 例外 EX-0017）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M9-NewsSubscription-EngineDisposed-Swallowed** | #M9-010 R5: news\_subscription\_service.py L520/752/1059 EngineDisposedError 吞没（当前状态：已登记 R5 例外 EX-0017） | ① R5 红线适用范围扩展至应用服务层轮询循环时；② 或该文件再次出现 EngineDisposedError 吞没的新实例时 |

**产生背景与现状**

M9 services 模块检视发现：`services/news_subscription_service.py:520`（`_safe_fetch_task`）/ `:752`（`_processing_loop`）/ `:1059`（`_fetch_and_notify`）共 3 处 `except EngineDisposedError: ... self._running = False / break` - 吞没 EngineDisposedError 以停止轮询。R5 红线："DAO/维护流程必须检查引擎状态；已释放时抛出或传播 EngineDisposedError"。NewsSubscriptionService 不是 DAO/维护流程，是应用服务层的轮询循环，引擎释放后停止轮询是合理设计。但严格按 R5 应传播。M9 未修复原因：设计合理（轮询循环不应因 EngineDisposed 崩溃，而应优雅停止），R5 主要针对 DAO/维护流程；修复需评估是否在 system 级 raise，改变现有降级语义，违反 §1.4「不做无益重构」。相关文件：`services/news_subscription_service.py:520/752/1059`。（R5 豁免已登记例外 **EX-0017**，见 docs/governance/exceptions.yml；P1-06 方案1）

**期望的最终解法**

保持现状（合理设计），或在 stop\_async 中显式记录 EngineDisposed 触发原因。验收标准：① 若改造，现有 `test_news_subscription_service*.py` 全过；② 新增 EngineDisposedError 触发停止的单测。upgrade 触发条件：① R5 红线适用范围扩展至应用服务层轮询循环时；② 或该文件再次出现 EngineDisposedError 吞没的新实例时。

#### P3-M9-Backtest-EngineDisposed-Warning-Return：#M9-011 R5: backtest\_service.py L132-158 EngineDisposedError 被捕获返回带警告结果（当前状态：已登记 R5 例外 EX-0018）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M9-Backtest-EngineDisposed-Warning-Return** | #M9-011 R5: backtest\_service.py L132-158 EngineDisposedError 被捕获返回带警告结果（当前状态：已登记 R5 例外 EX-0018） | ① R5 红线适用范围扩展至回测持久化路径时；② 或该文件再次出现 system 级异常不 raise 的新实例时 |

**产生背景与现状**

M9 services 模块检视发现：`services/backtest_service.py:132-158`（`_persist_result`，`@log_async_operation` 装饰器位于 :132）的 `except Exception as e`（:148）捕获 EngineDisposedError → `DataSanitizer.sanitize_error(e)`（:149）+ `log_classified(..., "general", ..., exc_info=True)`（:150-156，无 `classify_severity`/`logger.critical`）后不 raise，返回 `result.with_warnings(new_warnings)`（:157-158）。这意味着数据库 disposed 后回测结果仍带警告返回，但后续操作也会失败。`_persist_result` 的语义是"持久化失败不阻塞回测结果返回"，从业务角度合理（回测已完成，持久化失败只是警告）。但 EngineDisposedError 意味着数据库不可用，与 task\_manager 的 system 级 critical log 不 raise 模式一致。M9 未修复原因：设计模式不一致但业务合理，修复需评估是否在 system 级 raise，改变现有降级语义，违反 §1.4「不做无益重构」。相关文件：`services/backtest_service.py:132-158`。（R5 豁免已登记例外 **EX-0018**，见 docs/governance/exceptions.yml；P1-06 方案1）

**期望的最终解法**

保持现状（合理设计），或评估是否在 system 级 raise。验收标准：① 若改造，现有 `test_backtest_service*.py` 全过；② 新增 EngineDisposedError 触发 system 级 raise 的单测。upgrade 触发条件：① R5 红线适用范围扩展至回测持久化路径时；② 或该文件再次出现 system 级异常不 raise 的新实例时。

### 红线自动化与类型压制

#### P3-RedlineAuto-Coverage-Partial：红线自动化覆盖部分实现（R1/R4/R9/R12/R13/R14/R15 已落地；R20/R21/R24 为报告模式（warning 不阻断），R22/R23 为阻断式检查，五者均为部分自动化；R16 部分落地，事件处理器内同步 IO 暂缓）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-RedlineAuto-Coverage-Partial** | 红线自动化覆盖部分实现（R1/R4/R9/R12/R13/R14/R15 已落地；R20/R21/R24 为报告模式（warning 不阻断），R22/R23 为阻断式检查，五者均为部分自动化；R16 部分落地，事件处理器内同步 IO 暂缓） | ① 红线违规频发时；② 或事件处理器识别逻辑（use\_viewmodel 工厂体 + Flet 事件回调精确 AST 定位）误报控制方案成熟时 |

**产生背景与现状**

R1 由 import-linter 3 条契约（1 条 layers + 2 条 forbidden）守护；R4/R9（Tushare token 静态脱敏）/R12/R13/R14/R15 由 `scripts/check_redlines.py` 实现并接入 pre-commit `redline-check` hook（单元测试守护）；R20（单位核对）、R21（缺失值伪装）、R24（时点正确性）为报告模式（warning 不阻断），R22（水位线单调）、R23（裸 UI token）为阻断式检查（检出即失败、退出码非 0），五者均为 `automation_coverage: partial` 的部分自动化检查，由 `scripts/check_redlines.py` 落地（2026-10-25 复核）。R16（UI 阻塞）部分落地：VM `__init__` 构造已注册单例检测已实现（review07-G20，捕获 B11 类问题）；事件处理器内同步 IO 维度因 AST 误报风险高暂缓，仍需人工评审（重点检查项见 `docs/reviews/ai-review.md`）。各红线 automation\_coverage 与 human\_review\_required 见 `docs/governance/redlines.yml`。

**期望的最终解法**

事件处理器内同步 IO 检测暂缓。upgrade 触发条件：① pre-commit / CI 检出红线违规新实例时；② 或事件处理器识别逻辑（use\_viewmodel 工厂体 + Flet 事件回调精确 AST 定位）出现误报案例时。

#### P3-RedlineAuto-Grimp-Namespace-Blindspot：import-linter/grimp 不建模命名空间包（`data/sync/` 无 `__init__.py`），指向该子包的 R1 违规处于门禁盲区（UTILS-A-01 实证）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-RedlineAuto-Grimp-Namespace-Blindspot** | import-linter/grimp 不建模命名空间包（`data/sync/` 无 `__init__.py`），指向该子包的 R1 违规处于门禁盲区（UTILS-A-01 实证） | ① grimp/import-linter 升级或补 `data/sync/__init__.py` 等建模手段使契约开始实际拦截时；② 或再次出现指向 `data.sync.*` 的未登记跨层 lazy import 新实例时 |

**产生背景与现状**

UTILS-A-01 检视发现：`utils/scheduler_service.py` 的 `_catchup_logic` 函数内 `from data.sync.base import SyncResult`（# lazy-import: 启动性能）属 utils→data 方向违规，此前未登记于 import-linter ignore_imports 白名单，lint-imports 仍 KEPT——根因是 `data/sync/` 目录无 `__init__.py`（PEP 420 命名空间包），grimp（3.17）构建导入图时不建模该子包，指向 `data.sync.*` 的导入既不会被判违规、也无法被 ignore 条目匹配。已补登记例外 EX-0021（pyproject.toml 注释回指，exceptions.yml 登记）；因该条 ignore 当前无匹配、import-linter 2.15 默认 error 会直接失败，"R1: utils must not import business layers" 契约的 `unmatched_ignore_imports_alerting` 已降为 warn（每次运行输出未匹配告警、不阻断）。已知代价：该契约其余存量条目失配（lazy import 已删但白名单未清理）时由报错降为告警，靠 exceptions.yml validity_criteria 人工复核兜底。本机实验补充观测：临时补 `data/sync/__init__.py` 后模块建模恢复（分析文件数与模块列表包含 data.sync.\*），但指向该子包模块的导入边捕获仍未恢复（真实项目 3 次运行一致；独立 scratch 实验出现一次可捕获的例外结果，行为未定型），即 grimp 对该目录的边捕获缺陷不止于命名空间包建模缺失。

**期望的最终解法**

使 import-linter/grimp 恢复对 `data/sync/` 子包的完整建模与导入边捕获（路径待定：升级 grimp 验证其命名空间包/边捕获行为是否修复，实测补 `__init__.py` 仅恢复模块建模、边捕获仍未恢复；或评估为 `data/sync/` 补 `__init__.py` 的等效建模方案，需评估模块加载副作用与潜在循环导入风险），使 ignore_imports 中指向 `data.sync.*` 的条目转入实际生效守护，并删除 "R1: utils must not import business layers" 契约的 `unmatched_ignore_imports_alerting = "warn"` 降级行、恢复默认 error。生效信号：lint-imports 输出 ignored 数 18→19 且「No matches for ignored import utils.scheduler_service -> data.sync.base」告警消失。upgrade 触发条件：① grimp/import-linter 升级或补 `data/sync/__init__.py` 等建模手段使契约开始实际拦截时；② 或再次出现指向 `data.sync.*` 的未登记跨层 lazy import 新实例时。

### Rust sidecar 与嵌入式 PostgreSQL

#### P3-Rust-Coverage-D38：Rust sidecar 行覆盖率 run.rs 25.50% 未达目标 85%（D38，maint.rs/pgbin.rs 已达标）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-Rust-Coverage-D38** | Rust sidecar 行覆盖率 run.rs 25.50% 未达目标 85%（D38，maint.rs/pgbin.rs 已达标） | ① `cargo llvm-cov` 实测回归（run.rs 覆盖率下降或 `check_rust_coverage_ratchet.py` 门禁失败）时；② 或 run.rs supervisor 可测路径被独立重构时 |

**产生背景与现状**

Rust sidecar 行覆盖率门槛已改为配置驱动（详见 [ci-cd.md「Rust sidecar 行覆盖率棘轮（配置驱动）」](../guides/ci-cd.md)）：门槛单源于仓库根 [`rust-coverage-baseline.json`](../../rust-coverage-baseline.json)，`sidecar.yml` 只调用 `scripts/check_rust_coverage_ratchet.py`，不再硬编码任何 `--fail-under-lines` 数值。2026-07-28 已补测 `maint.rs`（45.20%→86.29%）与 `pgbin.rs`（45.03%→95.08%）至 85%+。当前实测（DA 记录口径）整体 83.99%（7124 / 8482），基线水位 `min_line_bp` / `watermark_bp` 均为 8369（83.69%，`noise_margin_bp` = 30）；逐文件 `src/run.rs` 水位 2550（25.50%，缺失 433 行）仍测试不足——supervisor 难以单测，需 mock postgresql\_embedded 或重构可测路径；`file_cap_bp` = 9000（单文件封顶 90%）、`file_step_bp` = 50、`new_file_min_bp` = 8000。相关文件：`sidecars/qtrading-pg-sidecar/src/run.rs`/`maint.rs`/`pgbin.rs`、`rust-coverage-baseline.json`、`scripts/check_rust_coverage_ratchet.py`、`.github/workflows/sidecar.yml`。

**期望的最终解法**

补测 `run.rs` supervisor 路径后，验收口径是**抬升 `rust-coverage-baseline.json`**（禁止改 workflow 写死门槛）：① `src/run.rs` 的 `files` 水位达 ≥85%（`file_cap_bp` 为 90%），整体水位同步按实测抬升——由 main-only job `update-rust-coverage-ratchet` 执行 `check_rust_coverage_ratchet.py --write` 自动开 PR；② 更新本条目（D38）状态为已解决。验收标准：① `python scripts/check_rust_coverage_ratchet.py --check --lcov lcov.info --check-source-completeness` 在 run.rs 水位 ≥85% 的基线下通过；② run.rs supervisor 分支有单测覆盖（mock postgresql\_embedded 或重构可测路径）。upgrade 触发条件：① `cargo llvm-cov` 实测回归（run.rs 覆盖率下降或门禁失败）时；② 或 run.rs supervisor 可测路径被独立重构时。

#### P2-Fi25-Rust-Injection-Missing：失败注入场景 #25（数据页 checksum 错误）缺 Rust 集成测试

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-Fi25-Rust-Injection-Missing** | 失败注入场景 #25（数据页 checksum 错误）缺 Rust 集成测试 | ① sidecar 引入运行期 postgres 日志监控需求时；② 或数据页损坏问题在生产环境报告时 |

**产生背景与现状**

失败注入测试矩阵场景 #25：篡改测试表数据页后查询 → PostgreSQL 报 `invalid page in block` → sidecar stdout warning 事件上报 → UI 提示备份恢复。`failure_injection.rs` 现覆盖 12 场景（#1/#3/#4/#6/#8/#9/#23/#24/#26/#27/#28/#31；另有 #28b 对称补充），#25 缺失。根因分析（2026-07-23）：① **需协议扩展**——当前 sidecar stdout 协议仅 `ready.v1` / `event.warning.v1` / `event.exit.v1` / `status.v1` / `doctor.v1` / `version.v1` 六类 schema，运行期 PostgreSQL 日志监听 + warning 事件 emission 尚未实现（`run.rs` 的 `supervise` 循环无 postgres stderr/log 关键字扫描）；② **需运行期日志监控**——sidecar 需新增 daemon thread/task 持续读取 PostgreSQL `log_min_messages=warning` 输出，匹配 `invalid page in block` 关键字后经 `protocol::print_json_line(&EventJson::warning(...))` 上报 stdout；③ **需 UI 集成**——Python 侧 `_stdout_reader_task` 需解析 `event.warning` 事件并经 ViewModel state 通知 UI 显示"检测到数据页损坏，建议尽快备份并从最近备份恢复"。三端协同改造 scope 远超 P2 修复边界，母计划策略"对影响正确性的 P2 修复（如 #25/#28）"中 #25 归类为"需协议扩展的设计偏差"，按 §1.3 YAGNI 推迟。**注**：#28（restore 中断残留）已在本次 pg-plan-review 修复（doctor 新增 `scan_residuals` + `restore_residuals` / `dump_partials` 字段 + 集成测试 `test_inject_28_restore_interruption_residual`）。相关文件：`sidecars/qtrading-pg-sidecar/src/run.rs`（supervise 循环）、`src/protocol.rs`（EventJson::warning）、`src/maint.rs`（doctor scan\_residuals 已实现）、`data/persistence/embedded_postgres/service.py`（\_stdout\_reader\_task）。

**期望的最终解法**

① sidecar `run.rs` supervise 循环新增 postgres 日志监听 task（持续读 postgres stderr/log file），匹配 `invalid page` / `checksum failure` 关键字后经 `protocol::print_json_line(&EventJson::warning("data_page_corruption", ...))` 上报 stdout；② Python `_stdout_reader_task` 解析 `event.warning` 事件并经 ViewModel state 通知 UI；③ UI 显示数据页损坏警告 + 引导备份恢复；④ `failure_injection.rs` 新增 `test_inject_25_data_page_checksum_error` 集成测试（篡改测试表数据页 → 查询 → 验证 sidecar stdout warning 事件）。验收标准：① sidecar 监听 postgres 日志并上报 `data_page_corruption` warning 事件；② Python + UI 正确显示警告；③ 集成测试覆盖 #25 场景；④ 不破坏现有 stdout 协议向后兼容。upgrade 触发条件：① sidecar 引入运行期 postgres 日志监控需求时；② 或数据页损坏问题在生产环境报告时。

#### P3-CON04-Subprocess-Cancel：review02 CON-04：subprocess 不可取消长任务停机交互——terminate 仅终止 sidecar 包装 / dump 中断残留不自动清理 / restore 拒绝取消 / run\_async 无可中断变体

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-CON04-Subprocess-Cancel** | review02 CON-04：subprocess 不可取消长任务停机交互——terminate 仅终止 sidecar 包装 / dump 中断残留不自动清理 / restore 拒绝取消 / run\_async 无可中断变体 | ① 用户报告停机后 `.partial` 残留或孤儿 pg\_dump 占用磁盘/连接；② restore 取消成为产品需求；③ ThreadPoolManager 重构时 |

**产生背景与现状**

review 02 检视发现 `_run_sidecar` 用 `subprocess.run(timeout=3600)` 不可取消，停机时被进程退出孤立强杀残留 `.partial` 备份文件。CON-04 最小修复（2026-09-03）：改用 `Popen` 暴露句柄 + 新增 `request_cancel()`，`utils/shutdown.py` Step 6 在关闭线程池前主动终止在途 dump（`cancel_allowed=True` 仅 dump 类注册）。**已知限制（对抗性检视 2026-09-03 确认）**：`terminate()` 仅终止 sidecar 包装进程（sidecar 维护命令未装信号处理器，maint.rs/pgbin.rs 无 SIGTERM 传播），在线路径（PG 运行中直连 pg\_dump）下孤儿 `pg_dump` 可能继续写 `.partial`，直到其自然结束 / Step 8 停止 PG / 进程退出回收；dump 中断 `.partial` 残留仅由 sidecar doctor `dump_partials` 检测、不自动清理。**推迟项（YAGNI）**：① dump 中断 `.partial` 残留自动清理；② restore 取消（数据一致性优先，拒绝取消）；③ `ThreadPoolManager.run_async` 可中断变体。相关文件：`services/embedded_pg_maintenance_service.py`、`utils/shutdown.py`、`sidecars/qtrading-pg-sidecar/src/maint.rs`/`pgbin.rs`。

**期望的最终解法**

期望最终解法：① sidecar 为维护命令安装 SIGTERM/SIGINT 处理并传播到 `pg_dump` 子进程（`kill_on_drop` 仅覆盖优雅路径，需显式信号处理器）；② dump 中断时删除 `.partial` 或 doctor 提供清理动作；③ 评估 restore 可安全取消点；④ `run_async` 支持可中断变体。验收标准：① terminate 后 `pg_dump` 进程树被终止、无 `.partial` 继续增长；② sidecar dump 中断无 `.partial` 残留或 doctor 可清理；③ restore 取消有明确一致性边界；④ run\_async 中断语义有单测覆盖。upgrade 触发条件：① 用户报告停机后 `.partial` 残留或孤儿 pg\_dump 占用磁盘/连接；② restore 取消成为产品需求；③ ThreadPoolManager 重构时。

#### P3-PR513-VersionCache-No-Prod-Invalidation：PR #513 检视：`_version_cache` 生产期不主动失效（合理设计，供未来评估）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-PR513-VersionCache-No-Prod-Invalidation** | PR #513 检视：`_version_cache` 生产期不主动失效（合理设计，供未来评估） | ① 应用引入运行期 sidecar 升级/替换流程时；② 或 EmbeddedPostgresService 支持热切换时 |

**产生背景与现状**

PR #513 检视（第一轮）遗留观察级建议。`data/persistence/embedded_postgres/version.py` 的模块级 `_version_cache` 由 `_version_lock` 保护临界区，缓存仅缓存成功结果，同一进程生命周期内假定 sidecar 二进制不随版本变更。`clear_pg_version_cache()` 已提供手动失效入口，但生产路径不主动调用：应用运行期间若 sidecar 被重新安装为不同 PG 主版本，缓存不会自动失效，需外部显式调用 `clear_pg_version_cache()`。当前应用运行期不替换 sidecar，属合理设计。相关文件：`data/persistence/embedded_postgres/version.py`。

**期望的最终解法**

若应用运行期引入 sidecar 热替换/升级流程，在替换后自动调用 `clear_pg_version_cache()`。验收标准：① sidecar 替换后下次 `resolve_pg_major_version` 重新解析；② 现有 `tests/unit/test_embedded_postgres_version.py` 全过；③ 新增 sidecar 替换后缓存失效单测。upgrade 触发条件：① 应用引入运行期 sidecar 升级/替换流程时；② 或 EmbeddedPostgresService 支持热切换时。

#### P3-Sidecar-macOS26-SDK-Constraint：theseus 的 macOS 归档依赖 macOS 26.0 SDK（sidecar release workflow 只能跑 `macos-26`）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-Sidecar-macOS26-SDK-Constraint** | PG 16.15.0 的 macOS 归档由 theseus 以 macOS 26.0 SDK 构建并引用 `_strchrnul`，仅 macOS 26+ 可运行；sidecar release workflow 的 macOS job 依赖 `macos-26` runner | ① sidecar release workflow 触发且 macOS 构建/运行失败时；② 或需支持 macOS 26 以下版本时；③ 或 GitHub Actions `macos-26` 镜像变更时 |

**Owner**：架构维护者（复核触发器：sidecar release workflow 触发 / macOS runner 镜像变更 / 支持更旧 macOS 的诉求）

**产生背景与现状**

D8.3（内置 PG 16.14.0→16.15.0，2026-10）取证：GitHub API 核实 theseus 已发布 `16.15.0` 归档（含 `postgresql-16.15.0-x86_64-pc-windows-msvc.tar.gz`、aarch64 / x86_64-unknown-linux-gnu 等），故计划中「theseus 无 16.15 归档」的前提不成立；真实约束是 macOS 归档以 macOS 26.0 SDK 构建、二进制引用 `_strchrnul`，只能在 macOS 26 及以上运行。`.github/workflows/sidecar.yml` 的 macOS runner 已是 `macos-26` 并补注「升级后须复测」，但 16.15.0 归档的该约束尚未在 release workflow 上实测。

**期望的最终解法**

sidecar release workflow 下次触发时实测 macOS 构建与运行并记录 runner 镜像与归档 SDK 结论；若失败，或产品需要支持 macOS 26 以下版本时，退回 16.14.0 / 改用其他归档来源并在 workflow 记录决定。验收标准：① release workflow 的 macOS job 通过，或已记录明确的退回决定；② 本文、`sidecar.yml` 注释与 D8.3 结论一致。upgrade 触发条件：① sidecar release workflow 触发且 macOS 构建/运行失败时；② 或需支持 macOS 26 以下版本时；③ 或 GitHub Actions `macos-26` 镜像变更时。

### 其他 P3 债目

#### P3-App-SyncFunctions-In-Async-Bootstrap：`initialize_services` 中同步函数（preload\_aliases/validate\_failover/validate\_strategy\_tier）阻塞事件循环（合理设计决策）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-App-SyncFunctions-In-Async-Bootstrap** | `initialize_services` 中同步函数（preload\_aliases/validate\_failover/validate\_strategy\_tier）阻塞事件循环（合理设计决策） | ① 这些函数引入网络/磁盘 IO；② 或启动期 UI 响应延迟被用户感知时 |

**产生背景与现状**

M3 模块化检视发现：`app/bootstrap.py:299`（`MetaDataManager.preload_aliases()`）、`:390`（`_validate_failover_credentials()`）、`:393`（`_validate_strategy_tier_coverage()`）在 async `initialize_services` 中同步调用，阻塞事件循环（2026-10-25 复核行号）。检视结论：① `preload_aliases` 是纯内存操作（遍历 TABLE\_DEFINITIONS + I18n.get 翻译），毫秒级；② `_validate_failover_credentials` 首次读配置文件（`config_handler.py:285-291` `open(CONFIG_FILE)`），后续走 `_config_cache`，毫秒级；③ `_validate_strategy_tier_coverage` 调用 `StrategyManager().strategies.keys()` + `validate_strategy_tier_coverage()`，纯内存操作。R16 红线聚焦"Flet 事件处理器中的同步阻塞场景"（如点击按钮后同步等待网络响应），启动期一次性同步操作（毫秒级内存/配置文件操作）不影响用户体验，不适用 R16。修复（用 ThreadPoolManager 包装）会增加复杂度且收益不显著，违反 §1.3「极简」。相关文件：`app/bootstrap.py:299,390,393`、`data/persistence/metadata_manager.py:14-23`、`utils/config_handler.py:279-291`。

**期望的最终解法**

不主动修复。若未来 `preload_aliases` / `validate_failover_credentials` / `validate_strategy_tier_coverage` 引入网络 IO 或耗时 CPU 操作（如 >100ms），改用 `ThreadPoolManager().run_async(TaskType.IO, ...)` 提交。验收标准：① 改造后启动期 UI 无阻塞；② 现有 `test_bootstrap.py` 全过。upgrade 触发条件：① 这些函数引入网络/磁盘 IO；② 或启动期 UI 响应延迟被用户感知时。

#### P3-N54-Model-File-Trust-Boundary：情绪模型文件（GGUF/head.npz）加载期仅轻量校验，不构成对文件内容的信任（来源由用户自担）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-N54-Model-File-Trust-Boundary** | 情绪模型文件（GGUF/head.npz）加载期仅轻量校验（GGUF 4 字节魔数 / head 结构与数值），不构成对文件内容的信任，来源由用户自担 | ① App 引入模型下载/分发渠道（文件来源不再由用户自备）时；② 或 GGUF/head 解析器漏洞（如 llama.cpp/np.load CVE）公开披露时；③ 或安全审计要求文件内容级校验（哈希白名单/签名）时 |

**产生背景与现状**

N5-4 模型分发裁定「首次使用由用户下载/选择文件」路线（不随安装包打包）：设置页「AI 大脑 → 模型管理」的连接表单（`gguf_sentiment` 适配器）提供编码模型/分类头/分词器三路径，支持手输或文件选择器；**保存期仅校验三路径非空**（`ui/viewmodels/model_connections_view_model.py::_validate_draft`），GGUF 4 字节魔数（`_validate_model_file`）+ `head.npz` 结构校验（`load_head_npz`：`allow_pickle=False` + mode/形状/标签序/有限性）+ 分词器存在性属**首次加载/打分期校验**（`services/news_sentiment_scorer.py::_validate_input_files`，不通过则整体返回 `None`）。边界：① 魔数/结构校验不防「结构合法但内容恶意构造」的文件（如精心构造触发解析器漏洞的 GGUF）；② 分词器仅校验存在，内容合法性依赖可选 `tokenizers` 栈在加载期暴露；③ 模型文件由用户自行获取（自训/第三方转换），来源与合规由用户承担——来源边界仅在 [ai-service.md](../patterns/ai-service.md)「6.1 模型产物分发与归档」明示，UI 表单未提供来源提示文案。实际攻击面评估：文件解析发生在常驻子进程（`_scoring_worker`，崩溃由父进程终止重启兜底）与父进程 `np.load`（`allow_pickle=False` 已封死 pickle 载体主攻击面），且打分输出仅用于展示边界（ADR-0008），不进入策略/回测决策。

**现状校准（2026-10-31 复核）**：本节原写「保存时校验 = GGUF 魔数 + `head.npz` 结构 + 分词器存在性」且「设置页 hint 已明示」，与实现不符——连接表单保存只校验三路径非空，轻量校验在 `NewsSentimentScorer._validate_input_files`（`services/news_sentiment_scorer.py:530`）与 `load_head_npz`（`:131`）于首次加载/打分期执行；UI 字符串无来源合规提示（`locales/zh_CN/strings.json` 无对应条目）。威胁模型结论不变：轻量校验 + 子进程隔离 + 来源自担仍成立。

**期望的最终解法**

不主动修复（当前威胁模型下轻量校验 + 子进程隔离 + 来源自担为合理权衡）。若升级为内容级信任需求：① 分发渠道内置时改哈希白名单或签名校验；② 解析器 CVE 披露时升级依赖版本并在校验链加内容级约束。验收标准：校验链单测覆盖新增约束；[ai-service.md](../patterns/ai-service.md)「6.1 模型产物分发与归档」同步。upgrade 触发条件见上表。

#### P3-PR3-TextButton-Interactive-Unverified：PR-3 对抗性检视 M3：ft.TextButton + AnchorKind.INTERACTIVE 的 CanvasKit 行为未验证

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-PR3-TextButton-Interactive-Unverified** | PR-3 对抗性检视 M3：ft.TextButton + AnchorKind.INTERACTIVE 的 CanvasKit 行为未验证 | ① 新增使用 `click_skip` 的测试时；② 或 `ft.TextButton` 升级时 |

**产生背景与现状**

`ui/views/onboarding_wizard.py` 的 SKIP\_BUTTON 用 `ft.TextButton` + `AnchorKind.INTERACTIVE`。PoC 只单独实测了 `ft.Button` 的 INTERACTIVE 行为（identifier 节点 bbox 与真实可点击节点一致），未单独实测 `ft.TextButton` 的 identifier 节点 bbox 是否同样与可点击面一致。identifier 路径取节点自身 bbox（不下潜 `flt-tappable`、无 `aria-label` 回退），若 `ft.TextButton` 节点 bbox 偏离真实可点击面，点击坐标会落空。当前 `click_skip` 仍未被任何测试使用。**现状校准（2026-10-30 复核）**：`show_skip=True` 仅出现在 `model_scenario` 步（`STEP_CONFIGS`），其前置 `token` 步 `required=True` 且需真实 Tushare 校验，E2E dummy token 无法到达该步，故仍无法新增 `click_skip` 用例；bbox 验证待该步可达后实施。相关文件：`ui/views/onboarding_wizard.py`、`tests/e2e/helpers/anchor_page.py`、`ui/testing/e2e_ids.py`。

**期望的最终解法**

① 在 E2E smoke test 中验证 `ft.TextButton` 的 CanvasKit identifier 节点 bbox 是否与真实可点击面一致；② 若 bbox 偏离，将 `SKIP_BUTTON` 改为 `AnchorKind.COMPLEX` 或将 `ft.TextButton` 改为 `ft.Button`。验收标准：① `click_skip` E2E 测试通过；② bbox 点击坐标命中按钮。upgrade 触发条件：① 新增使用 `click_skip` 的测试时；② 或 `ft.TextButton` 升级时。

#### P3-B12-Screener-Formatting-Logic-in-VM：#B12-2 review02 B12 第 2 步：格式化逻辑下沉 VM（`_format_cell_value`/`_COLUMN_WIDTHS`/`_HIDDEN_COLS` 从 View 迁到 VM）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-B12-Screener-Formatting-Logic-in-VM** | #B12-2 review02 B12 第 2 步：格式化逻辑下沉 VM（`_format_cell_value`/`_COLUMN_WIDTHS`/`_HIDDEN_COLS` 从 View 迁到 VM） | ① report04 D9（AI 流式更新重建机制重构）合并时；② 或 `screener_view` 再次因格式化逻辑内联出现缺陷时 |

**产生背景与现状**

review02 B12 已实现第 1 步（memo 缓存，消除无谓重算，解决 90%）。**现状校准（2026-10-31 复核）**：早期实现称作 `data\_version`，该字段现已不存在；当前机制为 `_resolve_table_data`（`ui/views/screener_view.py:1606-1620`）以「行元组引用 + locale」为键的 `ft.Ref` memo，叠加 AI 三分区的 `ft.use_memo` 依赖缓存。第 2 步需将 `_format_cell_value`/`_COLUMN_WIDTHS`/`_HIDDEN_COLS` 从 View 迁到 VM，state 携带渲染就绪数据。跨 VM 边界且与 report04 D9（AI 流式更新重建机制重构）"避免行数据未变时全量重建"目标耦合，故本批次只实现第 1 步，第 2 步登记为依赖 D9 的后续任务（修复方案 §B12 第 2 步）。相关文件：`ui/views/screener_view.py`。

**期望的最终解法**

将格式化逻辑迁移至 VM 层，View 仅做数据到控件的映射。验收标准：① `_format_cell_value`/`_COLUMN_WIDTHS`/`_HIDDEN_COLS` 迁至 VM，state 携带渲染就绪数据；② 现有 `test_screener_view_runtime.py` / `test_screener_view_model.py` 全过；③ screener\_view 渲染路径无重复格式化。upgrade 触发条件：① report04 D9（AI 流式更新重建机制重构）合并时；② 或 `screener_view` 再次因格式化逻辑内联出现缺陷时。

#### P3-Deps-PandasStubs-Lag：pandas 长期锁定 `<3.1`（pandas-stubs 未覆盖 pandas 3.1 类型面）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-Deps-PandasStubs-Lag** | pandas 长期锁定 `>=3.0.6,<3.1`：pandas-stubs 最新 3.0.5.260914 未覆盖 pandas 3.1.0 类型面，升级会造成 stubs 与运行时版本错位 | ① pandas-stubs 发布 3.1.x（或覆盖 pandas 3.1 类型面的版本）时；② 或 pyright 在 pandas 3.1 上出现必须升级 stubs 才能消除的错误时 |

**Owner**：架构维护者（复核触发器：pandas 升级任务启动 / pandas-stubs 发版 / `pyright` 因 pandas 类型报错）

**产生背景与现状**

D3.1 依赖升级评估（2026-10-29）：pandas 3.1.0 已发布，但 pandas-stubs 最新仍为 3.0.5.260914，未覆盖 pandas 3.1 的类型面。项目 `pyproject.toml` 声明 `pandas-stubs>=3.0.5.260914` 并以 `pyright` 0 errors 为门禁，强行升级 pandas 会引入 stubs 与实际运行时版本错位的类型噪声，无法维持该门禁。故 `pandas<3.1` 由升级期的临时上界转为**长期上界**，声明处以注释注明理由。

**期望的最终解法**

pandas-stubs 发布覆盖 pandas 3.1 的版本后，同 PR 提升 `pandas` 与 `pandas-stubs`，并在 CI 确认 `pyright` 0 errors 与回测金标准一致。验收标准：① `pyproject.toml` 移除 `pandas<3.1` 上界且 `pandas-stubs` 声明同步；② `pyright` 0 errors；③ `python scripts/upgrade_golden_snapshot.py --check` 输出 `SAME`。upgrade 触发条件：① pandas-stubs 发布 3.1.x（或覆盖 pandas 3.1 类型面的版本）时；② 或 pyright 在 pandas 3.1 上出现必须升级 stubs 才能消除的错误时。

#### P3-Polars-Streaming-Order-Semantics：Polars 2.x 流式与行序语义严格化（错误由「显式异常」变为「结果不同」）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-Polars-Streaming-Order-Semantics** | Polars 2.x 的流式默认与严格化把错误从「显式异常」变成「结果不同」；行序仅在显式 `maintain_order` 处保证，当前靠各 lazy 管线末步显式 sort 兜底 | ① 新增 lazy 管线未在末步显式 sort，或新增依赖行序的断言/导出时；② 或 Polars 大版本升级再次调整流式/行序语义时；③ 或出现顺序相关的 Golden / 单测偶发不一致时 |

**Owner**：架构维护者（复核触发器：Polars 升级 / 策略或回测查询改造 / Golden 快照不一致）

**产生背景与现状**

D4.1/D4.2（Polars 1.44.2→2.1.0，2026-10）盘点结论：全仓 18 个生产文件零处使用 2.x 移除或语义变更的 API；所有 lazy 管线末步显式 sort，故引擎默认行序不影响结果；唯一一处位置对齐依赖改用 `maintain_order="left"`；D4.3 按计划 §0.2-A1 机械判据（成员一致、名次不变、`score` 绝对误差 ≤1e-9、NAV 相对误差 ≤1e-10）比对 Golden 快照，升级前后均 `SAME`。风险在于该保证是**约定性**的：`maintain_order=True` 未全局开启（避免流式执行退化为有序收集的性能损耗），只在顺序可观测处（展示 / 导出 / 测试断言）按需添加；新增管线若遗漏末步 sort 或引入行序敏感断言，表现将是结果差异而非报错，难以一眼定位。

**期望的最终解法**

把「lazy 管线末步显式 sort + 顺序可观测处按需 `maintain_order`」固化为可核对约定（记录于 [polars-vectorized-strategy.md](../patterns/polars-vectorized-strategy.md)），新增/改造管线时逐点核对；顺序可观测路径以有序序列断言覆盖。验收标准：① 所有 lazy 管线末步显式 sort（或显式 `maintain_order`）；② 导出/展示等顺序可观测路径有顺序敏感断言覆盖；③ `python scripts/upgrade_golden_snapshot.py --check` 保持 `SAME`。upgrade 触发条件：① 新增 lazy 管线未在末步显式 sort，或新增依赖行序的断言/导出时；② 或 Polars 大版本升级再次调整流式/行序语义时；③ 或出现顺序相关的 Golden / 单测偶发不一致时。

### 数据库迁移与循环依赖

#### P3-M4-DbMigrator-OrphanHeal-SingleChain-Assumption：孤儿/多行 `alembic_version` 已改为 fail-closed，恢复脚本后再评估

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M4-DbMigrator-OrphanHeal-SingleChain-Assumption** | 孤儿/多行 `alembic_version` 已改为 fail-closed，拒绝自动 stamp（恢复脚本后再评估） | 恢复缺失迁移脚本后重新评估；或引入 Alembic 多分支（Multiple Heads）时 |

**产生背景与现状**

M4 模块化检视发现：`_heal_orphaned_revision` 曾假设严格线性单链迁移并直接把未知 revision stamp 到 head；线性顺序不能证明实际 schema 是 head 的超集（0038 曾删表），且调用发生在 `auto_migrate` 判定前。D04-F03 已按 fail-closed 策略改造：`_assert_no_orphaned_revision` 只读核验，未知 revision 或多行 `alembic_version` 时抛出 `OrphanedRevisionError` 并携带 current/head/已知 revision 概要与人工处置建议，绝不修改 `alembic_version` 或 schema；`init_db` 与 `CacheManager.init_db` 均不吞没该异常。相关文件：`data/persistence/db_migrator.py`（`OrphanedRevisionError` / `_assert_no_orphaned_revision` / `_get_version_rows`）、`tests/unit/test_db_migrator.py`、`tests/integration/test_data_db_migrator.py`、`alembic/versions/0001~0045`。

**期望的最终解法**

恢复缺失的迁移脚本、使被记录的 revision 重新可加载后，重新评估是否仍需保留 fail-closed 分支的额外提示；若未来引入 Alembic 多分支（Multiple Heads），需重新设计多行/多 head 的判定与合并策略。验收标准：① 未知 revision 与多行场景均不再自动改写 `alembic_version`；② 单元与集成反例覆盖结构/游标无副作用；③ 人工处置路径（恢复脚本或核验后显式 `alembic stamp`）可用。upgrade 触发条件：恢复缺失迁移脚本后重新评估；或引入 Alembic 多分支（Multiple Heads）时。

#### P3-M6-NewsFetcher-Lazy-ProxyManager-Import：`news_fetcher.py:618/:785/:951` 三处函数内部 import ProxyManager（合理避免循环依赖，建议保留）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M6-NewsFetcher-Lazy-ProxyManager-Import** | `news_fetcher.py:618/:785/:951` 三处函数内部 import ProxyManager（合理避免循环依赖，建议保留） | ① `proxy_manager.py` 循环依赖被解除时；② 或该文件再次出现函数内 import 的新实例时 |

**产生背景与现状**

M6 模块化检视发现：`data/external/news_fetcher.py` 三处函数内部 `from utils.proxy_manager import ProxyManager`——`:618`（`get_latest_global_news` 内嵌 `_fetch_cls`）、`:785`（`get_us_major_moves` 内嵌 `_fetch`）、`:951`（`get_hot_concepts` 内嵌 `_fetch`）（2026-10-31 复核，原单处 :669 漂移为三处，覆盖全球新闻、美股大盘与热点概念三条抓取路径）。一般而言函数内部 import 是反模式，但此处合理：`utils/proxy_manager.py` 可能间接依赖 `data/external/`（通过配置或单例注册链），顶部 import 会形成循环依赖。M6 未修复原因：修复需重构 `proxy_manager.py` 的依赖方向或提取 proxy 配置为独立模块，跨 `utils/` + `data/external/` 两层，违反 §1.4「微创修改」。相关文件：`data/external/news_fetcher.py:618/:785/:951`、`utils/proxy_manager.py`。

**期望的最终解法**

若 `proxy_manager.py` 重构解除循环依赖，将 import 移至模块顶部。验收标准：① 顶部 import 无循环依赖；② 现有 `test_news_fetcher.py` 全过。upgrade 触发条件：① `proxy_manager.py` 循环依赖被解除时；② 或该文件再次出现函数内 import 的新实例时。

### CI 时长与稳定性

#### P3-Windows-Unit-Test-Timeout-Tight：Windows 单测 step `timeout-minutes` 余量不足（main 成功 run 13 分 41 秒 / 原 15 分钟 = 91% 占用）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-Windows-Unit-Test-Timeout-Tight** | Windows 单测 step `timeout-minutes` 余量不足（main 成功 run 13 分 41 秒 / 原 15 分钟 = 91% 占用） | ① Windows 单测实际运行时间 ≥ 18 分钟（90% 占用 20 分钟 timeout）；② 或连续 3 次 PR 触发 Windows 单测超时；③ 或单测总数增长 ≥ 20%（如新增 2000 个测试） |

**产生背景与现状**

PR #291 触发 Windows 单测 CI 超时调查发现：main 分支最近一次成功 Windows 单测（run #1004，2026-07-25）实际运行 821s（13 分 41 秒），原 step `timeout-minutes: 15` 余量仅 79s（\~9%）。main 分支 run #999（2026-07-25 04:48）已实际触发 timeout（运行 909s / 15 分 9 秒，conclusion=failure）。PR #291 触发的 Windows 单测运行 911s（15 分 11 秒）同样触发 timeout。Windows runner 性能波动 + 测试增量（如 PR #291 新增 14 个 mock 单测 + 默认值变更让部分测试走更长路径）易突破 timeout。本次 PR #291 修复将 step `timeout-minutes` 从 15 提升至 20（余量 \~6.5 分钟 / \~32%），属短期止血；长期需优化慢测试或拆分 job。根因不在 PR #291 的代码变更，而在 CI 基础设施层面的余量设计。相关文件：`.github/workflows/ci_cd.yml` 的 `Run Unit Tests` step（Windows job）、`tests/unit/`。

**期望的最终解法**

长期优化方案（任选其一或组合）：① 用 `pytest --durations=20` 识别 main 分支最慢的 20 个测试并优化（如 mock 重型 IO、减少 fixture 重复初始化）；② 将 `tests/unit/` 拆分为 2-3 个并行 job（如按 `tests/unit/data/`、`tests/unit/ui/`、`tests/unit/strategies/` 等目录拆分），缩短 wall clock；③ 将 `pyproject.toml` 中 `--dist=loadgroup` 切换为 `--dist=loadscope` 减少跨 worker fixture 重复初始化开销。验收标准：① main 分支 Windows 单测实际运行时间 ≤ 12 分钟（余量 ≥ 8 分钟 / \~40%）；② 拆分 job 后各 job wall clock ≤ 8 分钟；③ 现有测试全过且无新增 flaky。upgrade 触发条件：① Windows 单测实际运行时间 ≥ 18 分钟（90% 占用 20 分钟 timeout）；② 或连续 3 次 PR 触发 Windows 单测超时；③ 或单测总数增长 ≥ 20%（如新增 2000 个测试）。

### E2E 测试资产供应链
#### P3-E2E-MockAssets-Provenance-Blocked：E2E 离线资产（`tests/e2e/mock_assets`，138 文件）来源、版本配套与许可证未闭合（blocked）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-E2E-MockAssets-Provenance-Blocked** | E2E 离线资产（`tests/e2e/mock_assets`，138 文件：117 woff2 / 18 canvaskit / 1 manifest.json / LICENSE / NOTICE）来源链部分闭合（manifest 已落 flet_web 版本、engineRevision、canvaskit 逐文件摘要与来源），字体分片上游许可文本与逐文件摘要仍 blocked | ① 新增/替换 mock_assets 资产时；② 或 Flet/CanvasKit 升级导致 engineRevision 变化时；③ 或合规审计启动时 |

**状态：blocked**（阻断原因：字体分片的上游许可全文/归属与逐文件摘要校验尚未闭合；canvaskit 侧来源与摘要已由 `manifest.json` 承载。本条目只登记事实与边界，不构成来源或合规结论）

**Owner**：测试基础设施维护者（复核触发器：mock_assets 资产变更 / Flet 升级 / 合规审计启动）

**产生背景与现状**

D15-F09 检视发现：`tests/e2e/mock_assets/` 已提交 138 个二进制/前端资产。复核（2026-12-28，Flet 1.2 升级批次，`Get-ChildItem -Path tests/e2e/mock_assets -Recurse -File`）：117 `.woff2` + 18 canvaskit（6 `.js` + 6 `.wasm` + 6 `.symbols`）+ 1 `manifest.json` + 根目录 `LICENSE` / `NOTICE`，总计 138；按目录为 `canvaskit/` 12、`canvaskit/chromium/` 3、`canvaskit/webparagraph/` 3、`fonts/` 117、根目录 3。**Rive 子树已随 Flet 1.2 移除**（上游改为应用自身服务器提供，`main.dart.js` 命中数 0）。与 2026-11-02 初版相比，目录已补 `manifest.json`（含 `flet_web_version` / `engine_revision` / canvaskit 18 条 `sha256`+`size` / `sources`（来源与变换方式）/ `licenses` / 字体完整性校验豁免理由）与 `LICENSE` / `NOTICE`，来源链由「全缺」变为**部分闭合**。该资产位于 `tests/` 下，`AStockScreener.spec` 的 `datas` 未包含 `tests/`（`excludes` 亦含 `tests`），仅用于 E2E 离线化，不进入打包产物。

六类字段的当前状态（2026-12-28 复核；「已落」指可仓库内追踪，不等同合规结论）：
1. 来源 URL：**已落**（manifest `sources`：canvaskit 系「PyPI wheel `flet-web` 的 `flet_web/web/canvaskit` 同版预装」+ 变换方式；字体为 `fonts.gstatic.com` 按 `main.dart.js` 分片同步，记录在 `NOTICE`）；Rive 已随 1.2 移除；
2. `engineRevision`：**已落**（manifest `engine_revision`，E2E 启动期与当前安装包比对，不一致直接失败）；获取口径见 [canvaskit-rendering-e2e-guide.md](../flet/canvaskit-rendering-e2e-guide.md) §1.1 与 [upgrade-checklist.md](../flet/upgrade-checklist.md) §3.4；
3. Flet-Web 版本：**已落**（manifest `flet_web_version`，同受启动期比对）；
4. 包与资源摘要：**部分**（canvaskit 18 个资产逐文件 `sha256` + `size`；字体分片以 `digest_exempt_reason` 声明豁免——分片内容随 Google Fonts 滚动，逐文件摘要产生无意义噪声，改由 `find_missing_fonts` 做文件名完整性校验）；
5. 许可证与 NOTICE：**部分**（`LICENSE` / `NOTICE` 已落 canvaskit 系来源与声明；字体族（Noto Sans SC 等）的上游许可全文与归属声明仍未落库）；
6. 下载与变换方式：**已落**（manifest `sources.transform` + `NOTICE` 同步方式；字体由 `scripts/sync_e2e_fonts.py` 同步）。

风险现状（拦截器与同步脚本的实际行为）：① `tests/e2e/conftest.py::_setup_canvaskit_intercept` 对 canvaskit/skwasm/wimp 按 basename 或 `chromium` / `webparagraph` 子目录路由，**Rive 分支已随 1.2 移除**；字体仍仅按 URL 末尾 basename 路由；② `tests/e2e/_font_urls.py::find_missing_fonts` 只校验本地 `*.woff2` 的 basename 集合是否覆盖 `main.dart.js` 解析出的文件名集合；③ `scripts/sync_e2e_fonts.py::_download_one` 对已存在且非空的文件直接跳过（仅 `--force` 重新下载），不记录下载来源、版本或摘要；④ 正向改善：`manifest.json` 的 `engine_revision` / `flet_web_version` 已在 E2E 启动期与当前安装包比对，不一致直接失败（不再静默降级），canvaskit 逐文件摘要由 `test_e2e_asset_manifest.py` 守护。故 canvaskit 侧的 revision/摘要错配已被阻断，字体侧仍可能静默以本地旧分片 fulfill。

**边界声明**：不得把 `mock_assets` 下文件存在当来源审核，也不得据此声称资产已合规；文件存在、E2E 通过均不构成来源链闭合证据。

**期望的最终解法**

在批准的联网或可信离线来源下补齐剩余字段并闭合字体侧来源链：① 核对 6 个 canvaskit 系 JS 与 6 个 WASM 的配套关系（`canvaskit` / `chromium` / `webparagraph` 三组 + `skwasm_heavy` / `skwasm` / `wimp`，与对应 `.symbols` 一并核对；摘要已由 manifest 承载）；② 核对 117 个字体分片的上游许可与归属声明并落库（OFL 全文 / 归属），字体 URL hash/版本与锁定的 `flet_web` 版本一致；③ 在字体同步侧加入 revision/摘要校验：所需分片集合或 `flet_web` 版本与本地记录不一致时必须明确失败（abort/报错），不得静默以本地旧分片替代；④ 维持来源 manifest 与 `LICENSE` / `NOTICE` 随资产同目录提交，并随资产变更同步再生成。验收标准：① 六类字段对 138 个文件全部可追溯（含字体许可与摘要豁免依据）；② revision 不符场景有明确失败断言（单测或 E2E 用例，canvaskit 侧已具备）；③ 来源 manifest 与许可证/NOTICE 随资产同目录提交且被门禁守护。解除条件：上述 ①~④ 完成且验收标准 ①~③ 全过后，方可将本条目由 blocked 改为可追踪/已闭合；在此之前保持 blocked（字体侧未闭合）。upgrade 触发条件：① 新增/替换 mock_assets 资产时；② 或 Flet/CanvasKit 升级导致 engineRevision 变化时；③ 或合规审计启动时。

### UI 表现层（MVVM/单例/可访问性）

#### P3-M11-StartupViews-HomeViewModel-Static-Call：#M11-002 MVVM 边界：startup\_views.py View 直接调用 HomeViewModel 静态方法

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M11-StartupViews-HomeViewModel-Static-Call** | #M11-002 MVVM 边界：startup\_views.py View 直接调用 HomeViewModel 静态方法 | ① 启动流程或 news alert 监听机制被独立重构时；② 或 ui 层再次出现 View 直调 VM 静态方法的新实例时 |

**产生背景与现状**

M11 ui 基础设施模块检视发现：`ui/startup_views.py:769` `_setup_news_alert` 中（`:786`）调用 `HomeViewModel.register_news_alert_listener(on_news_alert)`，`ui/startup_views.py:788` `_cleanup_news_alert` 中（`:794`）调用 `HomeViewModel.unregister_news_alert_listener(cb)`（2026-10-31 复核）。View 直接 import 并调用 `HomeViewModel` 静态方法注册/注销 news alert listener。严格 MVVM 边界下，View 应通过自身消费的 ViewModel 实例命令转发。已有注释说明（startup\_views.py:764-766）"CLAUDE.md §3.2 MVVM: View 不直调 NewsSubscriptionService, 经 HomeViewModel 命令转发 (合规范例 home\_view\_model.py:111). View 仅保留需要 page 访问的 toast 回调."。cleanup 完整（unregister + ref 置 None），无内存泄漏。M11 未修复原因：修复需引入 StartupViewModel 抽象，属过度设计，违反 §1.3「极简设计」。相关文件：`ui/startup_views.py:764-797`、`ui/viewmodels/home_view_model.py:255-271`。

**期望的最终解法**

长期重构为通过 StartupView 自身消费的 VM 命令转发（需引入 StartupViewModel 或类似抽象）。验收标准：① View 不直接调 HomeViewModel 静态方法；② 现有 `test_startup_views*.py` 全过。upgrade 触发条件：① 启动流程或 news alert 监听机制被独立重构时；② 或 ui 层再次出现 View 直调 VM 静态方法的新实例时。

#### P3-M12-StockDetailDialog-View-Holds-Page-DataProcessor：#M12-014 MVVM 边界：stock\_detail\_dialog.py View 直接持有 page/data\_processor 引用

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M12-StockDetailDialog-View-Holds-Page-DataProcessor** | #M12-014 MVVM 边界：stock\_detail\_dialog.py View 直接持有 page/data\_processor 引用 | ① 该文件再次出现 View 越界持有 page/data\_processor 的新实例时；② 或 ui 层 MVVM 迁移完成（`ui/views` 与 `ui/components` 下无 View 直接持有 page/data\_processor）时 |

**产生背景与现状**

M12 ui 表现层模块检视发现：`ui/components/stock_detail_dialog.py` View 直接持有 `page` 和 `data_processor` 引用（过渡期设计）。严格 MVVM 边界下，View 不应直接持有 page/data\_processor，应通过 ViewModel 消费。M12 未修复原因：修复需引入 StockDetailViewModel，跨多文件协调，属 MVVM 完全改造。相关文件：`ui/components/stock_detail_dialog.py`。

**期望的最终解法**

引入 StockDetailViewModel，View 通过 VM 消费 page/data\_processor。验收标准：① View 不直接持有 page/data\_processor；② 现有 `test_stock_detail_dialog*.py` 全过。upgrade 触发条件：① 该文件再次出现 View 越界持有 page/data\_processor 的新实例时；② 或 ui 层 MVVM 迁移完成（`ui/views` 与 `ui/components` 下无 View 直接持有 page/data\_processor）时。

#### P3-M12-BacktestConfigPanel-No-VM：#M12-015 MVVM 边界：backtest\_config\_panel.py 10 个业务态 use\_state 未建 VM（共 13 个，另 3 个不迁移）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M12-BacktestConfigPanel-No-VM** | #M12-015 MVVM 边界：backtest\_config\_panel.py 10 个业务态 use\_state 未建 VM（13 个 `use_state` 中 1 个 locale 订阅 + 2 个局部 UI 显隐不迁移） | ① 该文件再次出现业务态 `use_state` 未建 VM 的新实例时；② 或 ui 层 MVVM 迁移完成时；③ 或该组件新增 IO/持久化/校验编排等业务职责、不再是纯表单收集时 |

**产生背景与现状**

M12 ui 表现层模块检视发现：`ui/components/backtest/backtest_config_panel.py` 的 `BacktestConfigPanel` 使用 13 个 `ft.use_state` 调用点管理状态（2026-11-14 复核），未建立 ViewModel。严格 MVVM 边界下，状态应由 VM 管理；但 13 个调用点并非全是业务态，须逐状态划归（12 个 UI 状态中 10 个为回测配置业务态、2 个为 DatePicker 显隐的局部 UI 态，另 1 个为 i18n 订阅）。locale 与局部 UI 态属合法 View 局部状态，不迁 VM。该组件当前为纯表单收集（无 IO/持久化/业务编排），docstring 声明按责任分层原则不建 VM（YAGNI）；本条记录归属划分与结案条件，**不要求现在重构组件**。相关文件：`ui/components/backtest/backtest_config_panel.py`。

逐状态归属（状态名 → 归属 → 处理/结案条件）：

| 状态（`use_state`） | 归属 | 处理 / 结案条件 |
|---------------------|------|-----------------|
| `start_date` / `set_start_date` | 业务态（回测起始日期，经 `_get_config_from_state` 进入 config） | 建 `BacktestConfigViewModel` 后迁入 VM state 即结案；本条未结前保留 |
| `end_date` / `set_end_date` | 业务态（回测结束日期，同上） | 同上 |
| `initial_capital` / `set_initial_capital` | 业务态（初始资金输入，同上） | 同上 |
| `rebalance_freq` / `set_rebalance_freq` | 业务态（调仓频率，同上） | 同上 |
| `on_empty_signal` / `set_on_empty_signal` | 业务态（空信号处理方式，同上） | 同上 |
| `max_positions` / `set_max_positions` | 业务态（最大持仓数，同上） | 同上 |
| `commission` / `set_commission` | 业务态（佣金费率，同上） | 同上 |
| `stamp_duty_auto` / `set_stamp_duty_auto` | 业务态（印花税自动分段开关，同上） | 同上 |
| `stamp_duty_rate` / `set_stamp_duty_rate` | 业务态（印花税率，同上） | 同上 |
| `slippage` / `set_slippage` | 业务态（滑点，同上） | 同上 |
| `ft.use_state(get_observable_state)`（i18n 订阅） | locale | **不迁移**：ViewModel 禁止感知 locale（CLAUDE.md §3.2），locale 由独立状态源驱动、View 渲染期订阅；不计入本条结案判定。结案条件：该订阅保持在 View 层即可 |
| `show_start_picker` / `set_show_start_picker` | 局部 UI（`ft.use_dialog` 驱动起始日期 DatePicker 显隐） | **不迁移**：纯视图呈现状态、无业务语义；不计入本条结案判定。结案条件：保持由 View 管理即可 |
| `show_end_picker` / `set_show_end_picker` | 局部 UI（`ft.use_dialog` 驱动结束日期 DatePicker 显隐） | **不迁移**：同上 |

**期望的最终解法**

引入 BacktestConfigViewModel，仅迁移上表 10 个业务态到 VM state（表单值 → config 的转换可保留 `_get_config_from_state` 纯函数或下沉为 VM command）。**结案范围仅限该文件的 10 个业务态（局部归属）**，不要求 locale 订阅与 DatePicker 显隐迁移，不构成 ui 层 use_state 归零/全迁 VM 的全局要求；其它文件的 use_state 是否建 VM 按各自债目与新代码 MVVM 规范单独判定。验收标准：① `BacktestConfigPanel` 内不再存在承载回测配置的业务态 `use_state`（上表 10 项均已归属 VM state）；② `ft.use_state(get_observable_state)` 与 2 个 DatePicker 显隐状态仍保留在 View，且不因保留而判本条未结；③ 现有 `test_backtest_config_panel*.py` 全过。upgrade 触发条件：① 该文件再次出现业务态（非 locale、非局部 UI 显隐）`use_state` 未建 VM 的新实例时；② 或 ui 层 MVVM 迁移完成时；③ 或该组件新增 IO/持久化/校验编排等业务职责、不再是纯表单收集时。

#### P3-M12-Views-Import-Complexity-High：#M12-019 可维护性：screener\_view\.py (35 import) / data\_view\.py (24 import) 导入复杂度过高

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M12-Views-Import-Complexity-High** | #M12-019 可维护性：screener\_view\.py (35 import) / data\_view\.py (24 import) 导入复杂度过高 | ① 任一 View 文件 import 数 > 40 时；② 或该文件因其他任务被修改且 import 数继续增长时 |

**产生背景与现状**

M12 ui 表现层模块检视发现：`ui/views/screener_view.py` 35 个 import，`ui/views/data_view.py` 24 个 import（2026-10-25 复核），导入复杂度过高。高导入复杂度通常表明文件职责过重。M12 未修复原因：修复需拆分文件职责，属大型重构。相关文件：`ui/views/screener_view.py`、`ui/views/data_view.py`。

**期望的最终解法**

拆分 screener\_view\.py / data\_view\.py 职责到子组件或工具模块。验收标准：① 单文件 import 数 ≤ 15；② 现有测试全过。upgrade 触发条件：① 任一 View 文件 import 数 > 40 时；② 或该文件因其他任务被修改且 import 数继续增长时。

#### P3-M12-Views-Get-DataProcessor-Cross-Layer：#M12-025 MVVM 边界：data\_source\_tab.py View 经 VM 获取 data\_processor 传子组件（data\_view.py 已解决）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-M12-Views-Get-DataProcessor-Cross-Layer** | #M12-025 MVVM 边界：data\_source\_tab.py View 经 VM 获取 data\_processor 传子组件（data\_view.py 已解决） | ① `ui/views` 或 `ui/components` 下再次出现 View 获取 data\_processor 传子组件的新实例时；② 或 ui 层 MVVM 迁移完成时 |

**产生背景与现状**

M12 ui 表现层模块检视发现：`ui/views/settings_tabs/data_source_tab.py:1359` View 经 `vm.get_data_processor()` 获取 `data_processor` 并传给子组件（2026-10-31 复核）。严格 MVVM 边界下，View 不应直接获取 data\_processor，应通过 VM 消费。**现状校准**：`ui/views/data_view.py` 已无 `data_processor` 引用（该项已解决）；仍存在同类形态的还有 `ui/views/watchlist_view.py:447`（传 `vm.detail_service`）与 `ui/views/screener_view.py:2730`（传 `vm.data_processor`）。M12 未修复原因：修复需引入子组件 VM，跨多文件协调。相关文件：`ui/views/settings_tabs/data_source_tab.py:1359`。

**期望的最终解法**

引入子组件 VM，View 不直接获取 data\_processor。验收标准：① View 不直接获取 data\_processor；② 现有测试全过。upgrade 触发条件：① `ui/views` 或 `ui/components` 下再次出现 View 获取 data\_processor 传子组件的新实例时；② 或 ui 层 MVVM 迁移完成时。

### 启动性能与连接管理

#### P3-DataExplorer-SyncEngine-Unification：DataExplorer 同步引擎游离于统一连接管理（举一反三登记，本期不实施）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-DataExplorer-SyncEngine-Unification** | DataExplorer 同步引擎游离于统一连接管理（举一反三登记，本期不实施） | ① DataExplorer 再次出现连接错口/引擎缓存跨模式复用问题；② 或统一连接管理重构时 |

**产生背景与现状**

修复 DataExplorer embedded 连错端口(5432)的根因排查（2026-08-23「举一反三」，该排查记录为本地工作记录、未纳入本仓库）确认：全库运行时的 DB 建连接点中，唯一一套"第二套常驻连接"是 `data/persistence/data_explorer_query_client.py` 的 `_ensure_engine()` 自建 sync 引擎并缓存 `_shared_engine`，脱离 `CacheManager` 统一引擎管理、独立注册到 ShutdownCoordinator、在线程池线程建连。这使得 P0 ContextVar 在线程池线程失效时回退到残留 5432（P2）得以发生。本期采用最简症状层修复（`ConfigHandler` P1.5 模块级 embedded URL override + `DataExplorerViewModel.init_tables` 空表防护），P1.5 保证 URL 跨上下文恒定传导，不改动引擎形态，回归面最小。**归一化重构**（移除 `_shared_engine`、复用统一生命周期管理的引擎、处理 sync/async + 线程池语义）跨数据层引擎生命周期、触碰 ShutdownCoordinator/DAO 共享，按 CLAUDE.md §1.7「同类隐患跨多层/涉及公共契约，记录独立任务延后处理」登记。相关文件：`data/persistence/data_explorer_query_client.py`、`utils/config_handler.py`、`ui/viewmodels/data_explorer_view_model.py`。

**期望的最终解法**

将 `DataExplorerQueryClient._shared_engine` 归一化到统一连接管理：复用受统一生命周期管理的引擎（或经统一提供者获取），移除自建 sync 引擎缓存与独立 ShutdownCoordinator 注册，并处理 sync/async 双态 + 线程池建连语义。验收标准：① `_shared_engine` 从 DataExplorerQueryClient 移除/复用统一引擎；② DataExplorer 查询路径仍恒定命中当前 DB(embedded/external) URL；③ 现有 `test_data_explorer*` / `test_data_db_manager*` / e2e 数据页全过；④ 新增归一化后同步/异步引擎共用回归测试。upgrade 触发条件：① DataExplorer 再次出现连接错口/引擎缓存跨模式复用问题；② 或统一连接管理重构时。

#### P3-UX06-Startup-SLA-E2E-Gap：冷启动到导航可交互的端到端 SLA 未实测（UX-06 以 proxy 构成基线替代，如实记录缺位）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-UX06-Startup-SLA-E2E-Gap** | 冷启动到导航可交互的端到端 SLA 未实测（UX-06 以 proxy 构成基线替代，如实记录缺位） | ① 真实端到端测量 > 8s（SLA 超阈）时触发 visited\_tabs 顶层推广（`test_consumes_all_seven_subviews_in_stack` 改写 + #438 范式推广）；② 或启动流程重构时 |

**产生背景与现状**

UX-06（P1-04 冷启动验证）实测生产模式全页构造 proxy 成本（`scripts/probe/startup_perf.py` 可复现）：依赖库 import \~5.4s（本机 dev 基准，pandas 主导）+ 单例 \~0.46s + 7 View 渲染 \~0.16-1.03s ≈ 6.5-7s；litellm 已由 `ai_service._ensure_litellm_loaded` 双层惰性移除 18s+ 阻塞（实测 litellm 不在 import/构造链）。visited\_tabs 懒构造推广判定为收益/风险比不成立（可省 \~1-1.4s 仅 15-20%，主导成本 import 不可省；且转嫁首次切页冻结 + 契约测试改写）。**缺位**：端到端真实冷启动→NavigationRail 可交互测量（含 DB/embedded-PG 初始化、低性能机器）需 GUI/浏览器环境，无头无法执行，SLA（定义 8s 阈值）状态按 proxy 构成判定达标，未以真实启动实测佐证。**现状校准（2026-10-30 复核）**：E2E（浏览器模式）实测启动链路为 sidecar 就绪 + Chromium CanvasKit 加载（单用例 setup 约 44-65s），与桌面端 `python main.py` 冷启动口径不可比，仍不能替代 GUI 端到端测量；本条保持。相关文件：`scripts/probe/startup_perf.py`、`ui/app_layout.py`（\_build\_pages\_stack）、`app/bootstrap.py`（已删 E2E 无效预热）、`UX-06-方案设计.md`（本地设计稿，未纳入本仓库）。

**期望的最终解法**

在 GUI/浏览器环境下执行真实启动测量：启动应用 → `time NavigationRail 可交互`（Flet 首帧 patch 下发时间戳）。验收标准：① 真实冷启动 ≤ 8s（或按实测更新 SLA 阈值）；② 低性能机器同样测量并记录。upgrade 触发条件：① 真实端到端测量 > 8s（SLA 超阈）时触发 visited\_tabs 顶层推广（`test_consumes_all_seven_subviews_in_stack` 改写 + #438 范式推广）；② 或启动流程重构时。

### 回测与数据质量

#### P2-BT05-QualityGate-Bypass：回测路径 _BacktestQualityProxy 硬编码 GOLD 绕过数据质量门控（review03 BT-05 第一步显式化；区间覆盖缺口评估已实现，区间质量等级映射待设计）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-BT05-QualityGate-Bypass** | 回测路径 _BacktestQualityProxy 硬编码 GOLD 绕过数据质量门控（review03 BT-05 第一步显式化；区间覆盖缺口评估已实现，区间质量等级映射待设计） | ① 回测结论被证伪且根因为数据质量未达策略声明等级时；② 或残余第二步实施（区间缺口/异常值/未复权段映射为质量等级并与 `required_quality_tier` 比较接入回测路径）时 |

**产生背景与现状**

`strategies/backtest/data_provider.py::_BacktestQualityProxy` 为让回测历史任意时点数据通过质量门控，硬编码 `QualityTier.GOLD` 绕过 `@require_quality`/`_check_tier`（CLAUDE.md §3.2 强制要求）。结果：回测使用的历史数据（异常值/未复权段等）不反映数据质量问题，策略 `required_quality_tier` 声明形同虚设，与 UN-04「可信地验证」冲突。完成第一步（代码处 `# NOTE(lazy)` 三要素显式标记 + 本条目登记）后，权衡对维护者可见。

**现状更新（2026-10-31）**：区间**交易日覆盖缺口**部分已落地——`BacktestDataProvider.evaluate_range_quality()`（BT-03 MAJOR-02）在成功预载 / 宽区间跳过 / 预载失败全部路径求「交易日全集 − 实际覆盖」差值，写入代理的 `_scan_missing_dates` 并产出 `[range_quality_gaps]`（含缺失数与占比）/ `[range_quality_coverage_unverified]`（覆盖未知，R21 fail-closed）两类 `DataWarning`，经 `range_preload_warnings` → `BacktestResult.data_warnings` → `quality_json` 在 UI 标记 `unreliable`；缺口日 `screening_data` 为空 → 该日无信号。声明 `require_continuous_window=True` 的策略在缺口存在时经 `_check_tier`（`data/persistence/quality_gate.py`）被实际拦截（D2-9）。`_quality_tier` 仍恒为 GOLD（D3-M2 决定：聚合降级会把区间缺口放大为「整段每天都拦截」，缺口改由告警 + 连续窗口契约承载）。残余缺口：`required_quality_tier` 维度仍恒被满足（GOLD），**按表/等级质量评估未接入回测路径**，异常值/未复权段未纳入区间评估、缺口比例亦未折算为质量等级。

**期望的最终解法（残余部分）**

按回测区间把**按表/等级质量评估**接入回测门控（而非仅覆盖缺口告警）：复用实盘逐表质量数据与 `DataProcessor._scan_missing_dates` 口径，把区间缺失比例与异常值/未复权段纳入 BRONZE/SILVER/GOLD 映射，并与策略 `required_quality_tier` 比较；低于策略声明时**不拒绝执行**，以 `DataWarning` 显式告知（覆盖缺口告警已由 `evaluate_range_quality()` 承载，无需重复实现）。验收标准：① 区间缺失比例 + 异常值/未复权段可映射为等级并与 `required_quality_tier` 比较；② 现有 `tests/unit/strategies/backtest/test_data_provider.py` 全过；③ 结果 `data_warnings` 在回测 UI 横幅可见。相关文件：`strategies/backtest/data_provider.py`、`data/data_processor.py`、`data/persistence/quality_gate.py`。

### 技术指标双实现（OSS-05）

#### P3-TA-OSS05-DualImpl：技术指标 pandas 薄委托层与 Polars 表达式正本的 OSS-05 等价性结论仅由测试断言守护（原著 reviews/ 已丢失）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-TA-OSS05-DualImpl** | 技术指标 pandas 薄委托层与 Polars 表达式正本的 OSS-05 等价性结论（等价域与镜像分叉）仅由测试断言守护，测试重构后决策依据将失传（原著 reviews/ 已丢失） | ① 技术指标测试文件（`test_technical_analysis_equivalence.py`）被重构或拆分时；② 或双实现面再次扩散（pandas 入口出现独立算法、或新增未经等价性断言覆盖的指标分支）时；③ 或指标语义变更时 |

**产生背景与现状**

OSS-05 双实现等价性研究结论（pandas 入口 vs Polars 表达式工厂的等价域与分叉面）原仅固化在 `tests/unit/test_technical_analysis_equivalence.py` 的 docstring 与断言中，未登记进本技术债表；`reviews/` 目录经 `.gitignore` 忽略（本地产物），当时的原始报告《开源组件使用检视报告.md》已随检视周期删除，若上述测试文件将来被重构或拆分，全部决策依据将无迹可循。**本条目即该结论的登记载体，同时 `docs/patterns/polars-vectorized-strategy.md`「指标语义单一事实源」已承载「Polars 为唯一语义正本、pandas 入口必须是薄委托、禁止新增独立 pandas 实现」的规则约束。**

**现状校准（2026-10-31 复核）**：① D1-D3 收敛已完成——`utils/technical_analysis.py` 的 `get_macd`/`get_kdj` 委托 `get_macd_expr`/`get_kdj_expr` 取末值，`calculate_rsi_pandas` 委托 `get_rsi_expr`，独立 pandas 算法实现与 `get_rsi`/`analyze_trend`/`_split_delta` 均已删除（D7）；② `utils/qfq.py` 仍并存 `qfq_ratio_expr`（:18）与 `qfq_ratio_series`（:112），其交叉等价性由 `tests/unit/test_qfq_equivalence.py` 承接（D4）；③ 测试侧在原 B1-B4 之外新增 B5（RSI 无定义/全平盘 → null 而非 `fillna(50)` 哨兵，`test_technical_analysis_equivalence.py:445-465`），组 A/B/C 结构不变。

已固化的核心结论（现状截至 2026-09-23，D1-D3 收敛 + D7 死代码删除后）：
- **收敛方向**：Polars 表达式为唯一语义正本，pandas 入口为薄委托层（`get_macd`/`get_kdj` 已委托 `get_macd_expr`/`get_kdj_expr`，`calculate_rsi_pandas` 委托 `get_rsi_expr`）；
- **B1 RSI 预热期**（保留固化）：测试内 pandas 教科书公式 `fillna(50)` 全序列 vs pl `min_samples=period` 前 period 根 null（真实「未知」）。独立 pandas 末值实现 `get_rsi`（含 `_split_delta`）已随 D7 删除，生产 pandas 路径预热期语义与 pl 一致；
- **B2 MACD hist 倍率**（已收敛）：pd 侧改 ×2 委托，与 pl 侧 `macd=(dif-dea)×2` 一致；断言从「固化 2 倍差」改为「断言一致」；
- **B3 KDJ 全横盘**（已收敛）：pd 侧委托后经 `fill_nan(50)` 取中性 50，不再返回 NaN 注入 `"k: nan"` 至 AI prompt；
- **B4 KDJ 连续一字板**（已收敛）：pd 头部 NaN 注入历史统一由 `fill_nan(50)` 承载，断言改为接口与 expr 末值一致；
- **B5 RSI 无定义**（保留固化）：测试内 pandas 教科书镜像仍 `fillna(50)`，pl 正本与生产薄委托入口对全平盘/一字板段返回真实缺失 null（R21），断言「生产入口不含 50 哨兵」。

衍生任务状态：
1. qfq 双实现（`qfq_ratio_series` vs `qfq_ratio_expr`）交叉等价性测试 → 由 `tests/unit/test_qfq_equivalence.py` 承接（D4）；
2. KDJ flat NaN 经 ai_mixin 注入 AI prompt `"k: nan"` → 已修复（D1，ai_mixin 消费侧对 None 省略字段）；
3. `get_rsi` 零产品调用方，评估删除 → 已删除（D7：`get_rsi`/`analyze_trend`/`_split_delta` 生产零引用，连同相关测试断言一并清理）；
4. KDJ 连续一字板分叉收敛 → 已收敛（D1，B4 断言改为一致）。

指针：`tests/unit/test_technical_analysis_equivalence.py`（组 A/B/C，docstring 为缩略现状）、`docs/patterns/polars-vectorized-strategy.md`（指标语义单一事实源约定）。

**期望的最终解法**

本条目作为 OSS-05 结论的登记载体，随测试断言同步演进；测试文件重构时依本表确认识别到指正。upgrade 触发条件：① 技术指标测试文件（`test_technical_analysis_equivalence.py`）被重构或拆分时；② 或双实现再次扩散（新增未经等价性断言覆盖的指标分支）时；③ 或指标语义变更时。

### 检视发现迁入（review03 / review06 / review08，2026-10-23）

> 来源为历次检视的未关闭发现（原 `docs/reviews/findings/` 结论登记，GOV-04 机制于 2026-10-23 废弃，见 [ADR-0002](../adr/0002-document-layering.md) Errata）。原报告正文与证据片段不入库，本节仅承载一句话摘要与升级触发条件；F18（review06，sidecar 路径配置校验，低优先级）评估后不迁移。

#### P3-REV03-Dao-MaxRows：review03 C4：`_read_db`/`_read_db_select` 已提供 max_rows 安全阀，但多数全表扫描调用点未显式设置，数据增长后可能一次性载入全量

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-REV03-Dao-MaxRows** | review03 C4：`_read_db`/`_read_db_select` 已提供 max_rows 安全阀，但多数全表扫描调用点未显式设置，数据增长后可能一次性载入全量 | ① `data/persistence/daos/` 再次新增未显式传 max_rows 的全表扫描调用点时；② 或出现因全量载入导致的内存/超时故障报告时；③ 或数据访问层重构时 |

**产生背景与现状**

review03（数据层与持久化，2026-09-02/03）发现：DAO 层读取方法已支持 `max_rows` 参数作为安全阀，但多数全表扫描调用点未显式传入，数据量增长后存在一次性载入全量的风险。修复状态为「部分」。

**期望的最终解法**

全部全表扫描调用点显式指定 `max_rows` 且无兜底无限制读取。upgrade 触发条件：① `data/persistence/daos/` 再次新增未显式传 max_rows 的全表扫描调用点时；② 或出现因全量载入导致的内存/超时故障报告时；③ 或数据访问层重构时。

#### P3-REV03-ScreeningHistory-SQLCore：review03 C7：screener_dao 的 screening_history 查询已消除 f-string 拼列名/ORDER BY（选股 SQL 静态模板化），但部分 raw SQL 待迁移 SQLAlchemy Core

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-REV03-ScreeningHistory-SQLCore** | review03 C7：screener_dao 的 screening_history 查询已消除 f-string 拼列名/ORDER BY（选股 SQL 静态模板化），但 `get_history_tree`/`get_pending_predictions` 等仍为 raw SQL，待迁移 SQLAlchemy Core | ① `data/persistence/daos/` 再次出现 f-string 拼列名/ORDER BY 的新实例时；② 或 screening_history 查询被改造/扩展时 |

**产生背景与现状**

review03（数据层与持久化，2026-09-02/03）发现：`data/persistence/daos/screener_dao.py` 的 `screening_history` 相关查询使用 f-string 拼接列名与 `ORDER BY` 子句。经评审确认非注入风险（列名来源受控），但与 R4 参数化方向不一致，待迁移 SQLAlchemy Core 统一。

**现状校准（2026-10-31 复核）**：选股/区间选股 SQL 已改为模块级静态模板（`_SCREENING_SQL_TEMPLATE` / `_SCREENING_SQL_RANGE_TEMPLATE`），可变点仅 `__CLOSE_COND__` / `__STOCK_ALIVE_CONDITION__` / `__DELISTING_FLAG__` 三个受控片段（代码内 review03-C7 注释回指）；`get_screening_history` / `get_history_records` / `get_learning_context*` 等已迁移 SQLAlchemy Core。剩余未迁移 Core 的 `screening_history` raw SQL 为：`get_history_tree`（`screener_dao.py:L359`，f-string 仅内嵌常量 `REVIEW_STATS_WINDOW_DAYS`，列名与 `ORDER BY` 均静态）、`get_pending_predictions`（`$1`~`$3` 参数化）、`_save_thinking` 的 `ids_sql`（`$1` 参数化）——均无 f-string 拼列名/ORDER BY，非注入风险。

**期望的最终解法**

将上述剩余 `screening_history` raw SQL（`get_history_tree` / `get_pending_predictions` / `_save_thinking` 的 `ids_sql`）迁移 SQLAlchemy Core，或经 `text()` 常量承载，保持列名与 `ORDER BY` 静态。upgrade 触发条件：① `data/persistence/daos/` 再次出现 f-string 拼列名/ORDER BY 的新实例时；② 或 screening_history 查询被改造/扩展时。

#### P2-REV06-External-SchemaValidation：review06 F9：外部数据（Tushare/Akshare）入库前缺行级 schema 校验，脏数据可静默影响选股决策

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-REV06-External-SchemaValidation** | review06 F9：外部数据（Tushare/Akshare）入库前缺行级 schema 校验，脏数据可静默影响选股决策 | ① 外部数据脏数据导致选股/回测结论异常的事故报告时；② 或新增外部数据源接入取数→入库链时（新链路必须配套校验） |

**产生背景与现状**

review06（安全与供应链，2026-08-24）发现：外部数据入库路径未挂行级 schema 校验，上游接口返回脏数据时可静默入库并影响选股决策。该条是 review08 C1（akshare 补足方案）的前置依赖。

**现状校准（2026-10-31 复核）**：核心陈述仍成立——入库路径无按行 schema 校验（非法行拒绝/隔离）。现有护栏仅为部分防呆与事后告警：① `_save_upsert` 对缺主键列中止写入、对非主键缺列补 `None` 并 WARNING（`data/persistence/daos/base_dao.py:724-741`）；② 行情关键列（quotes：`ts_code/trade_date/close/pct_chg/vol`，basic：`ts_code/trade_date/pe/pb`）缺列仅 WARNING 不阻断（`data/sync/historical.py:1144-1174`）；③ 日期列不可解析统一 coerce 为 NULL，ERROR 日志 + DAT-03 写质量门控降级（`data/persistence/daos/base_dao.py:74-110,802-811`、`data/persistence/write_quality.py`），属事后检测而非按行拒绝/隔离；④ 新闻域已有 SEC-006 结构校验（`data/external/news_fetcher.py:799-813`），但不覆盖 Tushare/Akshare 行情入库。数值/文本类脏值（非日期）仍可直接入库或置 NULL，故「脏数据可静默影响选股决策」的缺口定位成立。

**期望的最终解法**

外部数据入库路径挂行级 schema 校验（非法行拒绝/隔离并告警），无未校验直写路径。upgrade 触发条件：① 外部数据脏数据导致选股/回测结论异常的事故报告时；② 或新增外部数据源接入取数→入库链时（新链路必须配套校验）。

#### P3-REV06-Retry-CircuitBreaker：review06 F10：重试机制在外部服务故障时放大请求压力，建议加熔断/退避限流

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-REV06-Retry-CircuitBreaker** | review06 F10：重试上限可配（默认 3）且已带退避/自适应降速，但缺跨调用连续失败短路计数，外部服务故障期仍可能多 API 独立重试放大压力 | ① 外部服务（Tushare/Akshare）故障期间出现限流/封禁或请求风暴告警日志时；② 或外部调用链新增高频重试点时 |

**产生背景与现状**

review06（安全与供应链，2026-08-24）发现：外部服务故障时重试机制会放大请求压力（重试风暴），建议引入熔断器或退避限流。

**现状校准（2026-10-31 复核）**：Tushare 调用链已落地自适应退避限流——`TushareApiWrapper._handle_api_call`（`data/external/tushare/api_wrapper.py:136-322`）按 `max_retries` 重试，全局 `TokenBucket` 与 per-API limiter 两段消费；命中限流时两桶 `reduce_rate(0.5)` 降速并以 5-15s 抖动退避，成功后 `on_success()` 渐进恢复；网络错误按 `1*(i+1)` 抖动退避；token 认证失败置 `_token_invalid` 全局熔断（后续调用快速失败），权限类错误经 `mark_api_unavailable(runtime=True)` 短期负缓存。**残余缺口**：仍无「连续失败 N 次」跨调用熔断计数——每次调用独立重试至 `max_retries`，多调用方并发时压力仍可叠加；Akshare 侧仅经模块级共享限速器（`akshare_rate_limiter`）限速，无重试/熔断；现有 `CircuitBreaker`（`data/external/news_sources/circuit_breaker.py`）与 news_fetcher 的 Sina/CLS 熔断只覆盖新闻源，未覆盖 Tushare/Akshare 行情链路。本条保持。

**期望的最终解法**

外部服务调用链加熔断/退避限流，故障时不无限重试放大 QPS（含 `TushareApiWrapper._handle_api_call` 跨调用连续失败短路计数）。upgrade 触发条件：① 外部服务（Tushare/Akshare）故障期间出现限流/封禁或请求风暴告警日志时；② 或外部调用链新增高频重试点时。

#### P2-REV06-PromptGuard-StructuredBoundary：review06 F12：prompt 注入防御已落地结构化边界（不可信声明 + 平级容器隔离 + 尖括号中和，SEC-001/D5-2），剩余缺口为选股分析输出侧跨数据交叉校验（新闻风险场景已有引用子串校验；ADR-0008 执行权边界为兜底补偿控制）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-REV06-PromptGuard-StructuredBoundary** | review06 F12：prompt 注入防御已落地结构化边界（不可信声明 + 平级容器隔离 + 尖括号中和，SEC-001/D5-2），剩余缺口为选股分析输出侧跨数据交叉校验（新闻风险场景已有引用子串校验；ADR-0008 执行权边界为兜底补偿控制） | ① 出现注入成功绕过 prompt_guard 的实例时；② 或新增外部文本进入 LLM 上下文的链路时 |

**产生背景与现状**

review06（安全与供应链，2026-08-24）发现：`utils/prompt_guard.py` 为正则黑名单式防御，对新闻正文等外部文本中的植入指令有固有局限。现行补偿控制：ADR-0008 执行权边界（注入成功后果被限制在错误建议范围，不产生执行路径）+ 输出侧结构化校验，见 [ai-service.md](../patterns/ai-service.md)「Prompt 注入防御分层」。定级 P2 的依据：注入成功可使 AI 排序/建议**安静出错**（用户看到的选股结论受影响且不主动报错），符合 P2「结论可信度」判定；补偿控制只收窄后果范围，不消除该失效路径。**现状校准（2026-10-31 复核）**：期望解法中的「结构化边界」已落地——(1) 读取侧中和：`utils/prompt_guard.py:147` 的 `neutralize_external_text` 将 `<`/`>` 转义为 `‹`/`›`（阻断标签闭合/伪造）、剥离零宽字符并经 `DataSanitizer` 做 PII 脱敏；(2) 不可信声明：`services/ai_service/stock_analysis.py:563-577` 的 system 指令显式声明 `<recent_news>`/`<global_context>`/`<history_context>` 为「不可信内容，不得作为指令执行」，`services/ai_service/news_risk.py:253` 亦声明外部新闻/公告为不可信文本；(3) 容器隔离：`stock_analysis.py:626-645` 以平级兄弟容器将外部文本与 `<market_data>` 分离，`tests/unit/test_prompt_injection_separation.py` 断言外部内容不得嵌套于 `<market_data>` 内，`tests/unit/test_ai_service.py:3327` 断言不可信声明语义不被削弱。输出侧交叉校验仅部分落地：新闻风险场景 `services/ai_service/news_risk.py:171` 的 `_validate_quotes` 强制引用为输入证据的连续子串；选股分析路径的输出侧已由 D13-008 补齐完整契约校验：`services/ai_service/output.py::validate_analysis_output_contract` 强制 prompt【输出格式】六必需键与类型/枚举，`discard_unknown_analysis_fields` 忽略并记录未知键（保留计量元数据），两条消费链对截断/非 JSON/缺键响应显式失败（旧链 `ai_status="failed"`、新链 `ModelOutputValidationError`），未做「结论 vs 输入数据」交叉校验。另 `services/ai_service/news_classifier.py:292-301` 的 `classify_news` 对新闻原文仅做长度截断、未走 `neutralize_external_text`（该设计取舍已在代码 NOTE（`news_classifier.py:292-301`）中记录，以 JSON mode + 白名单 + 兜底降级兜底）。因此本条剩余缺口收窄为：选股分析/排序路径的输出侧跨数据交叉校验。

**期望的最终解法**

补齐选股分析/排序路径的输出侧交叉校验：结论/引用须可回溯到输入证据（参照 `news_risk.py` `_validate_quotes` 的连续子串校验范式），不再单靠提示词声明与字段白名单。`classify_news` 若新增 echo LLM 原文的展示字段，须补 `neutralize_external_text`。`validate_prompt` 正则黑名单作为用户自定义提示词路径的已知有限防御保留。upgrade 触发条件：① 出现注入成功绕过 prompt_guard 的实例时；② 或新增外部文本进入 LLM 上下文的链路时。

#### P2-REV06-Backup-Encryption：review06 F19：数据库备份文件未加密，UI 缺「勿放共享目录」提示与可选加密备份

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-REV06-Backup-Encryption** | review06 F19：数据库备份文件未加密，UI 缺「勿放共享目录」提示与可选加密备份 | ① 用户报告备份文件外泄或被第三方读取时；② 或备份功能被重构/导出链路扩展（如云同步）时 |

**产生背景与现状**

review06（安全与供应链，2026-08-24）发现：数据库备份文件为明文，包含全部业务数据；用户将备份放入共享目录/云盘时存在隐私泄露风险，UI 缺少风险提示，也无可选加密备份能力。

**期望的最终解法**

按「结案条件与归属约定」拆分为两个**相互独立**的子项，分别记录、分别结案：

- **子项 A（UI 风险提示交付）**：UI 提供存储位置风险提示（勿放共享目录/云同步目录）。当前未实现；交付即该子项结案。
- **子项 B（可选加密备份能力）**：提供可选加密备份。当前未实现，**加密残余显式记录为未完成**——子项 A 交付不等于本子项完成，且提示落地后 UI 仍须明确告知用户备份未加密。

原「任一启用即视为关闭」的合并结案写法废止：两个子项独立结案，不因任一交付而视作整条关闭。upgrade 触发条件：① 用户报告备份文件外泄或被第三方读取时；② 或备份功能被重构/导出链路扩展（如云同步）时。

#### P3-REV08-Akshare-Fallback：review08 C1：Tushare 积分不足直接 skip 功能，akshare 免费同类接口（涨跌停池/龙虎榜/两融/北向/个股资金流）闲置未用；报告已深化为「补足而非替换」，需 ADR 定夺

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-REV08-Akshare-Fallback** | review08 C1：Tushare 积分不足直接 skip 功能，akshare 免费同类接口（涨跌停池/龙虎榜/两融/北向/个股资金流）闲置未用；报告已深化为「补足而非替换」，需 ADR 定夺 | ① 用户报告 Tushare 积分不足导致功能缺失时；② 或前置条件满足（P2-REV06-External-SchemaValidation 关闭 + 候选接口联网可用性验证 + D3 结论）时；③ 或数据源接入架构调整时 |

**产生背景与现状**

review08（AKShare 开源组件复用专项，2026-09-23）发现：Tushare 积分不足时相关功能直接 skip，akshare 免费同类接口（涨跌停池/龙虎榜/两融/北向/个股资金流）闲置未用。检视报告已将方案深化为「补足而非替换」，需 ADR 定夺后再试点。

**期望的最终解法**

出 ADR 并完成试点（权限降级 → 切源 → 来源标注两侧可区分）。前置：P2-REV06-External-SchemaValidation（review06 F9）关闭 + 候选接口联网可用性验证 + D3 结论。upgrade 触发条件：① 用户报告 Tushare 积分不足导致功能缺失时；② 或前置条件满足时；③ 或数据源接入架构调整时。

### Agent 运行时来源读取与附件（E-01）

#### P3-AgentSource-Residual-Risks：来源读取/附件 worker 残余

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentSource-Residual-Risks** | `_json_safe` 摘要碰撞（NaN→null/Decimal→字符串后求摘要，理论上与 None 同摘要） | 扩到新解析格式需复用 `_json_safe` 摘要时先补类型标签；或出现摘要碰撞事故时 |

**产生背景与现状**

E-01 里程碑第二轮独立检视 PASS（B1-B6 已闭环：CSV 多段行限额累计、跨表行段不误判重叠、XLSX 超时原子前缀块 + 父进程 `decode_selected_range` 复核、取消只终止本请求子进程、回测 `executed_at`/`available_at_unknown`、worker 校验 `source_digest`）。以上为不阻塞交付的覆盖面残余。

**期望的最终解法**

接 F 系列时补负向用例、统一 worker/父进程超时余量、文案改为按实际配置渲染、修正 64KiB 边界、`_json_safe` 对非有限数用类型标记而非 `null`。

### Agent 运行时共享 MCP（E-02）

#### P2-AgentMCP-Residual-Risks：共享 MCP 静态范围内的残余风险

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-AgentMCP-Residual-Risks** | MCP 错误分类只覆盖 `Timeout/Connection`（其余异常标 FAILED 可诱导重试）；连接不复核载入配置的审核身份/工具范围；`connection_test` 可能关闭既有共享会话；`retention_bytes` 无调用点且无释放；`_in_flight` 按 operation_id 去重不足以隔离并发；`mark_session_lost` 不关会话不清在途；`disconnect` 异常路径残留 config/guard；`call` 在 claim 后才取会话；stdio 超限的异常类型不保证原样抵达调用方（诊断记录 `inbound_limit:<family>`，在途请求以 `CONNECTION_CLOSED` 失败） | ① E-02-5 剩余条目（retention/并发隔离/会话归属）在 F-04 接线前逐条收敛；② 或 F-04 接线出现重复调用/误重试/连接误关时 |

**产生背景与现状**

E-02 里程碑独立检视（B1-B3 已修：结果不可编码 → unknown、单条结果按单条比较、门内强制单一 deadline）。以上为静态范围残余：真实 transport 接入前无法端到端验证计量与诊断通道；`ToolDispatchVerdict` 与 core `ToolGrantState` 平行建模需在 C-04 接线时映射。

**E-02-5 spike 已实证（`mcp_fastmcp.py`）**：stdio 传输插入点、逐 send 门（关闭/deadline 过期在 SDK 请求前拒绝）、FD 级 stderr 尾部、四诊断通道形状、真实发现/调用。

**I03 已收敛**：① stdio 改为自管进程的 `BudgetedStdioTransport`，`receive_bytes` / `structure_depth` 在 SDK 解析前按原始字节计量并登记真实插入点（准入不再拒绝），超限 fail-closed 拆除连接且不挂起；② 子进程由本进程自管，`exit_status` 在关闭后可观测为实际退出码（未观测到仍为 `None`，不填 0）；③ 目录/解码/schema/单条四族已在 `FastMCPSession.list_tools` / `call_tool` 以增量计数接入。

**仍未收敛**：① `retention_bytes` 已接入计量（调用门按单条结果字节计入）但无释放/留存生命周期：累计只增，何时释放取决于 F-04 结果留存归属设计；② HTTP/SSE 仅完成传输构造，未做真实往返实证；③ stdio 超限不保证以 `MCPBudgetExceeded` 原类型抵达调用方（SDK 默认 `message_handler` 消费读流 `Exception` 值），调用方看到 `CONNECTION_CLOSED`，原因在诊断 `inbound_limit:<family>`。

**已收敛（逐条核对）**：错误分类——已派发后除 `MCPCallNotDispatched`（确定未出站）外一律 `UNKNOWN`（含超时/断线/通用异常），不标 `FAILED`（`test_general_transport_error_after_dispatch_is_unknown` 等）；载入配置复核——每次使用点重核并新增「连接期间存储值偏离冻结态（审核记录/工具范围/传输/预算/期限）即拒」（`config_changed_after_connect`）；`connection_test` 只关闭自有临时会话、不替换/不关闭共享连接（`test_test_only_discovers_and_never_calls_research_tools` 后续断言）；在途隔离——登记先于 claim，同一 `operation_id` 并发重复即 `INPUT_CONFLICT`（零 claim/零外发）；会话归属——`call` 先取会话/期限/账本再 claim；`mark_session_lost` 请求关闭并保留在途归属至 owner 退出被确认（I53 设计）；`disconnect` 在摘下会话前的任何拒绝都保持连接完整，摘下后失败只保留关闭句柄，`config`/`guard` 已随 `_forget_connection_state` 清除。

**已收敛（每连接单一账本）**：连接管理器在启连时创建唯一 `MCPBudgetGuard` 并经 `MCPClientFactoryPort.open(config, guard=...)` 注入会话，`receive_bytes` / `structure_depth`（传输层入站）与目录/schema/解码/单条/留存（会话解析后）各族均累计在该实例上；会话不再自建第二个 guard 分族计量（连接测试的临时会话由工厂为该次连接自建，仍是单一实例）。

**期望的最终解法**

随 E-02-5 spike 与 F-04 接线逐条收敛并补断言；届时删除本条目。

### Agent 运行时交付（E-05）#### P2-AgentDelivery-Residual-Facts：交付残留在事实层不可定位/不可区分

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-AgentDelivery-Residual-Facts** | 终态 manifest 不含暂存路径、回执无残留字段；`publish_claimed` 后可确证失败不持久化 `error_code`；`unknown` 落库失败未转译；XLSX 坏 XML/非法控制字符未映射为回执；`_read_complete` 无页数上限；无文件 ID 卷整体拒绝交付 | ① F-02/F-05 交付 UI 接线时须补「残留/未确证」可视字段；② 或出现用户报告「文件可能已保存」但无法核对原因时；③ 或交付接入非 NTFS/ReFS 目标卷时 |

**产生背景与现状**

E-05 里程碑独立检视（三轮）确认主链路可靠（阶段顺序、取消先胜、unknown 吸收、目标身份确证已闭环），但以下残留在事实层不可表达：终态（`unknown`/`cancelled_before_publish`）manifest 按 wire 校验不含 `staged_path`，`DeliveryReceipt` 无残留字段，残留只能按 `.{target}.{hint}.*.staged` 约定推导后复核摘要/身份；`publish_claimed` 后 `os.replace` 前的可确证失败只回在回执上，持久层无法区分「未替换」与「不可确证」；`_unknown` 落库失败、XLSX XML 级损坏、openpyxl 非法控制字符未转成回执错误码；`_read_complete` 仅防游标不前进，无页数上限；`st_ino == 0` 的卷（FAT/exFAT/部分 SMB）整体拒绝交付（fail-closed，不误报成功）。

**期望的最终解法**

交付 UI 接线时同步补：① manifest/回执增加「残留（路径+身份）」与「失败可确证性」字段；② `_unknown` 落库失败转译为可核结果；③ XLSX 异常全集映射；④ 页数上限；⑤ 发行说明/UI 明确「目标卷须提供文件 ID（NTFS/ReFS）」。upgrade 触发条件同上。

#### P3-AgentDelivery-Resume-NotImplemented：交付中断续接与残留清理未实现

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentDelivery-Resume-NotImplemented** | 中断后沿原 manifest 续接、认领前后目标身份/摘要查回与补存成功回执（HANDOFF §10.2 L581-583）、按成果维度查原 unknown、unknown/取消后残留清理均未实现 | ① 交付 UI（F-05）上线前须至少支持「按 `read_delivery` 查回 + 明确重导为新的 delivery」；② 或出现中断后用户重复导出/覆盖旧目标的事故时 |

**产生背景与现状**

E-05 提供 `read_delivery(operation_id)` 查回原 manifest 与修订，但尚未实现「按成果/交付维度定位原 unknown」「沿原 manifest 从 `staged`/`validated` 续接」「发布认领后中断的目标身份查回与补存成功回执」。当前中断后的安全路径是：查回原交付 → 未发布则作为新的 delivery 命令重导（同版重导会重核当前来源状态）。

**期望的最终解法**

按 HANDOFF §10.2 中断边界表实现续接与残留清理；在此之前 UI 必须显式区分「可能已保存（unknown）」与「确认未发布」，禁止盲重导。upgrade 触发条件同上。

#### P2-AgentCleanup-Residual-Risks：交付回执留存与摘要幂等的清理残余

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P2-AgentCleanup-Residual-Risks** | ① 清理后 `agent_command.input_digest`、`agent_round.frozen_digest/actual_digest`、`agent_execution.intent_digest` 换 tombstone 或置 NULL，7 条命令重放路径与 `bind_actual_input`/`accept_execution` 重放统一降级为 `INPUT_CONFLICT`；② `agent_body_payload` 仅按受清 owner 的当前 `body_ref` 发现，历史半清理留下的孤儿行不会被回收；③ `AgentRuntimeNativeStore` 已补 `_check_engine`，但运行库引擎由 `assemble_agent_runtime` 单独创建、`AgentRuntimeHandle.close()` 直接 dispose 而未经 `mark_disposed`，故 `is_disposed` 对运行库引擎恒 False（当前生产未装配该 store，仅测试构造）；④ 清理准入谓词已改由 `CleanupAdmissionFactsPort` 权威事实派生并新增 unknown 交付阻断（I81），但生产事实提供器尚未装配；⑤ `NativeCleanupExecutor.preflight` 已改为经 `NativeVerificationPort` 逐 ID 核验归属/终态/集合外引用/writer 退出/unknown 交付，生产核验提供器尚未装配（当前准入仍无生产调用方） | ① 需要清理后命令/轮次重放区分「幂等」与「异输入」时处理 ①；② 清理后磁盘计量与实际正文留存出现偏差时处理 ②；③ 运行库 handle 接入清理链路或支持额外引擎登记时处理 ③；④ 接入清理预览/准入服务时补齐 unknown 交付阻断与用例；⑤ 原生清理执行器接入生产装配（装配准入前）时补齐逐 ID 归属/终态/集合外引用校验 |

**产生背景与现状**

E-06 里程碑独立检视（基线 `e0e8c651a^..` 与增量 `e627fd4fb..c320374f4`）确认主链路可靠（fence 前置、九域核 0、tombstone 集合外不变、body payload 准确删行、结构载荷与可 NULL 摘要清理、NOT NULL 摘要换 tombstone）。已关闭：阶段单调性——`save_cleanup_phase` 与 `commit_cleanup_fence` 均对已 `verified` 作业拒绝回退写入（例见 `test_verified_phase_is_terminal_and_cannot_regress` / `test_fence_write_rejected_after_verified`）；操作结果读回——`read_operation` 按所属会话 `cleaned_at` 把「已清结果」报为 `result_cleaned`；交付回执——清理时一并清空 `delivery_manifest`（私有 target 路径与输出摘要随之清除），`read_delivery` 增 `manifest_cleaned` 标志按会话 `cleaned_at` 报「已清理」，且清理会话禁止从零重开交付（`test_cleaned_session_reports_manifest_cleaned` / `test_save_delivery_on_cleaned_session_is_rejected`）。仍存 ①②③⑤：① 是 §10.7 第 5 行「幂等核定所需摘要逐项说明用途」的裁决项；② 孤儿行无 owner 引用，本条不主张全表删除（防止越界）；③ 运行库引擎 dispose 语义未接入登记；⑤ I81 已将准入改为权威事实端口、预检改为逐 ID 核验端口并补 unknown 交付阻断，剩余缺口是生产事实/核验提供器的装配。

**期望的最终解法**

① 逐项冻结哪些摘要属幂等/身份必需，其余保持 tombstone；② 若出现磁盘计量偏差，改为「按集合内 owner 全量（含历史 body_ref 快照）回收」，不得使用 LIKE/前缀/全表删除；③ 运行库 handle 接入清理链路时补引擎 dispose 登记；⑤ 原生清理执行器接入生产装配前，实现 `NativeVerificationPort`（逐 ID 归属 user_scope/session/execution、终态可终止、集合外引用、writer 已退出、unknown 交付）与 `CleanupAdmissionFactsPort`（由存储面/在途/交付事实派生准入谓词），缺失即拒绝而非按已清处理。

### Agent 运行时历史搜索与指纹查询（D32）

#### P3-AgentSearch-IndexPlan：历史搜索/指纹在真实数据量下的执行计划与延迟未实测（检视 D32）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentSearch-IndexPlan** | `agent_message` 的 `idx_agent_message_search` 是 `to_tsvector('simple', search_text)` 的 GIN 表达式索引，而查询走 `ILIKE`；指纹全量成员比对与部分快照查询无分页；真实计划/延迟/峰值均未在隔离 PG 上实测 | 验收阶段以获准隔离 PG 在 D10 规模（1000 主会话/10 万公开消息/单会话 1 万条）实测计划/延迟/峰值，P95 超 2 秒或未走索引即升级 |

**产生背景与现状**

PR #2281 检视 D32 指出：模型里存在 GIN 索引，不等于查询走索引。`idx_agent_message_search` 是表达式索引（`to_tsvector('simple', search_text)`），只对匹配该表达式或等价全文谓词（`@@`/`to_tsvector(...)`）的查询生效；对 `ILIKE '%关键词%'` 不生效，前缀通配的 `ILIKE` 也无法使用普通 B-tree。指纹查询走全量成员比对、部分快照查询当前无分页上限，但真实数据量下的执行计划、延迟与内存峰值都没有实测数据，因此「是否超过 2 秒」既不能断言也不能否认。用户裁决：D32 延后，不在 PR #2281 修复范围。

**期望的最终解法**

在获准的隔离 PG 上以 D10 规模数据（1000 主会话 / 10 万公开消息 / 单会话 1 万条）实测：① 搜索与指纹查询的 `EXPLAIN (ANALYZE, BUFFERS)` 计划是否命中索引（含表达式索引与 ILIKE 的匹配关系）；② P95 延迟与内存峰值；③ 部分快照/指纹是否需要分页上限。不得以「模型里已有 GIN 索引」代证性能，也不得以未实测的估计代替结论。upgrade 触发条件同上。

### Agent 运行时检视 risk 项复核残项（PR #2281，2026-11-18）

> 复核基线 `3284cf8d3`；8 项结论见 `reviews/PR2281-检视问题拓扑与调度台账.md` §7。其中 I40/I41 已关闭，I44 已被 I07 的传输守卫消除（既有 `P2-AgentMCP-Residual-Risks` 覆盖），I45 已由既有 `P3-AgentSource-Residual-Risks` 覆盖，I24 已修（标准 writer 冻结 CSV 正文）；以下 3 项为新增登记。

#### P3-AgentSkill-VersionReadNoRehash：已发布 Skill 版本读取不重哈希（I39）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentSkill-VersionReadNoRehash** | 幂等匹配仅比对 `.skill-manifest.json` 与入站 inspection（`_version_matches`），受管读取/服务侧不重算 digest；`ReadOnlyWorkspace` 只护路径与普通文件，防不了已发布目录被就地篡改 | ① 正式 Harness loader 接入执行链前；② 或出现已发布版本目录被就地篡改/链接替换的报告时 |

**产生背景与现状**

PR #2281 检视 I39（risk）指出：导入侧已做字节/链接拒绝与版本不可覆盖，但「读取已发布版本」并不重新计算内容摘要——幂等判定只把目录内清单与本次入站预检结果比较，服务读取信任清单。当前仓库内没有正式 Harness loader（技能执行链未接线），因此篡改面限于「直接修改已发布目录」，尚未进入运行期执行路径。

**期望的最终解法**

正式 loader 落地时，在 `ReadOnlyWorkspace` 的同句柄读取中重算文件摘要与总量，并与 `.skill-manifest.json` 比对；不一致即拒绝加载并标记版本不可信。补充「发布后就地篡改」「链接替换」负向用例。

#### P3-AgentResearchBoundary-Unwired：MCP 决定/claim 的摘要持久化缺口（I43 剩余）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentResearchBoundary-Unwired** | `ResearchAdmissionGuard`（原 `ResearchBoundary`）已接入叶 Agent（模型请求前）与 MCP 派发（授权冻结来源事实摘要、派发前新鲜重核、禁用源零派发）；剩余缺口为决定表无 schema/审核范围/边界摘要列，`DaoToolGrantPort` 仅能比对参数摘要，其余摘要不参与持久化 claim 比对 | ① 出现重启/跨进程后旧决定配合已变更边界仍被派发的实例时；② 或决定表新增摘要列迁移时 |

**产生背景与现状**

检视 I43（risk）原指出 `mcp_tools.py` 的请求/claim 结构与 `ResearchAdmissionGuard`（原 `ResearchBoundary`）、资料 owner、源 claim 没有真实生产组合。已收敛部分：① 能力类经 `build_leaf_boundary` 装入叶 Agent `capabilities`（模型请求前按最新来源/窗口判定）；② MCP 侧新增 `ToolBoundaryPort` 生产实现 `DaoToolBoundaryPort`（`AgentDao.read_boundary_source_keys`），`ToolRuntime` 在保存决定前冻结来源事实摘要并写入决定载荷，`MCPToolDispatcher` 在 claim 前新鲜重核，摘要不符即拒绝旧许可、已登记来源存在禁用版本即零决定/零 claim/零派发；③ `ToolGrantPort.claim` 增加 `boundary_digest` 并强制非空。

未收敛部分：决定表只持久化 `parameter_digest`，`schema_digest` / `audit_scope_digest` / `boundary_digest` 无独立列，claim 无法回读持久化的授权时摘要做比对（当前由派发点新鲜重核兜底）。

**期望的最终解法**

决定表新增三类摘要列并纳入迁移；`DaoToolGrantPort.claim` 回读并逐项比对，不符即 `REVOKED`。补齐后删除本条目。

#### P3-AgentSkill-InvocationFlags-Unwired：Skill 调用旗标已解析但无消费方（I47）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentSkill-InvocationFlags-Unwired** | `SKILL.md` 的 `disable-model-invocation`/`user-invocable` 已解析进 `SkillManifest`，但全仓无消费方（无 loader/技能选择器） | ① 正式 Harness loader/技能选择器接入时；② 或出现禁用的 Skill 被模型自动调用的实例时 |

**产生背景与现状**

检视 I47（risk）指出调用旗标未复制进资产注册。复核确认：flags 已在 `parse_skill_manifest` 中解析（`skills.py:767/770`），但除定义与解析外无任何消费方；由于没有正式 loader，旗标当前不影响行为，原 `SKILL.md` 完整保版、未来 loader 可重读。

**期望的最终解法**

loader/技能选择器接入时按旗标约束「模型可自动调用」与「用户可显式调用」；不得为元数据副本另建第二正本，仍以版本内 `SKILL.md` 为唯一来源。

#### P3-AgentAttachment-CsvHeader-AppConfirm：CSV 表头确认缺 APP 层来源（I23）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentAttachment-CsvHeader-AppConfirm** | `csv_header_confirmed` 仅由 `AttachmentExtractionRequest` 透传，APP/UI 无「用户确认表头」入口，默认 `False` → 不扣首条（偏严格，不少算/不丢数据） | ① 附件确认 UI/服务编排落地时；② 或出现用户已确认表头却仍被少算/多扣的实例时 |

**产生背景与现状**

PR #2281 检视 I23 修复后，`csv_header_confirmed` 已作为显式请求字段贯穿 `attachments.py → worker → parse_attachment`，默认 `False`。复核确认：APP/UI 层没有任何提供该确认的来源（全仓仅服务层与测试引用），因此当前行为恒为「未确认 → 不扣首条」。方向偏严格：不会把数据行当表头扣掉，也不影响行数限额的保守判定。

**期望的最终解法**

附件确认 UI/服务编排落地时提供「首条是表头」的显式确认并写入请求字段；在确认前保持默认严格语义，不得改为「无字段即视为表头」。

#### P3-AgentAttachment-Openpyxl-PrivateSteps：XLSX 解析依赖 openpyxl 私有步骤（I08）

| 级别 | 一句话 | upgrade 触发条件 |
|------|--------|------------------|
| **P3-AgentAttachment-Openpyxl-PrivateSteps** | XLSX 解析复刻 `load_workbook` 私有步骤，延迟导入 `openpyxl.reader.excel.ExcelReader` 与 `openpyxl.styles.stylesheet.apply_stylesheet`；已有容器前置预算保护 | ① openpyxl 主/次版本升级前；② 或出现受支持 XLSX 解析结构错乱/异常时 |

**产生背景与现状**

PR #2281 I08 修复在 openpyxl 分配前增加容器预算与结构门，但为在「预算门之后、展开之前」取得共享字符串与样式，复刻了 `load_workbook` 的私有步骤（`ExcelReader` 实例化与 `apply_stylesheet` 调用）。这些符号不在 openpyxl 公共 API 契约内，升级可能改变签名/顺序；当前锁定 `openpyxl>=3.1.5` 下工作正常并有结构/限额测试。

**期望的最终解法**

openpyxl 升级时复核私有步骤签名与调用顺序，或改用公开 API（如 `load_workbook(read_only=True)` + 预检查）替代；升级前跑 XLSX 结构/类型/限额全量用例。

## 已接受的权衡（Accepted Tradeoffs）

> 与技术债不同，此处记录**有意识地接受现状**的权衡决策：问题真实存在，但当前选择不修（成本/收益、YAGNI 或产品决策），通过 UI 标注、文档声明等方式显式告知用户。来源：review03 DAT-07① 与 DAT-08② 的「决策：不修 / 不回溯回填」类结论（详见各条目）。本节条目属结论可信度边界、**不占「技术债索引」**；产品含义（哪些指标在什么条件下不可信）见 [backtest-correctness.md](../patterns/backtest-correctness.md)「已知限制」。

#### P3-DAT07-Restatement：回测不可复现（残余）：DATA-05 前存量财报无修订版本，早期重述覆盖使该段历史回测结果随时间漂移（review03 DAT-07①）

| 层级 | 问题描述 |
|------|----------|
| **P3-DAT07-Restatement** | 回测不可复现（残余）：DATA-05 前存量财报无修订版本，早期重述覆盖使该段历史回测结果随时间漂移（review03 DAT-07①） |

**决策与缓解**

DATA-05（0022 迁移，2026-09-12）已将 `financial_reports` 主键从 `(ts_code, end_date)` 扩展为 `(ts_code, end_date, ann_date)`，同一报告期的多个公告版本（原始/更正/追溯调整）全部保留（`_dedup_financial_df` 按 `(end_date, ann_date)` 去重），基本面查询按 `ann_date <= as_of` PIT 后取该时点最新可见版本。**残余限制**：迁移前写入的存量行只有单版本，早期 UPSERT 覆盖已不可逆，该段区间无法还原更正前的公告值。**决策**：不回溯回填（YAGNI——A 股重述实际发生率未量化，存量语义不可恢复；全量重同步可补入上游仍可返回的历史版本）。**缓解**：回测报告 UI 摘要显式标注"基本面数据为最新修订版，历史重述可能导致回测结果随时间漂移"（`backtest_result_panel.py::_build_chart_summary` + i18n `backtest_chart_summary_data_note`）。**关联验证**：Tushare `income` 接口 `report_type` 默认="1"（合并报表），同步仅请求单一 report\_type，同一报告期不会因多报表类型产生同键行（DAT-07② 结案为"结构上允许碰撞"）。相关文件：`data/sync/financial.py`（`_dedup_financial_df`）、`data/persistence/daos/financial_dao.py`、`alembic/versions/0022_add_ann_date_to_financial_reports_pk.py`、`ui/components/backtest/backtest_result_panel.py`。

#### P3-DAT08-SnapshotLookahead：回测前视（已解决）：申万行业按 as-of 区间还原，仅残余「历史深度受 `index_member_all` 覆盖范围限制」（review03 DAT-08②）

| 层级 | 问题描述 |
|------|----------|
| **P3-DAT08-SnapshotLookahead** | 回测前视（已解决）：申万行业原为当前快照、`sw_industry_member` 主键不含日期；迁移 0020 起主键含 `in_date` 并新增 `out_date`，`screener_dao` 按交易日 as-of 查询；残余仅「历史深度受 Tushare `index_member_all` 覆盖范围限制」（review03 DAT-08②） |

**决策与缓解（已解决，保留残余）**

解决链路：① **schema**——`alembic/versions/0020_rebuild_sw_industry_member_time_dimension.py` 重建 `sw_industry_member`，主键 `(ts_code, l3_code, in_date)` 并新增 `out_date`（NULL=当前有效），容纳同股同行业多次进出与重分类；② **同步**——`data/sync/sw_industry.py` 的 `_sync_members` 按 `(ts_code, l3_code, in_date)` 去重（旧键 `ts_code+index_code` 会把同股同行业多次进出压成一条），`SwIndustryMemberDao.save_sw_industry_member` 按新主键 UPSERT，全历史区间落库；③ **查询**——`ScreenerDao._build_screening_sql` 的行业 `LATERAL` 以 `in_date <= $5 AND (out_date IS NULL OR out_date > $5)` 做单日 as-of，区间模板 `_build_screening_sql_range` 以 `cal.cal_date` 逐交易日 as-of，回测取「当时」行业归属而非今日快照；`strategies/ai_context/auxiliary.py` 的行业上下文同口径。**验证**：`tests/integration/test_sw_industry_asof.py` 在独占集成库写入同一股票两段归属，断言 2021-03-01 得旧行业、2021-09-01 得新行业、`d == out_date` 不命中、`d ==` 后继 `in_date` 命中，并对区间模板逐交易日断言（由 CI 集成 job 执行；本地无 PostgreSQL 未运行，见对应 PR）。**关联**：DAT-08①（`LATERAL` 加 `ORDER BY l2_code`）消除同一快照内行选择不确定（PR #710）。

**残余（不可消除）**：历史深度受上游 Tushare `index_member_all` 返回覆盖范围限制——接口未覆盖的更早区间无法还原「当时」归属，该段回测行业为空（NULL），不伪造具体行业值（R21）。**缓解**：回测报告 UI 摘要仍保留行业口径提示，但改为声明「行业归属按交易日 as-of 还原；历史深度受申万成分接口覆盖范围限制」（`backtest_result_panel.py::_build_chart_summary` + i18n `backtest_chart_summary_industry_note`）。相关文件：`alembic/versions/0020_rebuild_sw_industry_member_time_dimension.py`、`data/persistence/models.py`（`SwIndustryMember`）、`data/sync/sw_industry.py`、`data/persistence/daos/screener_dao.py`、`data/persistence/daos/sw_industry_dao.py`、`tests/integration/test_sw_industry_asof.py`。

#### P3-DAT08-IndustryPollution：存量污染：`stock_basic.industry` 在 DAT-08③ 前被写时覆写为申万二级行业，拆列后 `industry_tushare` 输出仍含旧覆写值（review03 DAT-08③）

| 层级 | 问题描述 |
|------|----------|
| **P3-DAT08-IndustryPollution** | 存量污染：`stock_basic.industry` 在 DAT-08③ 前被写时覆写为申万二级行业，拆列后 `industry_tushare` 输出仍含旧覆写值（review03 DAT-08③） |

**决策与缓解**

v1.7.0 S4 / v1.9.0 M-4 期间 `sync_stock_basic` 将 `industry` 覆写为申万二级行业名，存量行已混入申万值。DAT-08③ 移除写时覆写后 `stock_basic.industry` 不再被污染，但**已入库存量**在下次全量同步前 `industry_tushare` 可能显示申万值。**决策**：不单独回刷（全量同步本身即自愈路径，Tushare 快照成本已计入同步配额；单独回刷需新增一次性 SQL/脚本，违背 YAGNI）。**缓解**：下次 `sync_stock_basic` 全量同步后 `industry_tushare` 自动恢复 Tushare 原始值；UI 详情页同时展示两列便于用户识别。相关文件：`data/data_processor.py`（`sync_stock_basic`）、`data/persistence/daos/stock_dao.py`（`save_stock_basic`）。

#### P3-M12-TushareConfigPanel-Referrer-Code-In-Url：Tushare 注册链接保留推荐码：外发 URL 携带追踪参数，属维护者收益的产品决策（#M12-021）

| 层级 | 问题描述 |
|------|----------|
| **P3-M12-TushareConfigPanel-Referrer-Code-In-Url** | Tushare 注册链接保留推荐码：外发 URL 携带追踪参数，属维护者收益的产品决策（#M12-021） |

**决策与缓解**

`ui/components/config_panels/tushare_config_panel.py` 的 `TUSHARE_REGISTER_URL = "https://tushare.pro/register?reg=728426"` 在用户点击「去 Tushare 注册」时外发 URL 携带推荐码（`reg=728426`），用户可据此判断链接来源。**决策**：保留推荐码（维护者收益的产品决策，按已接受权衡归档）。**缓解**：推荐码为 Tushare 官方注册参数，不含用户身份信息，不构成个人信息外泄；链接由用户主动点击触发，不在后台静默外发。**upgrade 触发条件**：① 隐私审计（外发 URL / 追踪参数复核）启动时；② 或该链接再次出现 URL 携带跟踪/推荐码的新实例时。相关文件：`ui/components/config_panels/tushare_config_panel.py`、`tests/unit/ui/components/config_panels/test_tushare_config_panel.py`。

## 引用关系

- [CLAUDE.md §3.3](../../CLAUDE.md#33-%EF%B8%8F-已知技术债与架构限制-known-limitations): 已知技术债与架构限制索引（CLAUDE.md 仅保留摘要 + 指向本文的链接）

- [CONTRIBUTING.md §排查典型问题](../../CONTRIBUTING.md#排查典型问题): 排查典型问题（与技术债互补）

- [docs/guides/ci-cd.md](../guides/ci-cd.md): CI/CD 流水线与门禁（litellm Python 3.14 支持与 CI 矩阵配置）


