# installer_smoke_upgrade.ps1
# Phase 5 DoD §17.5 升级验证（保留数据）smoke test 脚本
# 用法: powershell -File scripts/installer_smoke_upgrade.ps1 -InstallerPath <path> [-OldVersion 0.9.0] [-OldVariant embedded-cpu] [-VerifyRollback]
# 前置: 已发布 OldVersion 的 embedded variant GitHub Release，且本机已登录 gh CLI
# OldVariant 对应 installer.iss 的 TargetVariant（现役 embedded-cpu / embedded-cuda；
# 历史版本若为 embedded 则显式传 -OldVariant embedded）。
# 判据: 旧版运行期经真实认证路径写入已提交业务哨兵，升级后读回完全一致，且 PG 根
#       （PG_VERSION / runtime\password / install）完整保留（不再以「目录非空」代表数据保留）。

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InstallerPath,

    [Parameter(Mandatory = $false)]
    [string]$OldVersion = "0.9.0",

    [Parameter(Mandatory = $false)]
    [string]$OldVariant = "embedded-cpu",

    # G4 §205：回滚腿（候选包 → 旧恢复包）。默认关闭以保持既有本地用法不变；
    # CI 显式开启以同时覆盖正向升级与恢复路径。
    [Parameter(Mandatory = $false)]
    [switch]$VerifyRollback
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
# app 日志目录（config.py::USER_DATA_ROOT + utils/logger.py::LOG_DIR）；迁移是否启动只看这里
$AppLogDir = Join-Path $env:LOCALAPPDATA "AStockScreener\logs"
# 仅用于「新版本」启动的最小 onboarding 配置（见 Enable-SmokeOnboarding）
$SmokeConfigFile = Join-Path $env:TEMP "qtrading-smoke-onboarding.json"

# ---- 工具函数 ----
function Write-Step([string]$msg) { Write-Host "`n[STEP] $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg)   { Write-Host "  [PASS] $msg" -ForegroundColor Green }
function Write-Fail([string]$msg) { Write-Host "  [FAIL] $msg" -ForegroundColor Red }
function Assert-True([bool]$cond, [string]$msg) {
    if ($cond) { Write-Ok $msg } else { Write-Fail $msg; throw "ASSERTION FAILED: $msg" }
}

# 启动期迁移（cache_manager.init_db → Alembic）只在 onboarding 门控放行后才执行：
# app/startup_controller.py::start() 先调 check_onboarding_needed(db_url, token,
# llm_api_key, onboarding_complete)，为真即停在 NEED_ONBOARDING，initialize_services
# 不会被执行。干净 runner 上既无用户配置也无 Tushare Token，旧版/新版都停在同一向导页，
# 于是 alembic_version 永远不会出现——run 52496939236 的 9b 失败即此因（不是查询竞态：
# 轮询 180s 期间迁移从未启动）。故给「新版本」注入一份最小 onboarding 配置放行门控，
# 让 9b 真正断言「包内迁移链能否把空库推进到 head」。
#
# 新旧版本都注入：v0.11.7 旧版会把库迁到它自己的 head（0045，D02-11 迁移合一之前），
# 新版据此走「旧链补丁 → 当前链 head」的真实增量升级（见 db_migrator 的 legacy 链分支）。
#
# 还需同时打开 AUTO_MIGRATE=1：产品对「存量库待迁移」的默认行为是停在 NEED_UPGRADE 页
# 等用户点确认（bootstrap 返回 error=db_upgrade_needed），不会静默迁移。冒烟要验证的是
# 「升级链路能否走通」，故按 tests/e2e/helpers/app_launcher.py 的既有约定显式开启自动迁移；
# 不开则新版只会停在确认页，9b 读到的仍是升级前的 0045（run 52884608009 实证）。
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

# 撤回 Enable-SmokeOnboarding 注入的环境变量与临时配置：
# 回滚腿（STEP 10）启动的旧版必须回到「无配置 → 向导页」的真实旧版用户态，
# 否则旧版会尝试用旧链迁移 0057 的库（fail-closed，失败原因与本判据无关）。
function Disable-SmokeOnboarding {
    Remove-Item Env:ASTOCK_CONFIG_FILE -ErrorAction SilentlyContinue
    Remove-Item Env:TS_TOKEN -ErrorAction SilentlyContinue
    Remove-Item Env:AUTO_MIGRATE -ErrorAction SilentlyContinue
    if (Test-Path $SmokeConfigFile) {
        Remove-Item -Force $SmokeConfigFile -ErrorAction SilentlyContinue
    }
}

# ready 判据 = sidecar status JSON 的 status == running 且 postgres_alive == true
# （与 run.rs 一致：ready 表示 PG 已启动；进程名存在只能作诊断提示，不能单独判定 ready）。
# 超时 180s：run 42357815491 实证 STEP 1 清空 PGDATA 后旧版冷启动（完整 initdb）在慢 runner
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
                    $lastRaw = ($raw -join "`n")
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
        Write-Fail "sidecar process present but status JSON never reported running/postgres_alive within ${TimeoutSec}s"
    } else {
        Write-Fail "qtrading-pg-sidecar process never appeared within ${TimeoutSec}s"
    }
    if ($null -ne $lastRaw) {
        Write-Fail "last sidecar status output: $lastRaw"
    }
    return $false
}

# Windows DPAPI 密码文件（sidecar password.rs：`PGPW2:<hex>`，CurrentUser 作用域）；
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
        return (($output -join "`n").Trim())
    } finally {
        if ($null -ne $previousPassword) {
            $env:PGPASSWORD = $previousPassword
        } else {
            Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
        }
    }
}

# sidecar 的 `status` 在 postmaster 进程存活时即推导为 running（commands.rs derive_status），
# 早于 run.rs 步骤 10 的 ensure_database。冒烟若只等 sidecar ready 就写哨兵，会与建库竞态
# （run 42324064125 因此报 database "qtrading" does not exist）。故额外轮询业务库是否已存在。
# 超时不再静默返回：run 42750440663 中两个 embedded 变体只得到同一句断言文案，无法区分
# 「认证失败 / 连接被拒 / sidecar 建库失败后退出」，故必须带出末次错误与 sidecar 自述状态。
# 密码必须在轮询内每次重读：run 42764622846 取证显示 sidecar 已 running 且无 last_start_error，
# 但 psql 持续 `password authentication failed`——旧版 sidecar 在自述 running 之后才落盘自己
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
            $exists = Invoke-Psql -Password $password -Port $port -Database "postgres" `
                -Sql "select 1 from pg_database where datname = '$PgDatabase'"
            if ($exists -eq "1") { return $true }
            $lastError = "postgres reachable (port $port) but pg_database has no '$PgDatabase' row"
        } catch {
            # 启动期连接可能被拒或 postmaster.pid 竞争：保留末次错误用于超时取证，继续轮询
            $lastError = $_.Exception.Message
        }
        Start-Sleep -Seconds 2
    }
    Write-Fail "application database '$PgDatabase' not ready within ${TimeoutSec}s ($attempts attempts, last port: $port)"
    Write-Fail "last probe error: $lastError"
    $appAlive = @(Get-Process -Name "AStockScreener" -ErrorAction SilentlyContinue).Count -gt 0
    $sidecarAlive = @(Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue).Count -gt 0
    Write-Fail "process alive: qTrading=$appAlive, qtrading-pg-sidecar=$sidecarAlive"
    Write-Fail "sidecar state: $(Get-SidecarStateDigest)"
    Write-EnvironmentSnapshot
    return $false
}

# STEP 9b 的前提是「新版本 app 已完成启动期 init_db 迁移」，而 sidecar ready 只代表 PG 进程健康。
# 迁移本身耗时：空库要从 base 全量建 68 张表 + 索引，慢 runner 上可持续数十秒，此刻查询会报
# `relation "alembic_version" does not exist`——立即断言会把「迁移进行中」误判成「从未迁移」。
# 故按有限时间轮询到「出现且等于包内 head」，超时仍判失败并带出末次记录值与末次错误。
# 注意：轮询只解决时间竞态；迁移「是否被启动」由 onboarding 门控决定（见 Enable-SmokeOnboarding），
# 两者不是一回事——run 52496939236 是门控未放行，不是竞态。
function Wait-AlembicHeadReached([string]$PasswordFile, [string]$ExpectedHead, [int]$TimeoutSec = 300) {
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
    Write-Fail "alembic_version did not reach bundled head '$ExpectedHead' within ${TimeoutSec}s ($attempts attempts)"
    Write-Fail "last recorded value: '$recorded'"
    Write-Fail "last probe error: $lastError"
    Write-EnvironmentSnapshot
    return $false
}

# 等旧版完成自己的启动期迁移：STEP 4b 用它证明「旧库确实带着旧链 cursor 进入升级」。
# 判据是「cursor 连续 3 次轮询不变」（迁移按 revision 逐个提交，值稳定即已收敛），
# 而不是猜某个具体 revision——升级基线是动态解析的已发布版本，其链 head 不由本脚本掌握。
# 若旧版不支持 ASTOCK_CONFIG_FILE/TS_TOKEN（停在向导页），cursor 永不出现，这里直接判失败：
# 否则 STEP 9b 会退化成「空库跑全新链」却仍报绿，等于把「没验证增量升级」伪装成通过。
function Wait-OldVersionCursor([string]$PasswordFile, [int]$TimeoutSec = 300) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $lastValue = $null
    $stableCount = 0
    while ((Get-Date) -lt $deadline) {
        try {
            $password = Read-PgPassword -PasswordFile $PasswordFile
            $port = Get-PostgresPort -DataDir $PgDataDir
            $value = Invoke-Psql -Password $password -Port $port -Sql "select version_num from alembic_version"
        } catch {
            $value = $null
        }
        if ([string]::IsNullOrEmpty($value)) {
            $stableCount = 0
        } elseif ($value -eq $lastValue) {
            $stableCount++
            if ($stableCount -ge 3) { return $value }
        } else {
            $lastValue = $value
            $stableCount = 0
        }
        Start-Sleep -Seconds 5
    }
    if ([string]::IsNullOrEmpty($lastValue)) {
        Write-Fail "旧版未在 ${TimeoutSec}s 内写入 alembic_version（启动期迁移没有发生）"
        Write-EnvironmentSnapshot
        return $null
    }
    Write-Fail "旧版 cursor 在 ${TimeoutSec}s 内未收敛，last='$lastValue'"
    Write-EnvironmentSnapshot
    return $null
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
# run 42770696954 中 state.json 自述 running 且无 last_start_error，psql 却持续
# `password authentication failed`——两者不可能同时为真，仅记录 state 摘要无法定因，须区分：
#   (a) state.json / postmaster.pid 来自上一步 smoke（陈旧，指向已停止的旧集群）；
#   (b) 旧版实际使用了另一个 data dir / 密码文件（状态与探测目标错配）；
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

    # app 日志是「迁移为何没有发生」的唯一直接证据（向导页 / INIT_FAILED / 迁移异常都在这里）。
    # run 52496939236 的失败报告只带 sidecar.log，无法判断 app 停在哪一步（PG 健康 ≠ 迁移已执行）。
    $appLog = Join-Path $AppLogDir "latest.log"
    if (-not (Test-Path $appLog)) { $appLog = Join-Path $AppLogDir "app.log" }
    if (Test-Path $appLog) {
        Write-Fail "app.log tail 80 ($appLog):"
        Get-Content -Path $appLog -Tail 80 | ForEach-Object { Write-Fail "  | $_" }
    } else {
        Write-Fail "app log missing ($AppLogDir)"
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
            $content = (Get-Content -Path $probe -Raw) -replace "\s+", " "
            Write-Fail "content [$probe]: $content"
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

# 读取已安装包声明的版本（Inno Setup 写入 HKCU 卸载项，PrivilegesRequired=lowest）。
# Inno Setup 的卸载项键名固定为 <AppId>_is1（installer.iss 的 AppId，行内 {{ 是 Inno 转义）。
# DisplayName 受 AppVerName 缺省规则影响、不保证等于 AppName（run 42340112867 因精确匹配
# "AStockScreener" 取不到条目），故按 AppId 定位；取不到时返回 $null，不伪造版本。
$UninstallKeyName = "{7E6D0B44-BD44-4E46-8B5C-3A5F2D237C1A}_is1"
$UninstallRoots = @(
    "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall",
    "HKCU:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"
)

function ConvertTo-AppInfo($props, [string]$keyPath) {
    $names = $props.PSObject.Properties.Name
    $displayName = if ($names -contains "DisplayName") { [string]$props.DisplayName } else { "" }
    $version = if ($names -contains "DisplayVersion") { [string]$props.DisplayVersion } else { "" }
    if ([string]::IsNullOrEmpty($version) -and $displayName -match "(\d+\.\d+\.\d+)") {
        $version = $Matches[1]
    }
    return [pscustomobject]@{
        KeyPath     = $keyPath
        DisplayName = $displayName
        Version     = $version
    }
}

function Get-InstalledAppInfo {
    # 首选：AppId 键（Inno 固定命名，与 DisplayName 文案无关）
    foreach ($root in $UninstallRoots) {
        $keyPath = Join-Path $root $UninstallKeyName
        if (-not (Test-Path $keyPath)) { continue }
        $props = Get-ItemProperty -Path $keyPath -ErrorAction SilentlyContinue
        if ($null -ne $props) { return ConvertTo-AppInfo $props $keyPath }
    }
    # 兜底：键名规则变化时按 DisplayName 前缀取证，避免再次盲跑
    foreach ($root in $UninstallRoots) {
        if (-not (Test-Path $root)) { continue }
        foreach ($entry in @(Get-ChildItem -Path $root -ErrorAction SilentlyContinue)) {
            $props = Get-ItemProperty -Path $entry.PSPath -ErrorAction SilentlyContinue
            if ($null -eq $props) { continue }
            if (-not ($props.PSObject.Properties.Name -contains "DisplayName")) { continue }
            if (([string]$props.DisplayName) -like "AStockScreener*") {
                return ConvertTo-AppInfo $props $entry.PSPath
            }
        }
    }
    return $null
}

# ---- 主流程 ----
Write-Host "=== Phase 5 Upgrade Smoke Test ===" -ForegroundColor Yellow
Write-Host "InstallerPath: $InstallerPath"
Write-Host "OldVersion:    $OldVersion"
Write-Host "OldVariant:    $OldVariant"
Write-Host "VerifyRollback:$VerifyRollback"
Write-Host "AppInstallDir: $AppInstallDir"
Write-Host "PgDataDir:     $PgDataDir"

if (-not (Test-Path $InstallerPath)) {
    Write-Fail "InstallerPath not found: $InstallerPath"
    exit 1
}

try {
    # STEP 1: 清理环境（确保旧版本不存在）
    Write-Step "1. Cleanup existing installation"
    Stop-QtradingGraceful
    $uninstaller = Join-Path $AppInstallDir "unins000.exe"
    if (Test-Path $uninstaller) {
        # Inno Setup 卸载器是 GUI 程序，`&` 调用不等待其结束；必须 -Wait。
        Start-Process -FilePath $uninstaller -ArgumentList '/SILENT', '/NORESTART' -Wait | Out-Null
        Start-Sleep -Seconds 5
    }
    if (Test-Path $AppInstallDir) {
        Remove-Item -Recurse -Force $AppInstallDir -ErrorAction SilentlyContinue
    }
    # 注意：不删除 PgDataDir，保留以验证升级保留数据；但首次运行需清空以建立已知基线
    if (Test-Path $PgDataDir) {
        Remove-Item -Recurse -Force $PgDataDir -ErrorAction SilentlyContinue
    }
    # runtime\password 必须一并重置（run 42790317629 根因）：同 job 前序 smoke
    # （crash_recovery / running_app / uninstall）以候选版运行，其捆绑 sidecar
    # （sidecar-v0.1.1+）写入 PGPW2(DPAPI) 密文；而升级基线旧版捆绑的 sidecar
    # （sidecar-v0.1.0）不含 PGPW2 解码能力，面对「data 已清空 + PGPW2 密文残留」
    # 会把整串密文当明文密码 initdb，旧 sidecar 自身健康检查用同一字面量故假绿 ready，
    # 测试探针用 DPAPI 解密出的真密码则 28P01 连败。删除后旧版 fresh initdb 自生成
    # 明文密码文件，与真实旧版用户状态一致（v0.1.0 时代用户的密码文件本就是明文，
    # 新版 sidecar 读明文有 fallback，真实升级路径不受影响）；「密码文件跨升级保留」
    # 语义仍由 STEP 7 断言（此时文件由旧版生成后验证保留）。
    if (Test-Path $PgPasswordFile) {
        Remove-Item -Force $PgPasswordFile -ErrorAction SilentlyContinue
    }
    Write-Ok "Environment cleaned"

    # STEP 2: 下载并安装旧版本
    Write-Step "2. Download & install old version v$OldVersion"
    $oldInstaller = "$env:TEMP\AStockScreener-Setup-$OldVariant-$OldVersion.exe"
    Write-Host "  Downloading from GitHub Release v$OldVersion..."
    # 资产名由 installer.iss 的 OutputBaseFilename=AStockScreener-Setup-{#TargetVariant} 决定；
    # 单个 Release 同时含 embedded-cpu / embedded-cuda 资产，故须按变体精确匹配（glob 会命中多个，
    # gh 的 --output 只接受唯一资产），历史命名（embedded）通过 -OldVariant 显式指定。
    gh release download "v$OldVersion" --repo $env:GITHUB_REPOSITORY `
        --pattern "AStockScreener-Setup-$OldVariant.exe" `
        --output $oldInstaller 2>&1 | Out-Null
    if (-not (Test-Path $oldInstaller)) {
        throw "Failed to download old version installer v$OldVersion"
    }
    # Inno Setup 安装器是 GUI 程序，`&` 调用立即返回、不等待解包完成；必须 -Wait 并校验退出码。
    $oldInstallerProc = Start-Process -FilePath $oldInstaller -ArgumentList '/SILENT', '/NORESTART' -PassThru -Wait
    Assert-True ($oldInstallerProc.ExitCode -eq 0) "Old version installer finished (exit code: $($oldInstallerProc.ExitCode))"
    Assert-True (Test-Path $AppExePath) "Old version installed: $AppExePath"

    # STEP 3: 启动旧版 qTrading，等待 sidecar ready
    Write-Step "3. Start old version & wait for sidecar ready"
    # 旧版同样注入 onboarding 配置：让旧版把库迁到它自己的 head（v0.11.7 为 0045），
    # 这样 STEP 9b 覆盖的是「真实增量升级」（旧链 cursor → 新版旧链补丁 → 当前链 head），
    # 而不是「空库直接跑全新链」。旧版不支持 ASTOCK_CONFIG_FILE/TS_TOKEN 时退化为
    # 向导页（库保持空），STEP 9b 退化为全新链校验，不会假绿（alembic_version 必须等于包内 head）。
    Enable-SmokeOnboarding
    $proc = Start-Process -FilePath $AppExePath -PassThru
    $ready = Wait-SidecarReady
    Assert-True $ready "Sidecar ready (old version, status JSON: running + postgres_alive)"

    # STEP 4: 旧版运行期写入已提交的合成业务哨兵，并记录升级前 PG 根证据
    # （真实认证路径：runtime\password（旧版 sidecar 自生成，明文或 PGPW2 皆可经
    # Read-PgPassword 读取）+ postmaster.pid 端口 + install\bin\psql.exe）
    Write-Step "4. Write committed sentinel & record PG root evidence (old version)"
    $sentinel = "d17-t02-" + [Guid]::NewGuid().ToString("N")
    if (-not ($sentinel -match '^d17-t02-[0-9a-f]{32}$')) {
        throw "sentinel marker format invalid"
    }
    $portBefore = Get-PostgresPort -DataDir $PgDataDir
    Assert-True (Wait-AppDatabaseReady -PasswordFile $PgPasswordFile) "Application database '$PgDatabase' created (sidecar ready precedes ensure_database)"
    # 轮询成功即证明读到的密码被服务端接受；重读一次供后续 psql 使用，避免沿用启动前旧值。
    $pgPassword = Read-PgPassword -PasswordFile $PgPasswordFile
    $sentinelCreateSql = "create table if not exists $SentinelTable (id integer primary key, marker text not null)"
    $sentinelInsertSql = "insert into $SentinelTable (id, marker) values (1, '$sentinel') on conflict (id) do update set marker = excluded.marker"
    Invoke-Psql -Password $pgPassword -Port $portBefore -Sql $sentinelCreateSql | Out-Null
    Invoke-Psql -Password $pgPassword -Port $portBefore -Sql $sentinelInsertSql | Out-Null
    $sentinelReadBefore = Invoke-Psql -Password $pgPassword -Port $portBefore -Sql "select marker from $SentinelTable where id = 1"
    Assert-True ($sentinelReadBefore -eq $sentinel) "Synthetic sentinel committed & read back before upgrade"

    # STEP 4b: 等旧版完成自己的启动期迁移，证明「旧库带着旧链 cursor 进入升级」。
    # 少了这一步，旧版可能来不及迁移就被 STEP 5 杀掉，STEP 9b 会退化为「空库跑全新链」——
    # 判据仍报绿，但「迁移合一前的旧库能否增量升级」根本没被验证。
    Write-Step "4b. Wait for old version migration cursor (incremental upgrade precondition)"
    $oldCursor = Wait-OldVersionCursor -PasswordFile $PgPasswordFile
    Assert-True (-not ([string]::IsNullOrEmpty($oldCursor))) "Old version recorded alembic_version (rev=$oldCursor)"

    Assert-True (Test-Path $PgDataDir) "PGDATA dir exists before upgrade: $PgDataDir"
    Assert-True (Test-Path $PgVersionFile) "PG_VERSION exists before upgrade: $PgVersionFile"
    $pgVersionBefore = (Get-Content -Path $PgVersionFile -Raw).Trim()
    Assert-True ($pgVersionBefore.Length -gt 0) "PG_VERSION is non-empty before upgrade ($pgVersionBefore)"
    Assert-True (Test-Path $PgPasswordFile) "runtime password file exists before upgrade"
    Assert-True (Test-Path $PsqlExePath) "install psql exists before upgrade"

    # STEP 5: 模拟用户关闭（升级前必须完全退出，否则安装器会拒绝 / 产生文件锁竞争）
    Write-Step "5. Stop qTrading before upgrade"
    Stop-QtradingGraceful
    Start-Sleep -Seconds 3
    Assert-True ($null -eq (Get-Process -Name "AStockScreener" -ErrorAction SilentlyContinue)) "App process exited before upgrade"
    Assert-True ($null -eq (Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue)) "Sidecar process exited before upgrade"

    # STEP 6: 安装新版本（覆盖升级）
    Write-Step "6. Install new version (in-place upgrade)"
    # 同 STEP 2：GUI 安装器必须 -Wait + 校验退出码，否则会在解包完成前断言安装结果。
    $upgradeInstallerProc = Start-Process -FilePath $InstallerPath -ArgumentList '/SILENT', '/NORESTART' -PassThru -Wait
    Assert-True ($upgradeInstallerProc.ExitCode -eq 0) "New version installer finished (exit code: $($upgradeInstallerProc.ExitCode))"
    Assert-True (Test-Path $AppExePath) "New version installed (overwritten)"

    # STEP 7: 验证 PG 根完整保留且仍指向原库（PG_VERSION 内容未变，password/install 仍在）
    Write-Step "7. Verify PG root preserved after upgrade"
    Assert-True (Test-Path $PgDataDir) "PGDATA dir preserved: $PgDataDir"
    Assert-True (Test-Path $PgVersionFile) "PG_VERSION preserved: $PgVersionFile"
    $pgVersionAfter = (Get-Content -Path $PgVersionFile -Raw).Trim()
    Assert-True ($pgVersionAfter -eq $pgVersionBefore) "PG_VERSION unchanged after upgrade ($pgVersionAfter)"
    Assert-True (Test-Path $PgInstallDir) "install dir preserved: $PgInstallDir"
    Assert-True (Test-Path $PsqlExePath) "install psql preserved: $PsqlExePath"
    Assert-True (Test-Path $PgRuntimeDir) "runtime dir preserved: $PgRuntimeDir"
    Assert-True (Test-Path $PgPasswordFile) "runtime password file preserved: $PgPasswordFile"

    # STEP 8: 启动新版本，等待真实 ready（status JSON: running + postgres_alive）
    Write-Step "8. Start new version & wait for real sidecar ready"
    # onboarding 配置在 STEP 3 已注入且保持到本步：新版启动即执行 init_db
    # （旧链补丁 → 当前链 head），9b 才有断言对象（详见 Enable-SmokeOnboarding）。
    $proc2 = Start-Process -FilePath $AppExePath -PassThru
    $ready2 = Wait-SidecarReady
    Assert-True $ready2 "Sidecar ready (new version, existing data, status JSON: running + postgres_alive)"

    # STEP 9: 读回哨兵并断言与升级前完全一致（已提交事务在原库中仍可见）
    Write-Step "9. Read back sentinel after upgrade & assert exact match"
    $pgPasswordAfter = Read-PgPassword -PasswordFile $PgPasswordFile
    Assert-True (-not ([string]::IsNullOrEmpty($pgPasswordAfter))) "Preserved password file decrypts after upgrade"
    $portAfterUpgrade = Get-PostgresPort -DataDir $PgDataDir
    $sentinelAfterUpgrade = Invoke-Psql -Password $pgPasswordAfter -Port $portAfterUpgrade -Sql "select marker from $SentinelTable where id = 1"
    Assert-True ($sentinelAfterUpgrade -eq $sentinel) "Synthetic sentinel survived in-place upgrade unchanged"

    # STEP 9b: 断言应用层迁移真的把库推进到「包内 head」（D02-11 假绿盲区修复）
    # sidecar ready + 哨兵可读只证明 PG 进程健康：若迁移脚本缺失或 alembic_version
    # 与包内脚本对不上（orphan），bootstrap 会停在 INIT_FAILED，而 PG 仍然健康、
    # 哨兵仍可读，此前的判据会「假绿」。这里直接比对 alembic_version 与包内脚本 head。
    Write-Step "9b. Assert alembic_version reached the bundled head"
    $alembicVersionsDir = Join-Path $AppInstallDir "_internal\alembic\versions"
    Assert-True (Test-Path $alembicVersionsDir) "Bundled alembic scripts present: $alembicVersionsDir"
    # D02-11：合一前的旧链必须随包分发，否则 rev=0045 的存量库无从升级（orphan fail-closed）。
    # 单独断言，缺失时报「旧链没打包」而不是把它混进下面的 head 计算里。
    $legacyVersionsDir = Join-Path $AppInstallDir "_internal\alembic\legacy_versions\versions"
    Assert-True (Test-Path $legacyVersionsDir) "Bundled legacy migration chain present: $legacyVersionsDir"
    $alembicScriptFiles = @(Get-ChildItem -Path $alembicVersionsDir -Filter "*.py")
    Assert-True ($alembicScriptFiles.Count -gt 0) "Bundled alembic scripts found ($($alembicScriptFiles.Count))"
    $knownRevisions = @{}
    $childRevisions = @{}
    foreach ($scriptFile in $alembicScriptFiles) {
        $scriptText = Get-Content -Path $scriptFile.FullName -Raw
        # 兼容两种声明形态：`revision = "0057"` 与带注解的 `revision: str = "0045"`。
        # 只匹配前者会把旧版脚本整体漏掉，heads 计算退化为「只剩新包几个文件」而报出假单 head
        # （run 52878300156 实证：48 个脚本只认出 3 个，掩盖了 0045/0057 双 head）。
        $revMatch = [regex]::Match($scriptText, '(?m)^revision\s*(?::[^=\r\n]+)?=\s*"([^"]+)"')
        if ($revMatch.Success) { $knownRevisions[$revMatch.Groups[1].Value] = $true }
        $downMatch = [regex]::Match($scriptText, '(?m)^down_revision\s*(?::[^=\r\n]+)?=\s*(?:"([^"]+)"|None)')
        if ($downMatch.Success -and $downMatch.Groups[1].Success) { $childRevisions[$downMatch.Groups[1].Value] = $true }
    }
    $bundleHeads = @($knownRevisions.Keys | Where-Object { -not $childRevisions.ContainsKey($_) })
    Assert-True ($bundleHeads.Count -eq 1) "Bundled migration chain exposes a single head (found: $($bundleHeads -join ','))"
    $expectedHead = [string]$bundleHeads[0]
    # 不在此处直接查询：此刻 app 的 init_db 可能仍在跑（见 Wait-AlembicHeadReached 注释），
    # 立即查询会把迁移进行中误判为从未迁移。轮询到 head 才通过，超时仍失败。
    $headReached = Wait-AlembicHeadReached -PasswordFile $PgPasswordFile -ExpectedHead $expectedHead
    Assert-True $headReached "alembic_version matches bundled head ($expectedHead)"

    Stop-QtradingGraceful
    # 候选版本判据已完成，撤回注入：回滚腿的旧版必须回到真实旧版用户态（无配置 → 向导页）。
    Disable-SmokeOnboarding

    # STEP 10: 回滚腿（G4 §205：候选包 → 旧恢复包）
    # 仅证明「同一数据目录可从候选包回退到旧恢复包且业务数据不变」；
    # 候选版本标识仅记录不判等（dispatch 构建可能将 AppVersion 写成分支名）。
    if ($VerifyRollback) {
        Write-Step "10. Rollback: restore baseline package over candidate"
        $candidateInfo = Get-InstalledAppInfo
        if ($null -eq $candidateInfo) {
            Write-Host "  Installed (candidate): uninstall entry not found ($UninstallKeyName)"
        } else {
            Write-Host "  Installed (candidate): $($candidateInfo.DisplayName) / version='$($candidateInfo.Version)'"
        }
        Stop-QtradingGraceful
        Assert-True ($null -eq (Get-Process -Name "AStockScreener" -ErrorAction SilentlyContinue)) "App process exited before rollback"
        Assert-True ($null -eq (Get-Process -Name "qtrading-pg-sidecar" -ErrorAction SilentlyContinue)) "Sidecar process exited before rollback"

        $rollbackProc = Start-Process -FilePath $oldInstaller -ArgumentList '/SILENT', '/NORESTART' -PassThru -Wait
        Assert-True ($rollbackProc.ExitCode -eq 0) "Restore installer finished (exit code: $($rollbackProc.ExitCode))"
        Assert-True (Test-Path $AppExePath) "Restored package installed: $AppExePath"

        $restoredInfo = Get-InstalledAppInfo
        Assert-True ($null -ne $restoredInfo) "Restored package registered in Add/Remove Programs ($UninstallKeyName)"
        $restoredVersion = $restoredInfo.Version
        Assert-True (-not [string]::IsNullOrEmpty($restoredVersion)) "Restored package declares a version"
        # 发布构建以 github.ref_name（形如 v0.11.3）作为 ISCC /DMyAppVersion，故 DisplayVersion
        # 带 v 前缀而 $OldVersion 已去前缀；比较前归一化，不修改断言目标版本。
        $restoredVersionNormalized = $restoredVersion.TrimStart('v', 'V')
        Assert-True ($restoredVersionNormalized -eq $OldVersion) "Restored version matches baseline ($restoredVersionNormalized vs $OldVersion)"
        Assert-True (Test-Path $PgVersionFile) "PG_VERSION preserved after rollback: $PgVersionFile"

        $proc3 = Start-Process -FilePath $AppExePath -PassThru
        $ready3 = Wait-SidecarReady
        Assert-True $ready3 "Sidecar ready (restored version, status JSON: running + postgres_alive)"

        $pgPasswordRollback = Read-PgPassword -PasswordFile $PgPasswordFile
        $portAfterRollback = Get-PostgresPort -DataDir $PgDataDir
        $sentinelAfterRollback = Invoke-Psql -Password $pgPasswordRollback -Port $portAfterRollback -Sql "select marker from $SentinelTable where id = 1"
        Assert-True ($sentinelAfterRollback -eq $sentinel) "Synthetic sentinel survived rollback unchanged"

        Stop-QtradingGraceful
    }

    Write-Host "`n=== UPGRADE SMOKE TEST PASSED ===" -ForegroundColor Green
    exit 0
}
catch {
    Write-Host "`n=== UPGRADE SMOKE TEST FAILED ===" -ForegroundColor Red
    Write-Host "Error: $_" -ForegroundColor Red
    Write-Host "Stack: $($_.ScriptStackTrace)" -ForegroundColor Red
    # 清理残留进程
    Stop-QtradingGraceful
    exit 1
}
