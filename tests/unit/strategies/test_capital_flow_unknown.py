"""D13-003：资金流缺失值必须渲染为「未知」，不得伪装成业务合法的 0（R21）。

覆盖：全缺失 / 部分缺失 / 真实 0 / 负值 / 非数值，以及注入 LLM 的上下文文本断言。
"""

from unittest.mock import patch

import pandas as pd
import pytest

from core.i18n import I18n
from data.constants import attach_column_units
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
        """NaN / None / inf / 非数值：主力与个股全单净流入口径全部保持未知。"""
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
        # 个股全单净流入 -10000 万元 = -1 亿元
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
        assert text.count(unknown) == 4  # 主力净流入 / 个股全单净流入 / 北向股数 / 北向比例
        assert f"0{I18n.get('ai_unit_yuan')}" not in text
        assert f"0{I18n.get('ai_shares')}" not in text
        assert "0.00%" not in text


def _top_inst_text(df: pd.DataFrame) -> str:
    with patch(
        "data.external.tushare_client.TushareClient.is_api_covered_by_tier",
        return_value=True,
    ):
        return _text({"top_inst_df": df})


class TestTopInstSeatFidelity:
    def test_seller_seats_preserved(self):
        """同日多家机构卖方席位不得被单条 net_buy 最大的买方席位抹去（D6-07 复核关键）。"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": TS_CODE,
                    "trade_date": "2024-01-18",
                    "exalter": "机构买方",
                    "side": "0",
                    "buy": 1000.0,
                    "sell": 0.0,
                    "net_buy": 1000.0,
                    "reason": "日涨幅偏离值达7%",
                },
                {
                    "ts_code": TS_CODE,
                    "trade_date": "2024-01-18",
                    "exalter": "机构卖方",
                    "side": "1",
                    "buy": 0.0,
                    "sell": 2000.0,
                    "net_buy": -2000.0,
                    "reason": "日涨幅偏离值达7%",
                },
            ]
        )
        text = _top_inst_text(df)
        assert I18n.get("ai_side_buy") in text
        assert I18n.get("ai_side_sell") in text
        assert "机构买方" in text
        assert "机构卖方" in text
        assert "-2000元" in text

    def test_multi_reason_not_summed(self):
        """同一席位跨多个 reason 重复出现，严禁直接 SUM(net_buy) 翻倍失真。"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": TS_CODE,
                    "trade_date": "2024-01-18",
                    "exalter": "机构X",
                    "side": "0",
                    "buy": 100000000.0,
                    "sell": 0.0,
                    "net_buy": 100000000.0,
                    "reason": "理由A",
                },
                {
                    "ts_code": TS_CODE,
                    "trade_date": "2024-01-18",
                    "exalter": "机构X",
                    "side": "0",
                    "buy": 100000000.0,
                    "sell": 0.0,
                    "net_buy": 100000000.0,
                    "reason": "理由B",
                },
            ]
        )
        text = _top_inst_text(df)
        assert "理由A" in text
        assert "理由B" in text
        # 两行各自净买入 1 亿；若盲目相加会出现 2 亿
        assert text.count(f"{I18n.get('ai_net_buy')}: 1.00{I18n.get('ai_unit_billion')}") == 2
        assert f"2.00{I18n.get('ai_unit_billion')}" not in text

    def test_net_buy_unit_is_yuan_not_wan(self):
        """官方 top_inst 单位是元：120000000 元 = 1.2 亿，不得误标万元（R20）。"""
        df = attach_column_units(
            pd.DataFrame(
                [
                    {
                        "ts_code": TS_CODE,
                        "trade_date": "2024-01-18",
                        "exalter": "机构专用",
                        "side": "0",
                        "buy": 120000000.0,
                        "sell": 0.0,
                        "net_buy": 120000000.0,
                        "reason": "日涨幅偏离值达7%",
                    },
                ]
            ),
            {"buy": "yuan", "sell": "yuan", "net_buy": "yuan"},
        )
        text = _top_inst_text(df)
        assert f"1.20{I18n.get('ai_unit_billion')}" in text
        assert "12000.00" not in text

    def test_trade_date_explicitly_labeled(self):
        """每条记录显式标注所属交易日，历史记录不得伪装为当日。"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": TS_CODE,
                    "trade_date": "2024-01-17",
                    "exalter": "机构专用",
                    "side": "0",
                    "buy": 1000.0,
                    "sell": 0.0,
                    "net_buy": 1000.0,
                    "reason": "理由",
                },
            ]
        )
        text = _top_inst_text(df)
        assert f"{I18n.get('ai_trade_date')}: 2024-01-17" in text
