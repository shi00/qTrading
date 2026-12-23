"""回测配置数据类"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from typing import ClassVar, Final, Literal

import polars as pl

from data.constants import DEFAULT_BENCHMARK_INDEX
from data.domain_services.transaction_cost import MAX_SLIPPAGE_BPS, TransactionCostConfig


@dataclass(frozen=True)
class DataWarning:
    """回测数据警告（结构化）

    用于记录 enrichment 失败时的详细信息，便于用户理解数据质量问题。
    自 MAJOR-01 起新增 ``category`` 维度，将原本混装的「撮合日志 / 性能提示」与
    「真实数据质量 / 终止条件」分离，供 UI 可信度分级（``_assess_credibility``）使用。
    """

    warning_type: Literal[
        "suspend_enrich_failed",
        "limit_enrich_failed",
        "suspend_data_absent",
        "limit_data_absent",
        # ENGINE-01 / R21：stk_limit 表非空但只覆盖部分行情键（或字段为空）——
        # 「覆盖未核实（未知）」不得与「已确认当日无限价」混为一谈。
        "limit_coverage_unverified",
        "benchmark_data_absent",
        "benchmark_data_partial",
        "portfolio_wiped_out",
        # 由 portfolio/engine 历史字符串类型化的真实 type（MAJOR-01）。
        "stale_estimate",
        "range_quality_gaps",
        # UIR-F11-005 / R21：区间覆盖**未核实**（交易日历或轻量覆盖查询失败）。
        # 质量未知 ≠ 无缺口，不得被渲染为「已检查通过」。
        "range_quality_coverage_unverified",
        "preload_range_too_wide",
        "range_preload_failed",
        "range_preload_error",
        # 交易日历返回区间窄于请求区间（数据源覆盖不足 / 离线日历可信区间截断，
        # D2-7 / M-DATA-12 语义）：实际模拟区间与 config 展示区间不一致，必须显式告警。
        "trade_dates_truncated",
        # R24 当期近似：区间回放的退市整理期排除口径使用当前名称/delist_date 快照，
        # name-history 缺覆盖时可能存在前视（screener_dao._delisting_flag_expr）。
        "delisting_asof_approximation",
        # D12-002 / R24：区间回放的 ST 排除口径对 name-history 无覆盖标的为**未知**
        # （is_st=NULL，不回退当前名称冒充历史取值），结果须显式声明该口径为当期近似。
        "st_asof_approximation",
        # UIR-X01-105 / R21：复权因子未知（adj_factor 全空或基准为 0）。
        # 未知 ≠ 合法的恒等复权：这些标的的复权价不可信（撮合层拒绝成交、IC 排除），
        # 结果必须标注，不得静默把未复权价当复权价使用。
        "qfq_adjustment_unknown",
        # D4-04①：回测首日成交量预热不足（avg_daily_volume 为 null），滑点退化为
        # fixed_bps。已知不可信不得静默伪装成「无问题」（R21）。
        "avg_daily_volume_warmup_insufficient",
        # D05-06 / R21：成交量滑点模型在实际成交时因 avg_daily_volume 缺失/非正
        # （首日后上市、长停、vol 缺失）退化为 fixed_bps，须按成交逐笔披露。
        "slippage_cost_degraded",
        # D4-07 / R21：配置 position_sizing=market_cap_weight，但信号日市值缺失，
        # 该调仓日实际按等权执行。必须显式披露，不得让结果继续宣称市值加权。
        "position_sizing_degraded",
        # 005-D05-05 / R21：区间预载失败后**逐日兜底查询也失败**（辅助表整段不可用）。
        # 旧实现复用 range_preload_failed 前缀 → 被归为慢路径提示，UI 仍渲染「无问题」。
        "aux_table_fetch_failed",
    ]
    start_date: str
    end_date: str
    affected_stock_count: int
    error_message: str
    # MAJOR-01: 告警类型化维度（决策①）。
    # - data_quality：enrich 失败 / 停牌·涨跌停数据缺失 / 基准缺失·部分缺失 /
    #   区间缺口 range_quality_gaps / 区间覆盖未核实 range_quality_coverage_unverified
    #   （UIR-F11-005，未知按不可信处理） / 长期旧价估值 stale-estimate /
    #   复权因子未知 qfq_adjustment_unknown（UIR-X01-105，未知 ≠ 恒等） /
    #   辅助表逐日兜底失败 aux_table_fetch_failed（005-D05-05，表整段不可用） → unreliable。
    # - termination：portfolio_wiped_out（爆仓）→ unreliable。
    # - performance_path：preload_range_too_wide / range_preload_failed /
    #   range_preload_error（慢路径）→ 仅提示，不升级级别。
    # - asof_approximation（R24）：delisting_asof_approximation —— 退市整理期排除口径
    #   使用当前名称/delist_date 快照，name-history 缺覆盖时可能前视。属**方法学声明**
    #   （在结果中以 caveat 通道呈现），不升级可信度级别。
    # 默认 None：经 ``__post_init__`` 从 ``WarningCategory._TYPE_TO_CATEGORY``
    # 按 warning_type 解析（历史构造点无需逐一补参）；未知 warning_type 回退
    # data_quality（fail-closed，避免把已知异常伪装成「无信息」，R21）。
    category: Literal["data_quality", "termination", "performance_path", "asof_approximation"] | None = None

    def __post_init__(self) -> None:
        if self.category is None:
            resolved = WarningCategory._TYPE_TO_CATEGORY.get(self.warning_type, WarningCategory.UNKNOWN_NOT_VERIFIED)
        elif isinstance(self.category, str) and self.category in WarningCategory._KNOWN_CATEGORIES:
            resolved = self.category
        else:
            # BC-02 / R21：显式传入未知 category（空串 / 拼写错误 / 非字符串）时按
            # 「未核实」fail-closed，禁止把非法值原样透传给消费方（查表报错或静默降级）。
            resolved = WarningCategory.UNKNOWN_NOT_VERIFIED
        object.__setattr__(self, "category", resolved)

    def __str__(self) -> str:
        return (
            f"[{self.warning_type}] {self.start_date}-{self.end_date}: "
            f"{self.affected_stock_count} stocks affected. {self.error_message}"
        )


# MAJOR-01: 告警类型化助手——把「已有 warning_type 的结构化 DataWarning」或
# 「历史上落库的无类型字符串」归一到 category，供 UI 分级 / 兼容解析。
# 依赖方向：仅依赖本模块数据结构，供 ui 层引用（strategies → ui 被允许，R1 合规）。
# 说明：DataWarning.category 缺省时经本类的 __post_init__ 查表解析；此处为常量命名空间 +
# 判责助手，纯类属性/类方法，无实例字段，故不用 dataclass。
class WarningCategory:
    """DataWarning.category 分类常量 + 判责助手（fail-closed 白名单）。"""

    DATA_QUALITY = "data_quality"
    TERMINATION = "termination"
    PERFORMANCE_PATH = "performance_path"
    # R24 当期近似（方法学声明）：结果正确性未被判定受影响，但必须在结果中标注。
    # 由 ``_assess_credibility`` 单独经 caveat 通道呈现，不计入可信度分级。
    ASOF_APPROXIMATION = "asof_approximation"
    # 系统级告警：结果正确性未受影响，但用户必须知晓（如持久化失败）。
    # 仅由 services 层以裸字符串追加（R1 禁止 services 运行时构造 DataWarning），
    # 故 DataWarning.category 的 Literal 不包含本值。
    SYSTEM = "system"

    # BC-02 / R21 fail-closed：未知 [type] 前缀 / 空值 / 未识别 category 的归一语义。
    # 复用既有 fail-closed 常量 data_quality（与 DataWarning.__post_init__ 对未知
    # warning_type 的既有回退一致）：未知 ≠ 无告警，按不可信处理（data_usable=False，
    # UI 判 unreliable）。不新增消费方未识别的 category 字符串，避免其查表 KeyError。
    UNKNOWN_NOT_VERIFIED = DATA_QUALITY

    # 合法的 category 取值（含仅经裸字符串出现的 system）；其余一律归入
    # UNKNOWN_NOT_VERIFIED，避免非法值透传到消费方。
    _KNOWN_CATEGORIES: ClassVar[frozenset[str]] = frozenset(
        {DATA_QUALITY, TERMINATION, PERFORMANCE_PATH, ASOF_APPROXIMATION, SYSTEM}
    )

    # 系统级告警的字符串前缀锚定（services 追加格式为 f"persist_failed: {sanitized}"）。
    # 必须锚定在字符串开头：payload 是任意异常文本，可能含 benchmark / suspension
    # 等 data_quality 关键词，若落入子串白名单会被误判为 unreliable。
    _SYSTEM_PREFIXES: ClassVar[tuple[str, ...]] = ("persist_failed",)

    # 结构化 warning_type → 默认 category 映射（若 DataWarning 已显式带 category，
    # 以显式值为准，这里仅作解析兜底）。含由历史字符串类型化的新 type（MAJOR-01）。
    _TYPE_TO_CATEGORY: ClassVar[dict[str, str]] = {
        "suspend_enrich_failed": "data_quality",
        "limit_enrich_failed": "data_quality",
        "suspend_data_absent": "data_quality",
        "limit_data_absent": "data_quality",
        # ENGINE-01 / R21：覆盖未核实（未知）→ data_quality（fail-closed，未知按不可信处理）。
        "limit_coverage_unverified": "data_quality",
        "benchmark_data_absent": "data_quality",
        "benchmark_data_partial": "data_quality",
        "portfolio_wiped_out": "termination",
        "stale_estimate": "data_quality",
        "range_quality_gaps": "data_quality",
        # UIR-F11-005：区间覆盖未核实（未知）→ data_quality（fail-closed：未知按不可信处理）。
        "range_quality_coverage_unverified": "data_quality",
        "preload_range_too_wide": "performance_path",
        "range_preload_failed": "performance_path",
        "range_preload_error": "performance_path",
        "trade_dates_truncated": "data_quality",
        "delisting_asof_approximation": "asof_approximation",
        # D12-002：历史 ST 判定未知（name-history 无覆盖）→ 方法学声明，不升级可信度级别。
        "st_asof_approximation": "asof_approximation",
        # UIR-X01-105：复权因子未知 → data_quality（未知按不可信处理，R21 fail-closed）。
        "qfq_adjustment_unknown": "data_quality",
        # D4-04①：成交量预热不足 → data_quality（滑点退化属已知不可信，R21 fail-closed）。
        "avg_daily_volume_warmup_insufficient": "data_quality",
        # D05-06：成交时均量缺失/非正导致滑点退化 → data_quality（R21 fail-closed）。
        "slippage_cost_degraded": "data_quality",
        # D4-07：市值加权降级为等权 → data_quality（实际执行与配置不符属产品结论失真）。
        "position_sizing_degraded": "data_quality",
        # 005-D05-12 / R21：is_tradable 缺失按「未命中停牌表=可交易」放行 → data_quality
        # （已知不可信，fail-closed；保证落库串回读仍为 data_quality，BT-03）。
        "tradable_flag_unknown": "data_quality",
        # 005-D05-05 / R21：辅助表逐日兜底查询也失败（表整段不可用）→ data_quality。
        # 与 range_preload_failed（预载阶段慢路径，仅提示）严格区分：该路径意味着本次
        # 回测缺失该维度数据，属已知不可信，不得渲染为「无问题」。
        "aux_table_fetch_failed": "data_quality",
    }
    # fail-closed 历史异常关键词白名单：无 [type] 前缀的真实异常一定能兜底归类，
    # 满足 R21 BT-03（不以「无前缀一律非 unreliable」为默认默认值）。
    _FAIL_CLOSED_PHRASES: tuple[tuple[str, str], ...] = (
        ("valued at last known price", "data_quality"),  # stale-estimate，D1-C1
        ("suspension", "data_quality"),
        # 历史无括号格式 "suspend_*/limit_*: ..."（真实数据问题，fail-closed 兜底）
        ("suspend_data_absent", "data_quality"),
        ("limit_data_absent", "data_quality"),
        ("suspend_enrich_failed", "data_quality"),
        ("limit_enrich_failed", "data_quality"),
        # 基准缺失/部分缺失；preload 慢路径（性能，非正确性）
        ("benchmark", "data_quality"),
        ("preload_range_too_wide", "performance_path"),
        ("range_preload_failed", "performance_path"),
        ("range_preload_error", "performance_path"),
        # 005-D05-05：辅助表逐日兜底失败（无括号历史/手工拼接串）→ data_quality。
        # 命中顺序在慢路径短语之后，且两串互不为子串，不改变既有慢路径归类。
        ("aux_table_fetch_failed", "data_quality"),
    )

    @classmethod
    def category_of(cls, warning: str | DataWarning) -> str | None:
        """把结构化或历史字符串告警归一为 category；命中失败返回 None（非 unreliable）。"""
        if isinstance(warning, DataWarning):
            return warning.category
        return cls._category_of_str(warning)

    @staticmethod
    def _category_of_str(text: str) -> str | None:
        # 0) 空值（含纯空白）是「未核实」，不是「无告警」（BC-02 / R21 fail-closed）。
        if not text.strip():
            return WarningCategory.UNKNOWN_NOT_VERIFIED
        # 1) [type] 前缀命中已知 warning_type 全集 → 映射 category；
        #    未知 / 空 / 不闭合的 type 一律 fail-closed（不得返回 None 静默丢失类型）。
        if text.startswith("["):
            closing = text.find("]")
            if closing <= 1:
                return WarningCategory.UNKNOWN_NOT_VERIFIED
            wtype = text[1:closing]
            return WarningCategory._TYPE_TO_CATEGORY.get(wtype, WarningCategory.UNKNOWN_NOT_VERIFIED)
        # 2) 系统级前缀锚定（services 层追加的 "persist_failed: <sanitized>"）。
        # 必须先于子串白名单：payload 为任意异常文本，可能误命中 data_quality 关键词。
        if text.startswith(WarningCategory._SYSTEM_PREFIXES):
            return WarningCategory.SYSTEM
        # 3) fail-closed 历史异常关键词白名单（含 stale-estimate / 慢路径）。
        for phrase, category in WarningCategory._FAIL_CLOSED_PHRASES:
            if phrase in text:
                return category
        # 4) 其余无前缀旧字符串（旧撮合 skip 噪音）→ None（非 unreliable，仅 degraded/提示）。
        return None


@dataclass(frozen=True)
class BacktestConfig:
    """回测配置（不可变，确保回测可复现）"""

    start_date: date
    end_date: date
    initial_capital: float = 1_000_000.0

    commission_rate: float = 3e-4
    commission_min: float = 5.0
    stamp_duty_rate: float | None = None  # None=自动按政策分段，显式值覆盖
    stamp_duty_buy: bool = False
    transfer_fee_rate: float = 1e-5

    slippage_model: Literal["fixed_bps", "volume_ratio", "sqrt_volume"] = "fixed_bps"
    slippage_bps: float = 5.0

    rebalance_freq: Literal["daily", "weekly", "monthly", "signal"] = "signal"
    position_sizing: Literal["equal_weight", "market_cap_weight", "rank_weighted"] = "equal_weight"
    max_position_count: int = 50
    max_single_weight: float = 0.1
    on_empty_signal: Literal["liquidate", "hold"] = "hold"
    """再平衡日无信号时的持仓处理（D1-M5）。

    旧实现：再平衡日信号为空 → 无条件全清仓（静默，无配置项、用户不可见），
    策略失效/数据异常时会误清空已持仓。

    修复后：
    - hold（默认）：保持现有持仓不动，仅累加 empty_signal_days 计数（供 UI 次级提示，
      不写 data_warnings，不升级可信度级别）；
    - liquidate：保留下沉到「全清仓」语义（沿用旧行为，供显式选择）。
    """

    renormalize_after_cap: bool = False
    """截顶后是否重新归一化到满仓（BT-03）。False=保留现金（默认，风控优先）；
    True=全部触顶时放宽单票上限、等比放大到满仓，权总=1（资金效率优先，但会超出
    max_single_weight 硬上限）。配合回测指标 avg_invested_pct / cash_drag_days 观察现金流。"""

    delist_recovery_rate: float = 0.3
    """退市清算回收率（0, 1]。

    A 股退市股票进入退市整理期后普遍连续跌停，按退市前最后已知价全额变现会系统性
    高估收益（永远高估、从不低估，且对低估值/低市值类策略放大更严重）。0.3 为保守
    经验值，默认按回收价进行强制清算，可配置以覆盖不同风险假设。
    """

    benchmark_code: str = DEFAULT_BENCHMARK_INDEX
    risk_free_rate: float = 0.02
    fail_fast: bool = True
    disable_ai: bool = True
    persist_artifacts: bool = False
    price_adjustment: Literal["qfq"] = "qfq"
    execution_price: Literal["next_open", "next_close"] = "next_open"
    allow_limit_up_buy: bool = False
    allow_limit_down_sell: bool = False
    cash_reserve_pct: float = 0.1
    """现金预留比例。语义：先从总资产扣除该比例，剩余部分才按目标权重分配。
    整手取整产生的余数计入现金，因此实际现金比例 >= cash_reserve_pct。
    """
    min_rebalance_delta_pct: float = 0.01  # 权重变化小于该百分比不交易，避免噪声换手
    preload_max_days: int = 366

    min_ic_sample_size: int = 10
    """单日 IC 计算所需的最小候选样本数（BT-07）。

    原硬编码 n>=3：n=3 的 Spearman 秩相关只能取 4 个离散值（3! 排列），
    是纯噪声却被等权计入 ic_mean/ic_ir。对信号稀疏的策略，大部分交易日的 IC
    都落在噪声区间，ic_mean 由噪声主导、ic_ir 因高方差被系统性低估。

    默认 10（常见统计意义的保守下限，n>=20 更稳妥可自行调高）。样本数不足的
    交易日被剔除（不产 IC），避免噪声伪装成「弱信号」；ic_mean 同时按样本数
    加权（Σ(nᵢ·icᵢ)/Σ(nᵢ)），让样本更充分的日期权重更高。
    """

    reallocate_unfilled: bool = False
    """单笔预算不足一手的标的，其释放预算是否在其余标的中补分配（BT-05）。

    默认 False：保持旧行为——`lot_size_indivisible` 标的被跳过、预算闲置，
    数值与既有回测完全一致（向后兼容）。

    True：按信号强度降序，把整手取整释放的预算在未触及单股硬上限
    （investable × max_single_weight）的标的上补投，重新投入组合。会改变收益数值
    （释放的闲置预算被用出），与默认配置的结果不可比；开启时补分配仅写 engine
    日志留存审计，不追加 data_warning（配置侧补分配，非数据质量缺陷）。
    """

    def validate(self) -> list[str]:
        errors = []
        if self.start_date >= self.end_date:
            errors.append("start_date must be before end_date")
        if self.initial_capital <= 0 or not math.isfinite(self.initial_capital):
            errors.append("initial_capital must be positive")
        if not math.isfinite(self.risk_free_rate):
            errors.append("risk_free_rate must be finite")
        if not math.isfinite(self.commission_rate) or self.commission_rate < 0 or self.commission_rate > 0.01:
            errors.append("commission_rate should be between 0 and 1%")
        if not math.isfinite(self.commission_min) or self.commission_min < 0:
            errors.append("commission_min must be non-negative")
        if self.stamp_duty_rate is not None and (not math.isfinite(self.stamp_duty_rate) or self.stamp_duty_rate < 0):
            errors.append("stamp_duty_rate must be non-negative")
        if not math.isfinite(self.transfer_fee_rate) or self.transfer_fee_rate < 0:
            errors.append("transfer_fee_rate must be non-negative")
        if not math.isfinite(self.slippage_bps) or self.slippage_bps < 0 or self.slippage_bps > MAX_SLIPPAGE_BPS:
            # D12-004: 10000bps=100% 已是卖出滑点上限；超过它会让卖出调整价为非正，
            # 导致「成交价回退原价、账务却按模型负数入账」的不一致。
            errors.append(f"slippage_bps must be in [0, {MAX_SLIPPAGE_BPS:g}]")
        if not math.isfinite(self.max_single_weight) or self.max_single_weight <= 0 or self.max_single_weight > 1:
            errors.append("max_single_weight must be in (0, 1]")
        if self.on_empty_signal not in ("liquidate", "hold"):
            errors.append("on_empty_signal must be one of 'liquidate' or 'hold'")
        # D4-10: 枚举字段非法值在下游会静默回退默认分支（滑点→fixed_bps、
        # 仓位分配→equal_weight、调仓节奏→每交易日、成交价→next_open），
        # 必须在配置校验阶段显式拒绝，避免用户配置失效却无感知。
        if self.slippage_model not in ("fixed_bps", "volume_ratio", "sqrt_volume"):
            errors.append("slippage_model must be one of 'fixed_bps', 'volume_ratio' or 'sqrt_volume'")
        if self.rebalance_freq not in ("daily", "weekly", "monthly", "signal"):
            errors.append("rebalance_freq must be one of 'daily', 'weekly', 'monthly' or 'signal'")
        if self.position_sizing not in ("equal_weight", "market_cap_weight", "rank_weighted"):
            errors.append("position_sizing must be one of 'equal_weight', 'market_cap_weight' or 'rank_weighted'")
        if self.execution_price not in ("next_open", "next_close"):
            errors.append("execution_price must be one of 'next_open' or 'next_close'")
        if not math.isfinite(self.delist_recovery_rate) or not 0 < self.delist_recovery_rate <= 1:
            errors.append("delist_recovery_rate must be in (0, 1]")
        if not math.isfinite(self.cash_reserve_pct) or self.cash_reserve_pct < 0 or self.cash_reserve_pct >= 1:
            errors.append("cash_reserve_pct must be in [0, 1)")
        if (
            not math.isfinite(self.min_rebalance_delta_pct)
            or self.min_rebalance_delta_pct < 0
            or self.min_rebalance_delta_pct >= 1
        ):
            errors.append("min_rebalance_delta_pct must be in [0, 1)")
        if self.max_position_count <= 0:
            errors.append("max_position_count must be positive")
        # D4-10: n<3 的 Spearman 秩相关无统计意义（见字段 docstring），
        # 非法类型同样拒绝，避免下游比较/除法时抛错或静默失真。
        if not isinstance(self.min_ic_sample_size, int) or self.min_ic_sample_size < 3:
            errors.append("min_ic_sample_size must be an integer >= 3")
        if self.preload_max_days < 30:
            errors.append("preload_max_days must be at least 30")
        return errors

    def get_cost_config(self) -> TransactionCostConfig:
        """获取交易成本配置。"""
        return TransactionCostConfig(
            commission_rate=self.commission_rate,
            commission_min=self.commission_min,
            stamp_duty_rate=self.stamp_duty_rate,
            stamp_duty_buy=self.stamp_duty_buy,
            transfer_fee_rate=self.transfer_fee_rate,
            slippage_model=self.slippage_model,
            slippage_bps=self.slippage_bps,
        )


class BacktestStatus:
    """回测运行终态（D12-005）。

    取消必须是**显式终态**：引擎在检测到取消后返回 ``CANCELLED`` 结果，
    服务层拒绝持久化，UI 映射为取消而非完成。缺省值仅用于兼容既有构造点，
    成功路径必须由引擎显式产出 ``COMPLETED`` 语义（取消不得伪装成完成）。
    """

    COMPLETED: Final = "COMPLETED"
    CANCELLED: Final = "CANCELLED"


# D05-10：引擎 metrics 产出、但既无独立 ORM 列也未随 quality_json 落库的诊断指标。
# UI 归因（如 avg_invested_pct < 0.7 的现金稀释告警）依赖这些值，历史记录必须可读；
# 缺失键写 None（R21：不得填 0 伪装「无闲置 / 无 IC」）。
_EXTRA_METRIC_KEYS: Final[tuple[str, ...]] = (
    "avg_invested_pct",
    "min_invested_pct",
    "cash_drag_days",
    "empty_signal_days",
    "ic_valid_days",
    "ic_median_n",
)

# 005-D05-11：影响结果可信度的告警类别。与 UI `_assess_credibility` 判 unreliable 的
# 口径一致——performance_path（慢路径）仅性能提示、asof_approximation 属方法学声明、
# system 与结果正确性无关，都不升级可信度级别。
_CREDIBILITY_CATEGORIES: Final[frozenset[str]] = frozenset({WarningCategory.DATA_QUALITY, WarningCategory.TERMINATION})


@dataclass(frozen=True)
class BacktestResult:
    """回测结果（不可变，确保回测可复现）"""

    config: BacktestConfig
    strategy_name: str
    params_snapshot: dict

    nav_curve: pl.DataFrame
    daily_returns: pl.Series
    benchmark_returns: pl.Series

    trades: pl.DataFrame
    positions: pl.DataFrame
    skipped_orders: pl.DataFrame

    metrics: dict[str, float | None]
    ic_series: pl.Series
    period_stats: pl.DataFrame
    # MAJOR-01: 类型放宽 —— 引擎新路径尽量产出结构化 DataWarning（带 category），
    # 历史/防御性字符串仅兼容保留；消费方经 WarningCategory 统一归一（决策③⑥）。
    data_warnings: tuple[str | DataWarning, ...]
    failed_signal_dates: tuple[dict, ...]

    run_id: str
    executed_at: datetime
    duration_ms: int

    # IC 序列对应的信号日期（仅内存透传，不持久化）。
    # 置于 dataclass 末尾并带默认值，避免破坏既有测试/调用方的关键字构造点。
    ic_dates: pl.Series = field(default_factory=lambda: pl.Series(dtype=pl.Date))
    # BT-01: 信号是否来自独立打分（存在 score/signal_score/rank_score/ai_score 列）。
    # False 表示 IC 仅基于策略排序字段的「排序 IC」，UI 据此调整呈现与 tooltip。
    # MINOR-02: 语义收紧为「区间内全部 IC 观测均来自独立打分」（= real_score_ratio == 1.0）。
    has_real_score: bool = True

    # MINOR-02: IC 观测中来自独立打分的比例（0.0~1.0）。1.0=纯真实口径；0.0=纯排序口径；
    # 0<r<1=混合口径（部分交易日降级缺打分列）。供 UI 区分三态、并随 quality_json 落库。
    real_score_ratio: float = 1.0

    # BT-02: 退市清算分项统计（置于末尾带默认值，避免破坏既有关键字构造点）。
    # delist_liquidation_count: 触发的退市强制清算笔数。
    # delist_loss_amount: 因 delist_recovery_rate 折扣相对全额变现被扣减的账面金额，
    # 用于让用户评估「退市假设」对收益的影响权重（recovery 本身为经验估计值）。
    delist_liquidation_count: int = 0
    delist_loss_amount: float = 0.0

    # D12-005: 运行终态。默认 COMPLETED 仅为兼容既有构造点；取消路径由引擎/服务
    # 显式置为 CANCELLED，消费方（服务持久化、UI 映射）必须以此判据区分，
    # 禁止把取消结果当成功样本落库或展示为「已完成」。
    status: Literal["COMPLETED", "CANCELLED"] = BacktestStatus.COMPLETED

    # D4-07 / R21：实际生效的仓位分配方式（不等于 config.position_sizing 时必须显式
    # 暴露）。取值：equal_weight / market_cap_weight / rank_weighted，以及
    # market_cap_weight_partial（部分调仓日降级为等权，混合口径）。None=未记录
    # （如取消结果），消费方不得据此宣称具体加权方式。
    effective_position_sizing: str | None = None

    def with_warnings(self, warnings: list[str | DataWarning] | tuple[str | DataWarning, ...]) -> BacktestResult:
        warnings_tuple = tuple(warnings) if isinstance(warnings, list) else warnings
        return BacktestResult(
            config=self.config,
            strategy_name=self.strategy_name,
            params_snapshot=self.params_snapshot,
            nav_curve=self.nav_curve,
            daily_returns=self.daily_returns,
            benchmark_returns=self.benchmark_returns,
            trades=self.trades,
            positions=self.positions,
            skipped_orders=self.skipped_orders,
            metrics=self.metrics,
            ic_series=self.ic_series,
            period_stats=self.period_stats,
            data_warnings=warnings_tuple,
            failed_signal_dates=self.failed_signal_dates,
            run_id=self.run_id,
            executed_at=self.executed_at,
            duration_ms=self.duration_ms,
            ic_dates=self.ic_dates,
            delist_liquidation_count=self.delist_liquidation_count,
            delist_loss_amount=self.delist_loss_amount,
            has_real_score=self.has_real_score,
            real_score_ratio=self.real_score_ratio,
            status=self.status,
            effective_position_sizing=self.effective_position_sizing,
        )

    def as_cancelled(self) -> BacktestResult:
        """返回同一结果的显式取消终态副本（D12-005）。

        取消检查在持久化前再次生效时使用：结果内容即使已算出，也不得被当作
        可比较的成功样本落库；调用方据此跳过持久化并在 UI 映射为「已取消」。
        """
        if self.status == BacktestStatus.CANCELLED:
            return self
        return replace(self, status=BacktestStatus.CANCELLED)

    def _skipped_reason_counts(self) -> dict[str, int] | None:
        """按 reason 聚合跳单原因分布（D05-10，随 quality_json 落库）。

        空 DataFrame → ``{}``（已确认无跳单）；非空但缺 ``reason`` 列 → ``None``
        （原因未知，R21 不得以 ``{}`` 冒充「无跳单」）。
        """
        if self.skipped_orders.is_empty():
            return {}
        if "reason" not in self.skipped_orders.columns:
            return None
        counts: dict[str, int] = {}
        for reason in self.skipped_orders.get_column("reason").to_list():
            key = reason if isinstance(reason, str) and reason else "unknown"
            counts[key] = counts.get(key, 0) + 1
        return counts

    @property
    def has_credibility_warnings(self) -> bool:
        """005-D05-11: 是否存在影响结果可信度的告警。

        判据与详情页 ``_assess_credibility`` 判 ``unreliable`` 一致：``data_warnings``
        中任一告警的 category 属 data_quality / termination，或存在失败交易日。
        此前列表页按「data_warnings 是否为空」判定，纯 performance_path（慢路径）提示
        也会被标成「带警告」，而详情页判 ok——同一记录两种口径。

        R1：``data/`` 不得 import ``strategies/``，故判定只能在策略层完成并随
        quality_json 落库，供 BacktestDAO.list_results 直接采信。
        """
        if self.failed_signal_dates:
            return True
        return any(WarningCategory.category_of(w) in _CREDIBILITY_CATEGORIES for w in self.data_warnings)

    def _nav_curve_with_benchmark(self) -> pl.DataFrame:
        """005-D05-11: 返回附 ``benchmark_return`` 列的 nav_curve 副本（原对象不变）。

        引擎按 ``trade_dates`` 行位置产出 ``benchmark_returns``（``_calc_benchmark_returns``
        以 ``maintain_order="left"`` 固化该契约），与 nav_curve 逐行对应，故按行位置拼接，
        不经 join（避免依赖 nav_curve.trade_date 的类型细节）。此前落库只有 nav 列，
        重载后基准曲线蒸发，历史记录无法复核超额收益（R21 BT-03）。

        行数与 ``benchmark_returns`` 不一致（或该字段不是可逐行对齐的 Series）时不得
        错位拼接，也不得静默丢列——写入同高度全 null 列表示「基准收益未知」
        （R21：缺失用 None，不臆造 0.0）。
        """
        if self.nav_curve.is_empty():
            return self.nav_curve
        if "benchmark_return" in self.nav_curve.columns:
            return self.nav_curve
        height = self.nav_curve.height
        benchmark_returns = self.benchmark_returns
        benchmark = (
            benchmark_returns.cast(pl.Float64)
            if isinstance(benchmark_returns, pl.Series) and benchmark_returns.len() == height
            else pl.Series([None] * height, dtype=pl.Float64)
        )
        return self.nav_curve.with_columns(benchmark.alias("benchmark_return"))

    def to_persist_dict(self) -> dict:
        """生成持久化所需的字典（不含 app_version，由调用方补充）。

        将 BacktestResult 与 BacktestConfig 中需要落库的字段平铺为单层 dict，
        供 BacktestService._persist_result 调用，避免在服务层散落字段映射逻辑。

        BT-03: 新增 config_json / quality_json 两个 JSONB 结构，完整落一组
        回测配置与可信度元数据，使历史记录可复现、可信度不因持久化而单向蒸发。
        """
        return {
            "run_id": self.run_id,
            "strategy_name": self.strategy_name,
            # D1-m3: 回收率假设并入 params_snapshot 落库（backtest_results.params_snapshot 为 JSONB，
            # 免新增列/migration），使「同一策略在不同 delist_recovery_rate 下的结果」可追溯复现。
            "params_snapshot": {
                **self.params_snapshot,
                "delist_recovery_rate": self.config.delist_recovery_rate,
            },
            "start_date": self.config.start_date,
            "end_date": self.config.end_date,
            "initial_capital": self.config.initial_capital,
            "metrics": self.metrics,
            # 005-D05-11: nav_curve 附 benchmark_return 列（副本），使基准曲线不在
            # 持久化边界蒸发（R21 BT-03）。
            "nav_curve": self._nav_curve_with_benchmark(),
            "trades": self.trades,
            "period_stats": self.period_stats,
            "duration_ms": self.duration_ms,
            "execution_price": self.config.execution_price,
            "allow_limit_up_buy": self.config.allow_limit_up_buy,
            "allow_limit_down_sell": self.config.allow_limit_down_sell,
            "slippage_model": self.config.slippage_model,
            # BT-09: 不再平铺 on_empty_signal 等无落库列的配置字段（历史死代码）——
            # 完整配置由下方 config_json（asdict 快照）承载，避免「看起来可追溯实则未落库」
            # 的误导性信号。平铺列仅保留有实际 DB 索引/查询意义的字段（execution_price 等）。
            # BT-03: 完整回测配置快照（dataclasses.asdict），含 date 对象，DAO 侧递归序列化。
            # 作为完整配置的唯一来源，平铺的 execution_price 等列保留做索引用。
            "config_json": asdict(self.config),
            # BT-03: 可信度元数据快照，供历史列表/详情页区分「干净」与「带警告」的回测。
            # MAJOR-01 决策④：落库统一转字符串（DataWarning → str(w)），DAO
            # _serialize_jsonb_value 不处理 DataWarning，直接落会静默失败；字符串向后兼容。
            "quality_json": {
                "data_warnings": [str(w) if isinstance(w, DataWarning) else w for w in self.data_warnings],
                "failed_signal_dates": list(self.failed_signal_dates),
                "skipped_order_count": 0 if self.skipped_orders.is_empty() else len(self.skipped_orders),
                "delist_liquidation_count": self.delist_liquidation_count,
                "delist_loss_amount": self.delist_loss_amount,
                "has_real_score": self.has_real_score,
                # MINOR-02: 独立打分占比随可信度元数据落库，供历史记录区分纯真实/混合/排序口径。
                "real_score_ratio": self.real_score_ratio,
                # D4-07 / R21：实际生效加权方式随可信度元数据落库，避免「config_json 宣称
                # 市值加权、实际等权」在持久化后继续误导（BT-03 变体）。
                "effective_position_sizing": self.effective_position_sizing,
                # D05-10：诊断指标在 metrics 中存在但无 ORM 列，此前落库即丢失；
                # 固定保留 6 个键，缺失写 None（R21）。
                "extra_metrics": {key: self.metrics.get(key) for key in _EXTRA_METRIC_KEYS},
                # D05-10：跳单原因分布，让「为何少成交」在历史记录中可归因。
                "skipped_reason_counts": self._skipped_reason_counts(),
                # 005-D05-11：可信度口径由策略层按 category 判定后落库，列表页直接采信，
                # 避免与详情页 `_assess_credibility` 分裂（R1：data 层无法自行判定）。
                "has_credibility_warnings": self.has_credibility_warnings,
            },
        }
