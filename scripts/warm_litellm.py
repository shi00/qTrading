"""开发者本地预热脚本（P0-6）：验证 litellm 首次导入与本地定价表可用。

用途：PyInstaller 构建 / 开发环境自检 `import litellm` 的耗时与离线定价表就绪，
不参与运行时启动链路。脚本仅执行本地导入，不发起网络请求；失败以非零退出码暴露。

用法::

    python scripts/warm_litellm.py
"""

from __future__ import annotations

import os
import sys
import time


def _litellm_version(litellm_module: object) -> str:
    """优先取已安装分发版本；无分发元数据时回退模块属性。"""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("litellm")
    except PackageNotFoundError:
        return str(getattr(litellm_module, "__version__", "unknown"))


def main() -> int:
    # 与 config.py 同款离线前置：脚本可能先于应用配置加载，必须在 import 前设置。
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

    started = time.perf_counter()
    try:
        import litellm  # type: ignore[import-untyped]  # litellm 无类型存根
    except Exception as exc:
        print(f"litellm import failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    elapsed = time.perf_counter() - started
    version_text = _litellm_version(litellm)
    model_cost = getattr(litellm, "model_cost", None) or {}
    print(f"litellm {version_text} imported in {elapsed:.2f}s")
    print(f"local model cost map entries: {len(model_cost)}")
    if not model_cost:
        print("error: local model cost map is empty (LITELLM_LOCAL_MODEL_COST_MAP not applied)", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
