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
