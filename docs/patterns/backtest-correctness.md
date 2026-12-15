# 回测与选股的正确性（Backtest Correctness）

> 来源：AI 文档操作系统检视报告 H1「约束体系与产品风险倒挂：量化正确性无任何文档承载」（本地 gitignored 报告，落 `reviews/`）。
> 宪法依据：[CLAUDE.md](../../CLAUDE.md) §3.1 R24（时点正确性）、R20（单位未核对）、R21（缺失值伪装）；§3.2（数据质量门控）。

本文件是「新增/修改回测」任务的 canonical 正本（由 [CLAUDE.md §1.8](../../CLAUDE.md) 与 [canonical-topics.yml](../governance/canonical-topics.yml) 路由）。它回答的不是「回测怎么配」，而是**「这条回测/选股结论在什么条件下可信」**——这是本项目（投研工具）的产品级不变量。回测**配置流程**见 [docs/guides/how-to.md](../guides/how-to.md) §7，本文不复制步骤正文。

## 正确性的四要素

结论会**失真而不报错**，只有四类偏差会同时满足「不报错」与「系统性」：取数时点、票池构造、复权口径、财报修订。任何一条回测/选股结论，都应由这四问自检。

### 1. 时点正确性（Look-ahead / 前视偏差）

**判据**：任何进入策略或回测的数据，其**取数时点不得晚于被决策的交易日**。使用「当前快照」类维度（行业分类、指数成分、股票池、财报最新值）参与**历史区间**计算即违规——必须改用带生效日期的维度表，或显式声明为「当期近似」并在结果中标注。

- 正确做法：按 `as_of` 时点做 PIT（point-in-time）过滤；财报按 `ann_date <= trade_date` 约束；存活判定用「退市日晚于 as_of」而非「今天是否在市」。
- 反面样本（已修复，可作范式）：`sw_industry_member`（申万行业成员）曾因主键不含日期而成为**全局快照**；迁移 0020 起主键含 `in_date` 并新增 `out_date`，查询按 as-of `LATERAL` 还原。若继续用**今天**的行业归属回测若干年前，跨分类调整期即前视——改用带生效日期的维度表后消除（残余见下方「已知限制」DAT-08②）。
- 新闻类数据的交易日归属口径（N5-2）：新闻按**发布时间（UTC → CST）**归属交易日——发布时刻 **< 15:00** 且当日为交易日 → 归属**当日**；**≥ 15:00** 或发布于非交易日 → 归属**次一交易日**；交易日历不可得 → 该条新闻**丢弃不归属**（禁止用自然日或当前日历近似）。实现锚点：`services/news_sentiment_index_service.py::assign_trade_day`（纯函数，单测 `tests/unit/test_news_sentiment_index_service.py`）。
- 自动守护：R24（`check_redlines.py::check_R24`，存量指纹冻结 + 新增即阻断），扫 `strategies/` 下对无生效日期维度表/ORM 类/派生列键的引用：基线内命中以 `[FROZEN]` 输出（存量仍须整改），基线外新增命中直接阻断；语义与升级期限见 [ruleset-changelog.md](../governance/ruleset-changelog.md)。

### 2. 幸存者偏差（Survivorship Bias / 票池构造）

**判据**：回测票池必须包含当时**已退市/后来退市**的股票，且必须按 `list_date <= trade_date` 排除**当时尚未上市**的股票。

- 只用「今天的在市股票」回测历史 = 幸存者偏差：绩效被系统性高估（失败者已被剔除）。
- 具体口径：区分**退市**与**临时停牌**——退市按最后已知价清算，停牌保留持仓（`BacktestDataProvider.get_stock_meta` 用 `delist_date` 判定）。
- 自检：票池 SQL 是否只按当前 `list_status` 过滤？是否漏用 `delist_date`？

### 3. 复权口径（Adjustment / 前复权 vs 后复权）

**判断**：跨期收益计算必须使用**同一复权口径**，且口径变更必须显式记录。

- **前复权（qfq）**：以当前价为基准回推，**历史价会随后续除权除息变化**——同一条回测在不同日期跑，历史价不同，结论不可复现。
- **后复权（hfq）**：以上市价为基准前推，历史价稳定，适合跨期收益与回测。
- 未复权价（raw）适用于市值/成交额类截面，不适合跨期收益率。
- **复权因子未知 ≠ 恒等复权**（UIR-X01-105 / R21）：`adj_factor` 全空或基准因子为 0 时，
  `utils/qfq.py:qfq_ratio_expr` 返回 `null`（不再返回恒等 1.0），并用
  `qfq_adjustment_unknown` 标记列标注；回测引擎据此产出 `qfq_adjustment_unknown`
  结果级 DataWarning（`data_quality` → UI `unreliable`），撮合层对 `ratio=null` 的标的
  拒绝成交（`missing_qfq_ratio`），IC 计算排除其未复权收益；技术指标入口
  （`TechnicalAnalysis._get_qfq_df`）则把价格显式置缺 → MACD/KDJ 返回 `UNKNOWN`。
  合法的恒等（因子有效且整段相同）仍按 1.0 处理，二者不可混为一谈。
- 自检：本次结论用的是哪种口径？跨期收益是否混用了前复权与未复权？复权因子缺失时是否按恒等 1.0 静默处理？

### 4. 财报修订（Restatement）

**判断**：财报可能被**重述**（restatement）。DATA-05（0022 迁移）起，`financial_reports` 主键为 `(ts_code, end_date, ann_date)`，**同一报告期的多个公告版本全部保留**；基本面查询统一按 `ann_date <= as_of` 做 PIT，再按 `end_date DESC, ann_date DESC` 取该时点最新可见版本（`screener_dao.get_fundamental_screening_data` / `financial_dao.get_financial_reports_history`），重述不再覆盖原始公告值。

- 残余限制：迁移前写入的存量行只有单版本（早期 UPSERT 覆盖已不可逆），该段历史无法还原更正前的公告值；全量重同步可补入上游接口仍可返回的历史版本（取决于接口回补范围）。
- 产品含义：**新数据**按 PIT 可见版本还原，不再因重述而静默改变；但含**存量区间**的基本面回测仍可能随时间漂移（同一区间，今天跑与半年前跑可能不同）。
- 缓解：回测报告 UI 摘要仍显式标注「基本面数据为最新修订版」；不要在文档/UI 中把含存量区间的基本面回测结果表述为「可精确复现」。详见下方「已知限制」DAT-07。

## 哪些指标在什么条件下不可信

| 指标类别 | 不可信条件 |
|---------|-----------|
| 基本面类收益 / 财务因子 | DATA-05 前存量财报仅单版本（DAT-07 残余）；含该段区间的回测结果随时间漂移 |
| 行业中性 / 行业轮动 / 行业分散度 | 行业归属已按交易日 as-of 还原（DAT-08②）；上游 `index_member_all` 未覆盖的更早区间无归属（NULL）→ 该段行业类指标不可用 |
| 含退市股的高收益 | 票池未纳入当时退市股（幸存者偏差）→ 绩效被高估 |
| 跨期收益率 | 复权口径不一致 or 混用前复权与未复权 |
| 带缺口的区间结论 | 回测区间存在缺失交易日（BT-05：代理等级恒 GOLD）→ 缺口日无信号；缺口/覆盖未知经 `[range_quality_gaps]` / `[range_quality_coverage_unverified]` `DataWarning` 显式告知；异常值/未复权段仍未纳入区间评估 |

> 通用原则：**任何「更漂亮」的回测曲线，先怀疑它是不是偏差的产物**。单位错 100 倍会被一眼看出（R20），但前视/幸存者/复权偏差会安静地产出一条好看的夏普率——后者更危险。

## 已知限制（结论可信度边界）

> 以下条目是**已知的结论可信度边界**，不是待修的代码欠债；决策与缓解记录以 [docs/debt/known-technical-debt.md](../debt/known-technical-debt.md)「已接受的权衡」为准（本文只给产品含义）。

- **DAT-07 回测不可复现（财报修订，残余）**：DATA-05（0022 迁移）已把主键扩展为 `(ts_code, end_date, ann_date)`，同一报告期多版本保留，基本面查询按 `ann_date <= as_of` PIT 还原可见版本；**残余限制**是迁移前存量行仅有单版本（早期 UPSERT 覆盖不可逆），含该段区间的历史回测结果仍可能随时间漂移。决策：不回溯回填（YAGNI——存量语义不可恢复；全量重同步可补入上游仍可返回的版本）。缓解：回测报告 UI 摘要显式标注「基本面数据为最新修订版」。
- **DAT-08② 行业归属（已解决，残余上游覆盖深度）**：迁移 0020 把 `sw_industry_member` 主键改为 `(ts_code, l3_code, in_date)` 并新增 `out_date`，`screener_dao` 单日/区间查询均按 as-of 过滤（`in_date <= as_of AND (out_date IS NULL OR out_date > as_of)`），回测取「当时」行业归属，不再用今日快照。**残余限制**是历史深度受 Tushare `index_member_all` 覆盖范围限制：未覆盖的更早区间行业为空（NULL，不伪造具体行业值）。缓解：回测报告 UI 摘要标注「行业归属按交易日 as-of 还原；历史深度受申万成分接口覆盖范围限制」。集成取证：`tests/integration/test_sw_industry_asof.py`。
- **DAT-08③ 存量污染（`industry_tushare`）**：早期同步曾把 `stock_basic.industry` 覆写为申万二级行业名，存量行在下次全量同步前可能显示申万值。决策：不单独回刷（全量同步即自愈路径）。
- **BT-05 回测质量门控绕过（残余）**：回测代理 `_BacktestQualityProxy` 的 `_quality_tier` 恒为 `QualityTier.GOLD`，策略 `required_quality_tier` 声明在回测路径不按实盘逐表等级判定——异常值、未复权段等非覆盖类质量问题仍不反映到等级门控。区间**交易日覆盖缺口**已由 `BacktestDataProvider.evaluate_range_quality()`（BT-03 MAJOR-02，成功预载 / 宽区间跳过 / 预载失败全部路径执行）评估，并以 `[range_quality_gaps]`（存在缺口，含缺失数与占比）与 `[range_quality_coverage_unverified]`（覆盖未知，R21 fail-closed）两类 `DataWarning`（`data_quality` → UI `unreliable`）显式告知；缺口日 `screening_data` 为空 → 该日无信号。声明 `require_continuous_window=True` 的策略在缺口存在时经 `_check_tier` 被实际拦截；缺口比例仍未折算为质量等级与 `required_quality_tier` 比较。因此：出现上述告警的区间，结论须按告警标注阅读；**无告警不代表历史数据质量达到策略声明等级**。

## 路由（必读 / 条件触发 / 完成判定）

### 必读

新增或修改回测/选股结论任务，至少阅读：

1. [CLAUDE.md](../../CLAUDE.md) §3.1 R24（时点正确性）、R20（单位未核对）、R21（缺失值伪装）与 §3.2（数据质量门控）
2. 本文件「正确性的四要素」与「哪些指标在什么条件下不可信」
3. [docs/guides/how-to.md](../guides/how-to.md) §7「新增回测配置」（配置流程正本）

### 条件触发

- 使用行业分类 / 指数成分 / 股票池 / 财报最新值参与历史区间计算 → 按「时点正确性」判断是否前视（R24）
- 涉及金额/数量列（`north_money` / `net_amount` / `amount` / `total_mv` / `circ_mv` / `vol`）的数值比较 → 经 `threshold_in_data_unit()` 统一入口换算后再比较（R20，见 [CLAUDE.md §3.1](../../CLAUDE.md)）
- 结论含基本面因子或基本面收益 → 按「财报修订」判断可复现性（DAT-07）
- 新增/修改策略 → 见 [docs/patterns/strategy-template.md](./strategy-template.md)

### 完成判定

- 取数时点：所有进入回测的维度数据满足「取数时点 ≤ 被决策交易日」，快照类维度已带生效日期或显式标注「当期近似」（R24）
- 票池构造：纳入当时在市/退市股，按 `list_date <= trade_date` 排除当时未上市股，退市与停牌分别处理
- 复权口径：跨期收益使用一致且显式的复权口径（qfq/hfq/raw 不混用），复权因子未知已作为结果级告警标注（不得按恒等 1.0 静默处理）
- 结论标注：对受「已知限制」影响的指标（基本面/行业/质量未核区间），结论或报告 UI 显式标注不可信条件
- 单测：新逻辑经 `tests/unit/` 覆盖（按 [docs/guides/testing.md](../guides/testing.md) 模板编写）
- 量化零漂移：修改策略/回测数值路径或依赖后，`python scripts/upgrade_golden_snapshot.py --check` 须输出 `SAME`（CI 由 `ci_cd.yml` 的 `golden-snapshot-guard` job 强制，见 [docs/guides/ci-cd.md](../guides/ci-cd.md)「CI Job 矩阵」第 11 项）；确属预期的结果变化须在 PR 中报告漂移项与依据后重建 expected，不得直接 `--update` 掩盖
- 最小验证命令：对照 [CONTRIBUTING.md](../../CONTRIBUTING.md)「变更类型 → 最小验证子集」该改动范围对应最小子集；另在提交前运行 `python scripts/check_redlines.py`，确认 R24 无「新增」命中（`[FROZEN]` 为存量冻结、不阻断）