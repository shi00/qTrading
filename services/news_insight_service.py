"""新闻风险解读服务编排（新闻风险解读第一期 Phase C，设计方案 §6.1/§8/§9/§10/§11）。

``NewsInsightService`` 是 data 层之上的纯编排服务（不依赖 UI），承载：
- 证据加载：实时抓取巨潮公告 + 东财新闻落库取 id + 首页快讯直接关联
  （``NewsFetcher`` / ``MarketDao`` / ``data.news_match``）；
- 确定性去重（§8.4）、公告优先截取 top-12（§9.1）、逐条 ``neutralize_external_text``
  生成 ``quoteable_text``（§10.1）；
- 缓存与子集例外（§11）：成功快照命中 / 部分来源失败复用更完整历史快照；
- AI 编排与降级（§10.3）：无证据→``no_evidence``、AI 不可用→``evidence_only``；
- 快照持久化（§7.2）：仅成功态作可缓存快照；``failed`` 仅在无既有成功快照时落库。

设计约束：本服务为可注入的普通服务（不在单例注册表内，R7/§16 优先可注入服务），
构造注入 ``market_dao`` / ``ai_service`` 便于测试隔离。
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import math
import os
import typing
from dataclasses import dataclass

from data.cache.cache_manager import CacheManager
from data.external.news_fetcher import NewsFetcher
from data.news_match import dedupe_documents, match_news_to_stock
from data.persistence.daos.base_dao import EngineDisposedError
from services.ai_service import AIService
from services.news_insight_models import (
    NEWS_RISK_PROMPT_VERSION,
    SUCCESS_STATUS,
    EvidenceDocument,
    NewsInsightRequest,
    NewsInsightResult,
)
from utils.app_env import is_e2e_mode
from utils.config_handler import ConfigHandler
from utils.error_classifier import log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.prompt_guard import neutralize_external_text
from utils.time_utils import from_utc_to_cst, get_now, to_utc_for_db

logger = logging.getLogger(__name__)

# 分析窗口（§9.1 最近 30 个自然日，含首尾）
_WINDOW_DAYS = 30
# 进 Prompt 的最大证据条数（§9.1）
_EVIDENCE_LIMIT = 12
# 单条 quoteable_text 上限（§9.1）
_QUOTEABLE_MAX_LEN = 500
# F39 冻结对齐最大重试轮数。NOTE(lazy): 对齐耗尽降级为未冻结路径（等价修复前行为，不劣化），
# 仅在多轮读取窗口内连续发生配置保存时可达（人工保存为低频瞬时操作，常态第 1 轮收敛）.
# ceiling: 连续 3 个读取窗口各命中一次保存（实际不可达）. upgrade: 若引入程序化高频配置写入
# （自动化同步/批量导入）导致保存不再是低频人工操作，须改为冲突重试/失败语义.
_FROZEN_ALIGN_ATTEMPTS = 3

# UIR-F05-002：execution_metadata 受控白名单（正本为 services/ai_service/news_risk.py
# ``_scenario_execution_metadata`` 的 8 键程序字段）。只落白名单键且值为 JSON 标量，
# 未知键 / 非标量值一律剔除并 warning——不把模型输出或异常形状整包透传落库。
_EXECUTION_METADATA_KEYS: typing.Final[frozenset[str]] = frozenset(
    {
        "invocation_id",
        "route_revision",
        "connection_id",
        "connection_revision",
        "actual_model",
        "usage_status",
        "ai_status",
        "config_revision",
    }
)


def _new_config_service() -> typing.Any:
    """ModelConfigurationService 构造锚（S4 §4.4，测试 monkeypatch 点）。"""

    from services.model_configuration_service import ModelConfigurationService  # lazy-import: 同层服务延迟加载

    return ModelConfigurationService()


def _new_scoring_service() -> typing.Any:
    """NewsDocumentScoringService 构造锚（D5-03，测试 monkeypatch 点）。"""

    from services.news_document_scoring_service import (  # lazy-import: 同层服务延迟加载
        NewsDocumentScoringService,
    )

    return NewsDocumentScoringService()


def _is_finite_number(value: typing.Any) -> bool:
    """有限数值判定（None/bool/NaN/Inf/非数值 → False，R21：缺失不计入）。"""
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


# D14-002：事件剔除质量提示写入既有 ``coverage`` 质量通道的受控键。
# 只保存 count / reason 代码；被剔除事件的 fact/quote 属未经引用校验的模型输出，
# 不进入服务结果与持久化（R9）。
_EVENT_VALIDATION_KEY: typing.Final[str] = "event_validation"
_DROP_REASON_MAX_LEN: typing.Final[int] = 64


def _is_controlled_drop_reason(reason: typing.Any) -> bool:
    """剔除原因须为受控代码（小写 ASCII / 数字 / 下划线），拒绝自由文本。"""
    if not isinstance(reason, str) or not reason or len(reason) > _DROP_REASON_MAX_LEN:
        return False
    return all(ch.isascii() and (ch.islower() or ch.isdigit() or ch == "_") for ch in reason)


def _summarize_events_dropped(dropped: list[dict] | None) -> list[dict]:
    """把分析层剔除明细压成受控摘要 ``[{"drop_reason", "dropped_count"}]``。

    仅保留受控 reason 代码与计数（R9：不保留未校验 fact/quote）。无剔除 → ``[]``，
    表示「已校验且无剔除」，区别于 ``None``（未知，R21）。
    """
    counts: dict[str, int] = {}
    for item in dropped or []:
        if not isinstance(item, dict):
            continue
        reason: typing.Any = item.get("drop_reason")
        code = reason if isinstance(reason, str) and _is_controlled_drop_reason(reason) else "unknown"
        counts[code] = counts.get(code, 0) + 1
    return [{"drop_reason": code, "dropped_count": counts[code]} for code in sorted(counts)]


def _events_dropped_from_coverage(coverage: typing.Any) -> list[dict] | None:
    """从 coverage 质量通道严格回读剔除摘要。

    缺失 / 非 dict / 脏值 → ``None``（旧快照未记录，R21：未知不得伪装成「无剔除」）。
    """
    if not isinstance(coverage, dict):
        return None
    payload = coverage.get(_EVENT_VALIDATION_KEY)
    if not isinstance(payload, dict):
        return None
    dropped = payload.get("dropped")
    if not isinstance(dropped, list):
        return None
    out: list[dict] = []
    for item in dropped:
        if not isinstance(item, dict):
            return None
        reason = item.get("drop_reason")
        count = item.get("dropped_count")
        if (
            not _is_controlled_drop_reason(reason)
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count <= 0
        ):
            return None
        out.append({"drop_reason": reason, "dropped_count": count})
    return out


@dataclass
class NewsInsightOutcome:
    """服务编排结果：``result`` 为结构化风险简报；``reused`` 标记是否复用历史快照。

    ``reuse_type`` 取值：``none`` / ``cache_hit``（§11 相同输入命中）/ ``subset``
    （§11 子集例外，部分来源失败复用更完整历史快照）。
    """

    result: NewsInsightResult
    reused: bool
    reuse_type: str = "none"


class NewsInsightSourceDbError(RuntimeError):
    """全部证据来源数据库读取失败（对抗性检视 Major① 修复）。

    §8.1 不得把"未观测数据"表述为"不存在"；§10.3 数据库缓存读取失败仍可尝试即时生成。
    该异常把 DB 基础设施故障向上显式暴露，由 VM 映射为可重试的 ``error`` 态，
    而非伪装成 ``no_evidence``（近 30 天未获取到相关材料）。
    """


class NewsInsightService:
    """按需新闻风险解读编排（可注入普通服务，非单例）。"""

    def __init__(
        self,
        market_dao=None,
        ai_service: AIService | None = None,
        scoring_service: typing.Any = None,
    ) -> None:
        self.dao = market_dao if market_dao is not None else CacheManager().market_dao
        self.ai = ai_service if ai_service is not None else self._resolve_ai_service()
        # D5-03：未评分公告/个股新闻的异步打分链路（惰性构造注册单例，避免 __init__ 建全局依赖）。
        self._scoring_service = scoring_service

    def _get_scoring_service(self) -> typing.Any:
        if self._scoring_service is None:
            self._scoring_service = _new_scoring_service()
        return self._scoring_service

    def _resolve_ai_service(self):
        """按环境解析 AI 服务：E2E 模式下可选 fake（env 驱动），否则真实 AIService。

        E2E 子进程是独立 Python 进程，无法经 unittest.mock 注入；故在装配处由
        ``is_e2e_mode()`` + ``NEWS_AISERVICE_MOCK`` env 选型 fake（Phase E3）。
        生产构建不满足 env 分支，恒走真实 ``AIService()``，零副作用。
        """
        if is_e2e_mode() and os.environ.get("NEWS_AISERVICE_MOCK"):
            from services.news_insight_e2e_fake import E2EFakeAIService  # lazy-import: 仅 E2E 生产不加载

            return E2EFakeAIService()
        return AIService()

    # ------------------------------------------------------------------
    # 纯工具
    # ------------------------------------------------------------------

    @staticmethod
    async def _read_snapshot_or_none() -> typing.Any:
        """读取统一配置快照；读取失败返回 None（不伪装 unified，R21）。

        F05 移交观察项评估（读取失败回退旧链指纹）：保留既有降级语义——该回退仅决定
        缓存指纹，不决定传输授权（执行侧准入已 fail-closed）；冻结路径下读取失败进入
        ``_freeze_profile_and_dispatch`` 重试环，瞬时故障大概率恢复，不在本会话改为阻断。
        """
        try:
            return await _new_config_service().get_snapshot()
        except asyncio.CancelledError:
            raise  # R2：取消必须传播
        except Exception as e:
            log_classified(logger, e, "general", "[NewsInsight] read mm snapshot failed (%s): %s")
            return None

    @staticmethod
    def _analysis_profile_from_snapshot(snapshot: typing.Any) -> str:
        """从冻结快照计算分析输入指纹（§7.2 §11；S4 §4.4 unified 化；F39 纯函数化）。

        migration_state=active → unified 指纹：news_risk 场景路由（有序候选 +
        task_routes）+ 候选连接的推理相关字段（adapter_kind / provider / model /
        api_base / credential_version / context_window / adapter_options）+
        security_revision 的规范化 JSON SHA-256（sort_keys + 紧凑分隔符）。
        **排除**显示名 / 价格（billing）/ last_validation / connection_revision
        ——仅改名称或价格不失效缓存；模型 / 地址 / 产物 / 候选序变化 → 新指纹。
        非 active（pending 期间旧链生产）/ 快照读取失败（None）/ 无 news_risk 路由 →
        旧链文本指纹（``cloud:provider/model,local:name``），不伪装（R21）。
        """
        if snapshot is None:
            return NewsInsightService._legacy_analysis_profile()
        if getattr(snapshot, "migration_state", None) != "active":
            return NewsInsightService._legacy_analysis_profile()

        route = next(
            (r for r in snapshot.scenario_routes if r.get("scenario_id") == "news_risk"),
            None,
        )
        if route is None:
            return NewsInsightService._legacy_analysis_profile()

        candidate_ids = list(route.get("candidates") or [])
        conns_by_id = {c.get("connection_id"): c for c in snapshot.connections}
        profile_payload: dict[str, typing.Any] = {
            "kind": "unified_profile_v1",
            "scenario": "news_risk",
            "route": {
                "scenario_id": route.get("scenario_id"),
                "enabled": bool(route.get("enabled")),
                "candidates": candidate_ids,
                "task_routes": route.get("task_routes") or {},
            },
            "connections": [
                {
                    "connection_id": conn.get("connection_id"),
                    "adapter_kind": conn.get("adapter_kind"),
                    "provider": conn.get("provider"),
                    "model": conn.get("model"),
                    "api_base": conn.get("api_base"),
                    "credential_version": conn.get("credential_version"),
                    "context_window": conn.get("context_window"),
                    "adapter_options": conn.get("adapter_options"),
                }
                for cid in candidate_ids
                if (conn := conns_by_id.get(cid)) is not None
            ],
            "security_revision": snapshot.security_revision,
        }
        canonical = json.dumps(profile_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    async def _analysis_profile() -> str:
        """独立读取并计算分析输入指纹（兼容入口；主流程经冻结方法保证同版）。"""
        snapshot = await NewsInsightService._read_snapshot_or_none()
        return NewsInsightService._analysis_profile_from_snapshot(snapshot)

    @staticmethod
    async def _freeze_profile_and_dispatch() -> tuple[str, bool, typing.Any]:
        """F39：单点冻结「配置指纹 + 分派结果」，保证缓存键与实际推理同版。

        编排层先后两次独立读盘（指纹快照 / ``resolve_executor`` 内部快照）之间若保存
        配置，B 模型结果会写入 A 指纹的缓存键（错误模型身份复用）。修复：读取后以
        ``config_revision`` 对齐断言（CAS 单调语义下同 revision 即同内容），不一致
        有限重试；``dispatch=None``（新链未命中）时指纹域（连接/路由字段）与准入域
        （迁移状态）不相交且 admission 非 allowed 即 raise 不落库，直接冻结。

        返回 ``(analysis_profile, dispatch_frozen, frozen_dispatch)``；
        ``dispatch_frozen=False``（重试耗尽）时执行侧保持既有自行解析语义（等价修复
        前行为，warning 留痕；NOTE(lazy) 见模块常量处）。
        """
        from services.ai_service.scenario_dispatch import resolve_executor  # lazy-import: 同层分派延迟加载

        profile = NewsInsightService._legacy_analysis_profile()
        for _attempt in range(_FROZEN_ALIGN_ATTEMPTS):
            snapshot = await NewsInsightService._read_snapshot_or_none()
            profile = NewsInsightService._analysis_profile_from_snapshot(snapshot)
            dispatch = await resolve_executor("news_risk")
            if dispatch is None:
                return profile, True, None
            if snapshot is not None and snapshot.config_revision == dispatch.snapshot.config_revision:
                return profile, True, dispatch
            # 指纹快照与分派快照不同版：两次读取间发生保存——重读对齐（常态 1 轮收敛）
        logger.warning(
            "[NewsInsight] frozen dispatch align exhausted after %s attempts, fallback to unfrozen dispatch",
            _FROZEN_ALIGN_ATTEMPTS,
        )
        return profile, False, None

    @staticmethod
    def _legacy_analysis_profile() -> str:
        """旧链文本指纹（pending / 快照不可用回退路径；S6 退役）。"""
        parts: list[str] = []
        try:
            llm = ConfigHandler.get_llm_config() or {}
            provider = llm.get("provider", "")
            model = llm.get("model", "")
            parts.append(f"cloud:{provider}/{model}" if provider and model else "cloud:none")
        except Exception as e:
            log_classified(logger, e, "general", "[NewsInsight] read llm config failed (%s): %s")
            parts.append("cloud:none")
        try:
            local_path = ConfigHandler.get_setting("local_model_path")
            if local_path:
                parts.append(f"local:{os.path.basename(os.fspath(local_path))}")
        except Exception as e:
            log_classified(logger, e, "general", "[NewsInsight] read local model path failed (%s): %s")
        return ",".join(sorted(parts))

    @staticmethod
    def _window() -> tuple[datetime.datetime, datetime.datetime, datetime.date, datetime.date]:
        """计算分析窗口（最近 30 个自然日，CST）。

        返回 ``(window_start_utc, window_end_utc, start_cst_date, end_cst_date)``：
        UTC naive 用于 DB 查询边界；CST 日期用于 input_hash（§11 按中国标准时间自然日归一化）。
        """
        now = get_now()
        end_cst = now.replace(hour=23, minute=59, second=59, microsecond=0)
        start_cst = (end_cst - datetime.timedelta(days=_WINDOW_DAYS - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        # start_cst/end_cst 为 tz-aware，to_utc_for_db 必返回非 None（仅 None 入参才返回 None）
        start_utc = to_utc_for_db(start_cst)
        end_utc = to_utc_for_db(end_cst)
        assert start_utc is not None and end_utc is not None
        return (
            start_utc,
            end_utc,
            start_cst.date(),
            end_cst.date(),
        )

    @staticmethod
    def _build_input_hash(
        ts_code: str,
        start_cst: datetime.date,
        end_cst: datetime.date,
        content_hashes: list[str],
        analysis_profile: str,
    ) -> str:
        """§11 input_hash：ts_code + CST 窗口日期 + 排序后证据内容哈希 + prompt 版本 + 配置指纹。"""
        parts = [ts_code, str(start_cst), str(end_cst), NEWS_RISK_PROMPT_VERSION, analysis_profile]
        parts += sorted(h for h in content_hashes if h)
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

    @staticmethod
    async def _maybe_cancel(cancel_event: asyncio.Event | None) -> None:
        """在异步阶段边界检查取消（协同传播 CancelledError，R2）。"""
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()

    @staticmethod
    def _sanitize_execution_metadata(metadata: typing.Any) -> tuple[dict | None, list[str]]:
        """按白名单提取 execution_metadata（键与值双受控），返回 ``(清洗结果, 被剔除键)``。

        仅保留 8 个程序键的 JSON 标量值（str / int / float / bool / None）；未知键与非
        标量值（datetime / 自定义对象 / 嵌套结构 / NaN、inf 等非有限浮点）一律剔除——模型
        输出伪造的同名键或异常返回形状不得整包落库，也不得覆盖程序构造字段。清洗后为空
        → None（未记录，R21）。``str`` 已覆盖 ``StrEnum``、``int`` 已覆盖 ``IntEnum``，
        落库即可 JSON 序列化。
        """
        if not isinstance(metadata, dict):
            return None, []
        cleaned: dict[str, typing.Any] = {}
        stripped: list[str] = []
        for key, value in metadata.items():
            if key not in _EXECUTION_METADATA_KEYS:
                stripped.append(str(key))
                continue
            if value is None or isinstance(value, (str, int)) or (isinstance(value, float) and math.isfinite(value)):
                cleaned[key] = value
            else:
                stripped.append(str(key))
        return (cleaned or None), stripped

    @staticmethod
    def _attach_event_validation(result: NewsInsightResult) -> None:
        """D14-002：把剔除质量提示写入结果与既有 coverage 质量通道（仅成功态记录）。

        - ``events_dropped`` 规范化为受控 count/reason 摘要（不含未校验 fact/quote，R9）；
        - 同一摘要落 ``coverage["event_validation"]``，缓存 / 子集复用从该键同源回读；
        - 非成功态不记录（failed / evidence_only 不落快照，也不得把校验失败伪装成提示）。
        """
        if result.analysis_status not in SUCCESS_STATUS:
            return
        summary = _summarize_events_dropped(result.events_dropped)
        result.events_dropped = summary
        base_coverage = result.coverage if isinstance(result.coverage, dict) else {}
        result.coverage = {**base_coverage, _EVENT_VALIDATION_KEY: {"dropped": summary}}

    @staticmethod
    def _row_to_result(row: dict, coverage: dict) -> NewsInsightResult:
        """把持久化快照行还原为 NewsInsightResult（缓存/子集复用）。

        ``generated_at`` 保留快照生成时点的 UTC-naive 原始语义；旧行 NULL / pandas NaT
        一律还原为 None（R21：未知不得伪装为读取时刻）。``execution_metadata`` 同样按
        原值恢复；历史 NULL / 非 dict 脏值还原为 None（未记录），不得用其他列推断或填默认。
        D14-002：剔除摘要从 coverage 质量通道同源回读；旧行缺失该键 → None（未知）。
        """
        generated_at = row.get("generated_at")
        # NaT 是 datetime 子类（isinstance 为 True），但其自比较为 True；同时拦截非 datetime 的脏值。
        if generated_at is not None and (
            not isinstance(generated_at, datetime.datetime) or generated_at != generated_at
        ):
            generated_at = None
        execution_metadata = row.get("execution_metadata")
        if not isinstance(execution_metadata, dict):
            execution_metadata = None
        # D14-002：剔除摘要只认快照行（同源回读）；调用方传入的本次 coverage 不参与判定。
        stored_coverage = row.get("coverage")
        base_coverage = coverage if coverage else (stored_coverage or {})
        merged_coverage = dict(base_coverage) if isinstance(base_coverage, dict) else {}
        merged_coverage.pop(_EVENT_VALIDATION_KEY, None)
        events_dropped = _events_dropped_from_coverage(stored_coverage)
        if events_dropped is not None:
            merged_coverage[_EVENT_VALIDATION_KEY] = {"dropped": events_dropped}
        return NewsInsightResult(
            analysis_status=row.get("analysis_status") or "failed",
            risk_level=row.get("risk_level"),
            confidence=row.get("confidence"),
            summary=row.get("summary"),
            events=row.get("events") or [],
            evidence_news_ids=row.get("evidence_news_ids") or [],
            coverage=merged_coverage,
            model_id=row.get("model_id"),
            analysis_profile=row.get("analysis_profile") or "",
            prompt_version=row.get("prompt_version") or NEWS_RISK_PROMPT_VERSION,
            generated_at=generated_at,
            execution_metadata=execution_metadata,
            events_dropped=events_dropped,
        )

    # ------------------------------------------------------------------
    # 证据加载
    # ------------------------------------------------------------------

    async def _load_name_frequency(self, stock_name: str | None) -> dict[str, int]:
        """全市场简称频次索引（D5-05：单候选池判重的权威依据）。

        读取失败时退化为空映射 → 简称不参与匹配（只保留代码关联），宁可漏报不误报；
        显式记录故障，不把「索引不可得」伪装成「无重名」（R21）。
        """
        if not stock_name:
            return {}
        try:
            return await self.dao.get_stock_name_frequency()
        except EngineDisposedError:
            raise  # R5：僵尸引擎错误须传播
        except asyncio.CancelledError:
            raise  # R2：取消须传播
        except Exception as e:
            log_classified(logger, e, "db", "[NewsInsight] load stock name index failed (%s): %s; names disabled")
            return {}

    async def _submit_scoring(self, unscored_docs: list[dict], ts_code: str) -> None:
        """把未评分公告/个股新闻投递到后台打分链路（D5-03，非阻塞）。

        失败不阻断证据加载（打分仅为展示增强），但不得吞掉取消（R2）与僵尸引擎错误（R5）。
        E2E 子进程无外网/无模型，跳过投递以保证确定性。
        """
        if not unscored_docs or is_e2e_mode():
            return
        try:
            await self._get_scoring_service().submit(unscored_docs, market_dao=self.dao)
        except EngineDisposedError:
            raise  # R5：僵尸引擎错误须传播
        except asyncio.CancelledError:
            raise  # R2：取消须传播
        except Exception as e:
            log_classified(
                logger, e, "general", "[NewsInsight] submit document scoring failed (%s): %s (ts_code=%s)", ts_code
            )

    async def _load_evidence(
        self,
        ts_code: str,
        stock_name: str | None,
        window_start_utc,
        window_end_utc,
        cancel_event: asyncio.Event | None,
    ) -> tuple[list[EvidenceDocument], dict]:
        """加载并组织证据（落库取 id → 去重 → 公告优先截取 top-12 → 生成 quoteable_text）。

        返回 ``(evidence, coverage)``；``coverage`` 记录各来源成功/失败、获取/采用数与时间范围，
        并对 telegraph 记录按自然日条数分布（§8.1，暴露时间空洞）。``status`` 取值：
        ``ok`` / ``fail``（实时抓取失败）/ ``db_error``（数据库读取失败）/
        ``persist_error``（抓取成功但落库失败，R21 不得沿用抓取侧 ``ok``）。
        """
        candidates: list[dict] = []
        coverage: dict = {
            "announcement": {"status": "fail", "fetched": 0, "adopted": 0, "earliest": None, "latest": None},
            "news": {"status": "fail", "fetched": 0, "adopted": 0, "earliest": None, "latest": None},
            "telegraph": {"status": "fail", "adopted": 0, "daily_counts": {}, "truncated": False},
        }

        await self._maybe_cancel(cancel_event)

        # 1) 实时抓取公告 + 新闻并落库（取 id 由 get_market_news_documents 反查）。
        #    E2E 独立子进程无外网且无法 mock，故 E2E 模式跳过实时抓取，直接用 DB 种子
        #    证据（tests/e2e/conftest.py market_news 已播种），保证 UI 阶段可确定性进入。
        fetched: dict = {"docs": [], "coverage": {}}
        if not is_e2e_mode():
            try:
                fetched = await NewsFetcher.get_stock_news_documents(ts_code, window_days=_WINDOW_DAYS)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log_classified(
                    logger, e, "external", "[NewsInsight] fetch documents failed (%s): %s (ts_code=%s)", ts_code
                )
        fetched_docs = fetched.get("docs") or []
        fetched_coverage = fetched.get("coverage") or {}
        for src in ("announcement", "news"):
            if src in fetched_coverage:
                coverage[src]["status"] = fetched_coverage.get(src, "fail") or "fail"
            coverage[src]["fetched"] = sum(1 for d in fetched_docs if d.get("source_kind") == src)
        if fetched_docs:
            try:
                await self.dao.save_market_news_batch(fetched_docs)
            except EngineDisposedError:
                raise  # R5：僵尸引擎错误须传播，不得吞成 persist_error
            except asyncio.CancelledError:
                raise  # R2：取消须传播
            except Exception as e:
                log_classified(logger, e, "db", "[NewsInsight] save fetched docs failed (%s): %s (ts_code=%s)", ts_code)
                # R21（BT-03）：抓取成功但落库失败 → 对应来源显式降级为 persist_error，
                # 不得沿用抓取侧 "ok" 把「已知不可信」伪装成「无问题」。
                for _src in {d.get("source_kind") for d in fetched_docs}:
                    if isinstance(_src, str) and _src in coverage:
                        coverage[_src]["status"] = "persist_error"

        await self._maybe_cancel(cancel_event)

        # 2) 落库后的公告/新闻（覆盖实时抓取与历史已入库行）
        #    读取失败显式标记 db_error（对抗性检视 Major①：不得吞成空证据伪装 no_evidence）。
        try:
            df = await self.dao.get_market_news_documents(ts_code, window_start_utc, window_end_utc)
        except EngineDisposedError:
            raise  # R5：僵尸引擎错误须传播，不得吞成 db_error
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_classified(logger, e, "db", "[NewsInsight] read documents failed (%s): %s (ts_code=%s)", ts_code)
            df = None
            coverage["announcement"]["status"] = "db_error"
            coverage["news"]["status"] = "db_error"
        unscored_docs: list[dict] = []
        if df is not None and not df.empty:
            for _, r in df.iterrows():
                candidates.append(
                    {
                        "id": r["id"],
                        "source_kind": r.get("source_kind"),
                        "source": r.get("source"),
                        "title": r.get("title"),
                        "content": r.get("content"),
                        "publish_time": r.get("publish_time"),
                        "url": r.get("url"),
                        "content_hash": r.get("content_hash"),
                        "sentiment": r.get("sentiment"),
                    }
                )
                # D5-03：score/conf 任一非有限即视为未评分（聚合层会排除该类行），投递后台打分。
                if _is_finite_number(r.get("sentiment_score")) and _is_finite_number(r.get("sentiment_conf")):
                    continue
                unscored_docs.append(
                    {
                        "id": r["id"],
                        "ts_code": ts_code,
                        "source_kind": r.get("source_kind"),
                        "title": r.get("title"),
                        "content": r.get("content"),
                        "publish_time": r.get("publish_time"),
                        "content_hash": r.get("content_hash"),
                    }
                )

        await self._submit_scoring(unscored_docs, ts_code)

        await self._maybe_cancel(cancel_event)

        # 3) 首页快讯直接关联（telegraph；ts_code 恒 NULL，需文本匹配）
        try:
            df_t = await self.dao.get_telegraph_news_for_stocks(
                [ts_code],
                [stock_name] if stock_name else [],
                window_start_utc,
                window_end_utc,
                exclude_content_prefix="【市场】",
                detect_truncation=True,
            )
            coverage["telegraph"]["status"] = "ok"
            coverage["telegraph"]["truncated"] = bool(getattr(df_t, "attrs", {}).get("truncated", False))
        except EngineDisposedError:
            raise  # R5：僵尸引擎错误须传播，不得吞成 db_error
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_classified(
                logger, e, "db", "[NewsInsight] fetch telegraph candidates failed (%s): %s (ts_code=%s)", ts_code
            )
            df_t = None
            # DB 读取故障显式标记 db_error（非实时抓取失败；对抗性检视 Major①）
            coverage["telegraph"]["status"] = "db_error"
        if df_t is not None and not df_t.empty:
            name_freq = await self._load_name_frequency(stock_name)
            candidates_pool = [{"ts_code": ts_code, "name": stock_name or ""}]
            for _, r in df_t.iterrows():
                text = f"{r.get('title') or ''} {r.get('content') or ''}"
                if ts_code in match_news_to_stock(text, candidates_pool, name_freq=name_freq):
                    candidates.append(
                        {
                            "id": r["id"],
                            "source_kind": r.get("source_kind") or "telegraph",
                            "source": r.get("source"),
                            "title": r.get("title"),
                            "content": r.get("content"),
                            "publish_time": r.get("publish_time"),
                            "url": r.get("url"),
                            "content_hash": r.get("content_hash"),
                            "sentiment": r.get("sentiment"),
                        }
                    )

        await self._maybe_cancel(cancel_event)

        # 全部证据来源数据库读取失败 → 显式失败（§8.1 不得把未观测数据表述为不存在）。
        # 用户决策：全来源 db_error 进 error 可重试；VM 依本异常映射 error 态。
        if all(coverage[src]["status"] == "db_error" for src in ("announcement", "news", "telegraph")):
            raise NewsInsightSourceDbError(f"all evidence sources DB read failed (ts_code={ts_code})")

        # 4) 确定性去重（§8.4，仅同 source_kind 内）
        kept, _dropped = dedupe_documents(candidates)

        # 5) 公告优先 + 同组内发布时间降序截取 top-12（§9.1）；未知发布时间在各组内末置
        top = _order_evidence(kept)[:_EVIDENCE_LIMIT]

        evidence: list[EvidenceDocument] = [
            EvidenceDocument(
                news_id=d["id"],
                source_kind=d.get("source_kind"),
                source=d.get("source"),
                title=d.get("title"),
                content=d.get("content"),
                publish_time=d.get("publish_time"),
                url=d.get("url"),
                content_hash=d.get("content_hash"),
                sentiment=d.get("sentiment"),
                quoteable_text=neutralize_external_text(
                    (d.get("title") or "") + "\n" + (d.get("content") or ""),
                    max_len=_QUOTEABLE_MAX_LEN,
                ),
            )
            for d in top
        ]

        # 6) coverage 采用数 / 时间范围 / telegraph 按日分布
        #    adopted 按 top-12 计；daily_counts 按去重后（top 截取前）的集合计——
        #    与 §8.1 覆盖分布口径一致，且不因 top-12 截取而抹掉窗口内的历史条数。
        for src, key in (("announcement", "announcement"), ("news", "news"), ("telegraph", "telegraph")):
            src_docs = [d for d in top if (d.get("source_kind") or "telegraph") == src]
            coverage[key]["adopted"] = len(src_docs)
            _fill_time_range(coverage[key], src_docs)
        daily: dict[str, int] = {}
        for d in kept:
            if (d.get("source_kind") or "telegraph") != "telegraph":
                continue
            if d.get("publish_time"):
                cst = from_utc_to_cst(d["publish_time"])
                day = cst.strftime("%Y-%m-%d") if cst else ""
                if day:
                    daily[day] = daily.get(day, 0) + 1
        coverage["telegraph"]["daily_counts"] = dict(sorted(daily.items()))

        return evidence, coverage

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    async def _persist(
        self,
        ts_code: str,
        input_hash: str,
        window_start_utc,
        window_end_utc,
        result: NewsInsightResult,
    ) -> None:
        """按 §7.2/§11 持久化（S4 §4.2：失败写入直接交 DAO 条件 upsert 裁决）。

        - 成功态 → save（无条件 upsert，允许刷新成功快照）；
        - failed → 直接 save（不再先查再写），由 DAO 条件 upsert 决定是否生效；
          消费返回的 ``kept_success`` 记录「既有成功快照保留」；
        - evidence_only / no_evidence：确定性/降级结果，不作为可缓存快照持久化。

        UIR-F05-003：服务侧记录程序生成时点（UTC-naive）并回填到 ``result``。缓存/子集复用
        不走本方法，故快照的 ``generated_at`` 永不被读取时刻刷新。

        UIR-F05-002：``execution_metadata`` 按 8 键白名单 + JSON 标量值受控提取；未知键
        剔除并 warning（不静默丢弃、不整包落库）。旧链结果为 None → 落为 SQL NULL。
        """
        generated_at = result.generated_at
        if generated_at is not None and generated_at.tzinfo is not None:
            generated_at = to_utc_for_db(generated_at)
        if generated_at is None:
            generated_at = to_utc_for_db(get_now())
        result.generated_at = generated_at
        execution_metadata, stripped_keys = self._sanitize_execution_metadata(result.execution_metadata)
        if stripped_keys:
            logger.warning(
                "[NewsInsight] dropped unrecognized execution_metadata keys (%s): %s",
                ts_code,
                ",".join(sorted(stripped_keys)),
            )
        brief = {
            "ts_code": ts_code,
            "input_hash": input_hash,
            "window_start": window_start_utc,
            "window_end": window_end_utc,
            "analysis_status": result.analysis_status,
            "risk_level": result.risk_level,
            "confidence": result.confidence,
            "summary": result.summary,
            "events": result.events,
            "evidence_news_ids": result.evidence_news_ids,
            "coverage": result.coverage,
            "model_id": result.model_id,
            "analysis_profile": result.analysis_profile,
            "prompt_version": result.prompt_version,
            "generated_at": generated_at,
            "execution_metadata": execution_metadata,
        }
        if result.analysis_status in SUCCESS_STATUS:
            await self.dao.save_news_risk_brief(brief)
            return
        if result.analysis_status == "failed":
            outcome = await self.dao.save_news_risk_brief(brief)
            if outcome.get("kept_success"):
                logger.info("[NewsInsight] failed analysis not persisted; keep existing success snapshot (%s)", ts_code)
            return
        # evidence_only / no_evidence：确定性/降级结果，不作为可缓存快照持久化

    async def load_evidence_preview(
        self,
        ts_code: str,
        stock_name: str | None = None,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[list[EvidenceDocument], dict]:
        """仅加载并整理证据（UI 打开详情的 preview 阶段，不触发 AI，§12 第 2 步）。

        ``select_stock`` 阶段由 VM 调用以展示材料与覆盖状态；返回 ``(evidence, coverage)``，
        与 ``analyze`` 内部证据加载共用同一实现（``_window`` + ``_load_evidence``），
        避免 UI 侧复制证据整理逻辑。
        """
        if not ts_code:
            raise ValueError("ts_code is required")
        window_start_utc, window_end_utc, _s, _e = self._window()
        return await self._load_evidence(ts_code, stock_name, window_start_utc, window_end_utc, cancel_event)

    def analysis_window_label(self) -> str:
        """分析窗口的可展示标签（CST 自然日）``YYYY-MM-DD ~ YYYY-MM-DD``。"""
        _start_utc, _end_utc, start_cst, end_cst = self._window()
        return f"{start_cst.isoformat()} ~ {end_cst.isoformat()}"

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------

    @log_async_operation(operation_name="news_insight_analyze", threshold_ms=PerfThreshold.AI_INFERENCE)
    async def analyze(
        self,
        ts_code: str,
        stock_name: str | None = None,
        *,
        regenerate: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> NewsInsightOutcome:
        """对 tscode 执行新闻风险解读（缓存命中 / 子集复用 / 降级 / AI 编排 / 快照持久化）。"""
        if not ts_code:
            raise ValueError("ts_code is required")

        window_start_utc, window_end_utc, start_cst, end_cst = self._window()
        await self._maybe_cancel(cancel_event)

        evidence, coverage = await self._load_evidence(
            ts_code, stock_name, window_start_utc, window_end_utc, cancel_event
        )
        await self._maybe_cancel(cancel_event)

        content_hashes = [ev.content_hash or "" for ev in evidence]
        # F39：单点冻结「配置指纹 + 分派结果」——缓存键与实际推理同版（防两次读盘间
        # 保存配置导致 B 模型结果写入 A 指纹缓存键）。
        analysis_profile, dispatch_frozen, frozen_dispatch = await self._freeze_profile_and_dispatch()
        input_hash = self._build_input_hash(ts_code, start_cst, end_cst, content_hashes, analysis_profile)

        # 无有效证据 → no_evidence（§10.3），不持久化、不调用 AI。
        # 对抗性检视 Major①：空证据 + 任一来源 db_error 时不得伪装 no_evidence——
        # DB 读取故障意味着"未观测到数据"而非"数据不存在"，须显式失败（VM 映射 error 可重试）。
        if not evidence:
            if any(isinstance(c, dict) and c.get("status") == "db_error" for c in coverage.values()):
                raise NewsInsightSourceDbError(
                    f"no evidence and DB read failed (ts_code={ts_code}, sources={sorted(coverage)})"
                )
            return NewsInsightOutcome(
                result=NewsInsightResult(
                    analysis_status="no_evidence",
                    risk_level=None,
                    confidence=None,
                    summary=None,
                    events=[],
                    evidence_news_ids=[],
                    coverage=coverage,
                    model_id=None,
                    analysis_profile=analysis_profile,
                    prompt_version=NEWS_RISK_PROMPT_VERSION,
                ),
                reused=False,
            )

        # 缓存命中（§11）：相同输入命中成功快照直接返回
        if not regenerate:
            hit = await self.dao.get_news_risk_brief(ts_code, input_hash)
            if hit is not None and hit.get("analysis_status") in SUCCESS_STATUS:
                return NewsInsightOutcome(
                    result=self._row_to_result(hit, coverage),
                    reused=True,
                    reuse_type="cache_hit",
                )

        # 子集例外（§11）：本次来源失败导致证据集为既有成功快照真子集时，复用更完整快照。
        # 对抗性检视 Minor 假子集：仅当本次 coverage 含任一来源 db_error 才启用该例外——
        # 去重/top-12 截取导致的真子集并非"部分来源失败"，不得误报 reuse_type='subset'。
        if not regenerate:
            latest = await self.dao.get_latest_success_brief(ts_code, window_start_utc, window_end_utc)
            if latest is not None and latest.get("evidence_news_ids"):
                curr_ids = {ev.news_id for ev in evidence}
                snap_ids = set(latest.get("evidence_news_ids") or [])
                has_db_error = any(isinstance(c, dict) and c.get("status") == "db_error" for c in coverage.values())
                # D06-07：子集复用只能发生在同一配置指纹与 Prompt 版本下；切换模型配置或
                # 升级 Prompt 后旧快照不得静默复用（缺失版本字段的旧行按不匹配处理）。
                same_profile = latest.get("analysis_profile") == analysis_profile
                same_prompt_version = latest.get("prompt_version") == NEWS_RISK_PROMPT_VERSION
                if curr_ids < snap_ids and has_db_error and same_profile and same_prompt_version:
                    return NewsInsightOutcome(
                        result=self._row_to_result(latest, coverage),
                        reused=True,
                        reuse_type="subset",
                    )

        await self._maybe_cancel(cancel_event)

        request = NewsInsightRequest(
            ts_code=ts_code,
            stock_name=stock_name or "",
            window_start=window_start_utc,
            window_end=window_end_utc,
            evidence=evidence,
            coverage=coverage,
            analysis_profile=analysis_profile,
            dispatch_frozen=dispatch_frozen,
            frozen_dispatch=frozen_dispatch,
        )
        result = await self.ai.analyze_news_risk(request)  # CancelledError 由 _chat_completion 传播（R2）

        # D14-002：剔除质量提示规范化并写入 coverage 质量通道，随成功快照持久化。
        self._attach_event_validation(result)
        await self._persist(ts_code, input_hash, window_start_utc, window_end_utc, result)
        return NewsInsightOutcome(result=result, reused=False)


def _publish_time_or_none(d: dict) -> datetime.datetime | None:
    """取可比较的发布时间；未知时间返回 None（缺失 / NaT / 非 datetime 脏值）。

    NaT 是 datetime 子类但自比较不等（同 ``_row_to_result`` 的 NaT 判定），
    不拦截会参与排序并留在组中，故与 None 同视为未知。
    """
    pub = d.get("publish_time")
    if not isinstance(pub, datetime.datetime) or pub != pub:
        return None
    return pub


def _order_evidence(docs: list[dict]) -> list[dict]:
    """按 §9.1 排序证据：公告优先，组内发布时间降序，未知时间在各组内末置。

    稳定排序：同发布时间保持输入（去重后）顺序，未知时间亦保持相对顺序。
    """

    def _newest_first(group: list[dict]) -> list[dict]:
        timed: list[tuple[datetime.datetime, dict]] = []
        untimed: list[dict] = []
        for d in group:
            pub = _publish_time_or_none(d)
            if pub is None:
                untimed.append(d)
            else:
                timed.append((pub, d))
        timed.sort(key=lambda item: item[0], reverse=True)
        return [d for _pub, d in timed] + untimed

    announcements = [d for d in docs if d.get("source_kind") == "announcement"]
    others = [d for d in docs if d.get("source_kind") != "announcement"]
    return _newest_first(announcements) + _newest_first(others)


def _fill_time_range(src_item: dict, src_docs: list[dict]) -> None:
    """填充 coverage 该来源的 earliest / latest（取采用文档的发布区间）。"""
    times = [d["publish_time"] for d in src_docs if d.get("publish_time")]
    if times:
        src_item["earliest"] = min(times).isoformat()
        src_item["latest"] = max(times).isoformat()
