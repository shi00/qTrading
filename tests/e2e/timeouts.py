"""E2E 测试超时预算单一来源（三层时钟：整例 / 步骤 / Playwright 隐式默认）。

设计正本见 ``docs/guides/testing.md``「E2E 超时预算（单一口径）」。三层取值全部从
本模块派生，测试文件里不得手写超时数值：

1. 整例预算：``PER_TEST_BUDGET_MS`` / ``OVERRIDES`` → conftest 按类别 marker
   注入 ``pytest.mark.timeout``；
2. 步骤预算：``TIMEOUTS.*`` → 经 ``scale_timeout()`` 缩放后传给 Playwright 单步调用；
3. Playwright 隐式默认：``TIMEOUTS.PW_DEFAULT`` → ``BrowserContext.set_default_timeout``。

缩放倍率 ``E2E_TIMEOUT_MULTIPLIER`` 由 conftest 从环境读取（本地 1.0，CI 2.0），
本模块只提供 ``scale_timeout()`` 单一缩放入口，不自行读取环境变量，避免口径分裂。

用法：
    from tests.e2e.timeouts import TIMEOUTS
    await e2e_page.click_text("选股", timeout_ms=TIMEOUTS.NAV)
"""

# 类别键 → 整例墙钟预算（毫秒，未缩放）
PER_TEST_BUDGET_MS: dict[str, int] = {
    "smoke": 60_000,
    "standard": 180_000,
    "real": 600_000,
}

# 类别 marker 名 → 类别键（conftest 注入与 scripts/check_e2e_timeouts.py 共用）
CATEGORY_MARKERS: dict[str, str] = {
    "timeout_e2e_smoke": "smoke",
    "timeout_e2e_standard": "standard",
    "timeout_e2e_real": "real",
}

# 有实证缘由的独立整例预算（毫秒，未缩放），键为 ``tests/e2e`` 下的测试文件名。
# 新增条目须在 PR 中给出触发它的失败 run 编号（见 docs/guides/testing.md）。
OVERRIDES: dict[str, int] = {
    # 多视口 × 三状态（关闭按钮 / 滚动底部 / 键盘关闭）串行，步骤链总上界超过
    # standard 类别预算，故单独登记。
    "test_r01_dialog_height.py": 300_000,
    # AI 生成 / 取消恢复链路含 mock 固定延时（DELAY_MS=1500）与多场景池串行。
    "test_news_risk.py": 240_000,
}


def scale_timeout(base_ms: int, multiplier: float) -> int:
    """按 E2E 全局倍率缩放超时预算（毫秒）——整例 / 步骤 / 隐式默认三层共用。

    命名用动词 ``scale_timeout`` 而非 ``scaled``：``FletPage`` 内已有 ``scaled``
    局部变量承载「已缩放的预算」，同名会形成遮蔽。
    """
    return int(base_ms * multiplier)


class TIMEOUTS:
    # 页面打开（最慢，含 CanvasKit 加载）
    PAGE_OPEN = 45000
    # 播种页导航（domcontentloaded 即返回，60s 为慢盘 IO 余量）
    PAGE_GOTO = 60000
    # 导航点击（侧边栏切换）
    NAV = 15000
    # 标题/文本出现（页面渲染完成）
    TITLE = 10000
    # 通用交互默认（按钮、下拉、输入框）
    INTERACTION = 8000
    # 快速断言（tab 切换、snackbar）
    FAST = 5000
    # 选股结果（策略执行 + 渲染）
    SCREEN_RESULT = 30000
    # 回测首卡（策略执行 + NAV 计算）
    BACKTEST = 60000
    # 引导向导 token 校验
    WIZARD_TOKEN = 20000
    # Playwright 隐式默认（未显式传 timeout 的调用，如 bounding_box / click）。
    # 取 30s 等于 Playwright 内置默认，保证本地（倍率 1.0）语义不变；CI 随倍率放大。
    PW_DEFAULT = 30000
    # 交互确认重试次数（retry_until_triggered / select_table 整体重试）
    RETRY_ATTEMPTS = 3
    # 重试间隔（毫秒）
    RETRY_INTERVAL_MS = 500

    # ---- 以下为非用例预算的固定值，**不参与倍率缩放**（常量集中于此只为禁止裸字面量）----
    # 子进程优雅退出等待（秒）：subprocess.wait 的单位是秒，与毫秒预算无关
    PROC_TERMINATE_WAIT_S = 10
    PROC_KILL_WAIT_S = 5
    # 应用就绪探测的单次 HTTP 超时（秒）：外层已有总时长轮询，单次探测必须保持短超时
    HTTP_PROBE_S = 3.0
    # 故意触发 Playwright TimeoutError 的哨兵值（毫秒）：必须恒为 1，不得缩放或放大
    ERROR_SENTINEL_MS = 1
    # 播种等待上界（秒）：setup 阶段的 deadline，不占整例预算（整例 marker 只覆盖调用阶段）
    SEEDING_DEADLINE_S = 600
    # 应用启动（HTTP 就绪探测）上界（秒）：setup 阶段 deadline，同上不占整例预算
    APP_STARTUP_S = 300
