"""重复运行 pytest 收集 pass/fail 列表，精确定位 flaky 测试 nodeid。

基于 pytest-json-report 输出对比多轮结果，识别 outcome 不一致的测试。
默认 --runs=10，支持 --parallel N（pytest-xdist）、--reruns N（pytest-rerunfailures）、--lf（仅复跑上次失败用例）。

用法：
    python scripts/detect_flaky.py
    python scripts/detect_flaky.py --path tests/unit/ --runs 10
    python scripts/detect_flaky.py --parallel 4 --reruns 2
    python scripts/detect_flaky.py --lf  # 仅复跑上次失败用例
    python scripts/detect_flaky.py --deselect tests/unit/slow_probe.py::test_x  # 排除不应每轮重复的慢测试
    # 分片并行（CI nightly）：5 个 job 各跑 2 轮，报告汇总后由 --compare 统一比较
    python scripts/detect_flaky.py --runs 2 --run-offset 0 --workdir flaky-runs
    python scripts/detect_flaky.py --compare --runs 10 --workdir flaky-runs
    # 额外落一份结构化摘要（机器可读，供 CI 自动建单使用）
    python scripts/detect_flaky.py --compare --runs 10 --workdir flaky-runs --summary-file flaky-summary.json

退出码：
    0: 未检测到 flaky（所有运行结果一致且无失败用例）
    1: 检测到 flaky（运行结果不一致）
    2: 无法判定（路径不存在、运行出错，或本轮无有效运行：
       报告缺失/为空/不可解析、收集失败、全部轮次一致失败）
"""

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

# pytest 仅在这两个退出码下仍产出可判定的完整测试结果：
# 0=全部通过，1=存在失败/错误；2=被中断/收集失败，3=内部错误，4=用法错误，5=未收集到测试。
_VALID_PYTEST_RETURNCODES = frozenset({0, 1})
_FAILED_OUTCOMES = frozenset({"failed", "error"})


@dataclass
class FlakyResult:
    """单个 flaky 测试的对比结果。"""

    nodeid: str
    outcomes_by_run: list[str | None]
    failed_runs: list[int]  # 1-based 轮次
    stdout_summary: str = ""


def parse_json_report(report_path: Path) -> dict[str, str]:
    """解析 pytest-json-report 输出，返回 {nodeid: outcome} 映射。

    缺失 tests 字段时返回空字典（collection 失败或空运行）。
    """
    data = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("pytest json-report 顶层不是 JSON 对象")
    tests = data.get("tests", [])
    return {t["nodeid"]: t["outcome"] for t in tests}


def validate_run_result(returncode: int, outcomes: dict[str, str]) -> str | None:
    """校验单轮运行结果是否可用于 flaky 判定。

    只有 pytest 正常完成（退出码 0/1）且报告含与退出码一致的用例结果时才算有效。
    无效运行不能参与 flaky 判定，否则空报告/收集失败会被误判为「无 flaky」。

    Args:
        returncode: pytest 子进程退出码
        outcomes: 该轮 {nodeid: outcome} 映射

    Returns:
        None 表示有效；否则返回无效原因（供 stderr 提示）
    """
    if not outcomes:
        return "未收集到任何测试（收集失败或空运行）"
    if returncode not in _VALID_PYTEST_RETURNCODES:
        return f"pytest 退出码 {returncode}（收集失败、被中断或运行错误）"
    has_failure = any(outcome in _FAILED_OUTCOMES for outcome in outcomes.values())
    if returncode == 1 and not has_failure:
        return "pytest 退出码 1 但 json-report 中无 failed/error 用例"
    if returncode == 0 and has_failure:
        return "pytest 退出码 0 但 json-report 含 failed/error 用例"
    return None


def identify_flaky_tests(runs: list[dict[str, str]]) -> list[FlakyResult]:
    """对比多轮结果，识别 outcome 不一致的 nodeid。

    Args:
        runs: 每轮 {nodeid: outcome} 映射列表

    Returns:
        flaky 测试结果列表（按 nodeid 排序稳定输出）
    """
    if len(runs) < 2:
        return []

    all_nodeids: set[str] = set()
    for run in runs:
        all_nodeids.update(run.keys())

    flaky: list[FlakyResult] = []
    for nodeid in sorted(all_nodeids):
        outcomes: list[str | None] = [run.get(nodeid) for run in runs]
        # outcome 不一致 或 某轮缺失（None）→ flaky
        unique_outcomes = {o for o in outcomes if o is not None}
        if len(unique_outcomes) > 1 or (None in outcomes and len(unique_outcomes) >= 1):
            failed_runs = [i + 1 for i, o in enumerate(outcomes) if o in (None, "failed", "error")]
            flaky.append(
                FlakyResult(
                    nodeid=nodeid,
                    outcomes_by_run=outcomes,
                    failed_runs=failed_runs,
                    stdout_summary="",
                )
            )
    return flaky


def format_flaky_report(flaky: list[FlakyResult], runs: int, path: str) -> str:
    """格式化 flaky 测试报告输出。

    Args:
        flaky: flaky 测试列表
        runs: 总运行轮数
        path: 测试路径

    Returns:
        格式化的报告字符串
    """
    lines = [f"路径: {path}", f"运行次数: {runs}", ""]

    if not flaky:
        lines.append(f"✓ 未检测到 flaky 测试（{runs} 次运行结果一致）")
        return "\n".join(lines)

    lines.append(f"✗ 检测到 {len(flaky)} 个 flaky 测试：")
    lines.append("")
    for i, result in enumerate(flaky, 1):
        outcomes_str = ", ".join(str(o) for o in result.outcomes_by_run)
        failed_runs_str = str(result.failed_runs)
        lines.append(f"  {i}. {result.nodeid}")
        lines.append(f"     失败轮次: {failed_runs_str}")
        lines.append(f"     outcome 序列: [{outcomes_str}]")
        if result.stdout_summary:
            summary = result.stdout_summary
            if len(summary) > 500:
                summary = summary[:500] + "..."
            lines.append(f"     stdout 摘要: {summary}")
        lines.append("")
    return "\n".join(lines)


def run_pytest_with_json_report(
    test_path: str,
    report_path: Path,
    parallel: int = 1,
    reruns: int = 0,
    lf_mode: bool = False,
    deselect: list[str] | None = None,
) -> tuple[int, Path]:
    """运行 pytest 并生成 json-report，返回 (returncode, report_path)。

    Args:
        test_path: pytest 测试路径
        report_path: json-report 输出路径
        parallel: 并行 worker 数（1 时不传 -n）
        reruns: 失败重试次数（0 时不传 --reruns）
        lf_mode: 是否仅复跑上次失败用例
        deselect: 需排除的 nodeid 列表（逐个透传为 --deselect）

    Returns:
        (returncode, report_path)
    """
    cmd: list[str] = [
        sys.executable,
        "-m",
        "pytest",
        test_path,
        "--json-report",
        "--json-report-file",
        str(report_path),
        "-q",
        "--tb=short",
        # 只比对 outcome/longrepr，不需要日志：pytest-json-report 会把原始 LogRecord 挂到
        # report 附加属性上（litellm 会给 record 写 object() 哨兵），xdist 序列化该 report
        # 时 worker 崩溃并导致 pytest 退出码 3，因此显式丢弃 log 记录。
        "--json-report-omit=log",
    ]
    if parallel > 1:
        cmd.extend(["-n", str(parallel)])
    if reruns > 0:
        cmd.extend(["--reruns", str(reruns)])
    for node_id in deselect or []:
        cmd.extend(["--deselect", node_id])
    if lf_mode:
        cmd.append("--lf")

    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    return result.returncode, report_path


_RETURNCODE_SUFFIX = ".rc"


def load_run_reports(workdir: Path, runs: int) -> tuple[list[dict[str, str]], list[Path], str | None]:
    """读取 workdir 中的 run_1..run_N 报告与退出码侧车，按运行模式的同一规则校验。

    分片并行时各 job 各自运行若干轮，汇总 job 无法拿到 pytest 子进程退出码，
    故每轮额外写 ``run_N.rc``；侧车缺失即视为无法判定（fail-closed），
    避免只凭报告文件把收集失败/中断冒充成有效轮次。

    Returns:
        (每轮 outcomes, 每轮报告路径, None)；校验失败时返回 ([], [], 原因)
    """
    runs_results: list[dict[str, str]] = []
    run_files: list[Path] = []
    for i in range(1, runs + 1):
        report_path = workdir / f"run_{i}.json"
        if not report_path.exists():
            return [], [], f"运行 {i} 缺少 json-report（{report_path}）"
        try:
            outcomes = parse_json_report(report_path)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return [], [], f"运行 {i} json-report 不可解析（{type(exc).__name__}: {exc}）"
        rc_path = report_path.with_suffix(_RETURNCODE_SUFFIX)
        try:
            returncode = int(rc_path.read_text(encoding="utf-8").strip())
        except OSError:
            # 缺失与不可读同属「拿不到退出码」，统一 fail-closed，避免以默认异常退出码冒充 flaky
            return [], [], f"运行 {i} 缺少退出码记录或不可读（{rc_path}）"
        except ValueError:
            return [], [], f"运行 {i} 退出码记录不可解析（{rc_path}）"
        invalid_reason = validate_run_result(returncode, outcomes)
        if invalid_reason is not None:
            return [], [], f"运行 {i} 无效：{invalid_reason}"
        runs_results.append(outcomes)
        run_files.append(report_path)
    return runs_results, run_files, None


def report_verdict(
    runs_results: list[dict[str, str]],
    run_files: list[Path],
    run_numbers: list[int],
    path: str,
) -> tuple[int, list[FlakyResult], str | None]:
    """对比多轮结果并输出报告。

    Args:
        run_numbers: 每轮对应的全局轮次号（分片运行为 run-offset+n，compare 为 1..N），
            用于报告中的失败轮次与 stdout 摘要，避免分片日志出现自相矛盾的编号。

    Returns:
        (退出码, flaky 列表, 无法判定的原因)
        退出码：0=无 flaky；1=有 flaky；2=无法判定（无有效运行或全部轮次一致失败）；
        原因仅在退出码为 2 时非 None（供 --summary-file 与自动建单引用）。
    """
    if not runs_results:
        print("✗ 无有效运行（--runs 必须大于 0）", file=sys.stderr)
        return 2, [], "无有效运行（--runs 必须大于 0）"

    flaky = identify_flaky_tests(runs_results)
    # identify_flaky_tests 的 failed_runs 是位置序号（1-based），转换为全局轮次号
    for result in flaky:
        result.failed_runs = [run_numbers[i - 1] for i in result.failed_runs]

    if not flaky:
        # 结果一致但存在失败用例 → 一致失败，不是「无 flaky」，必须 fail-closed
        consistent_failures = sorted(
            {nodeid for run in runs_results for nodeid, outcome in run.items() if outcome in _FAILED_OUTCOMES}
        )
        if consistent_failures:
            print(
                f"✗ {len(run_numbers)} 轮结果一致，但存在 {len(consistent_failures)} 个一致失败用例，无法判定为无 flaky",
                file=sys.stderr,
            )
            for nodeid in consistent_failures[:10]:
                print(f"    {nodeid}", file=sys.stderr)
            if len(consistent_failures) > 10:
                print(f"    ...（其余 {len(consistent_failures) - 10} 个省略）", file=sys.stderr)
            return (
                2,
                [],
                f"{len(run_numbers)} 轮结果一致，但存在 {len(consistent_failures)} 个一致失败用例",
            )

    # 补充 stdout 摘要（从失败轮的 report 提取 longrepr）
    for result in flaky:
        summaries: list[str] = []
        for run_number, run_result, report_path in zip(run_numbers, runs_results, run_files, strict=True):
            if (
                result.nodeid in run_result
                and run_result[result.nodeid] in ("failed", "error")
                and report_path.exists()
            ):
                try:
                    data = json.loads(report_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    # 摘要只是辅助信息，读不到时跳过，不影响已完成的 flaky 判定
                    continue
                for t in data.get("tests", []):
                    if t["nodeid"] == result.nodeid:
                        call = t.get("call", {})
                        longrepr = call.get("longrepr", "")
                        if longrepr:
                            summaries.append(f"run {run_number}: {longrepr}")
        result.stdout_summary = " | ".join(summaries)

    print(format_flaky_report(flaky, runs=len(run_numbers), path=path))
    return (1 if flaky else 0), flaky, None


def write_summary(path: Path, exit_code: int, flaky: list[FlakyResult], reason: str | None, runs: int) -> None:
    """写出结构化判定摘要（机器可读），供 CI 自动建单/追加评论消费。

    只落 ``nodeid`` 与失败轮次，不带 longrepr / stdout 摘要：Issue 正文不得包含
    原始日志（R9：日志可能含明文 Token / 个人信息），排障细节留在 run 日志与工件中。

    写失败不影响判定：退出码仍以 stdout/stderr 的判定结果为准，此处只留下告警，
    避免「摘要写不出来」被误读成「检出 flaky」（退出码 1）。
    """
    payload = {
        "exit_code": exit_code,
        "runs": runs,
        "reason": reason,
        "flaky": [{"nodeid": item.nodeid, "failed_runs": item.failed_runs} for item in flaky],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"✗ 无法写入摘要文件 {path}（不影响判定退出码）: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """主入口：解析参数、循环运行 pytest、识别 flaky、输出报告。

    Args:
        argv: 命令行参数（None 时用 sys.argv）

    Returns:
        退出码（0=无 flaky, 1=有 flaky, 2=无法判定：运行错误/无有效运行/一致失败）
    """
    parser = argparse.ArgumentParser(description="精确定位 flaky 测试")
    parser.add_argument("--path", default="tests/unit/", help="测试路径（默认 tests/unit/）")
    parser.add_argument("--runs", type=int, default=10, help="运行次数（默认 10；--compare 时为期望总轮数）")
    parser.add_argument("--parallel", type=int, default=1, help="并行 worker 数（默认 1）")
    parser.add_argument("--reruns", type=int, default=0, help="每轮内失败重试次数（默认 0）")
    parser.add_argument("--lf", action="store_true", help="仅复跑上次失败用例")
    parser.add_argument(
        "--workdir",
        default=None,
        help="临时报告目录（默认系统临时目录）",
    )
    parser.add_argument(
        "--deselect",
        action="append",
        default=[],
        metavar="NODEID",
        help="排除指定 nodeid（可重复指定），用于跳过成本高且不应每轮重复的慢测试",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="不运行 pytest，仅比较 --workdir 中已有的 run_*.json（分片并行后由汇总 job 使用）",
    )
    parser.add_argument(
        "--run-offset",
        type=int,
        default=0,
        help="轮次编号偏移（分片并行时各 job 用不同偏移，报告文件名 run_<offset+n>.json 不冲突）",
    )
    parser.add_argument(
        "--summary-file",
        default=None,
        metavar="PATH",
        help="额外写出结构化判定摘要 JSON（exit_code / reason / flaky[].nodeid），供 CI 自动建单使用",
    )
    args = parser.parse_args(argv)

    if args.workdir:
        workdir = Path(args.workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        temp_workdir = None
    else:
        # 自动创建的临时目录必须显式清理，避免每次运行残留 detect_flaky_* 目录
        temp_workdir = tempfile.TemporaryDirectory(prefix="detect_flaky_")
        workdir = Path(temp_workdir.name)

    if args.compare:
        runs_results, run_files, invalid_reason = load_run_reports(workdir, args.runs)
        if invalid_reason is not None:
            print(f"✗ {invalid_reason}", file=sys.stderr)
            if args.summary_file:
                write_summary(Path(args.summary_file), 2, [], invalid_reason, args.runs)
            if temp_workdir is not None:
                temp_workdir.cleanup()
            return 2
        exit_code, flaky, reason = report_verdict(
            runs_results, run_files, list(range(1, args.runs + 1)), path=args.path
        )
        if args.summary_file:
            write_summary(Path(args.summary_file), exit_code, flaky, reason, args.runs)
        if temp_workdir is not None:
            temp_workdir.cleanup()
        return exit_code

    runs_results: list[dict[str, str]] = []
    run_files: list[Path] = []
    run_numbers: list[int] = []

    for i in range(args.runs):
        run_number = args.run_offset + i + 1
        if args.run_offset:
            print(f"运行 {run_number}（本分片第 {i + 1}/{args.runs} 轮）...", flush=True)
        else:
            print(f"运行 {run_number}/{args.runs}...", flush=True)
        report_path = workdir / f"run_{run_number}.json"
        # 复用已存在的 --workdir 时，上一轮遗留的同名报告会让「文件存在」不再等价于
        # 「本轮刚生成」：先删除目标文件与退出码侧车，使后续存在性检查只读取本轮结果。
        # 只清理本次目标路径，不动 --workdir 下用户的其他文件。
        report_path.unlink(missing_ok=True)
        report_path.with_suffix(_RETURNCODE_SUFFIX).unlink(missing_ok=True)
        returncode, _ = run_pytest_with_json_report(
            test_path=args.path,
            report_path=report_path,
            parallel=args.parallel,
            reruns=args.reruns,
            lf_mode=args.lf,
            deselect=args.deselect,
        )
        if not report_path.exists():
            print(f"  ✗ 运行 {run_number} 未生成 json-report", file=sys.stderr)
            if args.summary_file:
                write_summary(Path(args.summary_file), 2, [], f"运行 {run_number} 未生成 json-report", args.runs)
            if temp_workdir is not None:
                temp_workdir.cleanup()
            return 2
        try:
            outcomes = parse_json_report(report_path)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            invalid_reason = f"json-report 不可解析（{type(exc).__name__}: {exc}）"
        else:
            invalid_reason = validate_run_result(returncode, outcomes)
        if invalid_reason is not None:
            # 无效轮次不能参与 flaky 判定，否则空报告/收集失败会以退出码 0 冒充「无 flaky」
            print(f"  ✗ 运行 {run_number} 无效：{invalid_reason}", file=sys.stderr)
            if args.summary_file:
                write_summary(Path(args.summary_file), 2, [], f"运行 {run_number} 无效：{invalid_reason}", args.runs)
            if temp_workdir is not None:
                temp_workdir.cleanup()
            return 2
        # 记录退出码：分片并行时汇总 job 只能拿到报告文件，需据此复核报告与退出码一致。
        report_path.with_suffix(_RETURNCODE_SUFFIX).write_text(str(returncode), encoding="utf-8")
        runs_results.append(outcomes)
        run_files.append(report_path)
        run_numbers.append(run_number)
        print(f"  returncode={returncode}, collected={len(outcomes)}", flush=True)

    exit_code, flaky, reason = report_verdict(runs_results, run_files, run_numbers, path=args.path)
    if args.summary_file:
        write_summary(Path(args.summary_file), exit_code, flaky, reason, args.runs)
    if temp_workdir is not None:
        temp_workdir.cleanup()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
