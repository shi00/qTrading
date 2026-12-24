# B4：新闻-股票直接关联 + 确定性去重（data/news_match.py 纯逻辑单测）。
# 覆盖 §15.1 的「直接关联：代码、公司全称、合法简称、歧义简称和行业词误匹配」
# 与「去重：URL、标题、内容哈希及相似但不同进展」。

import datetime
import pytest

import pandas as pd

from data.news_match import (
    dedupe_documents,
    match_news_to_stock,
    _is_excluded_number,
    _normalize_title,
    _unique_ts_suffixes,
)

pytestmark = pytest.mark.unit


# ---------- 内部辅助：排除段 ----------
class TestIsExcludedNumber:
    def test_year_prefix_excluded(self):
        """19xx/20xx 开头视为年份/日期段，不当作股票代码。"""
        assert _is_excluded_number("202403") is True
        assert _is_excluded_number("199900") is True

    def test_repeated_digits_excluded(self):
        """连续重复数字（如 888888）排除。"""
        assert _is_excluded_number("888888") is True

    def test_sequential_excluded(self):
        """连续递增/递减排除。"""
        assert _is_excluded_number("123456") is True
        assert _is_excluded_number("987654") is True

    def test_normal_code_kept(self):
        assert _is_excluded_number("600519") is False
        assert _is_excluded_number("000001") is False


# ---------- 直接关联 ----------
class TestMatchNewsToStock:
    def _candidates(self):
        # 600519 贵州茅台（含简称"茅台"）、601318 中国平安、000651 格力电器
        return [
            {"ts_code": "600519.SH", "name": "贵州茅台"},
            {"ts_code": "601318.SH", "name": "中国平安"},
            {"ts_code": "000651.SZ", "name": "格力电器"},
        ]

    def test_empty_text_returns_empty(self):
        assert match_news_to_stock(None, self._candidates()) == []
        assert match_news_to_stock("  ", self._candidates()) == []

    def test_empty_candidates_returns_empty(self):
        assert match_news_to_stock("贵州茅台提价", []) == []

    def test_full_code_suffix_form(self):
        """完整代码 ``600519.SH`` 直接命中。"""
        assert match_news_to_stock("600519.SH 发布业绩预告", self._candidates()) == ["600519.SH"]

    def test_full_code_prefix_form_case_insensitive(self):
        """``SH600519`` / ``sh600519`` 大小写不敏感命中。"""
        assert match_news_to_stock("SH600519 发布公告", self._candidates()) == ["600519.SH"]
        assert match_news_to_stock("sh600519 公告", self._candidates()) == ["600519.SH"]

    def test_full_code_prefix_form_sz(self):
        """``SZ000651`` 前缀形式命中深市候选（交易所取自候选 ts_code）。"""
        assert match_news_to_stock("SZ000651 发布业绩预告", self._candidates()) == ["000651.SZ"]

    def test_full_code_prefix_form_sz_case_insensitive(self):
        """``sz000651`` 小写前缀同样命中。"""
        assert match_news_to_stock("sz000651 发布业绩预告", self._candidates()) == ["000651.SZ"]

    def test_full_code_suffix_form_sz(self):
        """深市后缀形式 ``000651.SZ`` 命中。"""
        assert match_news_to_stock("000651.SZ 发布业绩预告", self._candidates()) == ["000651.SZ"]

    def test_full_code_prefix_form_bj(self):
        """北交所 ``BJ830799`` 前缀按候选交易所命中。"""
        cands = [{"ts_code": "830799.BJ", "name": "艾融软件"}]
        assert match_news_to_stock("BJ830799 发布公告", cands) == ["830799.BJ"]

    def test_full_code_prefix_exchange_mismatch_not_matched(self):
        """交易所不一致的完整前缀不得关联：SH000651 不关联 000651.SZ。"""
        assert match_news_to_stock("SH000651 发布公告", [{"ts_code": "000651.SZ", "name": "格力电器"}]) == []
        assert match_news_to_stock("SZ600519 发布公告", [{"ts_code": "600519.SH", "name": "贵州茅台"}]) == []

    def test_full_code_invalid_or_missing_exchange_not_guessed(self):
        """缺后缀/非法交易所候选不猜测交易所，前缀形式不命中。"""
        assert match_news_to_stock("SH600519 发布公告", [{"ts_code": "600519", "name": "贵州茅台"}]) == []
        assert match_news_to_stock("XX600519 发布公告", [{"ts_code": "600519.XX", "name": "贵州茅台"}]) == []

    def test_full_code_prefix_overscan_not_matched(self):
        """完整代码被更长数字/字母拼入时不视为完整 token。"""
        cands = [{"ts_code": "000651.SZ", "name": "格力电器"}]
        assert match_news_to_stock("SZ0006511 数据", cands) == []
        assert match_news_to_stock("1SZ000651 数据", cands) == []

    def test_multiple_codes_in_one_text_deduped(self):
        """一条新闻含多个代码形式时，每只股票只返回一次。"""
        text = "SZ000651 与 000651.SZ 同步公告，600519.SH 亦披露"
        assert match_news_to_stock(text, self._candidates()) == ["600519.SH", "000651.SZ"]

    def test_bare_6digit_suffix_in_pool(self):
        """裸 6 位落在候选池直接命中。"""
        assert match_news_to_stock("公司宣布 600519 相关事项", self._candidates()) == ["600519.SH"]

    def test_bare_6digit_not_in_pool_ignored(self):
        """裸 6 位不在候选池则不入。"""
        assert match_news_to_stock("提到 999999 数字", self._candidates()) == []

    def test_bare_excluded_number_ignored(self):
        """裸 6 位为年份（202403）等排除段则不算代码。"""
        assert match_news_to_stock("202403 数据发布", self._candidates()) == []

    def test_bare_6digit_overscan_matched_prefix(self):
        """裸 6 位被其他数字拼入（前紧邻数字）不匹配：1202519 不匹配 600519。"""
        # 构造文本里出现被拼接的 600519，前接"1"。裸数字 regex 前后不得紧邻字母数字。
        assert match_news_to_stock("总股本1600519", [{"ts_code": "600519.SH", "name": "贵州茅台"}]) == []

    def test_full_company_name_matches(self):
        """公司全称（>=4 汉字）直接出现在文本命中。"""
        assert match_news_to_stock("贵州茅台宣布分红方案", self._candidates()) == ["600519.SH"]

    def test_unique_short_name_matches(self):
        """唯一个股简称（>=3 汉字）命中。"""
        assert match_news_to_stock("格力电器新推产品线", self._candidates()) == ["000651.SZ"]
        # "茅台" 2 汉字 < 3，不按简称命中（全称已覆盖场景单独测）
        assert match_news_to_stock("茅台披露销售", [{"ts_code": "600519.SH", "name": "贵州茅台"}]) == []

    def test_ambiguous_short_name_not_matched(self):
        """歧义简称（候选池出现多次/更短）不作为直接关联依据。"""
        # 若两只股票简称都是 2 汉字（<3），不命中——可靠性优先，宁可漏报。
        cands = [
            {"ts_code": "600519.SH", "name": "贵州茅台"},
            {"ts_code": "000858.SZ", "name": "五粮液"},
        ]
        assert match_news_to_stock("茅台集团合作", cands) == []

    def test_industry_word_no_false_match(self):
        """行业词误匹配：不含代码/全称/唯一简称时不命中（保持只报确定，不报推测）。"""
        assert match_news_to_stock("白酒行业景气度回升", self._candidates()) == []

    def test_shortname_under_3_chars_no_match(self):
        """<3 汉字的简称（如 2 字）不直接匹配。"""
        cands = [{"ts_code": "600519.SH", "name": "茅台"}]
        assert match_news_to_stock("茅台发布", cands) == []

    def test_shortname_unique_3chars_matches(self):
        """恰好 3 汉字且候选池唯一的简称命中。"""
        cands = [{"ts_code": "600332.SH", "name": "白云山"}]
        assert match_news_to_stock("白云山发布公告", cands) == ["600332.SH"]

    def test_shortname_3chars_duplicated_in_pool_not_matched(self):
        """候选池存在两个同名裸简称时（歧义）不作为直接关联依据。"""
        cands = [
            {"ts_code": "600332.SH", "name": "白云山"},
            {"ts_code": "000261.SZ", "name": "白云山"},
        ]
        assert match_news_to_stock("白云山发布公告", cands) == []

    def test_no_duplicate_ts_codes_in_result(self):
        """同一条新闻命中同一股票多次去重，仅返回一次。"""
        text = "600519.SH 今日大涨，贵州茅台再创新高"
        assert match_news_to_stock(text, self._candidates()) == ["600519.SH"]


# ---------- 裸代码的金额/数量语境（UIR-F04-006） ----------
class TestBareCodeAmountContext:
    """紧邻金额/数量单位的裸 6 位数字是数值，不是股票代码证据。"""

    def _candidates(self):
        return [
            {"ts_code": "600519.SH", "name": "贵州茅台"},
            {"ts_code": "601318.SH", "name": "中国平安"},
        ]

    def test_amount_only_without_company_name_not_matched(self):
        """仅「公司拟募集600519万元」且无公司名：不关联 600519。"""
        assert match_news_to_stock("公司拟募集600519万元", self._candidates()) == []

    def test_full_code_with_same_amount_still_matched_once(self):
        """明确代码与同值金额并存时仍按完整代码关联一次。"""
        assert match_news_to_stock("600519.SH拟募集600519万元", self._candidates()) == ["600519.SH"]

    @pytest.mark.parametrize(
        "unit",
        [
            "元",
            "万元",
            "亿元",
            "千元",
            "百万元",
            "千万元",
            "股",
            "万股",
            "亿股",
            "千股",
            "手",
            "万手",
            "份",
            "张",
            "吨",
            "公斤",
            "块钱",
        ],
    )
    def test_cn_unit_adjacent_rejected(self, unit):
        assert match_news_to_stock(f"公司拟募集600519{unit}", self._candidates()) == []

    @pytest.mark.parametrize(
        "text",
        [
            "公司拟募集600519 万元",
            "公司拟募集600519\u3000万元",
            "公司拟募集600519 股",
            "公司拟募集600519\t手",
        ],
    )
    def test_whitespace_forms_rejected(self, text):
        assert match_news_to_stock(text, self._candidates()) == []

    @pytest.mark.parametrize(
        "text",
        [
            "公司拟募集600519，万元",
            "公司拟募集600519, 万元",
            "（600519万元）",
            "公司拟募集600519万元（含税）",
            "公司拟募集600519.00元",
            "公司拟募集600519.5亿元",
            "公司拟募集600519.00",
        ],
    )
    def test_punctuation_and_decimal_forms_rejected(self, text):
        assert match_news_to_stock(text, self._candidates()) == []

    @pytest.mark.parametrize(
        "text",
        [
            "raised 600519 yuan",
            "reported 600519 USD",
            "issued 600519 shares",
            "traded 600519 lots",
            "spent 600519 million",
        ],
    )
    def test_en_unit_adjacent_rejected(self, text):
        assert match_news_to_stock(text, self._candidates()) == []

    @pytest.mark.parametrize(
        "text",
        ["$600519", "¥600519", "￥600519", "US$600519", "HK$600519 上市", "人民币600519", "RMB600519"],
    )
    def test_currency_prefix_rejected(self, text):
        assert match_news_to_stock(text, self._candidates()) == []

    def test_multiple_numbers_judged_per_token(self):
        """逐 token 判定：600519 后接金额单位被拒，601318 为正常指代仍关联。"""
        assert match_news_to_stock("拟募集600519万元，601318发布公告", self._candidates()) == ["601318.SH"]

    def test_both_numbers_as_amounts_rejected(self):
        assert match_news_to_stock("拟投入600519万元与601318元", self._candidates()) == []

    def test_same_token_legit_occurrence_elsewhere_kept(self):
        """同一数值另有非计量语境出现时仍保留（不因某处金额片段整体否决）。"""
        assert match_news_to_stock("拟募集600519万元，另见公司600519", self._candidates()) == ["600519.SH"]

    def test_legit_bare_code_forms_preserved(self):
        """既有合法裸代码指代保持兼容（股票/股权/代码前缀/空格分隔）。"""
        assert match_news_to_stock("600519股票今日涨停", self._candidates()) == ["600519.SH"]
        assert match_news_to_stock("600519股权转让", self._candidates()) == ["600519.SH"]
        assert match_news_to_stock("600519只在主板上市", self._candidates()) == ["600519.SH"]
        assert match_news_to_stock("代码600519，公告发布", self._candidates()) == ["600519.SH"]
        assert match_news_to_stock("公司宣布 600519 相关事项", self._candidates()) == ["600519.SH"]


# ---------- 完整代码跨度 vs 裸码（RS-F01） ----------
class TestBareCodeFullCodeSpanIsolation:
    """完整代码 token 占用的文本跨度不得再降格为裸 6 位证据（防错交易所误关联）。"""

    def _ping_an(self):
        return [{"ts_code": "000001.SZ", "name": "平安银行"}]

    def test_other_exchange_full_code_not_downgraded_to_bare(self):
        """「上证指数000001.SH」不得因裸码降格关联到 000001.SZ。"""
        assert match_news_to_stock("上证指数000001.SH走强", self._ping_an()) == []

    def test_case_mixed_full_code_not_downgraded_to_bare(self):
        """小写后缀 ``000001.sh`` 同样属于完整代码跨度，不降格为裸码。"""
        assert match_news_to_stock("上证指数000001.sh走强", self._ping_an()) == []

    def test_independent_bare_code_still_matched(self):
        """同文另有独立裸 000001（不与完整代码跨度重叠）时仍正常命中。"""
        text = "上证指数000001.SH走强，平安银行000001发布公告"
        assert match_news_to_stock(text, self._ping_an()) == ["000001.SZ"]

    def test_correct_full_code_forms_still_matched(self):
        """正确交易所的 ``000001.SZ`` / ``SZ000001`` 仍按完整代码命中。"""
        assert match_news_to_stock("000001.SZ 发布公告", self._ping_an()) == ["000001.SZ"]
        assert match_news_to_stock("SZ000001 发布公告", self._ping_an()) == ["000001.SZ"]

    def test_prefix_other_exchange_still_not_matched(self):
        """前缀形式交易所不一致仍不命中（``SH000001`` 不关联 000001.SZ）。"""
        assert match_news_to_stock("SH000001 发布公告", self._ping_an()) == []

    def test_bj_full_code_span_not_downgraded(self):
        """北交所完整代码跨度不降格：``830799.BJ`` 不关联到 830799.SZ 候选。"""
        assert match_news_to_stock("北证830799.BJ走强", [{"ts_code": "830799.SZ", "name": "艾融软件"}]) == []
        assert match_news_to_stock("830799.BJ发布公告", [{"ts_code": "830799.BJ", "name": "艾融软件"}]) == ["830799.BJ"]

    def test_amount_date_exclusions_unchanged(self):
        """金额/小数/日期排除逻辑回归不变（不受跨度排除影响）。"""
        cands = [{"ts_code": "600519.SH", "name": "贵州茅台"}]
        assert match_news_to_stock("公司拟募集600519元", cands) == []
        assert match_news_to_stock("公司拟募集600519.00", cands) == []
        assert match_news_to_stock("202403 数据发布", cands) == []

    def test_full_code_and_same_value_amount_still_matched_once(self):
        """完整代码与同值金额并存时仍按完整代码命中一次（金额处仍按计量语境排除）。"""
        cands = [{"ts_code": "600519.SH", "name": "贵州茅台"}]
        assert match_news_to_stock("600519.SH拟募集600519万元", cands) == ["600519.SH"]


# ---------- 全市场名称频次索引（D5-05：重名简称 / 4 字简称 vs 全称） ----------
class TestMatchNewsToStockNameIndex:
    """单候选池下仍按全市场频次判重，4 字简称不得降级为全称无边界匹配。"""

    def _candidates(self, name="中国石油", full_name=None):
        cand = {"ts_code": "601857.SH", "name": name}
        if full_name is not None:
            cand["full_name"] = full_name
        return [cand]

    def test_unique_short_name_in_index_matches(self):
        """全市场唯一简称（含 4 字）正常关联。"""
        text = "中国石油发布公告"
        assert match_news_to_stock(text, self._candidates(), name_freq={"中国石油": 1}) == ["601857.SH"]

    def test_duplicate_short_name_in_index_not_matched(self):
        """全市场重名简称：即使候选池只有一只，也不得按名称关联（仅代码）。"""
        text = "中国石油发布公告"
        assert match_news_to_stock(text, self._candidates(), name_freq={"中国石油": 2}) == []

    def test_duplicate_short_name_still_matched_by_explicit_code(self):
        """重名简称时显式股票代码仍可关联。"""
        text = "中国石油（601857.SH）发布公告"
        assert match_news_to_stock(text, self._candidates(), name_freq={"中国石油": 2}) == ["601857.SH"]

    def test_four_char_short_name_not_treated_as_full_name(self):
        """回归：4 字简称重名时不得再走「全称」无边界子串匹配（中国石油 ⊂ 中国石油化工）。"""
        text = "中国石油化工集团发布业绩"
        assert match_news_to_stock(text, self._candidates(), name_freq={"中国石油": 2}) == []

    def test_name_absent_from_index_not_matched(self):
        """简称不在权威索引内 → 无法确认唯一性，保守不按名称关联。"""
        assert match_news_to_stock("中国石油发布公告", self._candidates(), name_freq={"贵州茅台": 1}) == []

    def test_explicit_full_name_matches_even_short_name_too_short(self):
        """显式 full_name（全称>=4 汉字）走全称分支；简称过短不影响。"""
        cands = [{"ts_code": "600519.SH", "name": "茅台", "full_name": "贵州茅台酒股份有限公司"}]
        assert match_news_to_stock("贵州茅台酒股份有限公司发布公告", cands) == ["600519.SH"]

    def test_full_name_requires_explicit_field(self):
        """未提供 full_name 时不得凭 4 字简称冒充全称（重名即仅代码匹配）。"""
        cands = [{"ts_code": "601857.SH", "name": "中国石油"}]
        assert match_news_to_stock("中国石油化工集团发布业绩", cands, name_freq={"中国石油": 2}) == []


# ---------- 简称的延伸构词 / 媒体署名边界（D07-06） ----------
class TestShortNameExtensionBoundary:
    """唯一简称仍须出现位置不被延伸构词/媒体署名覆盖，否则退化为仅代码匹配。"""

    def test_prefix_of_other_company_name_not_matched(self):
        """「中国石油化工集团」是另一主体（中国石化），不得命中 601857 中国石油。"""
        cands = [{"ts_code": "601857.SH", "name": "中国石油"}]
        assert match_news_to_stock("中国石油化工集团发布业绩", cands, name_freq={"中国石油": 1}) == []

    def test_group_suffix_not_matched(self):
        """「中国石油集团」是母公司口径的更长专名，按宁漏勿错放弃名称证据。"""
        cands = [{"ts_code": "601857.SH", "name": "中国石油"}]
        assert match_news_to_stock("中国石油集团召开会议", cands, name_freq={"中国石油": 1}) == []

    def test_sector_compound_not_matched(self):
        """「中国银行业协会」是行业组织而非中国银行，名称证据不采信。"""
        cands = [{"ts_code": "601988.SH", "name": "中国银行"}]
        assert match_news_to_stock("中国银行业协会发布报告", cands, name_freq={"中国银行": 1}) == []

    def test_media_signature_not_matched(self):
        """「东方财富证券研究所」是研报署名，报道对象另有其人。"""
        cands = [{"ts_code": "300059.SZ", "name": "东方财富"}]
        text = "东方财富证券研究所发布研报"
        assert match_news_to_stock(text, cands, name_freq={"东方财富": 1}) == []

    def test_business_and_performance_phrases_still_matched(self):
        """「业绩/业务」仍是本主体的描述，负向前瞻放行（避免把正常提及一并排除）。"""
        cands = [{"ts_code": "601988.SH", "name": "中国银行"}]
        assert match_news_to_stock("中国银行业绩增长", cands, name_freq={"中国银行": 1}) == ["601988.SH"]
        assert match_news_to_stock("中国银行业务调整", cands, name_freq={"中国银行": 1}) == ["601988.SH"]

    def test_other_clean_occurrence_still_matched(self):
        """同一简称另有未被延伸构词覆盖的出现位置时仍命中（逐出现位置判定）。"""
        cands = [{"ts_code": "601857.SH", "name": "中国石油"}]
        text = "中国石油化工集团与东方财富合作，中国石油发布公告"
        assert match_news_to_stock(text, cands, name_freq={"中国石油": 1}) == ["601857.SH"]

    @pytest.mark.parametrize("name", ["机器人", "太平洋"])
    def test_generic_word_names_are_code_only(self, name):
        """高歧义通用词（机器人/太平洋）不采信名称证据，只能靠显式代码关联。"""
        cands = [{"ts_code": "300024.SZ", "name": name}]
        assert match_news_to_stock(f"{name}今日走强", cands, name_freq={name: 1}) == []

    def test_generic_word_name_still_matched_by_code(self):
        """高歧义通用词的显式代码关联不受影响。"""
        cands = [{"ts_code": "300024.SZ", "name": "机器人"}]
        assert match_news_to_stock("300024.SZ 发布公告", cands, name_freq={"机器人": 1}) == ["300024.SZ"]


# ---------- 裸码的括号/单位边界（D07-06） ----------
class TestBareCodeBracketAndUnitBoundary:
    """被成对括号包裹的 6 位数字是代码引用；「股份/万科」类构词不是数量/金额单位。"""

    def _candidates(self):
        return [{"ts_code": "600519.SH", "name": "贵州茅台"}]

    @pytest.mark.parametrize(
        "text",
        [
            "(600519)亿元回购",
            "（600519）亿元回购",
            "(600519)股份减持",
            "600519，万科A",
            "600519股份减持",
            "600519股息率提升",
            "600519，亿航智能合作",
        ],
    )
    def test_bracket_wrapped_and_compound_forms_matched(self, text):
        assert match_news_to_stock(text, self._candidates()) == ["600519.SH"]

    @pytest.mark.parametrize("text", ["公司拟募集600519，万元", "公司拟募集600519份"])
    def test_amount_forms_still_rejected(self, text):
        """既有金额契约不回退：逗号后的「万元」与数量单位「份」仍是计量语境。"""
        assert match_news_to_stock(text, self._candidates()) == []


# ---------- 同 6 位跨交易所冲突（D07-06） ----------
class TestSameSuffixAcrossExchanges:
    """候选池同时含同 6 位不同交易所证券时，裸码不得同时命中两条。"""

    def _dual(self):
        return [
            {"ts_code": "000001.SZ", "name": "平安银行"},
            {"ts_code": "000001.SH", "name": "上证指数"},
        ]

    def test_bare_code_not_matched_when_suffix_ambiguous(self):
        assert match_news_to_stock("代码000001发布公告", self._dual()) == []

    def test_explicit_full_codes_still_matched(self):
        """冲突只影响裸码；显式完整代码仍按交易所准确关联。"""
        assert match_news_to_stock("000001.SZ 发布公告", self._dual()) == ["000001.SZ"]
        assert match_news_to_stock("000001.SH 发布公告", self._dual()) == ["000001.SH"]

    def test_unique_suffix_mapping_excludes_conflicts(self):
        assert _unique_ts_suffixes(self._dual()) == {}

    def test_unique_suffix_mapping_keeps_same_code_repeated(self):
        """同一 ts_code 重复出现不算冲突（大小写差异亦同股）。"""
        cands = [{"ts_code": "600519.SH", "name": "贵州茅台"}, {"ts_code": "600519.sh", "name": "贵州茅台"}]
        assert _unique_ts_suffixes(cands) == {"600519": "600519.SH"}

    def test_unique_suffix_mapping_skips_empty_suffix(self):
        assert _unique_ts_suffixes([{"ts_code": ""}, {"ts_code": ".SH"}]) == {}


# ---------- 标题标准化 ----------
class TestNormalizeTitle:
    def test_lowercase_and_collapse_whitespace(self):
        assert _normalize_title("  Hello   World  ") == "hello world"

    def test_none_returns_empty(self):
        assert _normalize_title(None) == ""
        assert _normalize_title("   ") == ""


# ---------- 去重 ----------
class TestDedupeDocuments:
    def _doc(self, **kw):
        base = {
            "source_kind": "news",
            "title": "某标题",
            "url": None,
            "content_hash": None,
            "publish_time": datetime.datetime(2026, 9, 1, 10, 0, 0),
        }
        base.update(kw)
        return base

    def test_no_duplicates_all_kept(self):
        docs = [self._doc(title="a"), self._doc(title="b")]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 2
        assert dropped == []

    def test_url_duplicate_dropped(self):
        docs = [
            self._doc(url="http://x.com/1"),
            self._doc(url="http://x.com/1", title="不同标题"),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "url_same"

    def test_content_hash_duplicate_dropped(self):
        docs = [
            self._doc(content_hash="abc"),
            self._doc(content_hash="abc", url="http://y.com/2"),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "content_hash_same"

    def test_title_time_similar_news_10min_dropped(self):
        """news 同源标题 10 分钟内视为重复。"""
        t0 = datetime.datetime(2026, 9, 1, 10, 0, 0)
        docs = [
            self._doc(source_kind="news", title="茅台提价", publish_time=t0),
            self._doc(source_kind="news", title="茅台提价", publish_time=t0 + datetime.timedelta(minutes=5)),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    def test_title_same_but_beyond_window_kept(self):
        """news 同标题但超过 10 分钟不视为重复（相似但不同进展）。"""
        t0 = datetime.datetime(2026, 9, 1, 10, 0, 0)
        docs = [
            self._doc(source_kind="news", title="茅台提价", publish_time=t0),
            self._doc(source_kind="news", title="茅台提价", publish_time=t0 + datetime.timedelta(minutes=30)),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 2  # 同标题但时间不接近 → 保留

    def test_announcement_same_day_title_dropped(self):
        """announcement 同一 CST 自然日同标题视为重复（publish_time 为 UTC naive）。"""
        # 01:00 UTC = 09:00 CST；08:00 UTC = 16:00 CST
        a = datetime.datetime(2026, 9, 1, 1, 0, 0)
        b = datetime.datetime(2026, 9, 1, 8, 0, 0)
        docs = [
            self._doc(source_kind="announcement", title="业绩预增", publish_time=a),
            self._doc(source_kind="announcement", title="业绩预增", publish_time=b),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    def test_announcement_cross_day_title_kept(self):
        """announcement 标题相同但跨 CST 自然日不视为重复（即便 UTC 日期相同）。"""
        # 15:00 UTC = 09-01 23:00 CST；16:30 UTC = 09-02 00:30 CST
        a = datetime.datetime(2026, 9, 1, 15, 0, 0)
        b = datetime.datetime(2026, 9, 1, 16, 30, 0)
        docs = [
            self._doc(source_kind="announcement", title="业绩预增", publish_time=a),
            self._doc(source_kind="announcement", title="业绩预增", publish_time=b),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 2

    def test_cross_source_kind_not_deduped(self):
        """跨 source_kind 不互去重：即使内容完全一致也保留。"""
        docs = [
            self._doc(source_kind="news", content_hash="same"),
            self._doc(source_kind="announcement", content_hash="same"),
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 2
        assert dropped == []

    def test_missing_time_title_only_hash_when_available(self):
        """缺时间但有不同 content_hash/url 时不误判。"""
        docs = [
            self._doc(source_kind="news", title="相同标题", publish_time=None, content_hash="h1"),
            self._doc(source_kind="news", title="相同标题", publish_time=None, content_hash="h2"),
        ]
        kept, dropped = dedupe_documents(docs)
        # 无时间 → 标题时间规则不触发；hash 不同 → 不重复
        assert len(kept) == 2

    def test_dropped_keeps_original_fields_plus_reason(self):
        """dropped 文档保留原字段并附加 dedup_reason。"""
        docs = [
            self._doc(url="http://x.com/1", title="原标题"),
            self._doc(url="http://x.com/1", title="副本"),
        ]
        kept, dropped = dedupe_documents(docs)
        assert dropped[0]["title"] == "副本"
        assert dropped[0]["dedup_reason"] == "url_same"


# ---------- 跨时区公告去重（D14-001） ----------
class TestCrossTimezoneAnnouncementDedupe:
    """公告「同日」按 Asia/Shanghai 自然日判定；publish_time 入库存 UTC tz-naive。"""

    def _ann(self, publish_time, title="业绩预增"):
        return {
            "source_kind": "announcement",
            "title": title,
            "publish_time": publish_time,
            "url": None,
            "content_hash": None,
        }

    def test_night_utc_pair_maps_to_same_cst_day(self):
        """23:30 UTC 与次日 00:10 UTC 同属次日 CST（07:30 / 08:10），UTC 日期不同仍应配对。"""
        a = datetime.datetime(2026, 9, 1, 23, 30, 0)  # 09-02 07:30 CST
        b = datetime.datetime(2026, 9, 2, 0, 10, 0)  # 09-02 08:10 CST
        kept, dropped = dedupe_documents([self._ann(a), self._ann(b)])
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    def test_same_utc_date_but_different_cst_day_kept(self):
        """15:00 / 16:30 UTC 分属 CST 09-01 23:00 与 09-02 00:30，UTC 同日也不得误配。"""
        a = datetime.datetime(2026, 9, 1, 15, 0, 0)
        b = datetime.datetime(2026, 9, 1, 16, 30, 0)
        kept, dropped = dedupe_documents([self._ann(a), self._ann(b)])
        assert len(kept) == 2
        assert dropped == []

    def test_cst_midnight_boundary(self):
        """16:00 UTC 恰为次日 00:00 CST：跨该边界分属不同自然日，同日内侧仍配对。"""
        before = datetime.datetime(2026, 9, 1, 15, 59, 59)  # 09-01 23:59:59 CST
        midnight = datetime.datetime(2026, 9, 1, 16, 0, 0)  # 09-02 00:00:00 CST
        kept, _ = dedupe_documents([self._ann(before), self._ann(midnight)])
        assert len(kept) == 2
        late = datetime.datetime(2026, 9, 2, 15, 59, 59)  # 09-02 23:59:59 CST
        kept2, dropped2 = dedupe_documents([self._ann(midnight), self._ann(late)])
        assert len(kept2) == 1
        assert dropped2[0]["dedup_reason"] == "title_time_similar"

    def test_naive_utc_and_aware_cst_same_instant(self):
        """naive(UTC) 与 aware(+08:00) 表示同一绝对时刻 → 同一 CST 日，应配对。"""
        naive_utc = datetime.datetime(2026, 9, 1, 23, 30, 0)  # 09-02 07:30 CST
        cst = datetime.timezone(datetime.timedelta(hours=8))
        aware_cst = datetime.datetime(2026, 9, 2, 7, 30, 0, tzinfo=cst)  # 同一时刻
        kept, dropped = dedupe_documents([self._ann(naive_utc), self._ann(aware_cst)])
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    def test_aware_utc_and_naive_utc_same_instant(self):
        """aware(UTC) 与 naive(UTC) 同刻视为同日，不因 tzinfo 差异漏配。"""
        naive_utc = datetime.datetime(2026, 9, 2, 0, 10, 0)
        aware_utc = datetime.datetime(2026, 9, 2, 0, 10, 0, tzinfo=datetime.UTC)
        kept, dropped = dedupe_documents([self._ann(naive_utc), self._ann(aware_utc)])
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    @pytest.mark.parametrize("bad", [None, "2026-09-01T10:00:00", pd.NaT])
    def test_missing_or_invalid_time_not_paired(self, bad):
        """缺失 / 非法 / NaT 时间不参与标题时间配对（不误配）。"""
        good = datetime.datetime(2026, 9, 1, 10, 0, 0)
        kept, dropped = dedupe_documents([self._ann(good), self._ann(bad)])
        assert len(kept) == 2
        assert dropped == []

    def test_news_threshold_unchanged_after_normalization(self):
        """news 秒级阈值口径不变：600 秒内配对、601 秒不配对（naive/aware 混合亦正确）。"""
        t0 = datetime.datetime(2026, 9, 1, 10, 0, 0)  # UTC naive
        cst = datetime.timezone(datetime.timedelta(hours=8))
        within = datetime.datetime(2026, 9, 1, 18, 10, 0, tzinfo=cst)  # 10:10 UTC，差 600 秒
        beyond = datetime.datetime(2026, 9, 1, 18, 10, 1, tzinfo=cst)  # 差 601 秒
        docs = [
            {"source_kind": "news", "title": "相同标题", "publish_time": t0},
            {"source_kind": "news", "title": "相同标题", "publish_time": within},
            {"source_kind": "news", "title": "相同标题", "publish_time": beyond},
        ]
        kept, dropped = dedupe_documents(docs)
        assert len(kept) == 2
        assert [d["publish_time"] for d in dropped] == [within]
