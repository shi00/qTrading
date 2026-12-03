import numpy as np
import polars as pl
import pandas as pd
from typing import Literal

# 复权因子「未知」标记列（UIR-X01-105）。由 ``qfq_unknown_expr`` 产出，
# 供回测引擎在结果级生成 DataWarning，并让消费方排除这些标的。
QFQ_UNKNOWN_COL = "qfq_adjustment_unknown"

QfqStatus = Literal["unknown", "identity", "adjusted"]
"""复权状态三态（UIR-X01-105）：

- ``unknown``：复权因子不可得（整组无有效值），或基准时点取到的是无效值
  （非有限 / <= 0，数据损坏）——复权价不可计算。**不是**恒等。
- ``identity``：因子有效但整段等于基准（未发生除权/送转）——合法的恒等复权。
- ``adjusted``：因子有效且发生变化，需按 ``因子/基准`` 缩放。

D05-12：非有限（NaN / ±inf）与 <= 0 的因子值一律视为**缺失**（脏值清洗），
既不作为缩放因子，也不参与基准选择。
"""


def _clean_factor_expr(col_name: str) -> pl.Expr:
    """把非有限（NaN / ±inf）与 <= 0 的因子值置为 null（D05-12 脏值清洗）。

    ``is_null()`` 不捕获 NaN，未清洗会让 NaN / 0 / 负数进入 ``filled / base``，
    产出 NaN / 0 / -1 的复权比率，并使未知标记漏报。
    """
    raw = pl.col(col_name).cast(pl.Float64)
    return pl.when(raw.is_finite() & (raw > 0)).then(raw).otherwise(pl.lit(None, dtype=pl.Float64))


def _filled_and_base_expr(
    col_name: str,
    group_col: str | None,
    ref: Literal["last", "first"],
) -> tuple[pl.Expr, pl.Expr, pl.Expr]:
    """返回 ``(filled, base, ref_row_invalid)`` 三个表达式。

    - ``filled``：清洗后的因子只做**前向填充**。前导缺口没有历史因子可延续，保持
      null（未知）；不做 backward_fill——后向填充会把未来除权因子倒填为首日基准，
      构成前视偏差（R24 / D05-12）。
    - ``base``：首个 / 末个**有效**因子（清洗后非空），前导 null 不会让整组退化。
    - ``ref_row_invalid``：基准时点原始值存在但非有限或 <= 0（数据损坏），整组不可解。
    """
    clean = _clean_factor_expr(col_name)
    filled = clean.forward_fill()
    base = clean.drop_nulls().first() if ref == "first" else clean.drop_nulls().last()
    raw = pl.col(col_name).cast(pl.Float64)
    ref_row = raw.first() if ref == "first" else raw.last()
    if group_col:
        filled = filled.over(group_col)
        base = base.over(group_col)
        ref_row = ref_row.over(group_col)
    ref_row_invalid = (ref_row.is_not_null() & ~(ref_row.is_finite() & (ref_row > 0))).fill_null(False)
    return filled, base, ref_row_invalid


def _clean_factor_series(series: pd.Series) -> pd.Series:
    """pandas 侧脏值清洗：非有限 / <= 0 → NaN（与 Polars 版同一判据）。"""
    numeric = pd.to_numeric(series, errors="coerce").astype(float)
    return numeric.where(np.isfinite(numeric) & (numeric > 0))


def qfq_ratio_expr(
    col_name: str = "adj_factor",
    group_col: str | None = "ts_code",
    ref: Literal["last", "first"] = "last",
) -> pl.Expr:
    """
    Calculate Point-in-Time Forward Adjusted Price (QFQ) ratio expression in Polars.

    ``ref`` selects the base factor used to normalize absolute price levels:
    - ``"last"``  (default): base = latest available date -> live/display and technical analysis.
    - ``"first"``: base = first trading day -> backtest Point-in-Time, so the absolute price
      level does NOT depend on future ex-right information (reproducible backtests).

    D05-12：非有限（NaN / ±inf）与 <= 0 的因子先清洗为缺失；缺失因子只做前向填充
    （不做后向填充——那会把未来除权因子倒填为首日基准，构成前视偏差 R24）。因此前导
    缺口行没有可信比例，返回 null 并由 ``qfq_unknown_expr`` 标记未知；基准取首个/末个
    **有效**因子，前导 null 不会让整组退化为未知。

    UIR-X01-105 / R21：**未知因子返回 null，不再返回恒等 1.0**。
    「复权因子不可得」（整组无有效值）与「基准时点因子无效（非有限 / <= 0）」都是**未知**，
    与「因子有效但整段未除权」（合法恒等 1.0）是两件事；把未知当作 1.0 会让回测/技术指标
    把未复权价当复权价使用（结论静默失真）。未知行同时可由 ``qfq_unknown_expr`` 标记。
    """
    filled, base, ref_row_invalid = _filled_and_base_expr(col_name, group_col, ref)
    unknown = filled.is_null() | base.is_null() | ref_row_invalid
    return pl.when(unknown).then(pl.lit(None, dtype=pl.Float64)).otherwise(filled / base).alias("qfq_ratio")


def qfq_unknown_expr(
    col_name: str = "adj_factor",
    group_col: str | None = "ts_code",
    ref: Literal["last", "first"] = "last",
) -> pl.Expr:
    """标记「复权因子未知」的布尔表达式（列名 ``qfq_adjustment_unknown``，UIR-X01-105）。

    未知判据（与 ``qfq_ratio_expr`` 完全同一套，D05-12）：
    - 整组清洗后无有效因子（adj_factor 全 NULL / 全为 NaN / 全 <= 0）；
    - 基准时点的原始因子存在但非有限或 <= 0（数据损坏，整组不可解）；
    - 该行清洗后仍无因子（前导缺口，无历史因子可前向填充）。

    该列是**结果级** warning 的唯一数据源：调用方在最靠近结果处（回测
    ``_load_quotes`` / 指标入口）据此产出 DataWarning，使「复权不可信」可被上层取得。
    """
    filled, base, ref_row_invalid = _filled_and_base_expr(col_name, group_col, ref)
    return (filled.is_null() | base.is_null() | ref_row_invalid).alias(QFQ_UNKNOWN_COL)


def qfq_series_status(
    series: pd.Series | None,
    ref: Literal["last", "first"] = "last",
) -> QfqStatus:
    """pandas 侧复权状态三态判定（UIR-X01-105）。

    ``qfq_ratio_series`` 用 ``None`` 同时表达「未知」与「无需调整（恒等）」，
    仅看返回值无法区分二者。消费方必须以本函数判定状态：

    - ``unknown``：``series`` 为空 / 无有效因子 / 基准时点因子无效（非有限或 <= 0）
      → 复权价**不可计算**，不得按 1.0 当作未除权（应显式置缺或标注结果不可信）；
    - ``identity``：因子有效且整段相同 → 复权与未复权等价，原值可直接使用；
    - ``adjusted``：需按 ``series / base`` 缩放（前导缺口的行由 NaN 显式表达未知）。

    D05-12：非有限（NaN / ±inf）与 <= 0 先清洗为缺失；缺失因子只做前向填充，
    不做后向填充（避免把未来除权因子倒填为首日基准的前视偏差，R24）。
    """
    if series is None or series.empty:
        return "unknown"

    numeric = pd.to_numeric(series, errors="coerce").astype(float)
    clean = _clean_factor_series(series)
    valid = clean.dropna()
    if valid.empty:
        return "unknown"

    ref_value = numeric.iloc[0] if ref == "first" else numeric.iloc[-1]
    if pd.notna(ref_value) and not (np.isfinite(ref_value) and ref_value > 0):
        return "unknown"

    base = valid.iloc[0] if ref == "first" else valid.iloc[-1]
    filled = clean.ffill()
    if (filled == base).all():
        return "identity"

    return "adjusted"


def qfq_ratio_series(
    series: pd.Series,
    ref: Literal["last", "first"] = "last",
) -> pd.Series | None:
    """
    Calculate Point-in-Time Forward Adjusted Price (QFQ) ratio series in Pandas.

    ``ref`` semantics match ``qfq_ratio_expr``:
    - ``"last"`` (default): base = latest available value -> live/display and technical analysis.
    - ``"first"``: base = first available value -> backtest Point-in-Time, so the absolute
      price level does NOT depend on future ex-right information (reproducible backtests).
      Calling a pandas-path consumer that needs PIT without ``ref="first"`` would silently
      degrade to ``"last"`` and introduce lookahead bias (the D4 defect this fixes).

    D05-12：非有限 / <= 0 的因子先清洗为缺失，缺失因子只做前向填充（不做后向填充，
    避免把未来除权因子倒填为首日基准的前视偏差 R24）。前导缺口行无法得到可信比例，
    返回 NaN 显式表达未知；基准取首个/末个有效因子。

    Returns:
        pd.Series: The adjustment ratio series (``status == "adjusted"``，前导缺口为 NaN)。
        None: 无调整比率。``None`` 有两个**不同含义**，须用 ``qfq_series_status`` 区分：
            未知（``unknown``：无有效因子 / 基准时点因子无效）→ 复权价不可计算，不得当恒等；
            恒等（``identity``：因子有效但整段未除权）→ 与未复权等价。
    """
    if qfq_series_status(series, ref) != "adjusted":
        return None

    clean = _clean_factor_series(series)
    valid = clean.dropna()
    base = valid.iloc[0] if ref == "first" else valid.iloc[-1]
    return clean.ffill() / base
