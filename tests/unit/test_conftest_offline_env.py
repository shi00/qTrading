"""F-12：测试会话必须在任何 litellm 导入之前完成离线定价与 tiktoken 缓存配置。

来源：reviews/litellm检视报告(new).md F-12。tests/conftest.py::pytest_configure 会预导入
``litellm.exceptions``，早于 config.py 执行；若此时未设置离线变量，litellm 首次 import
会尝试从 GitHub 拉取 model cost map，离线/受限网络下每个 worker 白等 7~10s 重试，
xdist 并发拉起多个真实 litellm 进程时还可能 MemoryError。
"""

import os

import pytest

import config

pytestmark = pytest.mark.unit


def test_litellm_local_model_cost_map_enabled() -> None:
    """litellm 首次 import 必须读取内置定价表，不得访问远端。"""
    assert os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") == "True"


def test_tiktoken_cache_dirs_match_config() -> None:
    """两个 tiktoken 变量必须指向 config.py 同一捆绑缓存（防取值漂移）。"""
    expected = os.path.join(config.RESOURCE_ROOT, "data", "tiktoken_cache")
    assert os.path.isdir(expected), "捆绑 tiktoken 缓存目录缺失，离线兜底失效"
    assert os.environ.get("TIKTOKEN_CACHE_DIR") == expected
    # litellm >=1.101.0 在 import 期无条件覆盖 TIKTOKEN_CACHE_DIR，只认 CUSTOM_ 前缀
    assert os.environ.get("CUSTOM_TIKTOKEN_CACHE_DIR") == expected
