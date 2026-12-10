import os
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# 程序资源目录：只读，随安装包分发（tiktoken 编码文件、locales、PG sidecar 二进制等）。
# 打包后（PyInstaller 6+ onedir）RESOURCE_ROOT 优先指向 sys._MEIPASS（_internal 目录），回退可执行文件所在目录；
# APP_ROOT 在打包后始终指向可执行文件所在目录（{app}），用于 D8-4 旧版配置/密钥/日志升级迁移；
# 源码运行 = 本文件所在目录。用户数据**不得**写于此
# （安装目录通常不可写，多用户共用互相覆盖，卸载/升级会丢失）。
if getattr(sys, "frozen", False):
    APP_ROOT = os.path.dirname(sys.executable)
    RESOURCE_ROOT = getattr(sys, "_MEIPASS", None) or APP_ROOT
else:
    APP_ROOT = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_ROOT = APP_ROOT

# 用户数据目录（D8-4）：可写、per-user、卸载不丢失，遵循各平台约定。
# 密钥/配置/日志必须位于此而非 RESOURCE_ROOT —— security_utils 的多用户隔离
# 意图（_get_machine_fingerprint 含 USERNAME）与机器级共享的文件位置矛盾。
# ASTOCK_USER_DATA_DIR 环境变量用于测试隔离与高级自定义。
_USER_DATA_DIR_ENV = "ASTOCK_USER_DATA_DIR"


def _user_data_dir(app_name: str = "AStockScreener") -> str:
    env = os.environ.get(_USER_DATA_DIR_ENV)
    if env:
        return env
    try:
        import platformdirs

        return str(platformdirs.user_data_dir(app_name, appauthor=False))
    except ImportError:
        pass
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return os.path.join(base, app_name)


USER_DATA_ROOT = _user_data_dir()


# Pre-configure tiktoken cache directory BEFORE litellm/tiktoken is imported.
# This ensures the bundled encoding files (cl100k_base, o200k_base) are used
# instead of downloading from openaipublic.blob.core.windows.net at runtime,
# which fails in mainland China due to SSL/GFW issues.
# NOTE: setdefault is used intentionally — tiktoken requires this env var
# before import and has no programmatic API to set cache_dir.  Unlike
# NO_PROXY (which affects all HTTP clients globally), TIKTOKEN_CACHE_DIR
# is only read by tiktoken itself, so the scope of pollution is minimal.
# CUSTOM_TIKTOKEN_CACHE_DIR is required in addition: litellm >=1.101.0
# unconditionally overwrites TIKTOKEN_CACHE_DIR at import time with its own
# bundled tokenizers dir (litellm_core_utils/tokenizers), and only honours
# this var. Setting both to the same bundled cache keeps tiktoken (used by
# litellm itself via default_encoding) offline-capable on first import,
# independent of what files litellm happens to ship.
_tiktoken_cache = os.path.join(RESOURCE_ROOT, "data", "tiktoken_cache")
if os.path.isdir(_tiktoken_cache):
    os.environ.setdefault("TIKTOKEN_CACHE_DIR", _tiktoken_cache)
    os.environ.setdefault("CUSTOM_TIKTOKEN_CACHE_DIR", _tiktoken_cache)

# P0-6：litellm 首次 import 默认从 GitHub 拉取 model_prices_and_context_window.json
# （代理 / GFW 下挂起启动链路，离线不可用）。改用 litellm 自带的本地定价副本；
# setdefault 允许部署方显式覆盖（如自建镜像价目表）。必须在 import litellm 之前设置。
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# PostgreSQL connection URL (async driver for CacheManager / DAOs)
# SECURITY: DATABASE_URL should be set via environment variable or .env file.
# Example: DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/astock
# If not set, the onboarding wizard will guide users to configure it.
DB_URL = os.environ.get("DATABASE_URL") or None

# Synchronous connection URL (for DataExplorerQueryClient read-only queries)
# Safe handling: DB_URL_SYNC is None when DB_URL is None
# 必须显式 +psycopg2：SQLAlchemy 2.1 起光秃 postgresql:// 的默认驱动为 psycopg 3，
# 项目同步路径只依赖 psycopg2-binary，裸 URL 会抛 ModuleNotFoundError: psycopg。
DB_URL_SYNC = (
    DB_URL.replace("+asyncpg", "+psycopg2").replace("postgresql://", "postgresql+psycopg2://") if DB_URL else None
)
