"""CI 选择与门禁结构的独立轻量元检查（检视 D22 / F21 / AC16 / LA12）。

背景：既有合同测试（``tests/docs/test_consistency.py`` 的
``TestDocsWorkflowMergeQueueContract``、``tests/unit/test_ci_aux_gate_workflow.py``）
只断言触发、job 名称、并发组与权限，不读取验证 job 的实际步骤；因此把
``docs-ci.yml`` 中真实执行的 ``run`` 替换成 ``echo``，这些合同仍全部通过。仅改
workflow 时主分类器判 ``code=false``（``scripts/classify_changed_paths.py``），
这些合同测试也不会被选中，缺口无法由未选中的单元测试兜底。

本脚本对真实 workflow 文件做静态 + 语义解析，并由 ``ci-aux-gate.yml`` 的独立必达
job ``ci-meta-contract`` 执行（每次 PR / merge_group 稳定运行），覆盖四类负例：

1. **删除必需文件**：验证 job 选中的检查脚本 / 测试文件 / pytest 配置必须真实存在；
2. **``run`` 被替换为 ``echo``**：必需命令必须由真实执行的 step 承载，纯 ``echo`` / 注释
   文本、仅在字符串参数里提及的命令文本、``--collect-only`` / ``--co`` 只收集不执行
   均不构成执行证据；
3. **禁用必要 job / step**：验证 job 不得带任何无法证明恒真的 ``if``，承载必需命令的
   step 也不得被 ``if: false`` / ``0`` 或事件名比较等可跳过条件关闭（GitHub 在 step
   被跳过时仍把 job 标为 success，等于「未执行却成功」）；聚合 job 必须 ``needs`` 两侧；
4. **吞失败**：``run`` 中出现 ``|| true`` / ``|| :`` / ``set +e``，或步骤
   ``continue-on-error`` 不是常量假值（``true`` / 动态表达式均可能吞失败），聚合 job
   的 ``success`` 比较、``exit 1``、``fail=1`` 未出现在真实执行命令（``echo`` / 注释
   不算）中均拒绝；
5. **主工作流核心指标门禁被绕过**（检视 M5-4）：``ci_cd.yml`` 的覆盖率棘轮
   （``--check`` / ``--guard``）、单文件与差异覆盖率、弱断言扫描、pip-audit、pyright
   必须由对应 job 内的真实命令承载，同样拒绝 ``echo`` 替换、``|| true`` 吞错、
   ``if: false`` 关闭与 ``continue-on-error`` 软化；门禁脚本与其基线 / 白名单文件缺失
   即失败。回测金标准快照（检视 M5-6）以 ``exact`` 命令守护：``--check`` 不得被
   ``--update``（覆写 expected 使门禁恒绿）替换，路径过滤 step 的条件也只能是
   「相关路径命中」那一条。
6. **补偿工作流门禁被绕过**（检视 M5-3）：``sidecar.yml`` 的 ``lint-test`` 必须真实执行
   失败注入场景正本校验（``scripts/check_failure_injection_coverage.py``），正常本与门禁
   依赖文件（``docs/governance/failure-injection-scenarios.yml`` / ``tests/failure_injection.rs``）
   缺失即失败；``sidecar.yml`` 的 job 允许事件过滤条件，故只拒绝常量假 ``if``。

同时断言本检查自身已接入辅助门必达聚合（job 存在且命令一致、聚合 ``needs`` 含该
job、非 ``success`` 即失败），避免检查被静默摘除后仍保持绿色。

已知边界：``ci_cd.yml`` 的门禁 job / step 允许携带事件或路径过滤条件（例如
``needs.changes.outputs.code`` 与 fork 判断，以及只在 PR 事件跑差异覆盖率），因此对
这些位置只拒绝**常量假** ``if``（``false`` / ``0``），不要求条件可证明恒真——否则
合法的事件过滤会被误报，而自称「恒真」的等价条件本身无法静态判定。门禁命令被搬进
composite action 或外部脚本时同样会失败，属预期行为：此时须同步更新本契约。

用法::

    python scripts/check_ci_meta_contract.py [--root <仓库根>]

退出码：0 = 合同满足；1 = 存在违规（逐条打印 ``FAIL:``）。
"""

from __future__ import annotations

import argparse
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]

WORKFLOWS_DIR = Path(".github") / "workflows"
DOCS_CI_NAME = "docs-ci.yml"
AUX_GATE_NAME = "ci-aux-gate.yml"
CI_CD_NAME = "ci_cd.yml"
SIDECAR_NAME = "sidecar.yml"

DOCS_STATIC_JOB = "docs-static"
DOCS_CONTRACTS_JOB = "docs-application-contracts"
DOCS_AGGREGATE_JOB = "docs-check"

META_JOB_ID = "ci-meta-contract"
META_SCRIPT = "scripts/check_ci_meta_contract.py"
AUX_AGGREGATE_JOB = "ci-aux-gate"

# 吞失败形态（含前后空白容忍的简单文本匹配）。
SWALLOW_MARKERS: tuple[str, ...] = ("|| true", "|| :", "set +e")

# 只把参数当文本输出、不执行参数内容的 shell 前缀（不能充当执行证据）。
OUTPUT_ONLY_COMMAND_PREFIXES: tuple[str, ...] = ("echo", "printf")

# pytest 的只收集不执行开关。
COLLECT_ONLY_FLAGS: frozenset[str] = frozenset({"--collect-only", "--co"})

# step 级 `if` 的常量假值（GitHub Actions 表达式：false / 0）。
DISABLED_STEP_CONDITIONS: frozenset[str] = frozenset({"false", "0"})

# 可证明恒真的 `if`：只有这些形式才允许出现在必需 step / 验证 job 上。
TRUE_LIKE_CONDITIONS: frozenset[str] = frozenset({"true", "always()"})

# 不改变被调用命令的前置 shell 修饰词。
SHELL_QUALIFIERS: frozenset[str] = frozenset({"command", "builtin", "exec", "time"})


@dataclass(frozen=True)
class JobContract:
    """单个验证 job 的最小选择合同。"""

    job_id: str
    # 归一化空白后必须出现于该 job 全部 run 文本中的命令片段。
    required_commands: tuple[str, ...]
    # 必须真实存在的仓库相对路径。
    required_files: tuple[str, ...]


@dataclass(frozen=True)
class GateCommand:
    """``ci_cd.yml`` 中一条必须真实执行的核心指标门禁命令。

    ``tokens`` 必须由同一条真实执行命令承载且首 token 位于可执行位置；``exact=True``
    要求整条命令与 ``tokens`` 完全一致（防
    ``check_per_file_coverage.py --report`` 这类 advisory 模式顶替阻断门禁）。
    ``allowed_step_conditions`` 非空时，承载该命令的 step 只允许缺省 ``if`` 或条件文本
    在此白名单内（防把门禁 step 改成事件过滤后在 PR 上静默跳过）。
    """

    label: str
    tokens: tuple[str, ...]
    exact: bool = False
    allowed_step_conditions: tuple[str, ...] = ()


@dataclass(frozen=True)
class MetricGateJobContract:
    """单个核心指标门禁 job 的最小合同。"""

    job_id: str
    gate_commands: tuple[GateCommand, ...]
    required_files: tuple[str, ...]


DOCS_JOB_CONTRACTS: tuple[JobContract, ...] = (
    JobContract(
        job_id=DOCS_STATIC_JOB,
        required_commands=(
            "python scripts/check_docs_consistency.py",
            "-m pytest -c tests/docs/pytest.ini --confcutdir=tests/docs tests/docs",
        ),
        required_files=(
            "scripts/check_docs_consistency.py",
            "tests/docs/pytest.ini",
            "tests/docs/test_consistency.py",
        ),
    ),
    JobContract(
        job_id=DOCS_CONTRACTS_JOB,
        required_commands=(
            "-m pytest tests/unit/test_docs_consistency.py "
            "tests/unit/test_docs_template_symbols.py "
            "tests/unit/test_docs_accessibility_baseline_api.py",
        ),
        required_files=(
            "tests/unit/test_docs_consistency.py",
            "tests/unit/test_docs_template_symbols.py",
            "tests/unit/test_docs_accessibility_baseline_api.py",
        ),
    ),
)

# 主工作流核心指标门禁（检视 M5-4）：命令、job 图或数据依赖被删改即在必达辅助门失败。
CI_CD_JOB_CONTRACTS: tuple[MetricGateJobContract, ...] = (
    MetricGateJobContract(
        job_id="ci-checks-static",
        gate_commands=(
            GateCommand("python scripts/run_pip_audit.py", ("python", "scripts/run_pip_audit.py")),
            GateCommand("pyright", ("pyright",)),
            GateCommand(
                "python scripts/scan_weak_assertions.py --base",
                ("python", "scripts/scan_weak_assertions.py", "--base"),
            ),
        ),
        required_files=(
            "scripts/run_pip_audit.py",
            ".security/audit-allowlist.yml",
            "scripts/scan_weak_assertions.py",
            "tests/weak_assertion_baseline.json",
        ),
    ),
    MetricGateJobContract(
        job_id="ci-coverage",
        gate_commands=(
            GateCommand(
                "python scripts/check_coverage_ratchet.py --check",
                ("python", "scripts/check_coverage_ratchet.py", "--check"),
                exact=True,
            ),
            GateCommand(
                "python scripts/check_per_file_coverage.py",
                ("python", "scripts/check_per_file_coverage.py"),
                exact=True,
            ),
            # 单文件覆盖率存量水位（D37 单调棘轮）：--check 只比「实测 vs 水位」，
            # 清单自洽即通过；必须另有一条相对基准版本的 --guard（含 --base）拦截水位下调。
            GateCommand(
                "python scripts/check_per_file_coverage.py --guard --base <rev>",
                ("python", "scripts/check_per_file_coverage.py", "--guard", "--base"),
            ),
            GateCommand(
                "python scripts/check_diff_coverage.py --strict",
                ("python", "scripts/check_diff_coverage.py", "--strict"),
            ),
        ),
        required_files=(
            "scripts/check_coverage_ratchet.py",
            "scripts/check_per_file_coverage.py",
            "scripts/check_diff_coverage.py",
            "coverage-baseline.json",
            "coverage-file-floors.json",
            "pyproject.toml",
        ),
    ),
    MetricGateJobContract(
        job_id="coverage-ratchet-guard",
        gate_commands=(
            GateCommand(
                "python scripts/check_coverage_ratchet.py --guard",
                ("python", "scripts/check_coverage_ratchet.py", "--guard"),
            ),
            # 本 job 不随 Changes 分类跳过，故单文件水位 guard 也必须在此常驻（只改
            # coverage-file-floors.json 的 PR 不会触发 ci-coverage）。
            GateCommand(
                "python scripts/check_per_file_coverage.py --guard --base <rev>",
                ("python", "scripts/check_per_file_coverage.py", "--guard", "--base"),
            ),
            # Rust sidecar 逐 .rs 文件水位同样常驻：只改 rust-coverage-baseline.json 的 PR
            # 不触发 sidecar.yml（非其 paths），必须在此拦截回退。
            GateCommand(
                "python scripts/check_rust_coverage_ratchet.py --guard --base <rev>",
                ("python", "scripts/check_rust_coverage_ratchet.py", "--guard", "--base"),
            ),
            # 红线存量冻结（R20/R21/R24/R4_sql）：只改 redlines-baseline.json 的非代码 PR
            # 不触发 pre-commit 与 ci-checks-static，必须在此常驻拦截回退。
            GateCommand(
                "python scripts/check_redlines.py --guard",
                ("python", "scripts/check_redlines.py", "--guard"),
            ),
            # 高危压制（suppressions-baseline.json）与圈复杂度（complexity-baseline.json）
            # 两类独立基线同样常驻：advisory 阶段复杂度只告警，但基线回退本身必须拦截。
            GateCommand(
                "python scripts/check_redlines.py --kind suppression --guard",
                ("python", "scripts/check_redlines.py", "--kind", "suppression", "--guard"),
            ),
            GateCommand(
                "python scripts/check_redlines.py --kind complexity",
                ("python", "scripts/check_redlines.py", "--kind", "complexity"),
            ),
            # 弱断言与 i18n 死键的跨版本只减不增：基线文件属 tests/**，非代码 PR 不会触发
            # ci-checks-static，必须在常驻 job 独立校验。
            GateCommand(
                "python scripts/scan_weak_assertions.py --guard",
                ("python", "scripts/scan_weak_assertions.py", "--guard"),
            ),
            GateCommand(
                "python scripts/ratchet_common.py --i18n-guard",
                ("python", "scripts/ratchet_common.py", "--i18n-guard"),
            ),
        ),
        required_files=(
            "scripts/check_coverage_ratchet.py",
            "scripts/check_per_file_coverage.py",
            "scripts/check_rust_coverage_ratchet.py",
            "scripts/check_redlines.py",
            "scripts/scan_weak_assertions.py",
            "scripts/ratchet_common.py",
            "coverage-baseline.json",
            "coverage-file-floors.json",
            "rust-coverage-baseline.json",
            "redlines-baseline.json",
            "suppressions-baseline.json",
            "complexity-baseline.json",
            "tests/weak_assertion_baseline.json",
            "tests/i18n_dead_keys_baseline.json",
        ),
    ),
    MetricGateJobContract(
        job_id="golden-snapshot-guard",
        gate_commands=(
            GateCommand(
                "python scripts/upgrade_golden_snapshot.py --check",
                ("python", "scripts/upgrade_golden_snapshot.py", "--check"),
                # exact：命令只能是 --check（--update 会覆写 expected，使漂移门禁恒绿）；
                # 也防止 CI 侧改成别的入参 / 追加吞错后缀。
                exact=True,
                # 路径过滤是合法设计（不相关变更不装依赖），但只允许这一条判据：改成事件过滤
                # 或常量假条件即等于在 PR 上跳过量化漂移门禁。
                allowed_step_conditions=("steps.detect.outputs.relevant == 'true'",),
            ),
        ),
        required_files=(
            "scripts/upgrade_golden_snapshot.py",
            "tests/fixtures/upgrade_golden/inputs/manifest.json",
            "tests/fixtures/upgrade_golden/expected/summary.json",
        ),
    ),
)

# 补偿工作流门禁（检视 M5-3）：失败注入场景正本校验不得被 echo/跳过/吞错替换。
SIDECAR_JOB_CONTRACTS: tuple[MetricGateJobContract, ...] = (
    MetricGateJobContract(
        job_id="lint-test",
        gate_commands=(
            GateCommand(
                "python ../../scripts/check_failure_injection_coverage.py",
                ("python", "../../scripts/check_failure_injection_coverage.py"),
                # exact：命令只能是默认正本的无参形式，防止 CI 侧加 --matrix 指向别的文件绕过门禁。
                exact=True,
                # 只允许平台过滤（静态文本检查单平台执行）；改成事件过滤即等于在 PR 上跳过门禁。
                allowed_step_conditions=("matrix.os == 'linux'",),
            ),
        ),
        required_files=(
            "scripts/check_failure_injection_coverage.py",
            "docs/governance/failure-injection-scenarios.yml",
            "sidecars/qtrading-pg-sidecar/tests/failure_injection.rs",
        ),
    ),
)


def _load_yaml(path: Path) -> dict[str, Any]:
    """BaseLoader 保留 ``on`` 字面键（safe_load 会按 YAML 1.1 解析为布尔 True）。"""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    if not isinstance(data, dict):
        raise ValueError(f"workflow 顶层应为 mapping: {path}")
    return data


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _job_runs(job: dict[str, Any]) -> list[str]:
    runs: list[str] = []
    steps = job.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict):
                run = step.get("run")
                if isinstance(run, str):
                    runs.append(run)
    return runs


def _strip_shell_comment(line: str) -> str:
    """去掉行内 shell 注释（引号内、``${var#pattern}`` 等词内的 ``#`` 不算注释）。"""
    quote: str | None = None
    for index, char in enumerate(line):
        if quote is not None:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace() or line[index - 1] in ";|&("):
            return line[:index]
    return line


def _split_shell_segments(line: str) -> list[str]:
    """按引号外的 ``&&`` / ``||`` / ``;`` 拆分命令，引号内的分隔符视为普通文本。"""
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote is not None:
            current.append(char)
            if char == quote:
                quote = None
            index += 1
        elif char in ("'", '"'):
            quote = char
            current.append(char)
            index += 1
        elif line.startswith(("&&", "||"), index):
            segments.append("".join(current))
            current = []
            index += 2
        elif char == ";":
            segments.append("".join(current))
            current = []
            index += 1
        else:
            current.append(char)
            index += 1
    segments.append("".join(current))
    return [segment.strip() for segment in segments if segment.strip()]


def _shell_commands(run_text: str) -> list[str]:
    """按 shell 行与分隔符拆出命令，合并续行并丢弃注释。

    逐条返回（不跨命令拼接），使必需命令只能来自单条真实命令，而不是
    ``python -m pytest; tests/docs`` 这类被分隔符切碎的文本；引号内的命令文本
    （如 ``echo "python -m pytest ..."``）也不会被拆成「可执行命令」。
    """
    lines: list[str] = []
    pending = ""
    for raw in run_text.splitlines():
        line = _strip_shell_comment(raw).strip()
        if not line:
            continue
        if line.endswith("\\"):
            pending = f"{pending} {line[:-1]}".strip()
            continue
        lines.append(f"{pending} {line}".strip() if pending else line)
        pending = ""
    if pending:
        lines.append(pending)

    commands: list[str] = []
    for line in lines:
        commands.extend(_split_shell_segments(line))
    return commands


def _tokenize(command: str) -> list[str]:
    """按 shell 引号规则分词；引号不配对时退化为空白分词。"""
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _first_executable_index(tokens: list[str]) -> int:
    """跳过前置环境变量赋值与 shell 修饰词，返回首个可执行 token 的下标。"""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        is_assignment = "=" in token and token.split("=", 1)[0].isidentifier()
        if token in SHELL_QUALIFIERS or is_assignment:
            index += 1
            continue
        break
    return index


def _is_echo_command(command: str) -> bool:
    """命令首个可执行 token 是 ``echo`` / ``printf``（只打印文本，不执行参数）。"""
    tokens = _tokenize(command)
    index = _first_executable_index(tokens)
    return index < len(tokens) and tokens[index] in OUTPUT_ONLY_COMMAND_PREFIXES


def _is_output_only_command(command: str) -> bool:
    """echo / printf 只打印参数文本，不执行被打印的命令。

    跳过前置的环境变量赋值与 ``command`` / ``builtin`` / ``exec`` / ``time``，
    避免 ``FOO=1 echo "python -m pytest ..."``、``CMD="python -m pytest ..."``
    被误认为执行证据。没有可执行 token（纯赋值）同样不构成执行证据。
    """
    tokens = _tokenize(command)
    index = _first_executable_index(tokens)
    return index >= len(tokens) or tokens[index] in OUTPUT_ONLY_COMMAND_PREFIXES


def _executed_commands(run_text: str) -> list[str]:
    return [command for command in _shell_commands(run_text) if not _is_output_only_command(command)]


def _job_non_echo_commands(job: dict[str, Any]) -> list[str]:
    """job 内去掉注释、排除 ``echo`` / ``printf`` 的命令（保留纯变量赋值如 ``fail=1``）。"""
    commands: list[str] = []
    steps = job.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            run = step.get("run")
            if isinstance(run, str):
                commands.extend(command for command in _shell_commands(run) if not _is_echo_command(command))
    return commands


def _is_noop_run(run_text: str) -> bool:
    """run 块去掉空行/注释后全部是 echo/printf（或被替换为占位 echo）即视为空操作。"""
    commands = _shell_commands(run_text)
    return bool(commands) and all(_is_output_only_command(command) for command in commands)


def _condition_text(condition: Any) -> str | None:
    """归一化条件表达式文本（去掉 ``${{ }}`` 包裹与整体引号），非字符串返回 None。"""
    if not isinstance(condition, str):
        return None
    normalized = _normalize(condition)
    if normalized.startswith("${{") and normalized.endswith("}}"):
        normalized = normalized[3:-2].strip()
    return normalized.strip("\"'").strip()


def _step_condition_problem(step: dict[str, Any], *, strict: bool) -> str | None:
    """必需 step 必须无条件执行；常量假值或无法证明恒真的条件都不可接受。

    GitHub 在 step 被 ``if`` 跳过时仍把所在 job 标为 success，因此事件名比较、
    分支比较、动态表达式等任何可能为假的条件都会造成「必需检查未执行却成功」。
    ``strict=False`` 时只拒绝常量假条件：``ci_cd.yml`` 的门禁 step 允许携带事件 /
    路径过滤（例如差异覆盖率只在 PR 事件跑），此时无法静态证明恒真。
    """
    raw = step.get("if")
    if raw is None:
        return None
    text = _condition_text(raw)
    if text is not None and text.lower() in TRUE_LIKE_CONDITIONS:
        return None
    if text is not None and text.lower() in DISABLED_STEP_CONDITIONS:
        return f"被 `if: {raw}` 关闭"
    if not strict:
        return None
    return f"带 `if: {raw}` 条件，无法证明必定执行（step 跳过时 job 仍为 success）"


def _continue_on_error_problem(step: dict[str, Any]) -> str | None:
    """``continue-on-error`` 只接受缺省或常量假值，动态表达式无法证明不吞失败。"""
    raw = step.get("continue-on-error")
    if raw is None:
        return None
    text = _condition_text(raw)
    if text is not None and text.lower() == "false":
        return None
    return f"设置 continue-on-error: {raw}，失败被吞掉或无法证明不吞"


def _has_token_sequence(tokens: list[str], sequence: tuple[str, ...]) -> bool:
    """判断 ``sequence`` 是否为 ``tokens`` 的连续子序列（按完整 token 边界匹配）。"""
    size = len(sequence)
    if size == 0:
        return False
    return any(tuple(tokens[index : index + size]) == sequence for index in range(len(tokens) - size + 1))


def _command_contains_tokens(command: str, needle_tokens: tuple[str, ...]) -> bool:
    """必需命令必须以完整 token 出现在真实命令中。

    用 token 连续子序列而非归一化子串，避免 ``python -c "print('python -m pytest ...')"``
    这类「命令文本只作为字符串参数」的伪造被当成执行证据。
    """
    return _has_token_sequence(_tokenize(command), needle_tokens)


def _collect_only_flags(command: str) -> set[str]:
    return {token for token in _tokenize(command) if token in COLLECT_ONLY_FLAGS}


def _gate_command_matches(command: str, gate: GateCommand) -> bool:
    """门禁命令匹配：``exact`` 全命令等值；否则首 token 必须位于可执行位置且其余 token 同现。

    首 token 锚定在执行位置（跳过前置环境变量赋值与 ``command`` / ``exec`` 等修饰词），
    使 ``pip install pyright``、``xargs echo scripts/... --strict`` 这类「命令文本只是
    别的程序的参数」不构成执行证据。
    """
    tokens = _tokenize(command)
    if gate.exact:
        return tuple(tokens) == gate.tokens
    start = _first_executable_index(tokens)
    if start >= len(tokens) or tokens[start] != gate.tokens[0]:
        return False
    return all(token in tokens[start:] for token in gate.tokens)


def _matching_steps(
    job: dict[str, Any], matcher: Callable[[str], list[str]]
) -> list[tuple[int, dict[str, Any], list[str]]]:
    """返回 job 内真实执行命令满足 matcher 的 step（含 step 下标与命中命令）。"""
    candidates: list[tuple[int, dict[str, Any], list[str]]] = []
    steps = job.get("steps")
    if isinstance(steps, list):
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            run = step.get("run")
            if not isinstance(run, str):
                continue
            matched = matcher(run)
            if matched:
                candidates.append((index, step, matched))
    return candidates


def _check_step_evidence(
    errors: list[str],
    *,
    label: str,
    job_id: str,
    display: str,
    candidates: list[tuple[int, dict[str, Any], list[str]]],
    strict_condition: bool,
    reject_swallow: bool,
    pytest_required: bool,
    allowed_conditions: tuple[str, ...] = (),
) -> None:
    """必需命令必须由该 job 内真实执行（未被关闭、非只收集、未吞失败）的 step 承载。

    ``reject_swallow`` 为真时由本函数负责该 step 的吞失败检查（``continue-on-error``
    与 run 内 ``|| true`` 等标记）；``docs-ci.yml`` / ``ci-aux-gate.yml`` 由 job 级
    ``_check_swallow`` 统一覆盖，故传假避免重复报错。``allowed_conditions`` 非空时只允许
    缺省 ``if`` 或条件文本命中白名单（防把门禁 step 改成事件过滤后静默跳过）。
    """
    if not candidates:
        errors.append(f"{label}: job `{job_id}` 未选择必需命令 `{display}`（echo/注释/字符串参数不构成执行证据）")
        return

    problems: list[str] = []
    # 与 step 条件走同一归一化（去 ${{ }} 与首尾引号、压缩空白），避免引号剥离差异造成误报。
    normalized_allowed = {
        normalized for item in allowed_conditions if (normalized := _condition_text(item)) is not None
    }
    for index, step, matched in candidates:
        condition_problem = _step_condition_problem(step, strict=strict_condition)
        if condition_problem is not None:
            problems.append(f"step[{index}] {condition_problem}")
            continue
        if allowed_conditions:
            condition = _condition_text(step.get("if"))
            if condition is not None and condition not in normalized_allowed:
                problems.append(f"step[{index}] 带 `if: {step.get('if')}`，只允许 {list(allowed_conditions)}")
                continue
        if reject_swallow:
            continue_on_error = _continue_on_error_problem(step)
            if continue_on_error is not None:
                problems.append(f"step[{index}] {continue_on_error}")
                continue
            marker = next((item for item in SWALLOW_MARKERS if item in (step.get("run") or "")), None)
            if marker is not None:
                problems.append(f"step[{index}] 含吞失败标记 `{marker}`")
                continue
        collect_flags = {flag for segment in matched for flag in _collect_only_flags(segment)}
        if pytest_required and collect_flags:
            problems.append(f"step[{index}] 使用 {'/'.join(sorted(collect_flags))} 只收集不执行")
            continue
        return
    errors.append(f"{label}: job `{job_id}` 的必需命令 `{display}` 缺少真实执行证据：{'；'.join(problems)}")


def _check_required_step(errors: list[str], label: str, job_id: str, job: dict[str, Any], command: str) -> None:
    """``docs-ci.yml`` / ``ci-aux-gate.yml``：必需命令按连续 token 子序列匹配。"""
    needle_tokens = tuple(_tokenize(command))

    def matcher(run_text: str) -> list[str]:
        return [segment for segment in _executed_commands(run_text) if _command_contains_tokens(segment, needle_tokens)]

    _check_step_evidence(
        errors,
        label=label,
        job_id=job_id,
        display=_normalize(command),
        candidates=_matching_steps(job, matcher),
        strict_condition=True,
        # job 级 _check_swallow 已覆盖同 job 全部 step，这里不再重复报错。
        reject_swallow=False,
        pytest_required="pytest" in command,
    )


def _check_gate_command(
    errors: list[str], job_id: str, job: dict[str, Any], gate: GateCommand, *, workflow: str = CI_CD_NAME
) -> None:
    """``ci_cd.yml`` / ``sidecar.yml``：核心门禁命令必须真实执行且未吞失败。"""

    def matcher(run_text: str) -> list[str]:
        return [segment for segment in _executed_commands(run_text) if _gate_command_matches(segment, gate)]

    _check_step_evidence(
        errors,
        label=workflow,
        job_id=job_id,
        display=gate.label,
        candidates=_matching_steps(job, matcher),
        strict_condition=False,
        reject_swallow=True,
        pytest_required=False,
        allowed_conditions=gate.allowed_step_conditions,
    )


def _check_job_not_disabled(errors: list[str], label: str, job_id: str, job: dict[str, Any]) -> None:
    condition = job.get("if")
    if condition is not None:
        text = _condition_text(condition)
        if text is None or text.lower() not in TRUE_LIKE_CONDITIONS:
            if text is not None and text.lower() in DISABLED_STEP_CONDITIONS:
                errors.append(f"{label}: 验证 job `{job_id}` 被条件关闭（if: {condition}），结果将不再代表真实执行")
            else:
                errors.append(f"{label}: 验证 job `{job_id}` 带条件 `if: {condition}`，无法证明必定执行")
    if not _job_runs(job):
        errors.append(f"{label}: 验证 job `{job_id}` 缺少可执行的 run 步骤（被禁用或清空）")


def _check_swallow(errors: list[str], label: str, job_id: str, job: dict[str, Any]) -> None:
    steps = job.get("steps")
    if isinstance(steps, list):
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            continue_on_error = _continue_on_error_problem(step)
            if continue_on_error is not None:
                errors.append(f"{label}: job `{job_id}` step[{index}] {continue_on_error}")
            run = step.get("run")
            if isinstance(run, str):
                for marker in SWALLOW_MARKERS:
                    if marker in run:
                        errors.append(f"{label}: job `{job_id}` step[{index}] 含吞失败标记 `{marker}`")


def _check_docs_job(errors: list[str], root: Path, jobs: dict[str, Any], contract: JobContract) -> None:
    job = jobs.get(contract.job_id)
    if not isinstance(job, dict):
        errors.append(f"{DOCS_CI_NAME}: 缺少验证 job `{contract.job_id}`（job 图被删改）")
        return

    _check_job_not_disabled(errors, DOCS_CI_NAME, contract.job_id, job)
    _check_swallow(errors, DOCS_CI_NAME, contract.job_id, job)

    runs = _job_runs(job)
    if runs and all(_is_noop_run(run) for run in runs):
        errors.append(f"{DOCS_CI_NAME}: job `{contract.job_id}` 的 run 全部为空操作（如被替换为 echo），未执行真实检查")

    for command in contract.required_commands:
        _check_required_step(errors, DOCS_CI_NAME, contract.job_id, job, command)

    for rel in contract.required_files:
        if not (root / rel).is_file():
            errors.append(f"必需文件缺失: `{rel}`（被 `{contract.job_id}` 选中但不存在）")

    if not job.get("runs-on"):
        errors.append(f"{DOCS_CI_NAME}: job `{contract.job_id}` 缺少 runs-on")


def _check_metric_gate_job(
    errors: list[str],
    root: Path,
    jobs: dict[str, Any],
    contract: MetricGateJobContract,
    *,
    workflow: str = CI_CD_NAME,
) -> None:
    """核心指标门禁 job：只拒绝常量假条件，合法的事件 / 路径过滤不误报。"""
    job = jobs.get(contract.job_id)
    if not isinstance(job, dict):
        errors.append(f"{workflow}: 缺少核心指标门禁 job `{contract.job_id}`（job 图被删改）")
        return

    condition = job.get("if")
    text = _condition_text(condition)
    if text is not None and text.lower() in DISABLED_STEP_CONDITIONS:
        errors.append(f"{workflow}: 门禁 job `{contract.job_id}` 被条件关闭（if: {condition}）")

    continue_on_error = _continue_on_error_problem(job)
    if continue_on_error is not None:
        errors.append(f"{workflow}: 门禁 job `{contract.job_id}` {continue_on_error}")

    if not _job_runs(job):
        errors.append(f"{workflow}: 门禁 job `{contract.job_id}` 缺少可执行的 run 步骤（被禁用或清空）")

    for gate in contract.gate_commands:
        _check_gate_command(errors, contract.job_id, job, gate, workflow=workflow)

    for rel in contract.required_files:
        if not (root / rel).is_file():
            errors.append(f"必需文件缺失: `{rel}`（核心指标门禁 `{contract.job_id}` 依赖但不存在）")


def _check_metric_gates(errors: list[str], root: Path, data: dict[str, Any]) -> None:
    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        errors.append(f"{CI_CD_NAME}: 缺少 `jobs` 块")
        return
    for contract in CI_CD_JOB_CONTRACTS:
        _check_metric_gate_job(errors, root, jobs, contract)


def _check_sidecar_gates(errors: list[str], root: Path, data: dict[str, Any]) -> None:
    """``sidecar.yml`` 的失败注入场景正本校验不得被替换/跳过（检视 M5-3）。"""
    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        errors.append(f"{SIDECAR_NAME}: 缺少 `jobs` 块")
        return
    for contract in SIDECAR_JOB_CONTRACTS:
        _check_metric_gate_job(errors, root, jobs, contract, workflow=SIDECAR_NAME)


def _check_docs_workflow(errors: list[str], root: Path, data: dict[str, Any]) -> None:
    triggers = data.get("on")
    if not isinstance(triggers, dict):
        errors.append(f"{DOCS_CI_NAME}: 缺少 `on` 触发块")
    else:
        for event in ("pull_request", "merge_group"):
            block = triggers.get(event)
            if not isinstance(block, dict):
                errors.append(f"{DOCS_CI_NAME}: 缺少 `{event}` 触发（required check 可能停在 Pending）")
                continue
            if "paths" in block:
                errors.append(f"{DOCS_CI_NAME}: `{event}` 触发使用 paths 过滤，未命中时 required check 不出现")

    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        errors.append(f"{DOCS_CI_NAME}: 缺少 `jobs` 块")
        return

    for contract in DOCS_JOB_CONTRACTS:
        _check_docs_job(errors, root, jobs, contract)

    aggregate = jobs.get(DOCS_AGGREGATE_JOB)
    if not isinstance(aggregate, dict):
        errors.append(f"{DOCS_CI_NAME}: 缺少聚合 job `{DOCS_AGGREGATE_JOB}`")
        return

    aggregate_needs = aggregate.get("needs")
    if not isinstance(aggregate_needs, list) or set(aggregate_needs) != {DOCS_STATIC_JOB, DOCS_CONTRACTS_JOB}:
        errors.append(
            f"{DOCS_CI_NAME}: 聚合 job `{DOCS_AGGREGATE_JOB}` 的 needs 必须精确为 "
            f"[{DOCS_STATIC_JOB}, {DOCS_CONTRACTS_JOB}]，实际 {aggregate_needs!r}"
        )

    aggregate_if = aggregate.get("if")
    if not isinstance(aggregate_if, str) or "always()" not in aggregate_if:
        errors.append(f"{DOCS_CI_NAME}: 聚合 job 必须 `if: always()`，否则上游失败会以 skipped 伪装通过")

    aggregate_tokens = [_tokenize(command) for command in _job_non_echo_commands(aggregate)]
    if not any(
        "success" in tokens and any(operator in tokens for operator in ("=", "==", "!=")) for tokens in aggregate_tokens
    ):
        errors.append(
            f"{DOCS_CI_NAME}: 聚合 job 未要求各验证 job 结果为 success（比较必须出现在真实执行命令中，echo/注释不算）"
        )
    if not any(_has_token_sequence(tokens, ("exit", "1")) for tokens in aggregate_tokens):
        errors.append(f"{DOCS_CI_NAME}: 聚合 job 缺少 `exit 1`，失败不会传播为门禁失败")
    if not any("fail=1" in tokens for tokens in aggregate_tokens):
        errors.append(f"{DOCS_CI_NAME}: 聚合 job 缺少 `fail=1` 失败累计")
    _check_swallow(errors, DOCS_CI_NAME, DOCS_AGGREGATE_JOB, aggregate)

    # 验证 job 不得反向依赖聚合 job，避免图被改成自证。
    for contract in DOCS_JOB_CONTRACTS:
        job = jobs.get(contract.job_id)
        if isinstance(job, dict) and DOCS_AGGREGATE_JOB in (job.get("needs") or []):
            errors.append(f"{DOCS_CI_NAME}: job `{contract.job_id}` 反向依赖聚合 job `{DOCS_AGGREGATE_JOB}`")


def _collect_env(job: dict[str, Any]) -> dict[str, str]:
    """聚合 job 的 env 可写在 job 级或 step 级，两者合并判定。"""
    env: dict[str, str] = {}
    job_env = job.get("env")
    if isinstance(job_env, dict):
        env.update({str(k): str(v) for k, v in job_env.items()})
    steps = job.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("env"), dict):
                env.update({str(k): str(v) for k, v in step["env"].items()})
    return env


def _check_aux_gate_wiring(errors: list[str], data: dict[str, Any]) -> None:
    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        errors.append(f"{AUX_GATE_NAME}: 缺少 `jobs` 块")
        return

    meta_job = jobs.get(META_JOB_ID)
    if not isinstance(meta_job, dict):
        errors.append(f"{AUX_GATE_NAME}: 缺少独立元检查 job `{META_JOB_ID}`")
        return

    _check_job_not_disabled(errors, AUX_GATE_NAME, META_JOB_ID, meta_job)
    _check_swallow(errors, AUX_GATE_NAME, META_JOB_ID, meta_job)
    _check_required_step(errors, AUX_GATE_NAME, META_JOB_ID, meta_job, f"python {META_SCRIPT}")
    if _job_runs(meta_job) and all(_is_noop_run(run) for run in _job_runs(meta_job)):
        errors.append(f"{AUX_GATE_NAME}: job `{META_JOB_ID}` 的 run 为空操作，元检查未真实执行")

    aggregate = jobs.get(AUX_AGGREGATE_JOB)
    if not isinstance(aggregate, dict):
        errors.append(f"{AUX_GATE_NAME}: 缺少聚合 job `{AUX_AGGREGATE_JOB}`")
        return

    needs = aggregate.get("needs")
    if not isinstance(needs, list) or META_JOB_ID not in needs:
        errors.append(f"{AUX_GATE_NAME}: 聚合 job `{AUX_AGGREGATE_JOB}` 的 needs 未包含 `{META_JOB_ID}`")

    env = _collect_env(aggregate)
    if env.get("META_RESULT") != f"${{{{ needs.{META_JOB_ID}.result }}}}":
        errors.append(
            f"{AUX_GATE_NAME}: 聚合 job 未以 `META_RESULT: ${{{{ needs.{META_JOB_ID}.result }}}}` 读取元检查结果"
        )

    aggregate_tokens = [_tokenize(command) for command in _job_non_echo_commands(aggregate)]
    if not any(_has_token_sequence(tokens, ("$META_RESULT", "!=", "success")) for tokens in aggregate_tokens):
        errors.append(f"{AUX_GATE_NAME}: 聚合 job 未把 `$META_RESULT` 非 success 判为失败")
    if not any(_has_token_sequence(tokens, ("exit", "1")) for tokens in aggregate_tokens):
        errors.append(f"{AUX_GATE_NAME}: 聚合 job 缺少 `exit 1`，元检查失败不会阻断门禁")


def check_repo(root: Path) -> list[str]:
    """对给定仓库根执行全部元合同检查，返回错误列表（空列表即通过）。"""
    errors: list[str] = []
    workflows_dir = root / WORKFLOWS_DIR

    docs_ci_path = workflows_dir / DOCS_CI_NAME
    aux_gate_path = workflows_dir / AUX_GATE_NAME
    ci_cd_path = workflows_dir / CI_CD_NAME
    sidecar_path = workflows_dir / SIDECAR_NAME
    for path in (docs_ci_path, aux_gate_path, ci_cd_path, sidecar_path):
        if not path.is_file():
            errors.append(f"workflow 文件缺失: `{path.relative_to(root).as_posix()}`")
    if errors:
        return errors

    _check_docs_workflow(errors, root, _load_yaml(docs_ci_path))
    _check_aux_gate_wiring(errors, _load_yaml(aux_gate_path))
    _check_metric_gates(errors, root, _load_yaml(ci_cd_path))
    _check_sidecar_gates(errors, root, _load_yaml(sidecar_path))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CI 选择与门禁结构元检查（D22）")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="仓库根目录（默认脚本所在仓库）")
    args = parser.parse_args(argv)

    errors = check_repo(args.root.resolve())
    if errors:
        for error in errors:
            print(f"FAIL: {error}")
        return 1
    print("CI meta contract: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
