"""OSS-05：技术指标 pandas/Polars 双实现等价性固化测试。

背景（reviews/开源组件使用检视报告.md §6）：RSI/MACD/KDJ 各有两份实现——
pandas 侧（`get_macd`/`get_kdj` 末值快速路径，RSI 经薄委托
``calculate_rsi_pandas``）与 Polars 侧 ``get_rsi_expr``/``get_macd_expr``/
``get_kdj_expr``（表达式工厂）。本测试将两侧的等价域与分叉面固化为
显式断言，防止未声明的口径漂移。独立 pandas 末值实现 ``get_rsi`` 与
``analyze_trend`` 已随 D7 删除（生产零引用、第三套 RSI 实现）。

核心结论（诊断探针实证，全部在 allclose(rtol=1e-9, atol=1e-12) 内等价）：
- MACD dif/dea 全场景等价（含短序列 n=8，实测 max|Δ|≤3e-13 量级）；
- KDJ 预热期前 n−1 根两侧同为缺失，其余全序列等价（short n=8 两侧全缺失）；
- RSI 预热期后可比区 [period:] 等价（limit_head 一字板段两侧均以 50 相遇）。

4 处边界分叉（组 B 固化，R21 存量缺陷现状固化、非目标契约）：
- B1 RSI 预热期：pd ``fillna(50)`` 全序列（含 ewm 种子污染值）vs
  pl ``min_samples=period`` 前 period 根 null（真实「未知」，不伪装）。
- B2 MACD hist 倍率：pd ``hist=dif-dea`` vs pl ``macd=(dif-dea)×2``。
  收敛方向：pl ×2 为国内行情软件通行口径（正本），收敛时 pd 侧改 ×2
  并同步更新本断言。
- B3 KDJ 全横盘：pd rsv=0/0=NaN → k/d/j 全 NaN vs pl 预热期前 n−1 根
  null（真实未知）+ 第 n 根起 ``fill_nan(50)`` → 50。
- B4 KDJ 连续一字板（恒定价格段，整窗同价触发 rsv=0/0）：pd 侧 pandas ewm
  「头部 NaN 输入 → NaN 输出；中尾部 NaN 输入 → 延续值」vs pl 侧「预热期
  null → 第 n 根起填 50 递推」。B4a 头部注入经 com=2 EWM 按 (2/3)^i 衰减，
  末值残余分叉≈8e-10（仅固化衰减收敛行为）；峰值在 k[9]。B4b 尾部单点注入
  不衰减，末值真分叉。

消费面事实（收敛指引）：
- ``get_macd``/``get_kdj`` 唯一产品调用方 strategies/ai_mixin.py:1538-1539
  （60 根历史窗口）；KDJ flat 时 NaN 注入 "k: nan" 已修复（D1）。
- ``get_kdj_expr`` 收敛前零生产消费方（仅测试引用），收敛后由 ``get_kdj`` 委托消费。
- 收敛（统一到 Polars 正本）时须同步更新：B1/B2/B3/B4 全部断言与组 C 对照。

衍生任务状态（本测试范围外，独立处理）：
1. qfq 双实现（qfq_ratio_series vs qfq_ratio_expr）交叉等价性 → 由 test_qfq_equivalence.py 承接（D4）。
2. KDJ flat NaN 经 ai_mixin 注入 AI prompt "k: nan" → 已修复（D1）。
3. get_rsi 零产品调用方，评估删除 → 已随 D7 删除（连同 analyze_trend / _split_delta）。
4. KDJ 连续一字板分叉收敛（pd NaN-跳过 vs pl 50-填充）→ 已收敛（D1，B4 断言一致化）。

适用域说明：
- 无 NaN 输入、无 adj_factor（QFQ 路径不触发，pd 侧 ``_get_qfq_df`` 原样返回）。
- pandas 侧为算法重建序列：``get_macd``/``get_kdj`` 不暴露序列仅返回末值，序列级
  断言只能重建镜像；重建 helper 逐行镜像接口内部算法，算法变更时须同步更新
  （此为固化契约的一部分）。
- 组 A 末值采用三源互证（接口末值 vs 重建末值 vs expr 末值，allclose），
  绝对值不 pin（跨平台浮点稳健）；仅分叉契约处（B4）pin 绝对值
  （pytest.approx rel=1e-9）。
"""

import numpy as np
import pandas as pd
import polars as pl
import pytest

from utils.technical_analysis import TechnicalAnalysis

pytestmark = pytest.mark.unit

RTOL = 1e-9
ATOL = 1e-12

RSI_PERIOD = 6
MACD_FAST, MACD_SLOW, MACD_SIGN = 12, 26, 9
KDJ_N, KDJ_M1, KDJ_M2 = 9, 3, 3


# ---------------------------------------------------------------------------
# 场景生成（每场景独立固定种子，与测试执行顺序无关）
# ---------------------------------------------------------------------------


def _ohl(close, rng):
    high = close * (1 + np.abs(rng.normal(0, 0.005, len(close))))
    low = close * (1 - np.abs(rng.normal(0, 0.005, len(close))))
    return pd.DataFrame({"close": close, "high": high, "low": low})


def _make_random(n, seed):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    return _ohl(close, rng)


def _make_up(n, seed):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(np.abs(rng.normal(0.01, 0.005, n))))
    return _ohl(close, rng)


def _make_down(n, seed):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(-np.cumsum(np.abs(rng.normal(0.01, 0.005, n))))
    return _ohl(close, rng)


def _make_flat(n):
    close = np.full(n, 100.0)
    return pd.DataFrame({"close": close, "high": close.copy(), "low": close.copy()})


def _make_limit_head(n=60, n_limit=9, seed=51):
    """前 n_limit 根恒定价格（连续一字板），其余随机游走。

    「一字板」= 恒定价格段（high=low=close=const）：整窗同价才触发 rsv=0/0；
    递变价格（真实连续涨停逐日抬价）不会触发，不构成本场景。
    """
    rng = np.random.default_rng(seed)
    walk = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n - n_limit)))
    close = np.concatenate([np.full(n_limit, 100.0), walk])
    high = close * (1 + np.abs(rng.normal(0, 0.005, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.005, n)))
    high[:n_limit] = 100.0
    low[:n_limit] = 100.0
    return pd.DataFrame({"close": close, "high": high, "low": low})


def _make_limit_tail(n=60, n_limit=9, seed=52):
    """后 n_limit 根恒定价格（连续一字板，涨停价=末根游走价×1.1），其余随机游走。"""
    rng = np.random.default_rng(seed)
    walk = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n - n_limit)))
    p1 = walk[-1] * 1.1
    close = np.concatenate([walk, np.full(n_limit, p1)])
    high = close * (1 + np.abs(rng.normal(0, 0.005, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.005, n)))
    high[n - n_limit :] = p1
    low[n - n_limit :] = p1
    return pd.DataFrame({"close": close, "high": high, "low": low})


# ---------------------------------------------------------------------------
# pandas 算法重建（逐行镜像 get_* 内部算法；get_* 算法变更时须同步更新）
# ---------------------------------------------------------------------------


def _rsi_pd_series(close, period):
    delta = close.diff()
    # D7：_split_delta 随 get_rsi 一并删除（生产零引用），此处内联涨跌分解
    up = delta.clip(lower=0)
    down = (-delta).clip(lower=0)
    ma_up = up.ewm(com=period - 1, adjust=False).mean()
    ma_down = down.ewm(com=period - 1, adjust=False).mean()
    rs = np.where(ma_down == 0, np.where(ma_up == 0, np.nan, np.inf), ma_up / ma_down)
    rsi = 100 - (100 / (1 + rs))
    return pd.Series(rsi, index=close.index).fillna(50)


def _macd_pd_series(close, fast, slow, sign):
    exp1 = close.ewm(span=fast, adjust=False).mean()
    exp2 = close.ewm(span=slow, adjust=False).mean()
    dif = exp1 - exp2
    dea = dif.ewm(span=sign, adjust=False).mean()
    return {"dif": dif, "dea": dea, "hist": dif - dea}  # pandas 版无 ×2


def _kdj_pd_series(df, n, m1, m2):
    """pandas 教科书镜像：与 pl 正本同口径（预热期前 n−1 根不足整窗 → NaN）。"""
    low_list = df["low"].rolling(window=n, min_periods=n).min()
    high_list = df["high"].rolling(window=n, min_periods=n).max()
    rsv = (df["close"] - low_list) / (high_list - low_list) * 100
    k = rsv.ewm(com=m1 - 1, adjust=False).mean()
    d = k.ewm(com=m2 - 1, adjust=False).mean()
    return {"k": k, "d": d, "j": 3 * k - 2 * d, "rsv": rsv}


# ---------------------------------------------------------------------------
# Polars expr 执行
# ---------------------------------------------------------------------------


def _pl_rsi(df, period=RSI_PERIOD):
    return (
        pl.from_pandas(df[["close"]].reset_index(drop=True))
        .with_columns(TechnicalAnalysis.get_rsi_expr("close", period=period, alias="rsi"))
        .select("rsi")
        .to_series()
        .to_pandas()
    )


def _pl_macd(df, fast=MACD_FAST, slow=MACD_SLOW, sign=MACD_SIGN):
    return (
        pl.from_pandas(df[["close"]].reset_index(drop=True))
        .with_columns(TechnicalAnalysis.get_macd_expr("close", fast=fast, slow=slow, sign=sign))
        .unnest("macd_struct")
        .to_pandas()
    )


def _pl_kdj(df, n=KDJ_N, m1=KDJ_M1, m2=KDJ_M2):
    return (
        pl.from_pandas(df[["high", "low", "close"]].reset_index(drop=True))
        .with_columns(TechnicalAnalysis.get_kdj_expr("high", "low", "close", n=n, m1=m1, m2=m2))
        .unnest("kdj_struct")
        .to_pandas()
    )


def _rtol_exceed_count(pd_series, pl_series):
    """序列相对差超 RTOL 的点数（与诊断探针同口径）。"""
    a = pd_series.to_numpy(dtype=float)
    b = pl_series.to_numpy(dtype=float)
    return int((np.abs(a - b) > RTOL * np.maximum(np.abs(a), 1e-12)).sum())


# ---------------------------------------------------------------------------
# 组 A：数值等价（适用域：无 NaN 输入、无 adj_factor/QFQ 路径）
# ---------------------------------------------------------------------------


class TestSeriesEquivalence:
    @pytest.mark.parametrize(
        ("make", "seed"),
        [(_make_random, 42), (_make_up, 43), (_make_down, 44)],
        ids=["random", "up", "down"],
    )
    def test_trend_scenarios_rsi_macd_kdj_equivalent(self, make, seed):
        """长序列（n=200）趋势场景：expr（Polars 正本）与教科书 pandas 公式一致。

        收敛（D1+D2+D3）后 pandas 接口薄委托 expr，组 A 断言重心从
        「接口 vs expr 等价」迁移为「expr vs 教科书公式在可比区一致」：
        - RSI: 预热期后可比区等价（保持，get_rsi 未纳入收敛）;
        - MACD: 预热期（前 slow-1 根）null + 可比区 dif 等价 + EWM 遗忘
          收敛窗内 dea/macd 等价（dea seed 差异随窗口衰减）;
        - KDJ: 两侧同口径，预热期前 n−1 根同为缺失，可比区全序列等价
          （random/up/down 无 0/0 窗，min_samples=n 与 pd min_periods=n 对齐）。
        """
        df = make(200, seed)

        pd_rsi, plr = _rsi_pd_series(df["close"], RSI_PERIOD), _pl_rsi(df)
        assert np.allclose(pd_rsi.iloc[RSI_PERIOD:], plr.iloc[RSI_PERIOD:], rtol=RTOL, atol=ATOL)

        m_pd, mpl = _macd_pd_series(df["close"], MACD_FAST, MACD_SLOW, MACD_SIGN), _pl_macd(df)
        # 预热期（min_samples=slow）：dif 前 slow-1 根 null，dea/macd 再延 sign-1
        assert mpl["dif"].iloc[: MACD_SLOW - 1].isna().all()
        # dif 不受 EWM seed 影响，可比区全等价
        assert np.allclose(m_pd["dif"].iloc[MACD_SLOW - 1 :], mpl["dif"].iloc[MACD_SLOW - 1 :], rtol=RTOL, atol=ATOL)
        # 接口一致性：get_macd 薄委托，返回值与 expr 末值一致（第三位为 ×2 macd 柱）
        _, dif_last, macd_last = TechnicalAnalysis.get_macd(df)
        assert dif_last == pytest.approx(mpl["dif"].iloc[-1], rel=RTOL)
        assert macd_last == pytest.approx(mpl["macd"].iloc[-1], rel=RTOL)

        k_pd, kpl = _kdj_pd_series(df, KDJ_N, KDJ_M1, KDJ_M2), _pl_kdj(df)
        # 两侧同口径：预热期前 n−1 根同为缺失，故须带 equal_nan=True（全序列断言）
        for col in ("k", "d", "j"):
            assert np.allclose(k_pd[col], kpl[col], rtol=RTOL, atol=ATOL, equal_nan=True), col

    def test_flat_scenario_rsi_macd_equivalent(self):
        """flat：MACD 两侧恒 0（等价域保留）。

        RSI 在 flat 下已无等价域——pl 正本因 rs = 0/0 全盘产出真实缺失 null
        （R21，检视 09-24 §3.5），pd 教科书镜像仍沿用 fillna(50)；该分叉由组 B
        B5 固化（与 KDJ flat 交组 B B3 同一约定）。
        """
        df = _make_flat(200)

        m_pd, mpl = _macd_pd_series(df["close"], MACD_FAST, MACD_SLOW, MACD_SIGN), _pl_macd(df)
        assert bool((m_pd["dif"].abs() < 1e-12).all())
        # macd null 段 = slow+sign-2（dea 在 dif 可用后再延 sign-1 根）
        macd_warmup = MACD_SLOW + MACD_SIGN - 2
        assert mpl["macd"].iloc[:macd_warmup].isna().all()
        assert bool((mpl["macd"].iloc[macd_warmup:].abs() < 1e-12).all())
        # 接口一致性：flat 下 get_macd 第三位为 ×2 macd 柱（仍恒 0）
        _, dif_last, macd_last = TechnicalAnalysis.get_macd(df)
        assert abs(dif_last) < 1e-12
        assert abs(macd_last) < 1e-12

    @pytest.mark.parametrize(
        "df_maker",
        [lambda: _make_limit_head(60, 9, 51), lambda: _make_limit_tail(60, 9, 52)],
        ids=["head", "tail"],
    )
    def test_limit_scenarios_rsi_macd_equivalent(self, df_maker):
        """连续一字板场景：RSI 仅用 close、MACD 不受 high/low 影响，均保持等价；
        KDJ 分叉由组 B B4 固化。

        RSI 仅在 pl 非缺失点等价：一字板段（价格恒定 → rs = 0/0）RSI 无定义，
        pl 正本产出缺失 null（R21），pd 镜像仍填中性 50，该分叉由组 B B5 固化。
        """
        df = df_maker()

        pd_rsi, plr = _rsi_pd_series(df["close"], RSI_PERIOD), _pl_rsi(df)
        comparable = plr.notna()
        assert bool(comparable.any())
        assert np.allclose(pd_rsi[comparable], plr[comparable], rtol=RTOL, atol=ATOL)

        m_pd, mpl = _macd_pd_series(df["close"], MACD_FAST, MACD_SLOW, MACD_SIGN), _pl_macd(df)
        assert mpl["dif"].iloc[: MACD_SLOW - 1].isna().all()
        assert np.allclose(m_pd["dif"].iloc[MACD_SLOW - 1 :], mpl["dif"].iloc[MACD_SLOW - 1 :], rtol=RTOL, atol=ATOL)

    def test_short_scenario_series_equivalent(self):
        """n=8 短序列：RSI 可比区仅 2 点（pl 前 period 根 null 剔除后）；
        MACD n=8 < slow+2：pandas 接口走哨兵（UNKNOWN,0,0），pl expr 因
        min_samples=slow 全体 null（预热期语义，R21）；KDJ n=8 < n → 两侧
        均无完整窗口，全序列缺失（真实未知）。"""
        df = _make_random(8, 45)

        pd_rsi, plr = _rsi_pd_series(df["close"], RSI_PERIOD), _pl_rsi(df)
        assert len(pd_rsi.iloc[RSI_PERIOD:]) == 2
        assert np.allclose(pd_rsi.iloc[RSI_PERIOD:], plr.iloc[RSI_PERIOD:], rtol=RTOL, atol=ATOL)

        m_pd, mpl = _macd_pd_series(df["close"], MACD_FAST, MACD_SLOW, MACD_SIGN), _pl_macd(df)
        # n=8 < slow：pl dif/dea/macd 全体 null（预热期未知），pandas 侧有 seed 值
        assert mpl["dif"].isna().all()
        assert mpl["macd"].isna().all()
        assert not m_pd["dif"].isna().any()

        k_pd, kpl = _kdj_pd_series(df, KDJ_N, KDJ_M1, KDJ_M2), _pl_kdj(df)
        for col in ("k", "d", "j"):
            assert bool(k_pd[col].isna().all()), f"pd {col}"
            assert bool(kpl[col].isna().all()), f"pl {col}"

    def test_random_interface_last_values_match_expr(self):
        """接口末值三源互证：get_* 末值 == 重建末值 == expr 末值（allclose，
        绝对值不 pin；MACD 第三位为收敛后 ×2 macd 柱，与 pl macd 直接互证）。"""
        df = _make_random(200, 42)

        pd_rsi, plr = _rsi_pd_series(df["close"], RSI_PERIOD), _pl_rsi(df)
        # D7：get_rsi 已删除，RSI 末值互证改以 calculate_rsi_pandas（薄委托）为接口第三方
        assert TechnicalAnalysis.calculate_rsi_pandas(df["close"], RSI_PERIOD).iloc[-1] == pytest.approx(
            plr.iloc[-1], rel=RTOL
        )
        assert TechnicalAnalysis.calculate_rsi_pandas(df["close"], RSI_PERIOD).iloc[-1] == pytest.approx(
            pd_rsi.iloc[-1], rel=RTOL
        )

        m_pd, mpl = _macd_pd_series(df["close"], MACD_FAST, MACD_SLOW, MACD_SIGN), _pl_macd(df)
        _, macd_last, macd_hist = TechnicalAnalysis.get_macd(df)
        # 委托 Polars 正本后：第二返回值 = dif 末值，第三返回值 = ×2 macd 柱（B2 收敛）
        assert macd_last == pytest.approx(mpl["dif"].iloc[-1], rel=RTOL)
        assert macd_last == pytest.approx(m_pd["dif"].iloc[-1], rel=RTOL)
        assert macd_hist == pytest.approx(mpl["macd"].iloc[-1], rel=RTOL)

        k_pd, kpl = _kdj_pd_series(df, KDJ_N, KDJ_M1, KDJ_M2), _pl_kdj(df)
        _, curr_k, curr_d, curr_j = TechnicalAnalysis.get_kdj(df)
        for got, pd_s, pl_s in (
            (curr_k, k_pd["k"], kpl["k"]),
            (curr_d, k_pd["d"], kpl["d"]),
            (curr_j, k_pd["j"], kpl["j"]),
        ):
            assert got == pytest.approx(pd_s.iloc[-1], rel=RTOL)
            assert got == pytest.approx(pl_s.iloc[-1], rel=RTOL)


# ---------------------------------------------------------------------------
# 组 B：边界语义固化（R21 存量缺陷现状固化、非目标契约；断言两侧各自语义）
# ---------------------------------------------------------------------------


class TestBoundaryDivergenceSolidified:
    def test_b1_rsi_warmup_fillna50_vs_null(self):
        """B1 RSI 预热期：pandas 教科书公式 fillna(50) 全序列（含 ewm 种子污染值）
        vs pl 前 period 根 null（真实「未知」）。D7 已删独立 pandas 末值实现
        get_rsi，生产 pandas 路径（calculate_rsi_pandas 薄委托）预热期亦为 null；
        此处 pd 侧为测试内教科书参照，固化 pl 预热期 null 语义（R21）。"""
        df = _make_random(200, 42)
        pd_rsi, plr = _rsi_pd_series(df["close"], RSI_PERIOD), _pl_rsi(df)
        assert plr.iloc[:RSI_PERIOD].isna().all()
        assert not pd_rsi.iloc[:RSI_PERIOD].isna().any()
        assert pd_rsi.iloc[0] == 50.0

    def test_b2_macd_hist_factor_two(self):
        """B2 MACD hist 倍率收敛：get_macd 委托 Polars 正本后第三返回值为
        ×2 macd 柱（B2 收敛方向，国内行情软件通行口径），与 expr macd 末值
        一致。同时保持 pandas 重建镜像 hist（未×2）与 expr macd 的 2 倍关系，
        以固定倍率语义。"""
        scenarios = [
            ("random", _make_random(200, 42)),
            ("up", _make_up(200, 43)),
            ("down", _make_down(200, 44)),
        ]
        tail = 40
        for name, df in scenarios:
            m_pd = _macd_pd_series(df["close"], MACD_FAST, MACD_SLOW, MACD_SIGN)
            mpl = _pl_macd(df)
            # dea 的 EWM seed 差异按遗忘衰减，仅尾窗保持教科书 ×2 关系
            assert np.allclose(2 * m_pd["hist"].iloc[-tail:], mpl["macd"].iloc[-tail:], rtol=RTOL, atol=ATOL), name
            # 收敛判定：接口第三位 == ×2 macd 柱（不再返回未×2 的 hist）
            _, _, hist_val = TechnicalAnalysis.get_macd(df)
            assert hist_val == pytest.approx(mpl["macd"].iloc[-1], rel=RTOL), name

    def test_b3_kdj_flat_all_fifty(self):
        """B3 KDJ 全横盘收敛：get_kdj 委托 Polars 正本后，预热期前 n−1 根为 null
        （真实未知，R21），第 n 根起 rsv=0/0 → fill_nan(50)，k=d=j=50（不再返回
        NaN 或以 "k: nan" 注入 AI prompt，D1）。断言接口与 expr 一致。"""
        df = _make_flat(200)
        kpl = _pl_kdj(df)
        for col in ("k", "d", "j"):
            assert bool(kpl[col].iloc[: KDJ_N - 1].isna().all()), col
            assert bool((kpl[col].iloc[KDJ_N - 1 :] == 50).all()), col
        status, k, d, j = TechnicalAnalysis.get_kdj(df)
        assert status == "NEUTRAL"
        assert k == pytest.approx(50.0, rel=RTOL)
        assert d == pytest.approx(50.0, rel=RTOL)
        assert j == pytest.approx(50.0, rel=RTOL)

    def test_b4a_kdj_head_limit_boards(self):
        """B4a 头部 9 根连续一字板（n=60）：get_kdj 委托 Polars 正本后，
        预热期前 n−1 根为 null（真实未知），第 n 根起 rsv=0/0 → fill_nan(50)
        填 50 递推；接口末值与 expr 末值一致（头部 NaN 注入历史已由
        fill_nan(50) 统一承载，末值残余分叉≈1e-12 内收敛）。"""
        df = _make_limit_head(60, 9, 51)
        k_pd, kpl = _kdj_pd_series(df, KDJ_N, KDJ_M1, KDJ_M2), _pl_kdj(df)

        # expr 头部语义：前 n−1 根不足整窗 → null；第 n 根起填 50 递推
        assert bool(kpl["k"].iloc[: KDJ_N - 1].isna().all())
        assert bool(kpl["d"].iloc[: KDJ_N - 1].isna().all())
        assert kpl["k"].iloc[KDJ_N - 1] == 50
        assert kpl["d"].iloc[KDJ_N - 1] == 50
        # pandas 重建镜像头部一字板段 rsv=0/0 → NaN（教科书参照，不再与接口绑定）
        assert k_pd["k"].iloc[:9].isna().all()
        assert k_pd["d"].iloc[:9].isna().all()

        # 收敛判定：接口末值 == pl expr 末值（衰减后残余分叉≈8e-10，非等价断言）
        assert k_pd["k"].iloc[-1] == pytest.approx(39.51971447153434, rel=RTOL)
        assert kpl["k"].iloc[-1] == pytest.approx(39.51971450309408, rel=RTOL)
        _, kk, dd, jj = TechnicalAnalysis.get_kdj(df)
        assert kk == pytest.approx(kpl["k"].iloc[-1], abs=1e-9)
        assert dd == pytest.approx(kpl["d"].iloc[-1], abs=1e-9)
        assert jj == pytest.approx(kpl["j"].iloc[-1], abs=1e-9)

    def test_b4b_kdj_tail_limit_boards(self):
        """B4b 尾部 9 根连续一字板（n=60）：get_kdj 委托 Polars 正本后，接口末值
        == expr 末值（尾部 rsv=0/0 的 NaN 注入由 fill_nan(50) 统一承载，
        D1/B4 收敛）。pandas 重建镜像保留原 NaN-延续行为作教科书参照。"""
        df = _make_limit_tail(60, 9, 52)
        k_pd, kpl = _kdj_pd_series(df, KDJ_N, KDJ_M1, KDJ_M2), _pl_kdj(df)

        # 教科书画像：整窗同价触发 0/0；pandas ewm 中尾 NaN 延续（非 NaN 输出）
        assert np.isnan(k_pd["rsv"].iloc[59])
        assert not np.isnan(k_pd["k"].iloc[59])

        # 收敛判定：接口末值 == pl expr 末值（不再返回 pandas NaN-延续值）
        # pin 随预热期语义修正更新（min_samples=n 使头部窗口不再以不完整窗口播种）
        pd_k_frozen = float(k_pd["k"].iloc[59])
        pl_k_frozen = float(kpl["k"].iloc[59])
        assert pl_k_frozen == pytest.approx(83.06762827149947, rel=RTOL)
        # 分叉率 |pd−pl|/|pd| 实测 16.60%（若以 pl 为分母则为 19.90%），阈值 >0.10 保留下限
        assert abs(pd_k_frozen - pl_k_frozen) / max(abs(pd_k_frozen), 1e-12) > 0.10
        _, kk, dd, jj = TechnicalAnalysis.get_kdj(df)
        assert kk == pytest.approx(pl_k_frozen, abs=1e-9)
        assert dd == pytest.approx(float(kpl["d"].iloc[59]), abs=1e-9)
        assert jj == pytest.approx(float(kpl["j"].iloc[59]), abs=1e-9)

    def test_b5_rsi_undefined_null_not_fillna50(self):
        """B5 RSI 无定义（全平盘/一字板段 rs = 0/0）边界固化（R21，检视 09-24 §3.5）：
        pl 正本产出真实缺失 null，pd 教科书镜像沿用已废弃的 fillna(50) 中性填充；
        生产 pandas 薄委托入口与 pl 同语义（缺失，不返回 50 哨兵）。"""
        flat = _make_flat(200)
        pd_rsi, plr = _rsi_pd_series(flat["close"], RSI_PERIOD), _pl_rsi(flat)
        # 镜像侧：50 中性填充（历史语义，已被 R21 判定为「用合法值伪装缺失」）
        assert bool((pd_rsi == 50).all())
        # 正本侧：全序列（预热期 + 全平盘 0/0）均为缺失，无一处为 50
        assert plr.isna().all()
        # 生产 pandas 入口同语义：缺失而非 50 哨兵
        prod_rsi = TechnicalAnalysis.calculate_rsi_pandas(flat["close"], RSI_PERIOD)
        assert prod_rsi.isna().all()
        assert not bool((prod_rsi == 50.0).any())

        # 一字板（价格恒定）段同样产出缺失：分叉点恰为 pd 镜像的 50 填充点
        head = _make_limit_head(60, 9, 51)
        pd_head, pl_head = _rsi_pd_series(head["close"], RSI_PERIOD), _pl_rsi(head)
        undefined = pl_head.isna() & (pl_head.index >= RSI_PERIOD)
        assert bool(undefined.any())
        assert bool((pd_head[undefined] == 50).all())


# ---------------------------------------------------------------------------
# 组 C：跨实现分叉面（pd 接口哨兵 vs pl expr 仍产出；纯 pd 哨兵行为已由
# test_technical_analysis.py 覆盖，此处只固化两侧对照）
# ---------------------------------------------------------------------------


class TestCrossImplSentinelFace:
    def test_c1_rsi_n_equals_period_all_null(self):
        """C1 n=6(=period)：pl expr ``min_samples=period``（仅 5 个非 null delta）
        → 全 null（真实「未知」，R21）；pandas 薄委托 calculate_rsi_pandas
        数据不足返回空 Series（显式缺省，非 50.0 哨兵——D7 已删 get_rsi）。"""
        df = _make_random(6, 46)
        assert _pl_rsi(df).isna().all()
        assert TechnicalAnalysis.calculate_rsi_pandas(df["close"], RSI_PERIOD).empty

    def test_c2_macd_short_sentinel_vs_expr_output(self):
        """C2 n=8：pd 接口 len<slow+sign-1=34 → ("UNKNOWN", None, None)，与 pl expr
        min_samples=slow 的全体 null（预热期未知语义，R21）一致（D3-13 统一）。"""
        df = _make_random(8, 45)
        assert TechnicalAnalysis.get_macd(df) == ("UNKNOWN", None, None)
        mpl = _pl_macd(df)
        assert len(mpl) == 8
        assert bool(mpl["macd"].isna().all())

    def test_c3_kdj_short_sentinel_vs_expr_output(self):
        """C3 n=8：pd 接口 len<9 → ("UNKNOWN", 0, 0, 0) vs pl expr
        ``min_samples=n`` 在 n=8 下全体 null（预热期未知，R21）。"""
        df = _make_random(8, 45)
        assert TechnicalAnalysis.get_kdj(df) == ("UNKNOWN", 0, 0, 0)
        kpl = _pl_kdj(df)
        assert len(kpl) == 8
        assert bool(kpl["k"].isna().all())
