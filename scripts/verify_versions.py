"""Verify version consistency across project files.

Checks:
1. pyright version consistency across pyproject.toml / requirements-dev.txt / ci_cd.yml / package.json
2. .release-please-manifest.json version matches pyproject.toml version
3. Repo URL consistency (no stale louis2sin/AStockScreener in docs)
4. SECURITY.md 支持策略结构：要求 `## Supported Versions` 章节存在，且不得重新引入
   版本字面量表格行（精确 / 通配均禁止；ADR-0017 Errata 2026-11-24）。
5. No empty markdown links ]() in README.md
6. CLAUDE.md reference-style pointers (见 `xxx.py`) target existing files
7. Flet 四包（flet / flet-desktop / flet-charts / flet-code-editor）
   版本一致性；并校验 dev 依赖 ``flet-mcp==X`` 与 flet 主包同版本（api.json 按版本生成，
   须锁步对齐，CLAUDE.md §1.10）
8. Sidecar 版本一致性：Cargo.toml [package].version / pyproject.toml [tool.qtrading.sidecar] /
   src/protocol.rs PROTOCOL_VERSION 三方对齐（pg_plan §15.5 AI-12）；
   可选 ``--check-sidecar-binary`` 启用四方校验（调用 sidecar version --json）。
9. 发行 tag 数值门（D22-001）：``--release-tag <tag>`` 时只执行本项——原始 tag 必须是严格
   ``v<major>.<minor>.<patch>``（拒绝前导零 / 预发布 / 构建元数据 / 缺 ``v`` 前缀），去 ``v``
   后同时等于 pyproject.toml [project].version 与 .release-please-manifest.json 的 ``.`` 值。
   该模式仅用标准库（不依赖 docs_markdown：缺失时模块属性置 None，仅实际执行文档检查时
   显式失败），供发行流水线在编译与 Release 创建前独立校验
   tag 数值；不检查远端 tag 指针（commit 归属由 release-windows 的 tag lock 负责），
   不得以「远端 tag 指向本提交」替代数值检查。
10. PostgreSQL 版本单一权威（版本字面量收敛）：pyproject.toml
    [tool.qtrading.sidecar].postgresql_version 为唯一手改点；.cargo/config.toml
    POSTGRESQL_VERSION 必须由其生成（--fix 同步）；CI service 镜像只写大版本
    ``postgres:<major>``（该字段不支持表达式）；目标文档不得出现补丁版本字面量。
11. 本机已安装版本 vs pyproject.toml ``==`` 精确锁定（``--check-installed`` 启用，
    默认关闭）：委托 check_env_pins 单一实现，与 tests/conftest.py 的 pytest 会话前置
    共用同一解析/比对函数。默认关闭的原因：pre-commit 的 verify-versions 运行在隔离
    hook 环境，其已安装版本与本机开发环境无关，默认启用会必红。

（原 installer.iss 检查 / 原 AGENTS.md「对应版本」检查 / 原 harness.toml [project].version 检查
已随「版本字面量收敛」移除：版本唯一正本为 pyproject.toml [project].version，文档与工具配置
不再携带产品版本字面量，故无副本可校验。installer.iss 的本地兜底默认值改为 0.0.0-local，
发布构建始终经 ``/DMyAppVersion`` 注入 tag 版本。）

D5（检视 §5.1 职责表）：文档引用检查（Check 5 / Check 6）委托 docs_markdown 统一解析
视图，不再维护第二套文档解析；产品/依赖/Flet/sidecar 版本职责保留在本脚本，SECURITY.md
仅保留仓库 URL 一致性与支持策略结构检查。

Usage: python scripts/verify_versions.py [--check-sidecar-binary <path>] [--check-installed]
       python scripts/verify_versions.py --release-tag <tag>
"""

import importlib
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent

# 文档解析视图（D5：与 check_docs_consistency 共用唯一解析实现，检视 §5.1）。
# 保留模块级属性 docs_markdown（tests/docs 通过 monkeypatch 该属性证明委托唯一解析）。
# ``--release-tag`` 发行门禁须在仅含标准库的环境（无 requirements-docs 依赖）独立运行，
# 故导入失败时置 None，由真正执行文档检查的路径显式失败（不静默降级为第二套解析）——
# verify-versions hook 环境须含 markdown-it-py（pre-commit additional_dependencies 由
# docs 组条目提供）。
try:
    docs_markdown: ModuleType | None = importlib.import_module("docs_markdown")
except ImportError:  # pragma: no cover - 发行门禁环境无 docs 依赖
    docs_markdown = None

# 环境漂移守卫（env-pin-guard）的解析/比对实现，与 tests/conftest.py 的 pytest 会话前置
# 共用同一份函数（禁止维护第二套 pin 解析）。与 docs_markdown 同样可选导入：--release-tag
# 等仅用标准库的路径不受影响，真正执行 --check-installed 时才显式失败。
try:
    env_pins: ModuleType | None = importlib.import_module("check_env_pins")
except ImportError:  # pragma: no cover - 非仓库布局（scripts/ 不在 sys.path）
    env_pins = None

PYPROJECT_PATH = ROOT / "pyproject.toml"
REQUIREMENTS_DEV_PATH = ROOT / "requirements-dev.txt"
PACKAGE_JSON_PATH = ROOT / "package.json"
RELEASE_MANIFEST_PATH = ROOT / ".release-please-manifest.json"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci_cd.yml"
README_PATH = ROOT / "README.md"
CONTRIBUTING_PATH = ROOT / "CONTRIBUTING.md"
SECURITY_PATH = ROOT / "SECURITY.md"
CLAUDE_PATH = ROOT / "CLAUDE.md"
SIDECAR_CARGO_PATH = ROOT / "sidecars" / "qtrading-pg-sidecar" / "Cargo.toml"
SIDECAR_PROTOCOL_PATH = ROOT / "sidecars" / "qtrading-pg-sidecar" / "src" / "protocol.rs"
# .cargo/config.toml 的 POSTGRESQL_VERSION 为 pyproject 单一权威的生成镜像（Check 10）
CARGO_CONFIG_PATH = ROOT / "sidecars" / "qtrading-pg-sidecar" / ".cargo" / "config.toml"
FLET_NIGHTLY_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "flet-nightly.yml"

STALE_REPO_URL = "louis2sin/AStockScreener"
EXPECTED_REPO_URL = "shi00/qTrading"

# SECURITY.md 支持策略（ADR-0017 Errata 2026-11-24）：章节必须存在，且不得重新引入
# 版本字面量表格行（精确版本或 `< major.minor` / `major.minor.x` 通配形态均禁止）。
_SECURITY_SUPPORTED_HEADING_RE = re.compile(r"^##\s+Supported Versions\s*$", re.MULTILINE)
# 表格首列版本形态：可带 `< ` 前缀；调用侧先剥离 `v` 前缀与反引号/粗体装饰，
# 故预发布后缀（`-rc.1`）与 `(latest)` 说明等尾部内容不参与匹配。
_SECURITY_VERSION_CELL_RE = re.compile(r"^(?:<\s*)?\d+\.\d+(?:\.\d+)?(?:\.x)?\b")


def _security_table_first_cell(line: str) -> str | None:
    """返回 Markdown 表格行首列原文；非表格行返回 None（允许省略前导 `|`）。"""
    stripped = line.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    return stripped.split("|", 1)[0].strip()


# sidecar version --json 调用超时（秒），与 generate_sidecar_manifest.py 对齐
SIDECAR_VERSION_TIMEOUT_S = 10

# 受支持的发行 tag 形式（release-please include-v-in-tag: true）：严格 semver，无前导零，
# 不接受预发布 / 构建元数据——这些形式无法与 [project].version 的 PVP 版本直接相等比较。
SUPPORTED_RELEASE_TAG_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _load_docs_markdown() -> ModuleType:
    """返回共享文档解析视图（D5：与 check_docs_consistency 共用唯一解析实现，检视 §5.1）。

    ``--release-tag`` 发行门禁须在仅含标准库的环境独立运行，故导入失败时模块属性置 None
    而不在此处中断；真正执行文档检查时显式失败（不静默降级为第二套解析）。
    """
    if docs_markdown is None:
        raise SystemExit(
            "verify_versions.py 需要文档解析依赖 docs_markdown（markdown-it-py）；"
            "请安装 docs 依赖组（requirements-docs.txt）"
        )
    return docs_markdown


def get_pyproject_version() -> str:
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    return cfg["project"]["version"]


def get_package_json_pyright_version() -> str:
    with open(PACKAGE_JSON_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return data["devDependencies"]["pyright"]


def get_ci_pyright_version() -> str:
    content = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    # CI 以 `uv pip install --system pyright==X` 安装（复用 uv 缓存）；兼容裸 `pip install` 形式。
    # P2-4 起 pyright 安装行收进 setup-python-uv 复合 action 的 `extras` 输入（独立行
    # `pyright==X`，逐行 `uv pip install --system <line>` 执行），故同时接受该独立行形态。
    m = re.search(r"pip install(?: --system)? pyright==(\S+)", content) or re.search(
        r"^\s*pyright==(\S+)\s*$", content, re.MULTILINE
    )
    if not m:
        raise ValueError(f"Could not find pyright version in {CI_WORKFLOW_PATH}")
    return m.group(1)


def get_pyproject_pyright_version() -> str:
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    dev_deps = cfg["project"]["optional-dependencies"]["dev"]
    for entry in dev_deps:
        if entry.startswith("pyright"):
            m = re.search(r"pyright(?:==|>=)(\S+)", entry)
            if m:
                return m.group(1)
    raise ValueError(f"Could not find pyright constraint in {PYPROJECT_PATH} [project.optional-dependencies.dev]")


def get_requirements_dev_pyright_version() -> str:
    content = REQUIREMENTS_DEV_PATH.read_text(encoding="utf-8")
    for line in content.splitlines():
        if line.startswith("pyright=="):
            return line.split("==", 1)[1].strip()
    raise ValueError(f"Could not find pyright==X.Y.Z line in {REQUIREMENTS_DEV_PATH}")


def get_release_manifest_version() -> str:
    with open(RELEASE_MANIFEST_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return data["."]


def update_release_manifest_version(new_ver: str) -> None:
    with open(RELEASE_MANIFEST_PATH, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or "." not in data:
        raise ValueError(f"Invalid manifest structure in {RELEASE_MANIFEST_PATH}: key '.' not found")
    data["."] = new_ver
    with open(RELEASE_MANIFEST_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def check_repo_url_consistency() -> list[str]:
    """Check 3: No stale repo URL in docs."""
    errors = []
    for doc_path in [README_PATH, CONTRIBUTING_PATH, SECURITY_PATH]:
        if not doc_path.exists():
            # F17/§5.1：必需正文缺失须显式失败，不得静默跳过装通过（fail-closed）
            errors.append(f"必需正文缺失: {doc_path} 不存在，仓库 URL 一致性检查无法执行（fail-closed）")
            continue
        content = doc_path.read_text(encoding="utf-8")
        if STALE_REPO_URL in content:
            errors.append(f"{doc_path.name} contains stale repo URL '{STALE_REPO_URL}', expected '{EXPECTED_REPO_URL}'")
    return errors


def check_security_policy() -> list[str]:
    """Check 4: SECURITY.md 支持策略结构（ADR-0017 Errata 2026-11-24）。

    支持版本不再登记为版本字面量：要求 ``## Supported Versions`` 章节存在，且不得重新
    引入表格行形式的版本号（精确 / 通配均禁止）。章节缺失或通配表回归即显式失败；
    正文缺失 fail-closed（F17/§5.1）。
    """
    if not SECURITY_PATH.exists():
        return [f"必需正文缺失: {SECURITY_PATH} 不存在，安全支持策略检查无法执行（fail-closed）"]
    content = SECURITY_PATH.read_text(encoding="utf-8")
    errors = []
    if not _SECURITY_SUPPORTED_HEADING_RE.search(content):
        errors.append("SECURITY.md 缺少 '## Supported Versions' 章节；安全支持策略必须显式声明")
    for lineno, line in enumerate(content.splitlines(), start=1):
        cell = _security_table_first_cell(line)
        if cell is None:
            continue
        normalized = cell.replace("`", "").replace("*", "").strip()
        if normalized[:1].lower() == "v" and normalized[1:2].isdigit():
            normalized = normalized[1:]
        if _SECURITY_VERSION_CELL_RE.match(normalized):
            errors.append(
                f"SECURITY.md:{lineno} 重新引入版本字面量表格行；支持版本须为策略表述（ADR-0017 Errata 2026-11-24）"
            )
    return errors


def check_empty_markdown_links() -> list[str]:
    """Check 5: No empty markdown links ]() in README.md（D5：经共享解析视图判定）。

    空链接 ``[text]()` ``在 CommonMark 下解析为 target 为空的 link token，
    经 docs_markdown 视图 links 提取（代码块/行内代码内的示例文本天然排除，
    替代旧行级子串扫描的第二套解析）。
    """
    errors = []
    if not README_PATH.exists():
        # D5/F22：README.md 为必需正文，缺失显式失败——不得静默跳过装通过（F17 失踪输入空转）。
        errors.append(f"必需正文缺失: {README_PATH} 不存在，空链接检查无法执行（fail-closed）")
        return errors
    view = _load_docs_markdown().load_document_view(README_PATH)
    for link in view.links:
        if link.target.strip() == "":
            errors.append(f"README.md:{link.line} contains empty markdown link ']()'")
    return errors


def check_claude_references() -> list[str]:
    """Check 6: CLAUDE.md reference-style pointers target existing files（D5：经共享解析视图判定）。

    反引号代码 span 经解析视图 code_spans 提取（替代旧行级正则的第二套解析）。
    仅校验指向代码文件的引用；§/章节类引用跳过。
    """
    errors = []
    if not CLAUDE_PATH.exists():
        # D5/F22：CLAUDE.md 为必需正文，缺失显式失败——不得静默跳过装通过（F17 失踪输入空转）。
        errors.append(f"必需正文缺失: {CLAUDE_PATH} 不存在，引用检查无法执行（fail-closed）")
        return errors
    view = _load_docs_markdown().load_document_view(CLAUDE_PATH)
    for span in view.code_spans:
        ref = span.text
        # Skip non-file references (e.g., section references like §4.1)
        if ref.startswith("§") or not (
            ref.endswith(".py") or ref.endswith(".yml") or ref.endswith(".yaml") or ref.endswith(".json")
        ):
            continue
        # 命令形态（含空白，如 `python scripts/check_redlines.py`）不是路径引用，跳过；
        # 路径引用为无空白的路径/文件名形态（与旧「见 `xxx.py`」语义等价的 token 判定）。
        if not ref or any(ch.isspace() for ch in ref):
            continue
        # Try as full path from root first
        target = ROOT / ref
        if target.exists():
            continue
        # Try as filename (search recursively)
        matches = list(ROOT.rglob(ref))
        if not matches:
            errors.append(f"CLAUDE.md references '{ref}' but file does not exist")
    return errors


def check_flet_version_consistency() -> list[str]:
    """Check 7: Flet 四包版本一致 + flet-mcp 与 flet 主包锁步对齐。

    pyproject.toml [project.dependencies] 中四包格式为 "flet==X.Y.Z" 等（行尾允许注释）。
    四包必须锁定同一版本（flet-charts 自 V1 拆包、flet-code-editor 为编辑器控件包，
    均须与 flet 主包同步升级）。flet-datatable2 自 Flet 1.2 起弃用并已移除
    （滚动表格引擎并入核心 ``ft.DataTable``）。
    另校验 [project.optional-dependencies].dev 中的 ``flet-mcp==X``：flet-mcp 的 api.json
    按 flet 版本生成，版本不一致时 ``get_api`` 结论不具权威性（CLAUDE.md §1.10）。
    """
    errors: list[str] = []
    packages = ("flet", "flet-desktop", "flet-charts", "flet-code-editor")
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    deps = cfg.get("project", {}).get("dependencies", [])
    versions: dict[str, str] = {}
    for entry in deps:
        # 行尾注释（如 "flet-charts==X.Y.Z",  # ...）不参与版本串匹配
        spec = str(entry).split("#", 1)[0].strip()
        for pkg in packages:
            m = re.match(rf"^{re.escape(pkg)}==(\S+)$", spec)
            if m:
                versions[pkg] = m.group(1)
    missing = [pkg for pkg in packages if pkg not in versions]
    if missing:
        errors.append(f"pyproject.toml missing flet packages: {', '.join(missing)}")
        return errors
    unique = set(versions.values())
    if len(unique) > 1:
        details = ", ".join(f"{pkg}={ver}" for pkg, ver in versions.items())
        errors.append(f"flet version mismatch: {details}")

    # dev 依赖 flet-mcp 必须与 flet 主包同版本（api.json 版本特定）
    dev_deps = cfg.get("project", {}).get("optional-dependencies", {}).get("dev", [])
    flet_mcp_ver: str | None = None
    for entry in dev_deps:
        spec = str(entry).split("#", 1)[0].strip()
        m = re.match(r"^flet-mcp==(\S+)$", spec)
        if m:
            flet_mcp_ver = m.group(1)
            break
    if flet_mcp_ver is None:
        errors.append("pyproject.toml [project.optional-dependencies].dev missing 'flet-mcp==<version>' pin")
    elif flet_mcp_ver != versions["flet"]:
        errors.append(f"flet-mcp version mismatch: dev flet-mcp={flet_mcp_ver} != flet={versions['flet']}")
    return errors


def get_sidecar_cargo_version() -> str:
    """读取 sidecars/qtrading-pg-sidecar/Cargo.toml [package].version。"""
    with open(SIDECAR_CARGO_PATH, "rb") as f:
        cfg = tomllib.load(f)
    return cfg["package"]["version"]


def get_pyproject_sidecar_config() -> object:
    """读取 pyproject.toml [tool.qtrading.sidecar] 配置节。

    返回配置节的原始值（合法形态为 TOML table，即 dict）。缺失时抛 KeyError，
    由调用方捕获转为 errors；非 table / 必需字段缺失或空串的结构校验由
    check_sidecar_version_consistency 的源码 schema 门（VV-02）负责，本 helper
    不编造默认值（与 query_sidecar_version_json 返回 object 的契约一致）。
    """
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    return cfg["tool"]["qtrading"]["sidecar"]


def get_sidecar_protocol_version() -> str:
    """读取 src/protocol.rs 中 ``pub const PROTOCOL_VERSION: &str = "..."`` 常量值。"""
    content = SIDECAR_PROTOCOL_PATH.read_text(encoding="utf-8")
    m = re.search(r'pub\s+const\s+PROTOCOL_VERSION\s*:\s*&str\s*=\s*"([^"]+)"', content)
    if not m:
        raise ValueError(f"Could not find PROTOCOL_VERSION const in {SIDECAR_PROTOCOL_PATH}")
    return m.group(1)


def query_sidecar_version_json(sidecar_binary: Path) -> object:
    """调用 ``sidecar version --json`` 获取构建元数据。

    返回 sidecar 输出经 ``json.loads`` 解析的任意 JSON 值（object）。合法工件应为
    dict（schema qtrading.embedded_postgres.version.v1），但损坏/旧协议工件可能输出
    其他形态，调用方须先做 payload 结构校验（VV-01），再提取版本字段。
    用于 --check-sidecar-binary 启用的四方校验。
    """
    if not sidecar_binary.exists():
        raise FileNotFoundError(f"sidecar binary not found: {sidecar_binary}")
    try:
        proc = subprocess.run(
            [str(sidecar_binary), "version", "--json"],
            capture_output=True,
            text=True,
            timeout=SIDECAR_VERSION_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"sidecar version --json timed out after {SIDECAR_VERSION_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"sidecar version --json exited {proc.returncode}; stderr={proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"sidecar version --json produced non-JSON stdout: {proc.stdout!r}") from exc


def check_sidecar_version_consistency(sidecar_binary: Path | None = None) -> list[str]:
    """Check 8: sidecar 版本一致性（pg_plan §15.5 AI-12 三方/四方校验）。

    默认三方校验（不调用 binary）：
    - Cargo.toml [package].version == pyproject.toml [tool.qtrading.sidecar] version
    - protocol.rs PROTOCOL_VERSION == pyproject.toml [tool.qtrading.sidecar] protocol_version
    - pyproject.toml [tool.qtrading.sidecar] postgresql_version 属于 16-19 系列（正则 `1[6-9]` 前缀匹配，pg_plan §15.2）
    - pyproject.toml [tool.qtrading.sidecar] crate_version == Cargo.toml [dependencies] postgresql_embedded version

    当 ``sidecar_binary`` 非空时启用四方校验，额外检查：
    - sidecar version --json 的 sidecar_version 与上述一致
    - sidecar version --json 的 protocol_version 与上述一致
    - sidecar version --json 的 postgres_version 与上述一致
    - sidecar version --json 的 postgresql_embedded_version 与上述一致

    四方校验前先做 payload schema 门（VV-01）：version --json 输出必须是 dict，
    且四个版本字段均为非空字符串；缺失/空/错型逐字段记 error 并短路（缺失不等于
    相等，不完整/旧协议工件不得静默绕过版本证明，须重建 binary）。

    三方校验前先做源码 schema 门（VV-02）：[tool.qtrading.sidecar] 必须是 table，
    且 version / protocol_version / postgresql_version / crate_version 四个必需
    字段均为非空字符串；缺失/空/错型逐字段记 error 并短路（.get(key, "") 的空串
    会静默跳过对应校验），禁止自动猜测或编造默认版本。
    """
    errors: list[str] = []

    # Cargo.toml / protocol.rs 可能不存在（仓库未含 sidecar 源码时）
    if not SIDECAR_CARGO_PATH.exists():
        errors.append(f"sidecar Cargo.toml not found: {SIDECAR_CARGO_PATH}")
        return errors
    if not SIDECAR_PROTOCOL_PATH.exists():
        errors.append(f"sidecar protocol.rs not found: {SIDECAR_PROTOCOL_PATH}")
        return errors

    try:
        cargo_ver = get_sidecar_cargo_version()
    except (KeyError, ValueError) as exc:
        errors.append(f"failed to read Cargo.toml [package].version: {exc}")
        return errors

    try:
        pyproject_sidecar = get_pyproject_sidecar_config()
    except KeyError as exc:
        errors.append(f"pyproject.toml [tool.qtrading.sidecar] missing key: {exc}")
        return errors

    # VV-02 源码 schema 门：sidecar 配置节必须是 table，且四个版本字段均为非空
    # 字符串（缺失/空串不等于相等；缺失时 .get(key, "") 会静默跳过对应校验，
    # 故逐字段显式记 error 并短路，不编造默认值）。
    if not isinstance(pyproject_sidecar, dict):
        errors.append(
            f"pyproject.toml [tool.qtrading.sidecar] must be a table (dict), "
            f"got {type(pyproject_sidecar).__name__}: {pyproject_sidecar!r}"
        )
        return errors
    source_schema_invalid = False
    for field in ("version", "protocol_version", "postgresql_version", "crate_version"):
        value = pyproject_sidecar.get(field)
        if not isinstance(value, str) or not value:
            errors.append(
                f"pyproject.toml [tool.qtrading.sidecar] field '{field}' missing or not "
                f"a non-empty string (got {value!r} of type {type(value).__name__})"
            )
            source_schema_invalid = True
    if source_schema_invalid:
        return errors

    pyproject_ver = pyproject_sidecar.get("version", "")
    pyproject_protocol = pyproject_sidecar.get("protocol_version", "")
    pyproject_pg_ver = pyproject_sidecar.get("postgresql_version", "")
    pyproject_crate_ver = pyproject_sidecar.get("crate_version", "")

    # 8a: Cargo.toml [package].version == pyproject.toml [tool.qtrading.sidecar] version
    if cargo_ver != pyproject_ver:
        errors.append(
            f"sidecar version mismatch: Cargo.toml [package].version '{cargo_ver}' != "
            f"pyproject.toml [tool.qtrading.sidecar] version '{pyproject_ver}'"
        )

    # 8b: protocol.rs PROTOCOL_VERSION == pyproject.toml [tool.qtrading.sidecar] protocol_version
    try:
        protocol_ver = get_sidecar_protocol_version()
    except ValueError as exc:
        errors.append(f"failed to read protocol.rs PROTOCOL_VERSION: {exc}")
        protocol_ver = ""
    if protocol_ver and protocol_ver != pyproject_protocol:
        errors.append(
            f"sidecar protocol_version mismatch: protocol.rs PROTOCOL_VERSION '{protocol_ver}' != "
            f"pyproject.toml [tool.qtrading.sidecar] protocol_version '{pyproject_protocol}'"
        )

    # 8c: postgresql_version 固定 16 系列（pg_plan §15.2，支持 16-19 系列）
    if pyproject_pg_ver and not re.match(r"1[6-9]\.", pyproject_pg_ver):
        errors.append(f"sidecar postgresql_version '{pyproject_pg_ver}' not in 16-19.x series (pg_plan §15.2)")

    # 8d: crate_version 与 Cargo.toml [dependencies] postgresql_embedded 版本对齐
    # （VV-02：依赖缺失/简写导致不可解析时显式报错，不再静默跳过比对；
    # 记 error 后继续后续校验，四方比较仍可与 pyproject 侧执行）
    cargo_crate_ver = _get_cargo_postgresql_embedded_version()
    if not cargo_crate_ver:
        errors.append(
            f"Cargo.toml postgresql_embedded dependency version is missing or unparseable (path: {SIDECAR_CARGO_PATH})"
        )
    elif cargo_crate_ver != pyproject_crate_ver:
        errors.append(
            f"sidecar crate_version mismatch: Cargo.toml postgresql_embedded '{cargo_crate_ver}' != "
            f"pyproject.toml [tool.qtrading.sidecar] crate_version '{pyproject_crate_ver}'"
        )

    # 可选四方校验
    if sidecar_binary is not None:
        try:
            version_json = query_sidecar_version_json(sidecar_binary)
        except (RuntimeError, FileNotFoundError) as exc:
            errors.append(f"--check-sidecar-binary failed: {exc}")
            return errors
        # VV-01 payload schema 门：缺失/空/错型不等于相等，不完整或旧协议工件不得
        # 静默绕过版本证明（须重建 binary，而非自动填当前版本）。
        if not isinstance(version_json, dict):
            payload_repr = repr(version_json)
            if len(payload_repr) > 200:
                payload_repr = payload_repr[:200] + "...(truncated)"
            errors.append(
                f"sidecar version --json returned non-dict JSON payload "
                f"(expected version object, got {type(version_json).__name__}): {payload_repr}"
            )
            return errors
        schema_invalid = False
        for field in ("sidecar_version", "protocol_version", "postgres_version", "postgresql_embedded_version"):
            value = version_json.get(field)
            if not isinstance(value, str) or not value:
                errors.append(
                    f"sidecar version --json field '{field}' missing or not a non-empty string "
                    f"(got {value!r} of type {type(value).__name__}); "
                    "binary artifact incomplete or outdated, rebuild required"
                )
                schema_invalid = True
        if schema_invalid:
            return errors
        binary_sidecar_ver = version_json["sidecar_version"]
        binary_protocol_ver = version_json["protocol_version"]
        binary_pg_ver = version_json["postgres_version"]
        binary_crate_ver = version_json["postgresql_embedded_version"]
        if binary_sidecar_ver != cargo_ver:
            errors.append(f"sidecar binary sidecar_version '{binary_sidecar_ver}' != Cargo.toml version '{cargo_ver}'")
        if binary_protocol_ver != pyproject_protocol:
            errors.append(
                f"sidecar binary protocol_version '{binary_protocol_ver}' != "
                f"pyproject.toml protocol_version '{pyproject_protocol}'"
            )
        if binary_pg_ver != pyproject_pg_ver:
            errors.append(
                f"sidecar binary postgres_version '{binary_pg_ver}' != "
                f"pyproject.toml postgresql_version '{pyproject_pg_ver}'"
            )
        if binary_crate_ver != pyproject_crate_ver:
            errors.append(
                f"sidecar binary postgresql_embedded_version '{binary_crate_ver}' != "
                f"pyproject.toml crate_version '{pyproject_crate_ver}'"
            )

    return errors


def _get_cargo_postgresql_embedded_version() -> str:
    """读取 Cargo.toml [dependencies] postgresql_embedded 的版本（剥离 ``=`` pin 前缀）。

    格式形如 ``postgresql_embedded = { version = "=0.21.0", ... }``，返回 ``0.21.0``。
    解析失败返回空字符串（不阻塞主流程，由 check 函数报告不一致或缺失）。
    """
    try:
        with open(SIDECAR_CARGO_PATH, "rb") as f:
            cfg = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    dep = cfg.get("dependencies", {}).get("postgresql_embedded")
    if not isinstance(dep, dict):
        return ""
    raw = str(dep.get("version", ""))
    return raw.lstrip("=").strip()


def get_cargo_config_pg_version(path: Path | None = None) -> str:
    """读取 .cargo/config.toml [env].POSTGRESQL_VERSION（剥离 ``=`` pin 前缀）。

    该值是 pyproject.toml [tool.qtrading.sidecar].postgresql_version 的生成镜像，
    缺失/空串/错型时显式失败（缺失不等于相等，不得静默跳过）。
    """
    target = path if path is not None else CARGO_CONFIG_PATH
    with open(target, "rb") as f:
        cfg = tomllib.load(f)
    raw = cfg.get("env", {}).get("POSTGRESQL_VERSION")
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{target} [env].POSTGRESQL_VERSION missing or not a non-empty string (got {raw!r})")
    return raw.lstrip("=").strip()


def sync_cargo_config_pg_version(authority: str, path: Path | None = None) -> bool:
    """把 .cargo/config.toml 的 POSTGRESQL_VERSION 重写为权威值（``=<version>``）。

    返回是否发生改动；未找到该行时抛 ValueError（不追加、不猜测）。
    """
    target = path if path is not None else CARGO_CONFIG_PATH
    content = target.read_text(encoding="utf-8")
    pattern = re.compile(r"(?m)^POSTGRESQL_VERSION\s*=\s*\"[^\"]*\"")
    if not pattern.search(content):
        raise ValueError(f"{target} 中未找到 POSTGRESQL_VERSION 行，无法同步")
    updated = pattern.sub(f'POSTGRESQL_VERSION = "={authority}"', content, count=1)
    if updated == content:
        return False
    target.write_text(updated, encoding="utf-8")
    return True


def _pg_version_doc_paths() -> tuple[Path, ...]:
    """Check 10c 扫描的文档集合（历史记录类文档如 SECURITY.md / debt 不在此列）。"""
    return (
        README_PATH,
        CONTRIBUTING_PATH,
        ROOT / "docs" / "guides" / "testing.md",
        *sorted((ROOT / "man").glob("*.md")),
    )


def check_postgresql_single_source(
    *,
    cargo_config_path: Path | None = None,
    ci_workflow_paths: tuple[Path, ...] | None = None,
    doc_paths: tuple[Path, ...] | None = None,
) -> list[str]:
    """Check 10: PostgreSQL 版本单一权威（版本字面量收敛，ADR-0017 同类）。

    - pyproject.toml [tool.qtrading.sidecar].postgresql_version 为唯一手改点；
    - .cargo/config.toml POSTGRESQL_VERSION 必须等于该权威（生成镜像）；
    - CI service 镜像必须写浮动大版本 ``postgres:<major>``，禁止次/补丁版本
      （``services.<id>.image`` 不支持表达式，工作流内无法引用变量）；
    - 目标文档不得出现 ``PostgreSQL <major>.x.y`` 补丁版本字面量。
    """
    errors: list[str] = []
    try:
        sidecar_cfg = get_pyproject_sidecar_config()
    except (KeyError, OSError, tomllib.TOMLDecodeError) as exc:
        return [f"无法读取 pyproject.toml [tool.qtrading.sidecar].postgresql_version: {exc}"]
    if not isinstance(sidecar_cfg, dict):
        return ["pyproject.toml [tool.qtrading.sidecar] 必须为 TOML table（dict）"]
    authority = sidecar_cfg.get("postgresql_version")
    if not isinstance(authority, str) or not authority:
        return ["pyproject.toml [tool.qtrading.sidecar].postgresql_version 必须为非空字符串"]

    # 10a: cargo config 生成镜像 == 权威
    try:
        cargo_ver = get_cargo_config_pg_version(cargo_config_path)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        errors.append(f"无法读取 .cargo/config.toml 的 POSTGRESQL_VERSION: {exc}")
    else:
        if cargo_ver != authority:
            errors.append(
                f".cargo/config.toml POSTGRESQL_VERSION '{cargo_ver}' != "
                f"pyproject.toml postgresql_version '{authority}'；"
                "运行 `python scripts/verify_versions.py --fix` 同步"
            )

    major = authority.split(".", 1)[0]

    # 10b: CI service 镜像浮动大版本且与权威一致
    workflows = ci_workflow_paths if ci_workflow_paths is not None else (CI_WORKFLOW_PATH, FLET_NIGHTLY_WORKFLOW_PATH)
    for wf in workflows:
        if not wf.exists():
            errors.append(f"CI 工作流不存在: {wf}（fail-closed）")
            continue
        for lineno, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), start=1):
            m = re.match(r"\s*image:\s*postgres:(\S+)\s*$", line)
            if not m:
                continue
            tag = m.group(1)
            if tag != major:
                errors.append(
                    f"{wf.name}:{lineno} postgres 镜像 tag '{tag}' 应浮动次版本（postgres:{major}），"
                    "避免每次次版本安全升级改多处 CI"
                )

    # 10c: 文档禁止补丁版本字面量
    literal_re = re.compile(rf"PostgreSQL\s+{re.escape(major)}\.\d+\.\d+")
    for doc in doc_paths if doc_paths is not None else _pg_version_doc_paths():
        if not doc.exists():
            errors.append(f"文档不存在: {doc}（fail-closed）")
            continue
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), start=1):
            if literal_re.search(line):
                errors.append(
                    f"{doc.name}:{lineno} 出现 PostgreSQL 补丁版本字面量；"
                    f"请改为 PostgreSQL {major}+ 或引用 pyproject.toml 单一权威"
                )
    return errors


def check_installed_dependency_versions(
    pyproject_path: Path | None = None,
    *,
    version_of: Callable[[str], str | None] | None = None,
) -> list[str]:
    """Check 11: 本机已安装版本 vs pyproject.toml ``==`` 精确锁定（``--check-installed``）。

    版本落后/偏离时的现场症状不是「版本错误」，而是一批晦涩的 ImportError / TypeError
    （新 API 符号在旧版本里不存在）；本检查把它们收敛为一条结构化差异 + 修复指引。
    解析与比对全部委托 check_env_pins（与 pytest 会话前置共用，不维护第二套实现）。
    """
    if env_pins is None:
        raise SystemExit(
            "verify_versions.py --check-installed 需要同目录的 check_env_pins 模块（scripts/ 须在 sys.path 上）"
        )
    mismatches = env_pins.collect_env_pin_mismatches(pyproject_path, version_of=version_of)
    return [env_pins.format_env_pin_report(mismatches)] if mismatches else []


def check_release_tag_version(tag: str) -> list[str]:
    """Check 9: 发行 tag 的版本数值必须等于产品正本（D22-001）。

    只校验「原始 tag 字符串」本身：严格 ``v<major>.<minor>.<patch>``（拒绝前导零 /
    预发布 / 构建元数据 / 缺 ``v`` 前缀），去 ``v`` 后须同时等于 pyproject.toml
    [project].version 与 .release-please-manifest.json 的 ``.`` 值。
    远端 tag 是否指向本次提交不在本检查范围（由 release-windows 的 tag lock 独立负责）：
    在旧版本提交上推新版本 tag 时指针完全合法，但安装器 ISCC 注入的 ``github.ref_name``
    与 Release 声明的版本会与产品正本不一致，故不得用指针检查替代数值检查。
    """
    if not SUPPORTED_RELEASE_TAG_RE.match(tag):
        return [
            f"release tag '{tag}' is not a supported form 'v<major>.<minor>.<patch>' "
            "(no leading zeros, pre-release or build metadata)"
        ]
    tag_version = tag[1:]
    try:
        pyproject_ver = get_pyproject_version()
        manifest_ver = get_release_manifest_version()
    except (OSError, KeyError, ValueError) as exc:
        return [f"failed to read product version: {exc}"]
    errors: list[str] = []
    if tag_version != pyproject_ver:
        errors.append(
            f"release tag '{tag}' version '{tag_version}' != pyproject.toml [project].version '{pyproject_ver}'"
        )
    if tag_version != manifest_ver:
        errors.append(
            f"release tag '{tag}' version '{tag_version}' != .release-please-manifest.json version '{manifest_ver}'"
        )
    return errors


def _parse_release_tag_arg(argv: list[str]) -> str | None:
    """解析 ``--release-tag <tag>`` 参数，未提供时返回 None。"""
    if "--release-tag" not in argv:
        return None
    idx = argv.index("--release-tag")
    if idx + 1 >= len(argv) or argv[idx + 1].startswith("--"):
        print("ERROR: --release-tag requires a tag argument", file=sys.stderr)
        sys.exit(2)
    return argv[idx + 1]


def _parse_check_sidecar_binary_arg(argv: list[str]) -> Path | None:
    """解析 ``--check-sidecar-binary <path>`` 参数，未提供时返回 None。"""
    if "--check-sidecar-binary" not in argv:
        return None
    idx = argv.index("--check-sidecar-binary")
    if idx + 1 >= len(argv):
        print("ERROR: --check-sidecar-binary requires a path argument", file=sys.stderr)
        sys.exit(2)
    return Path(argv[idx + 1])


def main() -> None:
    errors: list[str] = []
    fixed_any = False
    fix_mode = "--fix" in sys.argv
    release_tag = _parse_release_tag_arg(sys.argv)
    # Check 11 默认关闭：仅 --check-installed 显式启用（pre-commit 的 hook 环境与本机
    # 开发环境的已安装版本无关，默认启用会必红）。
    check_installed = "--check-installed" in sys.argv

    # Check 9 为独立模式：只校验原始 tag 数值，供发行流水线在编译 / Release 创建前运行，
    # 不执行其余检查（发行 job 只有标准库，且其余检查已在 ci-checks-static 全量执行）。
    if release_tag is not None:
        if fix_mode:
            print("ERROR: --release-tag cannot be combined with --fix", file=sys.stderr)
            sys.exit(2)
        if check_installed:
            print("ERROR: --release-tag cannot be combined with --check-installed", file=sys.stderr)
            sys.exit(2)
        errors = check_release_tag_version(release_tag)
        if errors:
            print("Release tag version check FAILED:")
            for e in errors:
                print(f"  - {e}")
            sys.exit(1)
        print(
            f"Release tag '{release_tag}' matches pyproject.toml / .release-please-manifest.json "
            f"version '{release_tag[1:]}'."
        )
        return

    sidecar_binary = _parse_check_sidecar_binary_arg(sys.argv)

    try:
        pyproject_ver = get_pyproject_version()
        pkg_pyright_ver = get_package_json_pyright_version()
        ci_pyright_ver = get_ci_pyright_version()
        manifest_ver = get_release_manifest_version()
    except Exception as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    # Check 1: pyright version consistency across pyproject.toml / requirements-dev.txt / ci_cd.yml / package.json
    pyproject_pyright_ver = get_pyproject_pyright_version()
    requirements_dev_pyright_ver = get_requirements_dev_pyright_version()
    pyright_versions = {
        "pyproject.toml": pyproject_pyright_ver,
        "requirements-dev.txt": requirements_dev_pyright_ver,
        "ci_cd.yml": ci_pyright_ver,
        "package.json": pkg_pyright_ver,
    }
    unique_pyright_versions = set(pyright_versions.values())
    if len(unique_pyright_versions) > 1:
        details = ", ".join(f"{src}={ver}" for src, ver in pyright_versions.items())
        errors.append(f"pyright version mismatch: {details}")

    # Check 2: release-please-manifest.json version
    if manifest_ver != pyproject_ver:
        if fix_mode:
            print(f"Auto-fixing .release-please-manifest.json: {manifest_ver} -> {pyproject_ver}")
            try:
                update_release_manifest_version(pyproject_ver)
                fixed_any = True
            except Exception as e:
                print(f"ERROR: {e}")
                sys.exit(1)
        else:
            errors.append(
                f".release-please-manifest.json version '{manifest_ver}' != pyproject.toml version '{pyproject_ver}'"
            )

    # Check 10 前置（--fix）：pyproject 为 PostgreSQL 版本唯一权威，同步 .cargo/config.toml 镜像
    if fix_mode:
        try:
            sidecar_cfg = get_pyproject_sidecar_config()
            cargo_authority = sidecar_cfg.get("postgresql_version") if isinstance(sidecar_cfg, dict) else None
            if isinstance(cargo_authority, str) and cargo_authority and sync_cargo_config_pg_version(cargo_authority):
                print(f"Auto-fixing .cargo/config.toml: POSTGRESQL_VERSION -> ={cargo_authority}")
                fixed_any = True
        except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
            # 读取/同步失败交由 Check 10 报告，此处不吞掉
            print(f"WARNING: 无法同步 .cargo/config.toml: {exc}", file=sys.stderr)

    # Check 3: Repo URL consistency
    errors.extend(check_repo_url_consistency())

    # Check 4: SECURITY.md 支持策略结构（禁止版本字面量表回归）
    errors.extend(check_security_policy())

    # Check 5: Empty markdown links
    errors.extend(check_empty_markdown_links())

    # Check 6: CLAUDE.md reference validity
    errors.extend(check_claude_references())

    # Check 7: Flet 四包版本一致性
    errors.extend(check_flet_version_consistency())

    # Check 8: Sidecar 版本一致性（pg_plan §15.5 AI-12）
    errors.extend(check_sidecar_version_consistency(sidecar_binary))

    # Check 10: PostgreSQL 版本单一权威（pyproject → .cargo/config.toml / CI / 文档）
    errors.extend(check_postgresql_single_source())

    # Check 11: 本机已安装版本 vs pyproject.toml `==` 精确锁定（--check-installed 启用）
    if check_installed:
        errors.extend(check_installed_dependency_versions(PYPROJECT_PATH))

    if fixed_any:
        print("Auto-fixed version mismatches. Please stage the changes and try committing again.")
        sys.exit(1)

    if errors:
        print("Version consistency check FAILED:")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)
    else:
        print("All version consistency checks passed.")
        print(f"  pyproject.toml: {pyproject_ver}")
        print(
            f"  pyright:        {pyproject_pyright_ver} (pyproject.toml) = "
            f"{requirements_dev_pyright_ver} (requirements-dev.txt) = "
            f"{ci_pyright_ver} (CI) = {pkg_pyright_ver} (package.json)"
        )
        print(f"  release-please: {get_release_manifest_version()}")
        # Check 8 摘要：sidecar 版本一致性
        try:
            sidecar_cargo_ver = get_sidecar_cargo_version()
            sidecar_protocol_ver = get_sidecar_protocol_version()
            sidecar_cfg = get_pyproject_sidecar_config()
            sidecar_pg_ver = sidecar_cfg.get("postgresql_version", "") if isinstance(sidecar_cfg, dict) else ""
            print(
                f"  sidecar:        Cargo.toml={sidecar_cargo_ver} / "
                f"protocol={sidecar_protocol_ver} / pg={sidecar_pg_ver}"
            )
            print(f"  postgresql:     {sidecar_pg_ver} (pyproject.toml 单一权威；.cargo/config.toml 已同步)")
            if check_installed:
                print("  installed:      pyproject.toml `==` 锁定项与本机已安装版本一致")
            if sidecar_binary is not None:
                print(f"  sidecar binary: {sidecar_binary} (4-way check passed)")
        except Exception:
            # 摘要失败不影响通过状态（主流程已通过 check_sidecar_version_consistency）
            pass


if __name__ == "__main__":
    main()
