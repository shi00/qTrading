# -*- mode: python ; coding: utf-8 -*-
import atexit
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, get_package_paths

project_root = Path(SPECPATH)

datas = [
    (str(project_root / "locales"), "locales"),
    (str(project_root / "assets"), "assets"),
    (str(project_root / "alembic"), "alembic"),
    (str(project_root / "alembic.ini"), "."),
    (str(project_root / "data" / "tiktoken_cache"), os.path.join("data", "tiktoken_cache")),
]
# flet 包内 icons.json（material/cupertino）通过 PEP 562 __getattr__ 懒加载，
# PyInstaller 静态分析无法发现，需显式收集。flet 包数据文件仅 5 个（2 json + 2 pyi + 1 typed），全收集无副作用。
datas += collect_data_files("flet")
# flet_code_editor：历史版本包内含 Flutter 资源文件（语法高亮配置、CodeMirror 基础主题等），
# PyInstaller 静态分析无法发现，故显式收集。当前锁定版本实测 collect_data_files("flet_code_editor")
# 返回 0 个文件（包内仅 __init__.py / code_editor.py / types.py），该行退化为无副作用防御性收集：
# 保留以兼容未来版本重新附带资源，每次 Flet 升级后复核返回值即可（D6.3 复核记录）。
datas += collect_data_files("flet_code_editor")
# akshare 包内数据文件（calendar.json 交易日历 + 5 个加密/解密 .js + 1 个 .zip + 1 个 .json），
# 运行时通过 cons.get_calendar() 等函数读取，PyInstaller 静态分析无法发现，全收集（8 文件）。
datas += collect_data_files("akshare")
# litellm 启动时读取包根目录 JSON 数据文件（model_prices_and_context_window_backup.json 等）。
# litellm 1.111+ 在 litellm_core_utils/tokenizers/ 新增 deepseek_tokenizer.json，
# token_counter 对默认 deepseek 模型会读取；静态分析无法发现，需显式收集（约 4MB）。
# NOTE(lazy): 只收集根目录 .json 与 litellm_core_utils/tokenizers/*.json，不收集 proxy/integrations 等未用子目录资源. ceiling: 根目录 JSON + 内置分词器 JSON. upgrade: litellm 升级后若运行期读取新 JSON 资源报 FileNotFoundError，需扩展 includes.
_litellm_pkg_path = Path(get_package_paths("litellm")[1])
datas += [(str(f), "litellm") for f in _litellm_pkg_path.iterdir() if f.is_file() and f.suffix == ".json"]
datas += [
    (str(f), os.path.join("litellm", "litellm_core_utils", "tokenizers"))
    for f in (_litellm_pkg_path / "litellm_core_utils" / "tokenizers").glob("*.json")
]

hiddenimports = [
    # alembic/env.py 以数据文件形式打包、由 alembic 运行时动态加载，
    # PyInstaller 静态分析无法发现其 `from logging.config import fileConfig`，
    # 首次启动迁移阶段会报 No module named 'logging.config'（frozen 缺 stdlib 子模块）。
    "logging.config",
    "logging.handlers",
    # 同因：alembic/env.py 是数据文件，它 import 的 data.persistence.migration_lock
    # 只出现在该文件里（应用代码不引用），静态分析看不到 → 冻结包内缺模块，
    # 启动期迁移报 ModuleNotFoundError: No module named 'data.persistence.migration_lock'
    # （run 52895132730 实证）。缺它不只是冒烟失败：任何冻结包的启动期迁移都会失败。
    "data.persistence.migration_lock",
    "flet",
    "flet_desktop",
    "flet_charts",
    "flet_code_editor",
    "pandas",
    "polars",
    "pyarrow",
    "asyncpg",
    "psycopg2",
    "sqlalchemy",
    "alembic",
    "tushare",
    "akshare",
    "litellm",
    # litellm 1.111+ 的 Rust 原生分词/计价扩展（约 66MB，utils.py 静态导入，
    # 但为避免懒加载路径漏检，显式声明）；缺失会静默回退纯 Python 分词。
    "litellm.rust_bridge._native",
    "apscheduler",
    "keyring",
    "cryptography",
    "requests",
    "httpx",
    "numpy",
    "tzdata",
    "readerwriterlock",
    "apscheduler.schedulers.background",
    "apscheduler.triggers.cron",
    "apscheduler.triggers.interval",
    "llama_cpp",
    # Agent 运行时栈（版本以 pyproject.toml 锁定为准）：harness 的
    # ``_LAZY_EXPORTS`` 与各能力子包按需动态导入，PyInstaller 静态分析无法发现。
    "pydantic_ai",
    "pydantic_ai.models",
    "pydantic_ai.capabilities",
    "pydantic_ai.messages",
    "pydantic_ai.profiles",
    "pydantic_ai.usage",
    "pydantic_ai.exceptions",
    "pydantic_ai.workspaces",
    "pydantic_ai.conversation",
    "pydantic_ai.conversation_store",
    # ADR-0022 答复分流：旧进程内令牌经 pydantic_ai.external_events 惰性导入解析。
    "pydantic_ai.external_events",
    # 叶持久执行能力（ADR-0022）：DBOS 后端按能力惰性注册 workflow / step。
    "pydantic_ai.durable_exec.dbos",
    "pydantic_ai_harness",
    "pydantic_ai_harness.compaction",
    "pydantic_ai_harness.planning",
    "pydantic_ai_harness.skills",
    "pydantic_ai_harness.repair_tool_arguments",
    # 会话历史/工作日志/媒体（conversation_store_adapter 函数级延迟导入链）。
    "pydantic_ai_harness.work_log",
    "pydantic_ai_harness.conversation_store",
    "pydantic_ai_harness.media",
    # 缓存击穿告警与自适应推理（能力栈挂载时按需导入）。
    "pydantic_ai_harness.warn_on_cache_busts",
    "pydantic_ai_harness.adaptive_reasoning",
    # PR-3 原生能力包（C1–C8）：按需导入的能力子包，静态分析无法发现。
    "pydantic_ai_harness.ask_user",
    "pydantic_ai_harness.advisor",
    "pydantic_ai_harness.tool_output_limits",
    "pydantic_ai_harness.tool_budgets",
    "pydantic_ai_harness.detect_loops",
    "pydantic_ai_harness.wrap_up_at_limits",
    "pydantic_ai_harness.report_tool_errors",
    "pydantic_ai_harness.report_remaining_budget",
    "pydantic_ai_harness.announce_current_time",
    "pydantic_ai_harness.label_cross_model_history",
    "pydantic_ai_harness.permissions",
    "pydantic_ai_harness.guardrails",
    "pydantic_ai_harness.artifact_scanning",
    "pydantic_ai_harness.refine_output",
    # 外部工具结果注入审计（OPT-03b）：函数级延迟导入，静态分析无法发现；
    # stackone-defender 随 harness[prompt-injection-defender] extra 安装（tier1 规则检测）。
    "pydantic_ai_harness.prompt_injection_defender",
    "stackone_defender",
    # PR-4 跨会话记忆/历史召回（C3）：记忆存储、召回语料源与步骤持久化消息类型。
    "pydantic_ai_harness.memory",
    "pydantic_ai_harness.memory._postgres",
    "pydantic_ai_harness.conversation_search",
    "pydantic_ai_harness.step_persistence",
    # ConvertFiles（图片转码）：原生能力按需导入，静态分析无法发现；
    # pillow-heif 随 harness[convert-files] extra 安装，承载 HEIC/AVIF 解码。
    "pydantic_ai_harness.convert_files",
    "pillow_heif",
    "fastmcp",
    "httpx2",
    "json_repair",
    "dbos",
    "psycopg",
]

# llama_cpp 通过 ctypes.CDLL 在 llama_cpp/lib/ 目录加载 llama.dll + ggml*.dll + mtmd.dll，
# PyInstaller 静态分析无法发现，需 collect_dynamic_libs 收集到 _internal/llama_cpp/lib/（保持原相对路径）。
binaries = collect_dynamic_libs("llama_cpp")

# pillow-heif 将 libheif 及解码器作为随包动态库/数据文件分发，PyInstaller 静态分析无法发现，
# 需显式收集，否则打包后 HEIC/AVIF 解码在运行期缺库。
datas += collect_data_files("pillow_heif")
binaries += collect_dynamic_libs("pillow_heif")

# qtrading-pg-sidecar Rust 二进制（pg_plan §15.4）：embedded PostgreSQL sidecar。
# 通过 cargo build --release 单独编译产物（见 .github/workflows/sidecar.yml build-artifacts job），
# PyInstaller 不参与 Rust 编译，仅打包已存在的 binary 到 _internal/sidecars/ 下。
# EmbeddedPostgresService.from_config 在 frozen 模式下从 sys._MEIPASS / "sidecars" 解析（P4-8）。
# 缺失时跳过：开发环境未编译 sidecar 也能构建普通发行物（installer.iss standard variant 不打包 sidecar）。
#
# UIR-F15-005：运行前完整性校验（EmbeddedPostgresService._verify_sidecar_sha256）要求
# 交付与 binary **同目录同名**的 ``<exe>.sha256``。构建时按实际打包的字节计算摘要
# （不依赖 release 资产 ``sha256sums-<target>.txt`` 的命名与清单格式），旁文件与 binary
# 一并收集到 ``_internal/sidecars/``；installer.iss 递归收集该目录并安装到
# ``{app}\_internal\sidecars\``。binary 以原字节复制（strip=False / upx=False），
# 故旁文件摘要即安装后 binary 的实际摘要。
def _cleanup_stage_dirs() -> None:
    """构建进程退出（atexit）时清理 sidecar 旁文件临时目录，不残留临时目录。

    spec 在 PyInstaller 主构建进程内执行：延时到进程退出才删除，保证 Analysis/COLLECT
    读取 ``datas`` 期间旁文件仍在（不破坏打包产物）；COLLECT 已把文件复制进 dist。
    """
    for stage_dir in _stage_dirs:
        shutil.rmtree(stage_dir, ignore_errors=True)
    _stage_dirs.clear()


_stage_dirs: list[Path] = []
atexit.register(_cleanup_stage_dirs)


def _stage_sidecar_with_sha256(binary_path: Path) -> None:
    binaries.append((str(binary_path), "sidecars"))
    stage_dir = Path(tempfile.mkdtemp(prefix="qtrading-sidecar-sha-"))
    _stage_dirs.append(stage_dir)  # 登记供 atexit 清理（构建结束不残留临时目录）
    side_file = stage_dir / f"{binary_path.name}.sha256"
    digest = hashlib.sha256(binary_path.read_bytes()).hexdigest()
    side_file.write_text(f"{digest}  {binary_path.name}\n", encoding="utf-8")
    datas.append((str(side_file), "sidecars"))


_sidecar_exe_name = "qtrading-pg-sidecar.exe" if os.name == "nt" else "qtrading-pg-sidecar"
_sidecar_src = project_root / "sidecars" / "qtrading-pg-sidecar" / "target" / "release" / _sidecar_exe_name
if _sidecar_src.exists():
    _stage_sidecar_with_sha256(_sidecar_src)
else:
    # 开发环境兜底：尝试 sidecars/qtrading-pg-sidecar/{exe_name}（cargo 输出软链接或本地构建）
    _sidecar_alt = project_root / "sidecars" / "qtrading-pg-sidecar" / _sidecar_exe_name
    if _sidecar_alt.exists():
        _stage_sidecar_with_sha256(_sidecar_alt)

excludes = [
    "tkinter",
    "test",
    "tests",
    "unittest",
    "IPython",
    "jupyter",
    "pytest",
    "_pytest",
]

import fnmatch

_key_patterns = ["*.key", "*.key.bak", "*.key.tmp", "*.salt", "*.salt.tmp", "*.legacy"]

_datas_filtered = []
for src, dst in datas:
    skip = False
    for pattern in _key_patterns:
        if fnmatch.fnmatch(os.path.basename(src), pattern):
            skip = True
            break
    if not skip:
        _datas_filtered.append((src, dst))
datas = _datas_filtered

_binaries_filtered = []
for src, dst in binaries:
    skip = False
    for pattern in _key_patterns:
        if fnmatch.fnmatch(os.path.basename(src), pattern):
            skip = True
            break
    if not skip:
        _binaries_filtered.append((src, dst))
binaries = _binaries_filtered

icon_path = project_root / "assets" / "hope.ico"
if not icon_path.exists():
    icon_path = project_root / "assets" / "icon.png"

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AStockScreener",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_path) if icon_path.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AStockScreener",
)

