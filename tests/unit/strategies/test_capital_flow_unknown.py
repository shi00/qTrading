"""D13-003 / D04-07：资金流缺失值与单位必须诚实渲染（R20/R21）。

覆盖：全缺失 / 部分缺失 / 真实 0 / 负值 / 非数值、金额单位换算、top_inst 全席位聚合。
"""

import logging
from unittest.mock import patch

import pandas as pd
import pytest

from core.i18n import I18n
from strategies.ai_context import _build_capital_flow_text

pytestmark = pytest.mark.unit

TS_CODE = "000001.SZ"


def _unknown() -> str:
    # 运行时取文案，避免模块导入早于 I18n 初始化
    return I18n.get("ai_unknown")


def _mf_df(**overrides: object) -> pd.DataFrame:
    row: dict[str, object] = {
        "ts_code": TS_CODE,
        "buy_lg_amount": 1000.0,
        "sell_lg_amount": 500.0,
        "buy_elg_amount": 200.0,
        "sell_elg_amount": 100.0,
        "net_mf_amount": 600.0,
    }
    row.update(overrides)
    return pd.DataFrame([row])


def _nb_df(vol: object = 100000.0, ratio: object = 2.5) -> pd.DataFrame:
    return pd.DataFrame([{"ts_code": TS_CODE, "vol": vol, "ratio": ratio}])


def _text(prefetched: dict) -> str:
    return _build_capital_flow_text(TS_CODE, prefetched)


class TestMoneyflowMissing:
    def test_all_components_missing_render_unknown(self):
        """NaN / None / inf / 非数值：主力与全市场净流入口径全部保持未知。"""
        text = _text(
            {
                "moneyflow_df": _mf_df(
                    buy_lg_amount=float("nan"),
                    sell_lg_amount=None,
                    buy_elg_amount=float("inf"),
                    sell_elg_amount="abc",
                    net_mf_amount=float("nan"),
                )
            }
        )
        assert f"{I18n.get('ai_main_net_inflow')}: {_unknown()}" in text
        assert f"{I18n.get('ai_total_net_inflow')}: {_unknown()}" in text
        # 不得出现伪造的 0 金额
        assert f"{I18n.get('ai_main_net_inflow')}: 0" not in text
        assert f"{I18n.get('ai_total_net_inflow')}: 0" not in text

    def test_partial_missing_whole_net_unknown(self):
        """四项中任一缺失即无法还原净额：整项未知，不用 0 补齐求差。"""
        text = _text({"moneyflow_df": _mf_df(sell_elg_amount=None)})
        assert f"{I18n.get('ai_main_net_inflow')}: {_unknown()}" in text
        # 独立的 net_mf_amount 仍有效，正常渲染 600 万元
        assert f"{I18n.get('ai_total_net_inflow')}: 600.00{I18n.get('ai_unit_ten_thousand')}" in text

    def test_real_zero_preserved(self):
        """真实 0 仍渲染 0（不是未知）。"""
        text = _text(
            {
                "moneyflow_df": _mf_df(
                    buy_lg_amount=0.0,
                    sell_lg_amount=0.0,
                    buy_elg_amount=0.0,
                    sell_elg_amount=0.0,
                    net_mf_amount=0.0,
                )
            }
        )
        assert f"{I18n.get('ai_main_net_inflow')}: 0{I18n.get('ai_unit_yuan')}" in text
        assert f"{I18n.get('ai_total_net_inflow')}: 0{I18n.get('ai_unit_yuan')}" in text
        assert _unknown() not in text

    def test_negative_values_preserved(self):
        """负值原样保留符号与量级。"""
        text = _text(
            {
                "moneyflow_df": _mf_df(
                    buy_lg_amount=100.0,
                    sell_lg_amount=200.0,
                    buy_elg_amount=0.0,
                    sell_elg_amount=0.0,
                    net_mf_amount=-10000.0,
                )
            }
        )
        # 主力净额 = (100+0)-(200+0) = -100 万元
        assert f"{I18n.get('ai_main_net_inflow')}: -100.00{I18n.get('ai_unit_ten_thousand')}" in text
        # 全市场净流入 -10000 万元 = -1 亿元
        assert f"{I18n.get('ai_total_net_inflow')}: -1.00{I18n.get('ai_unit_billion')}" in text


class TestNorthboundMissing:
    def test_all_missing_render_unknown(self):
        text = _text({"northbound_df": _nb_df(vol=float("nan"), ratio=None)})
        expected = f"{I18n.get('ai_north_holding')}: {_unknown()}, {I18n.get('ai_circulating_ratio')}: {_unknown()}"
        assert expected in text
        assert f"0{I18n.get('ai_shares')}" not in text
        assert "0.00%" not in text

    def test_partial_missing_only_that_field_unknown(self):
        text = _text({"northbound_df": _nb_df(vol="abc", ratio=2.5)})
        expected = f"{I18n.get('ai_north_holding')}: {_unknown()}, {I18n.get('ai_circulating_ratio')}: 2.50%"
        assert expected in text

    def test_real_zero_preserved(self):
        text = _text({"northbound_df": _nb_df(vol=0.0, ratio=0.0)})
        assert (
            f"{I18n.get('ai_north_holding')}: 0{I18n.get('ai_shares')}, "
            f"{I18n.get('ai_circulating_ratio')}: 0.00%" in text
        )


class TestPromptPayloadNoFabricatedZero:
    def test_top_inst_missing_net_buy_unknown(self):
        ti_df = pd.DataFrame([{"ts_code": TS_CODE, "net_buy": float("nan"), "trade_date": "20240102"}])
        with patch(
            "data.external.tushare_client.TushareClient.is_api_covered_by_tier",
            return_value=True,
        ):
            text = _text({"top_inst_df": ti_df})
        assert f"{I18n.get('ai_net_buy')}: {_unknown()}" in text
        assert f"{I18n.get('ai_net_buy')}: 0" not in text

    def test_missing_sections_produce_no_fake_zero_in_prompt(self):
        """三段落全缺失时，注入 LLM 的文本既无 0 金额也无 0 股/0% 伪造值。"""
        text = _text(
            {
                "moneyflow_df": _mf_df(
                    buy_lg_amount=None,
                    sell_lg_amount=None,
                    buy_elg_amount=None,
                    sell_elg_amount=None,
                    net_mf_amount=None,
                ),
                "northbound_df": _nb_df(vol=None, ratio=None),
            }
        )
        unknown = _unknown()
        assert text.count(unknown) == 4  # 主力净流入 / 全市场净流入 / 北向股数 / 北向比例
        assert f"0{I18n.get('ai_unit_yuan')}" not in text
        assert f"0{I18n.get('ai_shares')}" not in text
        assert "0.00%" not in text


class TestAmountUnitConversion:
    @pytest.mark.parametrize(
        ("unit", "amount", "expected_unit_key", "expected_value"),
        [
            ("yuan", 100_000_000.0, "ai_unit_billion", "1.00"),
            ("wan_cny", 5000.0, "ai_unit_ten_thousand", "5000.00"),
            ("wan_yuan", 5000.0, "ai_unit_ten_thousand", "5000.00"),
            ("million_cny", 120.0, "ai_unit_billion", "1.20"),
            ("yi_cny", 1.2, "ai_unit_billion", "1.20"),
        ],
    )
    def test_known_units_converted_by_multiplier(
        self, unit: str, amount: float, expected_unit_key: str, expected_value: str
    ):
        """D04-07：已知单位按统一倍率映射换算，wan_cny 不得被当作「元」缩水 1e4 倍。"""
        tl_df = pd.DataFrame([{"ts_code": TS_CODE, "reason": "日涨幅偏离值达7%", "net_amount": amount}])
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value=unit):
            text = _text({"top_list_df": tl_df})
        expected = f"{expected_value}{I18n.get(expected_unit_key)}"
        assert f"{I18n.get('ai_net_buy')}: {expected}" in text

    def test_unknown_unit_renders_unknown_and_warns(self, caplog: pytest.LogCaptureFixture):
        """未知单位不得静默按「元」渲染，也不得用 0 冒充（R20/R21）。"""
        tl_df = pd.DataFrame([{"ts_code": TS_CODE, "reason": "日涨幅偏离值达7%", "net_amount": 5000.0}])
        with (
            patch("strategies.ai_context.capital_flow.get_column_unit", return_value="furlong"),
            caplog.at_level(logging.WARNING, logger="strategies.ai_context.capital_flow"),
        ):
            text = _text({"top_list_df": tl_df})
        assert f"{I18n.get('ai_net_buy')}: {_unknown()}" in text
        assert f"{I18n.get('ai_net_buy')}: 0" not in text
        assert any("furlong" in record.getMessage() for record in caplog.records)


class TestTopInstAggregation:
    def _ti_text(self, rows: list[dict]) -> str:
        ti_df = pd.DataFrame(rows)
        with patch(
            "data.external.tushare_client.TushareClient.is_api_covered_by_tier",
            return_value=True,
        ):
            return _text({"top_inst_df": ti_df})

    @staticmethod
    def _seat(
        *,
        trade_date: str,
        exalter: str,
        side: str,
        buy: float,
        sell: float,
        net_buy: float,
        reason: str,
    ) -> dict:
        return {
            "ts_code": TS_CODE,
            "trade_date": trade_date,
            "exalter": exalter,
            "side": side,
            "buy": buy,
            "sell": sell,
            "net_buy": net_buy,
            "reason": reason,
        }

    def test_aggregates_institutional_seats_and_outputs_trade_date(self):
        """D04-07 DoD：1 机构买 3000 万 + 2 机构卖 1 亿 → 净卖出 7000 万，且含上榜交易日。"""
        reason = "日涨幅偏离值达7%"
        rows = [
            self._seat(
                trade_date="20240118",
                exalter="机构专用",
                side="0",
                buy=30_000_000.0,
                sell=0.0,
                net_buy=30_000_000.0,
                reason=reason,
            ),
            self._seat(
                trade_date="20240118",
                exalter="机构专用",
                side="1",
                buy=0.0,
                sell=60_000_000.0,
                net_buy=-60_000_000.0,
                reason=reason,
            ),
            self._seat(
                trade_date="20240118",
                exalter="机构专用",
                side="1",
                buy=0.0,
                sell=40_000_000.0,
                net_buy=-40_000_000.0,
                reason=reason,
            ),
            # 同一席位因另一个上榜理由重复出现，金额完全一致，不得重复求和。
            self._seat(
                trade_date="20240118",
                exalter="机构专用",
                side="0",
                buy=30_000_000.0,
                sell=0.0,
                net_buy=30_000_000.0,
                reason="连续三个交易日内涨幅偏离值累计达20%",
            ),
        ]
        text = self._ti_text(rows)

        assert "2024-01-18" in text
        assert f"{I18n.get('ai_buy_amount')}: 3000.00{I18n.get('ai_unit_ten_thousand')}" in text
        assert f"{I18n.get('ai_sell_amount')}: 1.00{I18n.get('ai_unit_billion')}" in text
        assert f"{I18n.get('ai_net_buy')}: -7000.00{I18n.get('ai_unit_ten_thousand')}" in text

    def test_only_latest_trade_date_used(self):
        """历史旧榜不得与当日记录混合：只取最近一个上榜交易日。"""
        rows = [
            self._seat(
                trade_date="20240117",
                exalter="机构专用",
                side="0",
                buy=100_000_000.0,
                sell=0.0,
                net_buy=100_000_000.0,
                reason="日涨幅偏离值达7%",
            ),
            self._seat(
                trade_date="20240118",
                exalter="机构专用",
                side="0",
                buy=10_000_000.0,
                sell=0.0,
                net_buy=10_000_000.0,
                reason="日涨幅偏离值达7%",
            ),
        ]
        text = self._ti_text(rows)

        assert "2024-01-18" in text
        assert "2024-01-17" not in text
        assert f"{I18n.get('ai_net_buy')}: 1000.00{I18n.get('ai_unit_ten_thousand')}" in text

    def test_no_institutional_seat_is_reported_honestly(self):
        """无「机构专用」席位时如实标注，不得把其他营业部冒充机构，也不得输出 0 净买入。"""
        rows = [
            self._seat(
                trade_date="20240118",
                exalter="某证券营业部",
                side="0",
                buy=10_000_000.0,
                sell=0.0,
                net_buy=10_000_000.0,
                reason="日涨幅偏离值达7%",
            )
        ]
        text = self._ti_text(rows)

        assert I18n.get("ai_top_inst_no_institution") in text
        assert "2024-01-18" in text
        assert f"{I18n.get('ai_net_buy')}: {_unknown()}" not in text
        assert f"{I18n.get('ai_net_buy')}: 0" not in text
