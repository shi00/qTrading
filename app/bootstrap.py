from __future__ import annotations

import asyncio
import atexit
import logging
import os
from collections.abc import Callable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from data.domain_services.market_data_service import MarketDataService
from services.news_document_scoring_service import NewsDocumentScoringService
from services.news_subscription_service import NewsSubscriptionService
from data.persistence.db_migrator import DatabaseMigrationNeeded
from data.persistence.metadata_manager import MetaDataManager
from services.task_manager import TaskManager
from utils.error_classifier import log_classified
from utils.sanitizers import DataSanitizer
from utils.scheduler_service import SchedulerService
from core.i18n import I18n
from core.model_management_types import InferenceAdapter, ensure_registered_adapter

# review01-A3: EmbeddedPgStartupScenario 下沉到 core.startup_types（纯类型），此处 re-export 兼容旧引用
from core.startup_types import EmbeddedPgStartupScenario

if TYPE_CHECKING:
    from core.model_management_types import (
        AdapterResponse,
        AttemptContext,
        ChatStreamEventHandler,
        ChatTurnRequest,
        ChatTurnResponse,
        InferenceRequest,
        ResolvedConnection,
    )
    from services.ai_service.litellm_client import LiteLLMChatAdapter
    from utils.config_models import AppConfig

logger = logging.getLogger(__name__)

# Phase 2A.1 §3.2.10：距上次 probe 超过此阈值时启动期自动触发 probe
_AUTO_PROBE_INTERVAL = timedelta(days=7)

# review01-A9: 原模块级 _services_initialized flag 在多 session 下不安全——
# Flet Web 多 session 共享进程时，第二个 session 会重新构造 CacheManager 但
# 模块级 flag 使 initialize_services 跳过，导致"引擎就绪、服务未启动"的不一致状态。
# 已改为 per-StartupController 实例状态（由调用方传入 services_initialized 参数），
# 模块级 flag 与 reset_services_initialized() 一并移除。

# Skeptic-MAJOR-4 修复：atexit handler 线性泄漏。Flet Web 模式下每个 main(page) 调用
# prepare_database_runtime，若 QTRADING_EMBEDDED_PG_URL_FILE 设置会无条件 atexit.register，
# 导致 N+1 个 handler 指向同一 url_file。模块级 flag 保证只注册一次。
_embedded_pg_url_file_atexit_registered = False

# S3（D9）：统一模型调度三服务组装结果（Recorder / Executor / Compatibility）。
# per-session 组装；失败重试由 StartupController 显式回传同一代复用（不重装），
# shutdown 回调经 bind_scheduling_cleanup 在组装完成的同一时点显式挂到当期 coordinator。
_scheduling_services: dict[str, Any] | None = None


def _ai_usage_dao_provider() -> Any:
    """账本 DAO 惰性解析（D6）：engine 未就绪 / 未组装时返回 None（persisted=False 降级）。"""

    from data.cache.cache_manager import CacheManager

    return getattr(CacheManager(), "ai_usage_dao", None)


class _LiteLLMChatAdapter:
    """``litellm_chat`` 适配器（D7 / 检视 M01）：薄委托真实
    :class:`services.ai_service.litellm_client.LiteLLMChatAdapter`，惰性解析单例。

    同时暴露旧入口 ``invoke``（单 prompt）与聊天入口 ``invoke_chat``（完整回合）；
    聊天入口只触达 ``invoke_chat``，零旧 ``invoke``——两协议分别校验、不混用。
    """

    def _adapter(self) -> LiteLLMChatAdapter:
        from services.ai_service import AIService
        from services.ai_service.litellm_client import LiteLLMChatAdapter

        return LiteLLMChatAdapter(AIService()._litellm)

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        on_chunk: Callable[[str, bool], None] | None = None,
    ) -> AdapterResponse:
        # F-01（P1-4）：必须与底层适配器同签名透传 on_chunk——ScenarioExecutor
        # 经 inspect.signature 判定（_accepts_on_chunk），缺该形参即静默降级为非流式。
        return await self._adapter().invoke(
            request,
            resolved_connection,
            deadline,
            attempt_context,
            on_chunk=on_chunk,
        )

    async def invoke_chat(
        self,
        request: ChatTurnRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        stream: bool = True,
        response_format: Mapping[str, Any] | None = None,
        on_event: ChatStreamEventHandler | None = None,
    ) -> ChatTurnResponse:
        return await self._adapter().invoke_chat(
            request,
            resolved_connection,
            deadline,
            attempt_context,
            stream=stream,
            response_format=response_format,
            on_event=on_event,
        )


class _GGUFAdapter:
    """``gguf_chat`` 适配器（D7）：薄委托 LocalModelManager 单连接入口。

    I50：仅承接旧单 prompt 入口（``invoke``）。本地 worker 无绑定 request_id /
    运行代次的 chunk / tool / final IPC（子进程内部 stream 后聚合最终 ok），故
    刻意不实现 ``invoke_chat``；agent 聊天回合对 ``gguf_*`` 一律在
    ScenarioExecutor 能力门控处显式拒绝，不虚报流式/工具准入。
    """

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
    ) -> AdapterResponse:
        from services.local_model_manager import LocalModelManager

        return await LocalModelManager().invoke_for_connection(request, resolved_connection, deadline, attempt_context)


class _GGUFSentimentAdapter:
    """``gguf_sentiment`` 适配器（F24 断裂 1 修复）：薄委托专用情绪转译层。

    检视 F24：gguf_sentiment 曾误绑 LocalModelManager.invoke_for_connection（聊天
    生成路径，把编码器模型当聊天模型跑），专用转译层 gguf_sentiment_adapter
    从未接线。本类仅补齐对象协议外壳，转译语义由
    :func:`services.ai_service.gguf_sentiment_adapter.invoke` 单点承载。
    """

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
    ) -> AdapterResponse:
        from services.ai_service.gguf_sentiment_adapter import invoke as invoke_sentiment

        return await invoke_sentiment(request, resolved_connection, deadline, attempt_context)


def _build_default_adapters() -> dict[str, InferenceAdapter]:
    """适配器协议注入（D7 / 检视 M01）：litellm / 本地 GGUF 按入口协议组装。

    组装期只校验「满足至少一个入口协议」（旧入口 ``.invoke`` / 聊天入口
    ``.invoke_chat``，见 :func:`core.model_management_types.ensure_registered_adapter`），
    由各执行路径派发前分别复核；两者皆缺的错误形状仍在组装期 TypeError 快速
    失败，而非执行期 AttributeError 被误判为模型故障重试。``litellm_chat`` 同时
    暴露两协议（聊天入口零旧 ``invoke`` 触达）。
    """
    adapters: dict[str, InferenceAdapter] = {
        "litellm_chat": _LiteLLMChatAdapter(),
        "gguf_chat": _GGUFAdapter(),
        "gguf_sentiment": _GGUFSentimentAdapter(),
    }
    for kind, adapter in adapters.items():
        ensure_registered_adapter(kind, adapter)
    return adapters


def assemble_scheduling_services() -> dict[str, Any]:
    """组装统一模型调度三服务（S3 D9；DI 组合根）。

    构造均为轻量对象，无 IO / 无网络；adapter 内部惰性解析重依赖
    （AIService / LocalModelManager 单例），不拖慢启动链路。
    """
    global _scheduling_services
    from services.ai_service.model_compatibility import ModelCompatibilityService
    from services.ai_service.scenario_executor import ScenarioExecutor
    from services.ai_service.usage_recorder import UsageRecorder
    from services.model_configuration_service import ModelConfigurationService

    recorder = UsageRecorder(dao_provider=_ai_usage_dao_provider)
    compatibility = ModelCompatibilityService()
    adapters = _build_default_adapters()
    executor = ScenarioExecutor(
        config_service=ModelConfigurationService(),
        recorder=recorder,
        compatibility=compatibility,
        adapters=adapters,
    )
    # F15：适配器表同时暴露给「模型连接」页单次测试（同一组合根组装，测试路径
    # 直连适配器、不经 Executor 业务授权通道——测试 consent 与业务 grant 两通道）
    _scheduling_services = {
        "recorder": recorder,
        "compatibility": compatibility,
        "executor": executor,
        "adapters": adapters,
    }
    # S4（R1）：调度服务注入 services 层分派点（services 不 import app，app→services 合法方向）
    from services.ai_service.scenario_dispatch import set_scheduling_services_provider

    set_scheduling_services_provider(lambda: _scheduling_services)
    return _scheduling_services


def get_scheduling_services() -> dict[str, Any] | None:
    """访问当期组装结果（S4 三入口接线用；未组装返回 None 不伪装）。"""
    return _scheduling_services


def bind_scheduling_cleanup(coordinator: Any, services: dict[str, Any] | None) -> None:
    """把当期组装结果的 Recorder 最终落账显式绑定到会话 coordinator（S3 D8）。

    D02-F04：绑定与组装在同一时点完成，coordinator / 组合结果由调用方
    （StartupController → initialize_services）显式传递，不再经模块级 pending
    等待「下一次任意 assemble」消费——失败重试时复用由调用方持有的同一代，
    避免新建无人绑定的 Recorder 代且其缓冲无人 flush。

    仅对「本次全新组装」调用；传入既有组合结果（重试复用）时不重复绑定，
    由持有它的启动会话保证首次组装时已绑定。

    注册点为动态清理回调（F02：worker 收敛后、异步 engine dispose 前执行），
    Recorder 缺失（异常兜底形态）时不挂载 Recorder 回调、不伪装注册成功；strict
    新链客户端池的停机清理独立注册，不依赖 Recorder 是否存在。
    """
    if coordinator is None:
        return
    recorder = (services or {}).get("recorder")
    if recorder is not None:
        coordinator.register_cleanup_callback(
            "usage recorder final flush", recorder.aclose, critical=True, timeout_s=5.0
        )
    # P0-7：strict 新链的 loop-local 客户端池在停机路径优雅关闭（仅淘汰/关停关闭；
    # 关闭失败降级告警，不影响退出流程）。
    from services.ai_service.litellm_client import aclose_strict_client_pool

    coordinator.register_cleanup_callback(
        "litellm strict client pool", aclose_strict_client_pool, critical=False, timeout_s=5.0
    )
    # D07-08：公告打分后台回填写库必须在 Step 3a/3b（释放所有权 / dispose 异步 engine）前
    # 收敛——否则 UPDATE 撞已 dispose 引擎抛 EngineDisposedError，打分结果静默丢失（R5）。
    # 注册点必须留在 app 层：utils/core 不得 import services（R1）。
    # 超时 5.0s 覆盖 stop_async 的「排空 2.0s + 取消后再等 2.0s」两段预算，避免回调
    # 在取消未落位时被外层 wait_for 截断；critical=False（打分属增强链路，不拖累退出）。
    coordinator.register_cleanup_callback(
        "news document scoring drain", _drain_news_document_scoring, critical=False, timeout_s=5.0
    )


async def _drain_news_document_scoring() -> None:
    """关机排空公告/新闻打分在途后台任务（D07-08）。

    单例未创建（未打开过个股详情面板）时零副作用；已创建则有限窗口排空，超时取消。
    以 ``critical=False`` 注册：打分属增强链路，排空失败降级告警、不拖累关键停机步骤。
    """
    instance = NewsDocumentScoringService._instance
    if instance is None:
        logger.debug("[Bootstrap] news document scoring service not created, skip drain.")
        return
    await instance.stop_async(drain_timeout=2.0)


class InitResult(TypedDict):
    success: bool
    error: str | None
    detail: str | None
    current_rev: str | None
    head_rev: str | None
    # Phase 2A.1 §3.2.9：启动期自动 probe 任务（fire-and-forget），
    # 由 main.py 注册到 ShutdownCoordinator 以便关机时取消
    auto_probe_task: asyncio.Task | None
    # review01-A8: 分阶段初始化完成情况，供调用方决定回滚粒度。
    # 字段: db_initialized / task_manager_initialized / services_started(list[str]|None)。
    partial_state: dict[str, bool] | None
    # D02-F04: 本会话持有的调度组合结果（失败可重试时由调用方显式回传复用；
    # 组装前失败为 None）。
    scheduling_services: NotRequired[dict[str, Any] | None]
    # P01（DD §7.4/§10.6）：本会话的 Agent 接线（facade + 共享桥 + 宿主/关闭前置）；
    # 接线失败或未执行时为 None（零派发）。
    agent_wiring: NotRequired[Any]


async def initialize_services(
    cache_manager,
    show_toast_fn=None,
    services_initialized: bool = False,
    *,
    scheduling_coordinator: Any | None = None,
    scheduling_services: dict[str, Any] | None = None,
) -> InitResult:
    from utils.correlation import ensure_correlation_id

    ensure_correlation_id()

    # review03-C15: 生产构建（非 E2E、非 DEBUG）下禁止关闭质量门控严格模式
    _validate_quality_gate_strictness()

    # review01-A9: 由调用方（StartupController per-session 实例）传入 services_initialized。
    # 原模块级 flag 在多 session 下不安全——Flet Web 多 session 共享进程时，第二个 session
    # 重新构造 CacheManager 但模块级 flag 跳过初始化，导致"引擎就绪、服务未启动"的不一致状态。
    # 单例服务（SchedulerService/NewsSubscriptionService/MarketDataService）自身有幂等 guard，
    # 但 TaskManager.init_db() 不幂等（每次 UPDATE task_history）、auto_probe_task 每次创建新 task。
    # 同一 session 内重复调用时直接返回成功结果，避免重复副作用。
    if services_initialized:
        logger.debug("[Bootstrap] services already initialized, skipping duplicate initialize_services call")
        return {
            "success": True,
            "error": None,
            "detail": None,
            "current_rev": None,
            "head_rev": None,
            "auto_probe_task": None,
            "partial_state": None,
            "scheduling_services": scheduling_services,
        }

    try:
        logger.info("[Bootstrap] Calling cache_manager.init_db()...")
        await cache_manager.init_db()
        logger.info("[Bootstrap] cache_manager.init_db() completed.")
    except DatabaseMigrationNeeded as e:
        logger.warning("[Bootstrap] Database needs migration: %s", e)
        return {
            "success": False,
            "error": "db_upgrade_needed",
            "detail": DataSanitizer.sanitize_error(e),
            "current_rev": e.current_rev,
            "head_rev": e.head_rev,
            "auto_probe_task": None,
            "partial_state": {"db_initialized": False},
            "scheduling_services": None,
        }
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] Database initialization failed (%s): %s",
            exc_info=True,
        )
        if show_toast_fn:
            show_toast_fn(I18n.get("error_db_init_failed"), "error")
        return {
            "success": False,
            "error": "db_init_failed",
            "detail": DataSanitizer.sanitize_error(e),
            "current_rev": None,
            "head_rev": None,
            "auto_probe_task": None,
            "partial_state": {"db_initialized": False},
            "scheduling_services": None,
        }

    MetaDataManager.preload_aliases()

    if cache_manager.engine is None:
        logger.error("[Bootstrap] Database engine not created after init_db().")
        if show_toast_fn:
            show_toast_fn(I18n.get("error_db_engine_missing"), "error")
        return {
            "success": False,
            "error": "db_engine_missing",
            "detail": None,
            "current_rev": None,
            "head_rev": None,
            "auto_probe_task": None,
            "partial_state": {"db_initialized": False},
            "scheduling_services": None,
        }

    # S3（D9）：CacheManager 就绪后组装统一模型调度三服务（轻量、无 IO）。
    # D02-F04：同一启动会话持有组合结果；失败重试由调用方回传同一代复用，
    # 不重复组装换出无人绑定的新 Recorder。组装与停机回调绑定在同一时点完成，
    # coordinator 作为显式参数传入（不再依赖模块级 pending）。传入既有组合结果时
    # 已由其首次组装时绑定，此处不重复注册。
    if scheduling_services is None:
        scheduling_services = assemble_scheduling_services()
        bind_scheduling_cleanup(scheduling_coordinator, scheduling_services)

    # D07-08：会话级复位公告打分准入。上一会话关机时 stop_async 会把单例置为「不再接受
    # 新任务」；Flet Web 多会话共享同一进程，新会话不显式复位则详情面板的公告打分永久
    # 静默跳过（R21：不得把「已停机」伪装成「无文档需要评分」）。仅在单例已存在时复位，
    # 启动路径不额外创建单例。
    _scoring_instance = NewsDocumentScoringService._instance
    if _scoring_instance is not None:
        _scoring_instance.start()

    try:
        logger.info("[Bootstrap] Calling TaskManager.init_db()...")
        await TaskManager().init_db()
        logger.info("[Bootstrap] TaskManager.init_db() completed.")
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] TaskManager init failed (%s): %s",
            exc_info=True,
        )
        if show_toast_fn:
            show_toast_fn(I18n.get("error_task_manager_init_failed"), "error")
        return {
            "success": False,
            "error": "task_manager_init_failed",
            "detail": DataSanitizer.sanitize_error(e),
            "current_rev": None,
            "head_rev": None,
            "auto_probe_task": None,
            "partial_state": {"db_initialized": True, "task_manager_initialized": False},
            "scheduling_services": scheduling_services,
        }

    import os

    from utils.app_env import is_e2e_mode  # review03-C16: E2E 判定统一收口

    logger.info("[Bootstrap] After TaskManager init, checking E2E_TESTING env (=%s)...", os.environ.get("E2E_TESTING"))
    if is_e2e_mode():
        # review03-C16: 非 DEBUG 环境下 E2E 模式激活应被审计（后门误触发显式化）
        is_debug = os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")
        if not is_debug:
            logger.critical(
                "[Bootstrap] E2E_TESTING=true 在非 DEBUG 环境激活：确认这是显式测试运行，"
                "否则该环境变量残留会使质量门控/日历服务后门静默生效。"
            )
        # DS-06: 启动横幅升级 warning——E2E 模式是测试态，必须显式可见
        # （用户为排查临时设变量后遗忘 = 质量门控从此静默关闭的隐患）。
        logger.warning(
            "[Bootstrap] E2E testing mode detected, skipping background scheduler and data polling services."
        )
        # (UX-06) 已删除旧 E2E 预热块：其调用 AIService() 以"触发 litellm import 约 18s+"
        # 预加载；但 litellm 已由 ai_service._ensure_litellm_loaded 双层惰性化，
        # __init__ 不再触发 litellm import → 预热为 no-op，删除（死代码）。
        auto_probe_task = None
    else:
        started: list[str] = []
        try:
            # review01-A2-1: 先注册业务 job（夜间预测等）再启动调度器。
            # SchedulerService 不再感知具体业务类，由 app 层完成依赖注入装配。
            _register_scheduler_jobs()
            SchedulerService().start()
            started.append("scheduler")
            await NewsSubscriptionService().start()
            started.append("news")
            await MarketDataService().start()
            started.append("market_data")
        except BaseException:
            # TD-P2 / CON-09：启动阶段部分服务成功即后续失败 → 逆序停止已启动服务防资源泄漏。
            # 采用 shield + asyncio.wait 范式，确保外层收到取消信号时回滚清理任务依然执行完毕，不遗留孤儿服务。
            # 清理完成后 re-raise 原始异常（R2 合规）。
            cleanup_task = asyncio.create_task(_stop_started_services(started))
            try:
                await asyncio.shield(cleanup_task)
            except BaseException:
                await asyncio.wait([cleanup_task])
                raise
            raise

        await _warmup_tushare_capabilities()

        _validate_failover_credentials()

        # Phase 2A.1 Task 2A.1.10：启动期校验策略档位覆盖（warning 不 raise）
        _validate_strategy_tier_coverage()

        # Phase 2A.1 Task 2A.1.8：启动期自动 probe（fire-and-forget）
        auto_probe_task = asyncio.create_task(_maybe_auto_probe_on_startup())

    # S3（D9/D4）：启动前恢复过期 owner 租约（dispatched 预留转 held_unconfirmed）；
    # 失败不阻断启动（恢复属尽力而为，账本不可用时降级为无在途预留）
    try:
        from data.cache.cache_manager import CacheManager

        ai_usage_dao = getattr(CacheManager(), "ai_usage_dao", None)
        if ai_usage_dao is not None:
            recovered = await ai_usage_dao.recover_expired_owners()
            if recovered:
                logger.info("[Bootstrap] Recovered %s expired AI usage owner lease(s).", recovered)
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] AI usage owner recovery skipped (%s): %s",
        )

    # P01（DD §7.4/§10.6）：Agent 生产接线——facade（共享引擎/账本）+ 共享桥 +
    # 宿主组装/启动隔离（needs-spike 前不 launch）+ 关闭前置。放在所有关键启动步骤
    # 成功之后，接线失败一律降级为零派发，不阻断既有业务启动；CancelledError 继续
    # 传播（R2）。
    agent_wiring: Any | None = None
    try:
        from app.agent_wiring import (
            process_agent_wiring,
            set_process_agent_wiring,
            wire_agent_runtime,
        )
        from config import USER_DATA_ROOT

        # 宿主是进程级唯一实例（DBOS 全局单例 + 单实例执行锁）：Flet 每个会话都会跑一次
        # 启动流程，已就绪的接线必须跨会话复用，否则第二个会话撞锁降级为「未就绪」。
        # 未就绪不缓存：下次会话可重试（失败本身不持有任何宿主资源）。
        agent_wiring = process_agent_wiring()
        if agent_wiring is None or not bool(getattr(agent_wiring, "ready", False)):
            agent_wiring = await wire_agent_runtime(
                cache_manager,
                skills_root=str(Path(USER_DATA_ROOT) / "agent" / "skills"),
            )
            if bool(getattr(agent_wiring, "ready", False)):
                set_process_agent_wiring(agent_wiring)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] Agent runtime wiring skipped (%s): %s",
            exc_info=True,
        )

    # review01-A9: 不再由本模块写模块级 flag；调用方（StartupController per-session 实例）
    # 根据 result["success"] 自行置位 _services_initialized。
    return {
        "success": True,
        "error": None,
        "detail": None,
        "current_rev": None,
        "head_rev": None,
        "auto_probe_task": auto_probe_task,
        "partial_state": {"db_initialized": True, "task_manager_initialized": True},
        "scheduling_services": scheduling_services,
        "agent_wiring": agent_wiring,
    }


def _register_scheduler_jobs() -> None:
    """review01-A2-1: 注册定时业务 job（SchedulerService 依赖注入装配）。

    夜间预测等业务编排已下沉到 services/scheduled_jobs/。因 services 禁入 strategies
    （R1: layered dependencies 契约），AI 策略执行器（AISelectionRunner）由本 app 层构造并注入——
    app 层作为编排层可合法 import strategies + services，实现依赖倒置。
    """
    from strategies.ai_strategy import AISelectionStrategy
    from services.scheduled_jobs.nightly_prediction import build_nightly_prediction_job
    from services.scheduled_jobs.review_backfill import build_review_backfill_job

    async def _ai_runner(context: dict):
        # 每次执行新建策略实例（与原 SchedulerService._prediction_logic 行为一致）
        strategy = AISelectionStrategy()
        return await strategy.filter(context)

    SchedulerService().register_job("nightly_prediction", build_nightly_prediction_job(_ai_runner))
    SchedulerService().register_job("review_backfill", build_review_backfill_job())


async def _stop_started_services(started: list[str]) -> None:
    """TD-P2：启动阶段部分服务已启动即后续失败时，逆序停止已启动服务防资源泄漏。

    started 保存按启动顺序登记的已成功启动服务名；逆序遍历停止，保证无论哪个
    位置失败都能清理其前的所有服务。单个服务停止失败仅记 warning 不中断清理，
    以免一个清理异常阻断后续服务释放；清理阶段的 CancelledError 同样记为 warning
    不再传播（原始启动失败异常才是需要传播的对象）。
    """
    for name in reversed(started):
        try:
            if name == "scheduler":
                # D01-08: AsyncIOScheduler.shutdown(wait=False) 延后落位，同步 stop() 返回时
                # 调度器仍 running；回滚路径必须走 stop_async 等 shutdown 落位并 drain 补跑任务，
                # 否则紧随其后的用户 Retry/start() 会被排队 _shutdown 反杀。
                await SchedulerService().stop_async()
            elif name == "news":
                await NewsSubscriptionService().stop_async()
            elif name == "market_data":
                await MarketDataService().stop_async()
        except BaseException as e:  # [reason: 清理阶段防御性捕获全部异常（含取消）以保证后续服务仍被释放]
            if isinstance(e, asyncio.CancelledError):
                logger.warning(
                    "[Bootstrap] cancelled while stopping service %s during startup rollback, continuing with remaining services",
                    name,
                )
            else:
                logger.warning(
                    "[Bootstrap] failed to stop startup service %s after startup failure: %s",
                    name,
                    DataSanitizer.sanitize_error(str(e)),
                )


async def _warmup_tushare_capabilities() -> None:
    """
    Warm up Tushare capability cache from AppState on startup.

    This ensures that API availability status persists across restarts,
    avoiding repeated probe calls that waste API quota.
    """
    from data.external.tushare_client import TushareClient

    client = TushareClient()
    if not client.token:
        logger.debug("[Bootstrap] No Tushare token configured, skipping capability warmup")
        return

    try:
        await client.load_capabilities_from_app_state()

        cache = client.get_capability_cache()
        if cache:
            logger.info("[Bootstrap] Loaded %s Tushare capabilities from AppState", len(cache))
        else:
            logger.debug("[Bootstrap] Tushare capability cache empty after load (first startup or token changed)")
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] Tushare capability warmup failed (non-critical) (%s): %s",
            exc_info=True,
        )


def _validate_failover_credentials() -> None:
    """
    Validate failover provider credentials on startup.

    Logs a warning if any failover provider is missing API key.
    """
    from utils.config_handler import ConfigHandler

    try:
        missing = ConfigHandler.validate_failover_credentials()
        if missing:
            logger.warning(
                "[Bootstrap] Failover providers missing credentials: %s. Cross-provider fallback may fail.",
                ", ".join(missing),
            )
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] Failover credential validation skipped (%s): %s",
            exc_info=True,
        )


async def _maybe_auto_probe_on_startup() -> None:
    """Phase 2A.1 Task 2A.1.8：启动期自动 probe（fire-and-forget，不阻塞 UI）。

    决策逻辑：
    1. Token 未配置时短路跳过（不读 AppState，避免无谓 IO）
    2. 距上次 probe > 7 天（``_AUTO_PROBE_INTERVAL``）时触发 ``probe_api_capabilities``
    3. 失败降级 ``warning`` 日志（不 raise，不影响主流程）
    4. CancelledError 必须 raise（R2 红线，配合优雅停机）

    本函数返回的 Task 由 ``initialize_services`` 保存到 ``InitResult.auto_probe_task``，
    再由 main.py 注册到 ``ShutdownCoordinator`` 以便关机时取消。
    """
    from data.external.tushare_client import TushareClient
    from utils.time_utils import get_now

    try:
        client = TushareClient()
        if not client.token:
            logger.debug("[Bootstrap] No Tushare token configured, skipping auto probe")
            return

        last_probe = client.get_last_probe_time()
        if last_probe is not None and (get_now() - last_probe) < _AUTO_PROBE_INTERVAL:
            logger.debug(
                "[Bootstrap] Last probe %s within %s days, skipping auto probe",
                last_probe.isoformat(),
                _AUTO_PROBE_INTERVAL.days,
            )
            return

        logger.info(
            "[Bootstrap] Auto probe triggered (last_probe=%s)",
            last_probe.isoformat() if last_probe else "never",
        )
        await client.probe_api_capabilities()
    except asyncio.CancelledError:
        # R2 红线：CancelledError 必须 raise 以配合优雅停机
        raise
    except Exception as e:
        # 非取消异常降级 warning，不影响主流程
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] Auto probe failed (non-critical) (%s): %s",
            exc_info=True,
        )


def _validate_quality_gate_strictness() -> None:
    """review03-C15: 生产构建（非 E2E、非 DEBUG）下 STRICT_QUALITY_GATE=false 时拒绝启动。

    质量门控是量化决策的安全机制——非严格模式下 processor 缺失会静默放行策略，
    这对生产是"不应该发生"的配置。E2E 模式（测试数据本就低质量）与 DEBUG=true
    （本地调试豁免）放行。
    """
    from data.persistence.quality_gate import is_strict_quality_gate_enabled
    from utils.app_env import is_e2e_mode  # review03-C16: E2E 判定统一收口

    is_e2e = is_e2e_mode()
    is_debug = os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")
    if not is_e2e and not is_debug and not is_strict_quality_gate_enabled():
        logger.error("[Bootstrap] STRICT_QUALITY_GATE=false 且非开发模式：质量门控是安全机制，拒绝启动。")
        raise RuntimeError(
            "STRICT_QUALITY_GATE=false 禁止在非开发模式启动：数据质量门控是量化决策安全机制。"
            "请删除该环境变量，或设置 DEBUG=true 豁免（仅限本地调试）。"
        )


def _validate_strategy_tier_coverage() -> None:
    """Phase 2A.1 Task 2A.1.10：启动期校验已注册策略是否都在 _STRATEGY_MIN_TIER 中登记。

    R1 红线：services/ 不可导入 strategies/（反向依赖禁止），因此由 app/ 层（可同时
    引用 services/ 和 strategies/）查询 ``StrategyManager().strategies.keys()`` 后
    注入 ``services.ai_service.validate_strategy_tier_coverage``。warning 不 raise，
    避免阻断启动。
    """
    try:
        from services.ai_service import validate_strategy_tier_coverage
        from strategies.all_strategies import StrategyManager

        registered_keys = set(StrategyManager().strategies.keys())
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] validate_strategy_tier_coverage skipped (%s): %s",
            exc_info=True,
        )
        return

    try:
        validate_strategy_tier_coverage(registered_keys)
    except Exception as e:
        log_classified(
            logger,
            e,
            "general",
            "[Bootstrap] validate_strategy_tier_coverage failed (%s): %s",
            exc_info=True,
        )


def check_onboarding_needed(db_url, token, llm_api_key, onboarding_complete):
    # FR-UX-001: 云端 AI 可选化，llm_api_key 不再是 onboarding 硬门槛
    # （参数保留以兼容 startup_controller.start 调用签名；未配置云端 AI 时
    # 主界面 AI 入口走 ai_not_configured 降级路径）
    return not db_url or not token or not onboarding_complete


def mask_sensitive(value):
    """R9 一致性：复用 DataSanitizer.sanitize_token 替换私有前缀脱敏实现。

    旧实现固定泄露 token 前 4 字符，对短 token 仍泄露显著片段；改用 sanitize_token
    后短 token（< 32）全部隐藏为 ***，长 token 部分脱敏（前 3 + *** + 后 4）。
    """
    return DataSanitizer.sanitize_token(value)


async def prepare_database_runtime() -> str | None:
    """根据数据库模式准备运行时（Phase 2 §3.4）。

    - embedded: 启动 EmbeddedPostgresService → 返回 ``info.url``，由调用方永久设置
      ``config.DB_URL = url``（D15：不持久化到 config 文件，不设 DATABASE_URL 环境变量）
    - external: 返回 ``None``（沿用既有 DATABASE_URL/db_* 配置）

    必须在 ``CacheManager()`` 之前调用（CacheManager 构造时建引擎）。

    模式判定统一委托 ``utils.config.db.resolve_database_mode``（UIR-F15-001）：
    环境变量 ``QTRADING_DATABASE_MODE`` 显式设置时优先，否则读取设置页持久化的
    ``db_mode``（旧配置回退 ``embedded_pg_enabled``），标准版 frozen 包无 sidecar
    时自动降级 external。默认仍是 embedded（spec.md §3 不变量 1）。

    Returns:
        embedded 模式且启动成功时返回 sidecar ``ConnectionInfo.url``；
        external 模式 / 未启用 / 跳过时返回 ``None``。

    Raises:
        EmbeddedPostgresStartError: sidecar 启动失败时透传（不吞没，R2 红线要求
            CancelledError 也透传）。
    """
    import os

    from utils.config.db import DatabaseMode, resolve_database_mode
    from utils.config_handler import ConfigHandler
    from utils.config_models import AppConfig

    config = AppConfig.model_validate(ConfigHandler.load_config())
    resolution = resolve_database_mode(config)

    if resolution.mode is not DatabaseMode.EMBEDDED:
        if resolution.env_mode is DatabaseMode.EXTERNAL and config.embedded_pg_enabled:
            # M5: mode=external 但 config.embedded_pg_enabled=True → 记 WARNING（用户可能误配置）
            logger.warning(
                "[Bootstrap] QTRADING_DATABASE_MODE=%s but embedded_pg_enabled=True; "
                "embedded PostgreSQL service will NOT start (external mode takes precedence)",
                resolution.env_mode.value,
            )
        elif resolution.env_mode is DatabaseMode.EMBEDDED and not config.embedded_pg_enabled:
            logger.warning("[Bootstrap] QTRADING_DATABASE_MODE=embedded but embedded_pg_enabled=False; skip")
        elif resolution.fallback_reason == "standard_variant":
            logger.info(
                "[Bootstrap] Standard frozen build without bundled sidecar binary detected; "
                "falling back to external database mode"
            )
        else:
            logger.info("[Bootstrap] external database mode selected (source=%s)", resolution.source)
        return None

    from data.persistence.embedded_postgres.service import EmbeddedPostgresService

    # R-Arch-2/Ske-1：embedded 模式下若 DATABASE_URL 环境变量被外部误设，
    # ConfigHandler.get_db_url() Priority 1 会返回该值覆盖 embedded URL，
    # 导致 CacheManager 连错 DB 而 embedded sidecar 空转。emit WARNING 让用户感知。
    # P3 根因修复后：main.py 启动时会自动 pop 此 env var，但建议用户清理 shell profile
    # 从源头消除冲突（spec.md §1.7 不变量：embedded URL 永不写入 DATABASE_URL）。
    external_db_url = os.environ.get("DATABASE_URL")
    if external_db_url:
        logger.warning(
            "[Bootstrap] QTRADING_DATABASE_MODE=embedded but DATABASE_URL env var is set. "
            "main.py 启动时会自动 pop 此 env var 以避免 ContextVar 在调度边界外失效，"
            "但建议清理 shell profile（如 .bashrc/.zshrc/系统环境变量）中的残留 DATABASE_URL，"
            "从源头消除冲突。"
        )

    # R16: from_config 内含 resolve_pg_major_version（同步子进程），在 async 层卸载到线程池，
    #      避免阻塞事件循环。单例构造用 RLock 保护，线程安全（与 service.start 的 to_thread 一致）。
    service = await asyncio.to_thread(EmbeddedPostgresService.from_config, config)
    # H3: start 失败时清理单例，避免后续 CacheManager 误用残留状态
    try:
        info = await service.start()
    except Exception:
        EmbeddedPostgresService._reset_singleton()
        raise
    logger.info(
        "[Bootstrap] embedded postgres ready on %s:%s",
        config.embedded_pg_listen,
        info.port,
    )
    # E2E 专用：Agent 运行库/运行角色的部署职责由测试环境就地补齐（生产不设置开关）。
    # 放在 URL 文件写出之前：补齐失败即真实启动失败，URL 文件不出现（供 E2E 主进程判定就绪）。
    await _provision_e2e_agent_runtime(info.url)
    # E2E 测试支持：当设置 QTRADING_EMBEDDED_PG_URL_FILE 环境变量时，
    # 把 sidecar URL 写入该文件，供 E2E 主进程读取后连接 sidecar DB 播种数据。
    # 生产环境不设置此环境变量，无副作用。
    # 安全：文件权限 0600（仅所有者可读写），URL 含密码；atexit 注册清理。
    url_file_path = os.environ.get("QTRADING_EMBEDDED_PG_URL_FILE")
    if url_file_path:
        try:
            url_file = Path(url_file_path)
            url_file.parent.mkdir(parents=True, exist_ok=True)
            url_file.write_text(info.url, encoding="utf-8")  # noqa: ASYNC240  # 启动期一次性字节级写入（Web 模式，纯路径已 resolve）
            # Skeptic-MAJOR-4 修复：用模块级 flag 保证 atexit 只注册一次，
            # 避免 Flet Web 模式下多个 main(page) 调用导致 handler 线性泄漏。
            # MINOR-6 修复：先注册 atexit 再 chmod，避免 chmod 失败导致 atexit 被跳过。
            global _embedded_pg_url_file_atexit_registered
            if not _embedded_pg_url_file_atexit_registered:
                atexit.register(_cleanup_embedded_pg_url_file, url_file)
                _embedded_pg_url_file_atexit_registered = True
                logger.info("[Bootstrap] embedded PG URL file atexit handler registered")
            try:
                os.chmod(url_file, 0o600)
            except OSError as chmod_err:
                # chmod 失败不阻塞：URL 文件已写入，atexit 已注册
                logger.warning("[Bootstrap] os.chmod 0600 failed for URL file: %s", chmod_err)
            logger.info("[Bootstrap] embedded postgres URL written to %s", url_file)
        except OSError as e:
            # URL 文件写入失败不阻塞启动，E2E 主进程会超时失败
            logger.warning("[Bootstrap] failed to write embedded PG URL file: %s", e)
    # D15（pg-plan §22）：返回 URL 供调用方永久设置 config.DB_URL，
    # 不再调 ConfigHandler.save_db_config 持久化（embedded URL 不应写 config 文件）。
    return info.url


async def _provision_e2e_agent_runtime(sidecar_url: str) -> None:
    """E2E 专用：为 embedded sidecar 补齐 Agent 运行库与运行角色。

    Agent 运行库/运行角色的创建属部署流程职责（HANDOFF §8.1 第 1/5 条），生产与
    外置部署一律不在此自动化；仅当 ``E2E_TESTING=true`` 且显式设置
    ``QTRADING_E2E_AGENT_RUNTIME_PROVISION=1``（E2E 启动器注入）时执行，使研究
    运行时的就绪检查面对真实可用的资源，而不是靠跳过/伪造。

    失败原样抛出（不吞、不降级成「未就绪」）：显式请求的准备失败是真实启动失败。
    """
    from data.persistence.agent_migrator import (
        E2E_PROVISION_ENV,
        premigrate_runtime_system_schema,
        provision_runtime_database,
    )
    from utils.app_env import is_e2e_mode

    if not is_e2e_mode() or os.environ.get(E2E_PROVISION_ENV) != "1":
        return
    await asyncio.to_thread(provision_runtime_database, sidecar_url)
    # 运行库刚建、本进程尚未打开任何会话：此处提前完成 DBOS 系统库迁移，
    # 使 app 内 should_migrate 直接为 False（避免 CIC 等待同库 idle-in-transaction 会话而挂死）。
    await asyncio.to_thread(premigrate_runtime_system_schema, sidecar_url)
    logger.info("[Bootstrap] E2E agent runtime database/role provisioned and migrated")


def _cleanup_embedded_pg_url_file(url_file: Path) -> None:
    """atexit 回调：清理 sidecar URL 文件（E2E 测试支持）。"""
    try:
        url_file.unlink(missing_ok=True)
    except OSError as e:
        logger.debug("[Bootstrap] failed to cleanup embedded PG URL file: %s", e)


def detect_embedded_pg_startup_scenario(config: AppConfig) -> EmbeddedPgStartupScenario | None:
    """检测 embedded PostgreSQL 启动场景，供 LoadingView 显示差异化文案。

    判定逻辑（spec §「Requirement: 启动场景检测」）：
    - ``QTRADING_DATABASE_MODE != "embedded"`` → 返回 ``None``（external 模式不检测）
    - ``config.embedded_pg_enabled == False`` → 返回 ``None``
    - 否则检查 ``<install_dir>/.setup-complete`` 与 ``<data_dir>/PG_VERSION`` 存在性：
      * 两者均不存在 → ``FIRST_RUN``
      * 两者均存在 → ``NORMAL``
      * 不一致 → ``UNKNOWN`` + WARNING 日志（不阻塞启动）

    路径解析复用 ``EmbeddedPostgresService.from_config`` 的逻辑：构造单例后读取
    ``_data_dir`` / ``_install_dir`` 私有属性。单例 idempotent，后续
    ``prepare_database_runtime`` 再次调用 ``from_config`` 会返回同一实例。

    模式判定：``QTRADING_DATABASE_MODE`` 环境变量（默认 ``embedded``，spec.md §3 不变量 1）。

    Args:
        config: ``AppConfig`` 实例

    Returns:
        ``EmbeddedPgStartupScenario`` 枚举值；external 模式或未启用时返回 ``None``
    """
    from utils.config.db import DatabaseMode, resolve_database_mode

    resolution = resolve_database_mode(config)
    if resolution.mode is not DatabaseMode.EMBEDDED:
        logger.debug(
            "[Bootstrap] detect skipped: database mode=%s (source=%s)", resolution.mode.value, resolution.source
        )
        return None

    from data.persistence.embedded_postgres.service import EmbeddedPostgresService

    # 复用 from_config 路径解析；service 为单例，已初始化时 from_config 直接返回。
    service = EmbeddedPostgresService.from_config(config)
    install_marker = Path(service._install_dir) / ".setup-complete"  # type: ignore[attr-defined]  # [reason: EmbeddedPostgresService 未暴露公开 install_dir 属性，复用 from_config 路径解析需访问私有属性；后续可暴露公开属性重构]
    pg_version = Path(service._data_dir) / "PG_VERSION"  # type: ignore[attr-defined]  # [reason: 同上，复用 from_config 路径解析访问私有 data_dir]

    marker_exists = install_marker.exists()
    pg_version_exists = pg_version.exists()

    if not marker_exists and not pg_version_exists:
        return EmbeddedPgStartupScenario.FIRST_RUN
    if marker_exists and pg_version_exists:
        return EmbeddedPgStartupScenario.NORMAL
    logger.warning(
        "[Bootstrap] embedded PG startup scenario UNKNOWN: "
        "install_marker=%s (%s), pg_version=%s (%s); treating as NORMAL for UX",
        marker_exists,
        install_marker,
        pg_version_exists,
        pg_version,
    )
    return EmbeddedPgStartupScenario.UNKNOWN
