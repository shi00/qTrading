"""LiteLLM 升级运行期烟雾：子进程绕过 conftest 的全局 litellm mock，验证真实库可用。"""

import json
import subprocess
import sys

_SMOKE_CODE = """
import importlib.metadata
import json

import litellm

input_cost, output_cost = litellm.cost_per_token(
    model="gpt-4o", prompt_tokens=1000, completion_tokens=1000
)
tokens = litellm.token_counter(model="deepseek/deepseek-chat", text="量化交易选股策略")
print(
    json.dumps(
        {
            "version": importlib.metadata.version("litellm"),
            "input_cost": input_cost,
            "output_cost": output_cost,
            "tokens": tokens,
        }
    )
)
"""


def test_real_litellm_pricing_and_token_counter_smoke() -> None:
    """真实 litellm（非 mock）可导入，计价与内置分词器可用。"""
    completed = subprocess.run(
        [sys.executable, "-c", _SMOKE_CODE],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip(), completed.stderr

    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["version"].startswith("1.111.")
    assert payload["input_cost"] > 0
    assert payload["output_cost"] > 0
    # 精确值用于鉴别「真实 deepseek 分词器」与回退：同文本 cl100k=11、o200k=6，仅内置分词器为 5。
    assert payload["tokens"] == 5


_EFFORT_PROBE_SMOKE_CODE = """
import json

from litellm.llms.anthropic.chat.transformation import AnthropicConfig

probe = AnthropicConfig._model_supports_effort_param
print(
    json.dumps(
        {
            "callable": callable(probe),
            "opus_4_6": probe("claude-opus-4-6", "anthropic"),
            "sonnet_4_6": probe("claude-sonnet-4-6", "anthropic"),
            "haiku_4_6": probe("claude-haiku-4-6", "anthropic"),
        }
    )
)
"""


def test_real_litellm_anthropic_effort_param_contract_smoke() -> None:
    """真实 litellm 的私有静态方法仍可调用，且 Claude 4.6 代际档位结论不变。

    ``_anthropic_effort_param_supported`` 依赖 ``AnthropicConfig._model_supports_effort_param``
    这一私有符号；litellm 升级一旦改名/移除它，4.6+ 的 ``output_config.effort`` 会静默
    降级为服务端默认档。此用例只在当前锁定版本断言「可调用 + 模型→布尔」契约
    （纯本地成本表查询，不触网），不锁定 litellm 版本号，避免无关升级误红。
    """

    completed = subprocess.run(
        [sys.executable, "-c", _EFFORT_PROBE_SMOKE_CODE],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip(), completed.stderr

    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["callable"] is True, payload
    assert payload["opus_4_6"] is True, payload
    assert payload["sonnet_4_6"] is True, payload
    # Haiku 4.6 支持 adaptive thinking 却不接受 output_config.effort 字段。
    assert payload["haiku_4_6"] is False, payload
