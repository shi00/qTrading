# installer_smoke_upgrade.ps1
# Phase 5 DoD §17.5 升级能力 smoke test 脚本（覆盖安装 + 基线库增量升级）
# 用法: powershell -File scripts/installer_smoke_upgrade.ps1 -InstallerPath <候选包> [-BaselineInstallerPath <上一正式版安装包>] [-RepoRoot <仓库根>] [-PythonExe python]
#
# 三条腿（按顺序执行，任一失败即整体失败）：
#   A 同版本覆盖安装：装候选包 → 运行期写已提交哨兵 → 用同一候选包再次覆盖安装
#     → 哨兵读回一致 + PG 根（PG_VERSION / runtime\password / install）保留 + alembic_version 仍在包内 head。
#   B 基线库增量升级：库在包内 head 后，用仓库 alembic 把库 downgrade 到当前基线（D02-11 合一后的
#     0055），再启动应用，断言 alembic_version 按当前链增量推进回 head、业务哨兵保留。
#     这条腿验证的是「后续版本基于新基线的升级能力」，不依赖任何历史迁移脚本或历史发布包。
#   C 上一正式版升级（可选）：给定 -BaselineInstallerPath 时，装旧版 → 写哨兵 → 覆盖装候选包
#     → 断言哨兵保留且到达包内 head。当前阶段无正式发布版本，CI 会自动跳过该腿。
#
# 明确不做：不下载、不恢复迁移合一前已被删除的历史迁移脚本；历史库不再作为升级基线。

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InstallerPath,

    # 可选：上一个正式发布的安装包。缺省时跳过腿 C（其余两条腿照常执行）。
    [Parameter(Mandatory = $false)]
    [string]$BaselineInstallerPath,

    # alembic CLI 的工作目录（须含 alembic.ini 与 alembic/versions）。
    [Parameter(Mandatory = $false)]
    [string]$RepoRoot,

    [Parameter(Mandatory = $false)]
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

# ---- 路径常量 ----
$AppInstallDir = Join-Path $env:LOCALAPPDATA "Programs\AStockScreener"
$AppExePath = Join-Path $AppInstallDir "AStockScreener.exe"
# PGDATA 路径以 resources/maintenance/README-maintenance.md 为准（platformdirs 默认；Windows 追加 author=appname，故为两层）
$PgDataDir = Join-Path $env:LOCALAPPDATA "qTrading\qTrading\postgres\16\data"
# 嵌入 PG 根布局 <用户数据>\postgres\16\{data,install,runtime}（sidecars/qtrading-pg-sidecar/src/paths.rs）
$PgInstallDir = Join-Path (Split-Path -Parent $PgDataDir) "install"
$PgRuntimeDir = Join-Path (Split-Path -Parent $PgDataDir) "runtime"
$PgPasswordFile = Join-Path $PgRuntimeDir "password"
$PgVersionFile = Join-Path $PgDataDir "PG_VERSION"
$PsqlExePath = Join-Path $PgInstallDir "bin\psql.exe"
# sidecar 自述状态（paths.rs：state_file = runtime\state.json；run.rs 启动失败时写
# status=failed 与 last_start_error），用于诊断「等库超时」的真实原因。
$PgStateFile = Join-Path $PgRuntimeDir "state.json"
# 与 sidecars/qtrading-pg-sidecar/src/cli.rs 的 DEFAULT_USERNAME / DEFAULT_DATABASE 一致
$PgUsername = "postgres"
$PgDatabase = "qtrading"
$SentinelTable = "smoke_upgrade_sentinel"
# sidecar CLI 位于安装目录 _internal\sidecars（resources/maintenance/README-maintenance.md）
$SidecarExePath = Join-Path $AppInstallDir "_internal\sidecars\qtrading-pg-sidecar.exe"
# 仅用于启动应用的最小 onboarding 配置（见 Enable-SmokeOnboarding）
$SmokeConfigFile = Join-Path $env:TEMP "qtrading-smoke-upgrade-onboarding.json"

# ---- 工具函数 ----
function Write-Step([string]$msg) {
    Write-Host ""
    Write-Host "[STEP] $msg" -ForegroundColor Cyan
}
function Write-Ok([string]$msg)   { Write-Host "  [PASS] $msg" -ForegroundColor Green }
function Write-Fail([string]$msg) { Write-Host "  [FAIL] $msg" -ForegroundColor Red }
function Assert-True([bool]$cond, [string]$msg) {
    if ($cond) { Write-Ok $msg } else { Write-Fail $msg; throw "ASSERTION FAILED: $msg" }
}

# 启动期迁移（cache_manager.init_db → Alembic）只在 onboarding 门控放行后才执行：
# app/startup_controller.py::start() 先调 check_onboarding_needed(db_url, token,
# llm_api_key, onboarding_complete)，为真即停在 NEED_ONBOARDING，initialize_services
# 不会被执行。干净 runner 上既无用户配置也无 Tushare Token，应用停在该向导页，
# alembic_version 永远不会出现（run 52496939236 的失败即此因，不是查询竞态）。
# 故注入一份最小 onboarding 配置放行门控，让本脚本能真正验证包内迁移链。
#
# 同时打开 AUTO_MIGRATE=1：产品对「存量库待迁移」的默认行为是停在 NEED_UPGRADE 页
# 等用户点确认（bootstrap 返回 error=db_upgrade_needed），不会静默迁移；冒烟验证的是
# 「升级链路能否走通」，故按 tests/e2e/helpers/app_launcher.py 的既有约定显式开启自动迁移。
function Enable-SmokeOnboarding {
    $config = [ordered]@{
        onboarding_complete = $true
        locale              = "zh_CN"
        embedded_pg_enabled = $true
    }
    # 显式无 BOM 写入：PS 5.1 的 -Encoding UTF8 会加 BOM，app 侧 json.load 按 utf-8 读取会解析失败，
    # 那会把「配置没生效」伪装成「迁移又没跑」，重现同一个失败。
    $json = $config | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($SmokeConfigFile, $json, (New-Object System.Text.UTF8Encoding($false)))
    $env:ASTOCK_CONFIG_FILE = $SmokeConfigFile
    # check_onboarding_needed 还要求 token 非空；占位值按运行时随机生成，
    # 不写入任何形似真实凭据的字面量（R10），也不参与真实取数。
    if ([string]::IsNullOrEmpty($env:TS_TOKEN)) {
        $env:TS_TOKEN = "smoke-" + [Guid]::NewGuid().ToString("N")
    }
    $env:AUTO_MIGRATE = "1"
    Write-Host "  [INFO] onboarding 门控已放行（ASTOCK_CONFIG_FILE=$SmokeConfigFile），AUTO_MIGRATE=1"
}

# ready 判据 = sidecar status JSON 的 status == running 且 postgres_alive == true
# （与 run.rs 一致：ready 表示 PG 已启动；进程名存在只能作诊断提示，不能单独判定 ready）。
# 超时 180s：run 42357815491 实证清空 PGDATA 后冷启动（完整 initdb）在慢 runner
# 上超过 60s（上次成功已耗时 50s 逼近上限），60s 属边缘性超时，非产品缺陷。
function Wait-SidecarReady([int]$TimeoutSec = 180) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $sidecarProcessSeen = $false
    $lastRaw = $null
    while ((Get-Date) -lt $deadline) {
        if (Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue) { $sidecarProcessSeen = $true }
        $status = $null
        if (Test-Path $SidecarExePath) {
            try {
                $raw = @(& $SidecarExePath status --data-dir $PgDataDir 2>$null)
                if ($LASTEXITCODE -eq 0 -and $raw.Count -gt 0) {
                    $lastRaw = ($raw -join [Environment]::NewLine)
                    $status = ($lastRaw | ConvertFrom-Json)
                }
            } catch {
                $status = $null
            }
        }
        if ($null -ne $status -and $status.status -eq "running" -and $status.postgres_alive -eq $true) {
            return $true
        }
        Start-Sleep -Seconds 2
    }
    if ($sidecarProcessSeen) {
        Write-Fail "sidecar process present but status JSON never reported running/postgres_alive within $($TimeoutSec)s"
    } else {
        Write-Fail "qtrading-pg-sidecar process never appeared within $($TimeoutSec)s"
    }
    if ($null -ne $lastRaw) {
        Write-Fail "last sidecar status output: $lastRaw"
    }
    return $false
}

# Windows DPAPI 密码文件（sidecar password.rs：前缀 "PGPW2:"，CurrentUser 作用域）；
# 无前缀按明文读（Unix 或升级前旧格式）。严禁伪造密码文件或绕过认证。
function Read-PgPassword([string]$PasswordFile) {
    if (-not (Test-Path $PasswordFile)) { throw "password file missing: $PasswordFile" }
    $rawText = Get-Content -Path $PasswordFile -Raw
    if ([string]::IsNullOrEmpty($rawText)) { throw "password file empty: $PasswordFile" }
    $raw = $rawText.Trim()
    if ([string]::IsNullOrEmpty($raw)) { throw "password file blank: $PasswordFile" }
    if (-not $raw.StartsWith("PGPW2:")) { return $raw }
    $hex = $raw.Substring(6)
    if ($hex.Length -eq 0 -or ($hex.Length % 2) -ne 0) { throw "DPAPI password blob hex length invalid" }
    Add-Type -AssemblyName System.Security
    $blob = New-Object byte[] ([int]($hex.Length / 2))
    for ($i = 0; $i -lt $blob.Length; $i++) {
        $blob[$i] = [Convert]::ToByte($hex.Substring($i * 2, 2), 16)
    }
    $plainBytes = [System.Security.Cryptography.ProtectedData]::Unprotect(
        $blob, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
    $plain = [System.Text.Encoding]::UTF8.GetString($plainBytes)
    if ([string]::IsNullOrEmpty($plain)) { throw "DPAPI password decrypt returned empty value" }
    return $plain
}

# 端口取自 postmaster.pid 第 4 行（sidecar 每次启动随机分配端口，重启后必须重读）。
function Get-PostgresPort([string]$DataDir) {
    $pidFile = Join-Path $DataDir "postmaster.pid"
    if (-not (Test-Path $pidFile)) { throw "postmaster.pid missing: $pidFile" }
    $lines = @(Get-Content -Path $pidFile)
    if ($lines.Count -lt 4) { throw "postmaster.pid has fewer than 4 lines (port required)" }
    $portText = ([string]$lines[3]).Trim()
    $parsed = 0
    if (-not [int]::TryParse($portText, [ref]$parsed) -or $parsed -lt 1 -or $parsed -gt 65535) {
        throw "postmaster.pid port invalid: $portText"
    }
    return $parsed
}

# 真实认证路径执行 SQL：密码经 PGPASSWORD 进程环境传递（不进入命令行/日志），调用后清理。
function Invoke-Psql([string]$Password, [int]$Port, [string]$Sql, [string]$Database = $PgDatabase) {
    if (-not (Test-Path $PsqlExePath)) { throw "psql not found: $PsqlExePath" }
    $previousPassword = $env:PGPASSWORD
    $env:PGPASSWORD = $Password
    try {
        $output = @(& $PsqlExePath -h 127.0.0.1 -p $Port -U $PgUsername -d $Database -v ON_ERROR_STOP=1 -t -A -c $Sql 2>&1)
        if ($LASTEXITCODE -ne 0) {
            throw "psql failed (exit $LASTEXITCODE): $($output -join ' ')"
        }
        return (($output -join [Environment]::NewLine).Trim())
    } finally {
        if ($null -ne $previousPassword) {
            $env:PGPASSWORD = $previousPassword
        } else {
            Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
        }
    }
}

# sidecar 的 status 子命令在 postmaster 进程存活时即推导为 running（commands.rs derive_status），
# 早于 run.rs 步骤 10 的 ensure_database。冒烟若只等 sidecar ready 就写哨兵，会与建库竞态
# （run 42324064125 因此报 database "qtrading" does not exist）。故额外轮询业务库是否已存在。
# 超时不再静默返回：run 42750440663 中两个 embedded 变体只得到同一句断言文案，无法区分
# 「认证失败 / 连接被拒 / sidecar 建库失败后退出」，故必须带出末次错误与 sidecar 自述状态。
# 密码必须在轮询内每次重读：run 42764622846 取证显示 sidecar 已 running 且无 last_start_error，
# 但 psql 持续报 password authentication failed——sidecar 在自述 running 之后才落盘自己
# （重新生成）的密码，启动前缓存的密码已过期，被误判成「业务库未创建」。
function Wait-AppDatabaseReady([string]$PasswordFile, [int]$TimeoutSec = 120) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $attempts = 0
    $lastError = $null
    $port = $null
    $password = $null
    $previousPassword = $null
    while ((Get-Date) -lt $deadline) {
        $attempts++
        try {
            $password = Read-PgPassword -PasswordFile $PasswordFile
            if ($null -ne $previousPassword -and $password -ne $previousPassword) {
                # 只报「发生了轮换」，不打印密码本身（R9）。
                Write-Ok "password file rotated during startup (attempt $attempts)"
            }
            $previousPassword = $password
            $port = Get-PostgresPort -DataDir $PgDataDir
            $exists = Invoke-Psql -Password $password -Port $port -Database "postgres" -Sql "select 1 from pg_database where datname = '$PgDatabase'"
            if ($exists -eq "1") { return $true }
            $lastError = "postgres reachable (port $port) but pg_database has no '$PgDatabase' row"
        } catch {
            # 启动期连接可能被拒或 postmaster.pid 竞争：保留末次错误用于超时取证，继续轮询
            $lastError = $_.Exception.Message
        }
        Start-Sleep -Seconds 2
    }
    Write-Fail "application database '$PgDatabase' not ready within $($TimeoutSec)s ($attempts attempts, last port: $port)"
    Write-Fail "last probe error: $lastError"
    $appAlive = @(Get-Process -Name "AStockScreener" -ErrorAction SilentlyContinue).Count -gt 0
    $sidecarAlive = @(Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue).Count -gt 0
    Write-Fail "process alive: qTrading=$appAlive, qtrading-pg-sidecar=$sidecarAlive"
    Write-Fail "sidecar state: $(Get-SidecarStateDigest)"
    Write-EnvironmentSnapshot
    return $false
}

# alembic_version 判据的前提是「应用已完成启动期 init_db 迁移」，而 sidecar ready 只代表 PG 进程健康：
# 空库要从基线全量跑迁移需要时间。run 52485659236 实证：sidecar ready 后 15s 立即查询即报
# relation "alembic_version" does not exist——此时迁移仍在进行，属查询与迁移竞态；
# 立即断言会把「迁移进行中」误判成「迁移从未发生」。故按有限时间轮询到「出现且等于包内 head」，
# 超时仍判失败并带出末次记录值与末次错误（不吞掉真实升级缺陷）。
function Wait-AlembicHeadReached([string]$PasswordFile, [string]$ExpectedHead, [int]$TimeoutSec = 180) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $attempts = 0
    $lastError = $null
    $recorded = $null
    while ((Get-Date) -lt $deadline) {
        $attempts++
        try {
            $password = Read-PgPassword -PasswordFile $PasswordFile
            $port = Get-PostgresPort -DataDir $PgDataDir
            $recorded = Invoke-Psql -Password $password -Port $port -Sql "select version_num from alembic_version"
            if ($recorded -eq $ExpectedHead) { return $true }
            $lastError = "alembic_version recorded '$recorded' (expected '$ExpectedHead')"
        } catch {
            # alembic_version 尚未建出（迁移进行中）或连接竞争：保留末次错误用于超时取证，继续轮询
            $lastError = $_.Exception.Message
        }
        Start-Sleep -Seconds 5
    }
    Write-Fail "alembic_version did not reach bundled head '$ExpectedHead' within $($TimeoutSec)s ($attempts attempts)"
    Write-Fail "last recorded value: '$recorded'"
    Write-Fail "last probe error: $lastError"
    Write-EnvironmentSnapshot
    return $false
}

# 读 sidecar 的 state.json（status / last_start_error / port / postgres_pid）做超时取证；
# 文件缺失或解析失败同样如实报告，不得用空字符串让「无信息」冒充「无异常」。
function Get-SidecarStateDigest {
    if (-not (Test-Path $PgStateFile)) { return "state.json missing ($PgStateFile)" }
    try {
        $state = Get-Content -Path $PgStateFile -Raw | ConvertFrom-Json
    } catch {
        return "state.json unreadable: $($_.Exception.Message)"
    }
    $names = @($state.PSObject.Properties.Name)
    $fields = foreach ($name in @("status", "last_start_error", "port", "postgres_pid")) {
        if ($names -contains $name) { "$name=$($state.$name)" } else { "$name=<absent>" }
    }
    return ($fields -join ", ")
}

# 失败时刻的环境快照：进程命令行 / sidecar 日志尾部 / PG 根文件时间戳与凭据形态。
# run 42770696954 中 state.json 自述 running 且无 last_start_error，psql 却持续报
# password authentication failed——两者不可能同时为真，仅记录 state 摘要无法定因，须区分：
#   (a) state.json / postmaster.pid 来自上一步 smoke（陈旧，指向已停止的集群）；
#   (b) 应用实际使用了另一个 data dir / 密码文件（状态与探测目标错配）；
#   (c) 遗留 postgres 仍占端口（Stop-QtradingGraceful 只杀 sidecar，不连带其子进程）。
# 只输出路径、时间戳、命令行与密码文件形态（前缀/长度）；密码内容与解密结果不落日志（R9）。
function Write-EnvironmentSnapshot {
    $userRoot = Split-Path -Parent (Split-Path -Parent $PgDataDir)
    Write-Fail "user root: $userRoot (exists=$(Test-Path $userRoot))"
    $legacyRoot = Join-Path (Split-Path -Parent $userRoot) "postgres"
    Write-Fail "legacy single-layer root: $legacyRoot (exists=$(Test-Path $legacyRoot))"

    $procs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @("AStockScreener.exe", "qtrading-pg-sidecar.exe", "postgres.exe") })
    Write-Fail "process snapshot (count=$($procs.Count)):"
    $sidecarCmd = $null
    foreach ($p in $procs) {
        $cmd = [string]$p.CommandLine
        if ([string]::IsNullOrEmpty($cmd)) { $cmd = "<unavailable>" }
        # 命令行可出现 --password-file 路径，但绝不允许出现明文密码（R9）。
        $cmd = [regex]::Replace($cmd, "(?i)--password\s+\S+", "--password <redacted>")
        if ($p.Name -eq "qtrading-pg-sidecar.exe") { $sidecarCmd = $cmd }
        Write-Fail "  $($p.Name) pid=$($p.ProcessId) started=$($p.CreationDate.ToUniversalTime().ToString('o')) cmd=$cmd"
    }

    # 日志路径以 sidecar 实际 --log-file 参数为准：run 42781862047 中按固定路径推导少了一层
    # （落到 postgres\postgres-logs），最关键的 initdb / 认证日志因此缺失；解析失败才回退约定路径。
    $logPath = $null
    if ($sidecarCmd -match "(?i)--log-file\s+(\S+)") { $logPath = $Matches[1].Trim('"') }
    if ([string]::IsNullOrEmpty($logPath)) {
        $logPath = Join-Path (Split-Path -Parent $userRoot) "postgres-logs\sidecar.log"
    }
    if (Test-Path $logPath) {
        Write-Fail "sidecar.log tail 60 ($logPath):"
        Get-Content -Path $logPath -Tail 60 | ForEach-Object { Write-Fail "  | $_" }
    } else {
        Write-Fail "sidecar.log missing ($logPath)"
    }

    $pgBaseDir = Split-Path -Parent $PgDataDir
    foreach ($file in @($PgStateFile, (Join-Path $PgDataDir "postmaster.pid"), $PgPasswordFile,
            (Join-Path $pgBaseDir "install\.setup-complete"), (Join-Path $PgDataDir "PG_VERSION"),
            (Join-Path $PgDataDir "pg_hba.conf"))) {
        if (Test-Path $file) {
            $item = Get-Item -Path $file
            Write-Fail "file: $file mtime=$($item.LastWriteTimeUtc.ToString('o')) size=$($item.Length)"
        } else {
            Write-Fail "file: $file missing"
        }
    }

    if (Test-Path $PgPasswordFile) {
        $rawPassword = (Get-Content -Path $PgPasswordFile -Raw).Trim()
        $format = if ($rawPassword.StartsWith("PGPW2:")) { "PGPW2(DPAPI)" } else { "plaintext" }
        Write-Fail "password file format: $format"
        try {
            Write-Fail "password file decrypted length: $((Read-PgPassword -PasswordFile $PgPasswordFile).Length)"
        } catch {
            Write-Fail "password file decrypt failed: $($_.Exception.Message)"
        }
    } else {
        Write-Fail "password file missing ($PgPasswordFile)"
    }

    # 集群是否本次新建：PG_VERSION 由 initdb 写入，其 mtime 是最直接判据（区分「复用旧集群」与「重新 initdb」）。
    foreach ($probe in @($PgStateFile, (Join-Path $PgDataDir "PG_VERSION"),
            (Join-Path $pgBaseDir "install\.setup-complete"))) {
        if (Test-Path $probe) {
            $probeContent = (Get-Content -Path $probe -Raw) -replace "\s+", " "
            Write-Fail "content [$probe]: $probeContent"
        }
    }
    $hbaPath = Join-Path $PgDataDir "pg_hba.conf"
    if (Test-Path $hbaPath) {
        Write-Fail "pg_hba auth lines ($hbaPath):"
        Get-Content -Path $hbaPath | Where-Object { $_ -match "^\s*(host|local)\s" } |
            ForEach-Object { Write-Fail "  | $_" }
    }
    if (Test-Path $PsqlExePath) {
        Write-Fail "psql file version: $((Get-Item $PsqlExePath).VersionInfo.FileVersion) ($PsqlExePath)"
    }
    $postgresExe = Join-Path $PgInstallDir "bin\postgres.exe"
    if (Test-Path $postgresExe) {
        try {
            Write-Fail "postgres --version: $((& $postgresExe --version 2>&1) -join ' ')"
        } catch {
            Write-Fail "postgres --version failed: $($_.Exception.Message)"
        }
    }
    $appExe = Join-Path $AppInstallDir "AStockScreener.exe"
    if (Test-Path $appExe) {
        Write-Fail "app file version: $((Get-Item $appExe).VersionInfo.FileVersion) ($appExe)"
    }
}

function Stop-QtradingGraceful {
    $p = Get-Process -Name "AStockScreener" -ErrorAction SilentlyContinue
    if ($p) {
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 3
    }
    $sidecar = Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue
    if ($sidecar) {
        Stop-Process -Name "qtrading-pg-sidecar" -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
}

# 清理到已知基线：无安装、无数据目录、无遗留密码文件。
# runtime\password 必须一并重置（run 42790317629 根因）：同 job 前序 smoke
# （crash_recovery / running_app / uninstall）以候选版运行并写入 PGPW2(DPAPI) 密文；
# 面对「data 已清空 + PGPW2 密文残留」，sidecar 会把整串密文当明文密码 initdb，
# 自身健康检查用同一字面量故假绿 ready，而测试探针用 DPAPI 解密出的真密码则 28P01 连败。
function Reset-SmokeEnvironment([string]$Label) {
    Write-Step "$Label. Cleanup existing installation"
    Stop-QtradingGraceful
    $uninstaller = Join-Path $AppInstallDir "unins000.exe"
    if (Test-Path $uninstaller) {
        # Inno Setup 卸载器是 GUI 程序，直接调用不等待其结束；必须 -Wait。
        Start-Process -FilePath $uninstaller -ArgumentList '/SILENT', '/NORESTART' -Wait | Out-Null
        Start-Sleep -Seconds 5
    }
    if (Test-Path $AppInstallDir) {
        Remove-Item -Recurse -Force $AppInstallDir -ErrorAction SilentlyContinue
    }
    if (Test-Path $PgDataDir) {
        Remove-Item -Recurse -Force $PgDataDir -ErrorAction SilentlyContinue
    }
    if (Test-Path $PgPasswordFile) {
        Remove-Item -Force $PgPasswordFile -ErrorAction SilentlyContinue
    }
    # 删除不得静默失败：sidecar 的 postgres 子进程可能尚未退出，占用会让 Remove-Item 失败，
    # 下一腿就会在脏库上运行并给出误导性失败。
    Assert-True (-not (Test-Path $PgDataDir)) "$Label PGDATA removed before next leg: $PgDataDir"
    Assert-True (-not (Test-Path $PgPasswordFile)) "$Label runtime password file removed before next leg"
    Write-Ok "Environment cleaned ($Label)"
}

# 安装指定安装包：Inno Setup 安装器是 GUI 程序，直接调用立即返回、不等待解包完成；
# 必须 -Wait 并校验退出码，否则会在解包完成前断言安装结果。
function Install-Package([string]$Installer, [string]$Label) {
    if (-not (Test-Path $Installer)) { throw "installer not found: $Installer" }
    $installerProc = Start-Process -FilePath $Installer -ArgumentList '/SILENT', '/NORESTART' -PassThru -Wait
    Assert-True ($installerProc.ExitCode -eq 0) "$Label installer finished (exit code: $($installerProc.ExitCode))"
    Assert-True (Test-Path $AppExePath) "$Label installed: $AppExePath"
}

# 启动应用并等到「PG 进程健康 + 业务库存在」，返回应用进程对象。
function Start-AppAndWaitDatabase([string]$Label) {
    Enable-SmokeOnboarding
    $appProc = Start-Process -FilePath $AppExePath -PassThru
    Assert-True (Wait-SidecarReady) "$Label sidecar ready (status JSON: running + postgres_alive)"
    Assert-True (Wait-AppDatabaseReady -PasswordFile $PgPasswordFile) "$Label application database '$PgDatabase' created (sidecar ready precedes ensure_database)"
    return $appProc
}

# 记录覆盖安装前的 PG 根证据：目录、PG_VERSION 内容、runtime 密码文件与安装目录 psql。
function Get-PgRootEvidence {
    Assert-True (Test-Path $PgDataDir) "PGDATA dir exists before overwrite: $PgDataDir"
    Assert-True (Test-Path $PgVersionFile) "PG_VERSION exists before overwrite: $PgVersionFile"
    $pgVersionBefore = (Get-Content -Path $PgVersionFile -Raw).Trim()
    Assert-True ($pgVersionBefore.Length -gt 0) "PG_VERSION is non-empty before overwrite ($pgVersionBefore)"
    Assert-True (Test-Path $PgPasswordFile) "runtime password file exists before overwrite"
    Assert-True (Test-Path $PsqlExePath) "install psql exists before overwrite"
    return $pgVersionBefore
}

# 覆盖安装后逐项复核 PG 根仍指向原库（不以「目录非空」代表数据保留）。
function Assert-PgRootPreserved([string]$pgVersionBefore) {
    Assert-True (Test-Path $PgDataDir) "PGDATA dir preserved: $PgDataDir"
    Assert-True (Test-Path $PgVersionFile) "PG_VERSION preserved: $PgVersionFile"
    $pgVersionAfter = (Get-Content -Path $PgVersionFile -Raw).Trim()
    Assert-True ($pgVersionAfter -eq $pgVersionBefore) "PG_VERSION unchanged after overwrite ($pgVersionAfter)"
    Assert-True (Test-Path $PgInstallDir) "install dir preserved: $PgInstallDir"
    Assert-True (Test-Path $PsqlExePath) "install psql preserved: $PsqlExePath"
    Assert-True (Test-Path $PgRuntimeDir) "runtime dir preserved: $PgRuntimeDir"
    Assert-True (Test-Path $PgPasswordFile) "runtime password file preserved: $PgPasswordFile"
}

# 经真实认证路径写入并读回已提交业务哨兵（证明数据链路可写、事务已提交）。
function Write-BusinessSentinel {
    $sentinel = "d17-t02-" + [Guid]::NewGuid().ToString("N")
    if (-not ($sentinel -match '^d17-t02-[0-9a-f]{32}$')) {
        throw "sentinel marker format invalid"
    }
    $password = Read-PgPassword -PasswordFile $PgPasswordFile
    $port = Get-PostgresPort -DataDir $PgDataDir
    $sentinelCreateSql = "create table if not exists $SentinelTable (id integer primary key, marker text not null)"
    $sentinelInsertSql = "insert into $SentinelTable (id, marker) values (1, '$sentinel') on conflict (id) do update set marker = excluded.marker"
    Invoke-Psql -Password $password -Port $port -Sql $sentinelCreateSql | Out-Null
    Invoke-Psql -Password $password -Port $port -Sql $sentinelInsertSql | Out-Null
    $sentinelReadBefore = Invoke-Psql -Password $password -Port $port -Sql "select marker from $SentinelTable where id = 1"
    Assert-True ($sentinelReadBefore -eq $sentinel) "Synthetic sentinel committed & read back before overwrite install"
    return $sentinel
}

# 读回业务哨兵（密码必须重读：sidecar 可能在启动后重新生成密码文件）。
function Read-BusinessSentinel {
    $password = Read-PgPassword -PasswordFile $PgPasswordFile
    Assert-True (-not ([string]::IsNullOrEmpty($password))) "Preserved password file decrypts after overwrite install"
    $port = Get-PostgresPort -DataDir $PgDataDir
    return (Invoke-Psql -Password $password -Port $port -Sql "select marker from $SentinelTable where id = 1")
}

# 解析包内当前迁移链（alembic/versions；不含任何历史脚本目录）：
# ScriptCount / Heads（无子节点的 revision）/ Baseline（down_revision=None 的根）。
# 兼容两种声明形态：revision = "0057" 与带注解的 revision: str = "0057"；
# 只认裸字面量会让带注解的脚本整体漏掉，heads 计算退化成「只剩少数文件」而报假单 head
# （run 52878300156 实证：48 个脚本只认出 3 个）。
function Get-BundledAlembicChain([string]$VersionsDir) {
    $scriptFiles = @(Get-ChildItem -Path $VersionsDir -Filter "*.py")
    if ($scriptFiles.Count -eq 0) { throw "no alembic scripts found under $VersionsDir" }
    $knownRevisions = @{}
    $childRevisions = @{}
    $rootRevisions = @()
    foreach ($scriptFile in $scriptFiles) {
        $scriptText = Get-Content -Path $scriptFile.FullName -Raw
        $revMatch = [regex]::Match($scriptText, '(?m)^revision\s*(?::[^=\r\n]+)?=\s*"([^"]+)"')
        if ($revMatch.Success) { $knownRevisions[$revMatch.Groups[1].Value] = $true }
        $downMatch = [regex]::Match($scriptText, '(?m)^down_revision\s*(?::[^=\r\n]+)?=\s*(?:"([^"]+)"|None)')
        if ($downMatch.Success) {
            if ($downMatch.Groups[1].Success) {
                $childRevisions[$downMatch.Groups[1].Value] = $true
            } elseif ($revMatch.Success) {
                $rootRevisions += $revMatch.Groups[1].Value
            }
        }
    }
    # 解析完整性 fail-closed：有脚本未被识别（单引号 / 元组 down_revision 等写法）时，
    # heads 可能仍凑巧为 1，从而把「漏解析」伪装成「单 head」。
    if ($knownRevisions.Count -ne $scriptFiles.Count) {
        throw "alembic script parse incomplete: $($knownRevisions.Count)/$($scriptFiles.Count) revisions recognized under $VersionsDir"
    }
    $heads = @($knownRevisions.Keys | Where-Object { -not $childRevisions.ContainsKey($_) })
    return [pscustomobject]@{
        ScriptCount = $scriptFiles.Count
        Heads       = $heads
        Baselines   = $rootRevisions
    }
}

# 用仓库 alembic CLI 把库回退到指定 revision（腿 B 构造「新基线库」）。
# 连接串含密码，只经 DATABASE_URL 进程环境传递，不进入命令行/日志（R9）；
# 失败输出按密码替换脱敏后才打印。
function Invoke-AlembicDowngrade([string]$TargetRevision) {
    if ([string]::IsNullOrEmpty($RepoRoot)) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath) }
    $alembicIni = Join-Path $RepoRoot "alembic.ini"
    Assert-True (Test-Path $alembicIni) "Repository alembic.ini present: $alembicIni"
    $password = Read-PgPassword -PasswordFile $PgPasswordFile
    $port = Get-PostgresPort -DataDir $PgDataDir
    $encoded = [uri]::EscapeDataString($password)
    $previousUrl = $env:DATABASE_URL
    $output = @()
    $exitCode = 0
    # 逐段拼接而非内插：密码/端口紧邻冒号，内插形态 $var: 会被解析成作用域变量。
    $dbUrl = "postgresql+asyncpg://" + $PgUsername + ":" + $encoded + "@127.0.0.1:" + $port + "/" + $PgDatabase
    $env:DATABASE_URL = $dbUrl
    # Windows PowerShell 5.1：原生命令向 stderr 写任何内容（alembic 的 INFO 日志即写 stderr），
    # 在 $ErrorActionPreference=Stop 下会被包成 RemoteException 直接终止脚本，即使退出码为 0。
    # 故调用期间临时降为 Continue（输出仍被 2>&1 收集、不打印），结束后恢复，
    # 由显式退出码断言决定成败；SilentlyContinue 会丢弃 stderr 内容，不可用。
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        Push-Location $RepoRoot
        try {
            $output = @(& $PythonExe -m alembic -c $alembicIni downgrade $TargetRevision 2>&1)
            $exitCode = $LASTEXITCODE
        } finally {
            Pop-Location
        }
    } finally {
        $ErrorActionPreference = $previousEap
        if ($null -eq $previousUrl) {
            Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
        } else {
            $env:DATABASE_URL = $previousUrl
        }
    }
    # 只保留尾部：alembic 正常输出可达上千行（实测 2089 行），整段打印会撑爆 CI 日志。
    $tailLines = @($output | Select-Object -Last 40)
    $digest = "tail 40 of $($output.Count) lines:" + [Environment]::NewLine + ($tailLines -join [Environment]::NewLine)
    if (-not [string]::IsNullOrEmpty($password)) {
        # 明文与 URL 编码两种形态都要替换：连接串里的密码是百分号编码形态（R9）。
        $digest = $digest.Replace($password, "<redacted>").Replace($encoded, "<redacted>")
    }
    if ($exitCode -ne 0) {
        Write-Fail "alembic downgrade $TargetRevision failed (exit $exitCode): $digest"
    }
    Assert-True ($exitCode -eq 0) "alembic downgrade to baseline $TargetRevision finished (exit $exitCode)"
}

# 腿 A：同版本覆盖安装（验证安装器覆盖已有安装与已有数据不破坏数据目录/迁移脚本）。
function Invoke-OverwriteLeg {
    Write-Host ""
    Write-Host "--- Leg A: same-version overwrite install ---" -ForegroundColor Yellow
    Reset-SmokeEnvironment "A1"
    Write-Step "A2. Install candidate package (first pass)"
    Install-Package -Installer $InstallerPath -Label "A2 first pass"
    Write-Step "A3. Start application & write committed sentinel"
    Start-AppAndWaitDatabase -Label "A3 first pass" | Out-Null
    $sentinel = Write-BusinessSentinel
    $pgVersionBefore = Get-PgRootEvidence
    Write-Step "A4. Stop application before overwrite install"
    Stop-QtradingGraceful
    Start-Sleep -Seconds 3
    Assert-True ($null -eq (Get-Process -Name "AStockScreener" -ErrorAction SilentlyContinue)) "App process exited before overwrite install"
    Assert-True ($null -eq (Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue)) "Sidecar process exited before overwrite install"
    Write-Step "A5. Overwrite install with the same candidate package"
    Install-Package -Installer $InstallerPath -Label "A5 overwrite"
    Assert-PgRootPreserved $pgVersionBefore
    Write-Step "A6. Start application after overwrite install & read back sentinel"
    Start-AppAndWaitDatabase -Label "A6 after overwrite" | Out-Null
    $sentinelAfter = Read-BusinessSentinel
    Assert-True ($sentinelAfter -eq $sentinel) "Synthetic sentinel survived overwrite install unchanged"
    Stop-QtradingGraceful
}

# 腿 B：基线库增量升级（验证「后续版本基于新基线」的升级能力，不依赖历史脚本/历史发布包）。
function Invoke-BaselineUpgradeLeg {
    Write-Host ""
    Write-Host "--- Leg B: incremental upgrade from current baseline ---" -ForegroundColor Yellow
    Reset-SmokeEnvironment "B1"
    Write-Step "B2. Install candidate package & migrate fresh DB to bundled head"
    Install-Package -Installer $InstallerPath -Label "B2 install"
    Start-AppAndWaitDatabase -Label "B2" | Out-Null
    $alembicVersionsDir = Join-Path $AppInstallDir "_internal\alembic\versions"
    Assert-True (Test-Path $alembicVersionsDir) "Bundled alembic scripts present: $alembicVersionsDir"
    $bundleChain = Get-BundledAlembicChain -VersionsDir $alembicVersionsDir
    Assert-True ($bundleChain.ScriptCount -gt 0) "Bundled alembic scripts found ($($bundleChain.ScriptCount))"
    Assert-True ($bundleChain.Heads.Count -eq 1) "Bundled migration chain exposes a single head (found: $($bundleChain.Heads -join ','))"
    Assert-True ($bundleChain.Baselines.Count -eq 1) "Bundled migration chain exposes a single baseline (found: $($bundleChain.Baselines -join ','))"
    $expectedHead = [string]$bundleChain.Heads[0]
    $baselineRev = [string]$bundleChain.Baselines[0]
    Assert-True ($baselineRev -ne $expectedHead) "Baseline $baselineRev differs from head $expectedHead (增量迁移腿有可验证的迁移步)"
    $headReached = Wait-AlembicHeadReached -PasswordFile $PgPasswordFile -ExpectedHead $expectedHead
    Assert-True $headReached "alembic_version reached bundled head ($expectedHead)"
    # 取舍：downgrade 期间必须让应用继续运行——嵌入式 PG 由应用拉起的 sidecar 提供，
    # 停应用等于停库。此处只改列精度（0056/0057 的 downgrade 仅还原 numeric → bigint），
    # 冒烟环境无 Tushare token，应用无取数写入，空闲连接不持 ACCESS EXCLUSIVE 锁。
    Write-Step "B3. Roll the database back to the bundled baseline ($baselineRev)"
    Invoke-AlembicDowngrade -TargetRevision $baselineRev
    $passwordNow = Read-PgPassword -PasswordFile $PgPasswordFile
    $portNow = Get-PostgresPort -DataDir $PgDataDir
    $recordedRevision = Invoke-Psql -Password $passwordNow -Port $portNow -Sql "select version_num from alembic_version"
    Assert-True ($recordedRevision -eq $baselineRev) "Database sits on baseline $baselineRev (recorded $recordedRevision)"
    Write-Step "B4. Write committed sentinel on the baseline library"
    $sentinel = Write-BusinessSentinel
    Write-Step "B5. Stop application & restart to run the incremental upgrade"
    Stop-QtradingGraceful
    Start-Sleep -Seconds 3
    Start-AppAndWaitDatabase -Label "B5" | Out-Null
    $headReachedAfter = Wait-AlembicHeadReached -PasswordFile $PgPasswordFile -ExpectedHead $expectedHead
    Assert-True $headReachedAfter "Incremental upgrade from baseline reached bundled head ($expectedHead)"
    $sentinelAfter = Read-BusinessSentinel
    Assert-True ($sentinelAfter -eq $sentinel) "Synthetic sentinel survived baseline upgrade unchanged"
    Stop-QtradingGraceful
}

# 腿 C：从上一个正式发布版本升级（仅在给定 -BaselineInstallerPath 时执行）。
function Invoke-PublishedBaselineLeg([string]$BaselineInstaller) {
    Write-Host ""
    Write-Host "--- Leg C: upgrade from published baseline ---" -ForegroundColor Yellow
    Reset-SmokeEnvironment "C1"
    Write-Step "C2. Install published baseline package"
    Install-Package -Installer $BaselineInstaller -Label "C2 published baseline"
    Write-Step "C3. Start baseline app & write committed sentinel"
    Start-AppAndWaitDatabase -Label "C3 published baseline" | Out-Null
    $sentinel = Write-BusinessSentinel
    $pgVersionBefore = Get-PgRootEvidence
    Write-Step "C4. Stop baseline app before candidate install"
    Stop-QtradingGraceful
    Start-Sleep -Seconds 3
    Write-Step "C5. Install candidate package over the published baseline"
    Install-Package -Installer $InstallerPath -Label "C5 candidate"
    Assert-PgRootPreserved $pgVersionBefore
    Write-Step "C6. Start candidate app & assert data preserved and schema at bundled head"
    Start-AppAndWaitDatabase -Label "C6 candidate" | Out-Null
    $sentinelAfter = Read-BusinessSentinel
    Assert-True ($sentinelAfter -eq $sentinel) "Synthetic sentinel survived published-baseline upgrade unchanged"
    $alembicVersionsDir = Join-Path $AppInstallDir "_internal\alembic\versions"
    $bundleChain = Get-BundledAlembicChain -VersionsDir $alembicVersionsDir
    Assert-True ($bundleChain.Heads.Count -eq 1) "Bundled migration chain exposes a single head (found: $($bundleChain.Heads -join ','))"
    $expectedHead = [string]$bundleChain.Heads[0]
    $headReached = Wait-AlembicHeadReached -PasswordFile $PgPasswordFile -ExpectedHead $expectedHead
    Assert-True $headReached "alembic_version reached bundled head after published-baseline upgrade ($expectedHead)"
    Stop-QtradingGraceful
}

# ---- 主流程 ----
Write-Host "=== Phase 5 Upgrade Smoke Test (overwrite + baseline incremental upgrade) ===" -ForegroundColor Yellow
Write-Host "InstallerPath:        $InstallerPath"
Write-Host "BaselineInstallerPath: $BaselineInstallerPath"
Write-Host "AppInstallDir:        $AppInstallDir"
Write-Host "PgDataDir:            $PgDataDir"

if (-not (Test-Path $InstallerPath)) {
    Write-Fail "InstallerPath not found: $InstallerPath"
    exit 1
}
if ([string]::IsNullOrEmpty($RepoRoot)) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath) }

try {
    Invoke-OverwriteLeg
    Invoke-BaselineUpgradeLeg
    if ([string]::IsNullOrEmpty($BaselineInstallerPath)) {
        Write-Host ""
        Write-Host "--- Leg C skipped: no published baseline installer provided ---" -ForegroundColor Yellow
    } else {
        Invoke-PublishedBaselineLeg -BaselineInstaller $BaselineInstallerPath
    }

    Write-Host ""
    Write-Host "=== UPGRADE SMOKE TEST PASSED ===" -ForegroundColor Green
    exit 0
}
catch {
    Write-Host ""
    Write-Host "=== UPGRADE SMOKE TEST FAILED ===" -ForegroundColor Red
    Write-Host "Error: $_" -ForegroundColor Red
    Write-Host "Stack: $($_.ScriptStackTrace)" -ForegroundColor Red
    Write-EnvironmentSnapshot
    # 清理残留进程
    Stop-QtradingGraceful
    exit 1
}
