#ifndef MyAppVersion
; ADR-0017: 本地兜底默认值，仅为本地裸跑 ISCC 可编译；CI/发布构建始终经 /DMyAppVersion=<tag> 注入真实版本。
#define MyAppVersion "0.0.0-local"
#endif

#ifndef TargetVariant
#define TargetVariant "unknown"
#endif

[Setup]
; Stable AppId for in-place upgrades. Do not change after release.
AppId={{7E6D0B44-BD44-4E46-8B5C-3A5F2D237C1A}
AppName=AStockScreener
AppVersion={#MyAppVersion}
AppPublisher=QTrading
; Force user-level installation to prevent UAC / access denied issues
DefaultDirName={localappdata}\Programs\AStockScreener
DefaultGroupName=AStockScreener
DisableProgramGroupPage=yes
OutputBaseFilename=AStockScreener-Setup-{#TargetVariant}
OutputDir=Output
Compression=lzma2/ultra64
SolidCompression=yes
PrivilegesRequired=lowest
SetupIconFile=assets\hope.ico
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "chinesesimplified"; MessagesFile: "assets\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; 包内 Alembic 脚本树每次构建整体替换，必须先删旧树：覆盖安装不清理「新包已不存在的旧文件」
; （[Files] 用 ignoreversion + recursesubdirs 只会覆盖同名文件）。实测 run 52878300156：
; v0.11.7 → 候选包覆盖安装后 _internal\alembic\versions 里残留旧版 45 个脚本 + 新包 3 个，
; Alembic ScriptDirectory 因此看到两条互不相连的链（head=0045 与 head=0057），
; get_current_head() 抛 MultipleHeads，启动期迁移直接失败（INIT_FAILED），存量用户升级即不可用。
; 目录内的脚本全部随包分发、不含用户数据，删除安全。
Type: filesandordirs; Name: "{app}\_internal\alembic"

[Files]
; common: 递归收集 PyInstaller 产物，排除 sidecar binary（仅 embedded variants 收集）。
; maintenance 脚本位于 resources/ 不在 dist/AStockScreener/ 下，无需 Excludes。
Source: "dist\AStockScreener\*"; DestDir: "{app}"; Excludes: "\_internal\sidecars\"; Flags: ignoreversion recursesubdirs createallsubdirs
#if TargetVariant == "embedded-cpu" || TargetVariant == "embedded-cuda"
; embedded variants: 收集 sidecar binary（PyInstaller 产物中存在时，避免无 sidecar 构建时 iscc 报错）
#ifexist "dist\AStockScreener\_internal\sidecars\qtrading-pg-sidecar.exe"
Source: "dist\AStockScreener\_internal\sidecars\*"; DestDir: "{app}\_internal\sidecars"; Flags: ignoreversion recursesubdirs createallsubdirs
#endif
; embedded variants: 收集离线维护脚本（pg_plan §16.2）
Source: "resources\maintenance\*"; DestDir: "{app}\resources\maintenance"; Flags: ignoreversion recursesubdirs createallsubdirs
#endif

[Icons]
Name: "{group}\AStockScreener"; Filename: "{app}\AStockScreener.exe"
Name: "{autodesktop}\AStockScreener"; Filename: "{app}\AStockScreener.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\AStockScreener.exe"; Description: "启动 AStockScreener"; Flags: nowait postinstall skipifsilent

#if TargetVariant == "embedded-cpu" || TargetVariant == "embedded-cuda"
[UninstallRun]
; Phase 5 失败注入 #32 配套：卸载前先 stop sidecar（防止文件占用）；Check 确保开发环境无 sidecar binary 时不报错
; --data-dir 路径与 resources/maintenance/README-maintenance.md 一致（platformdirs 默认；Windows 追加 author=appname，故为 qTrading\qTrading 两层）
Filename: "{app}\_internal\sidecars\qtrading-pg-sidecar.exe"; Parameters: "stop --data-dir ""{localappdata}\qTrading\qTrading\postgres\16\data"""; Flags: runhidden; RunOnceId: "StopSidecar"; Check: SidecarExists
#endif

[Code]
// Phase 5 失败注入 #32 + P1-11 + B06：所有变体在 AStockScreener.exe 运行中均拒绝安装升级；
// embedded-* 变体额外检测 qtrading-pg-sidecar.exe 与卸载前 SidecarExists()。
// 使用 tasklist + find（Windows 原生，无需 PowerShell，Inno Setup Exec 调用 cmd 更稳定）
// find 返回 0 表示找到匹配（进程存在），非 0 表示未找到
function IsProcessRunning(const ProcessName: String): Boolean;
var
  ResultCode: Integer;
begin
  Result := False;
  if Exec(ExpandConstant('{cmd}'), '/C tasklist /FI "IMAGENAME eq ' + ProcessName + '" | find "' + ProcessName + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    if ResultCode = 0 then
      Result := True;
  end;
end;

function InitializeSetup(): Boolean;
begin
  if IsProcessRunning('AStockScreener.exe') then
  begin
    // /SILENT 与 /VERYSILENT 下不得弹模态框：安装脚本（CI 冒烟）需能拿到退出码，
    // 否则 MsgBox 会挂起等待点击，Start-Process -Wait 永不返回（run 40988072135 即此现象）
    if not WizardSilent() then
      MsgBox('AStockScreener 正在运行，请先关闭后再升级。', mbError, MB_OK);
    // 拒绝原因认证（RUNNING-01）：/LOG 下写入受控日志行，供安装包冒烟脚本区分
    // 「运行中守卫拒绝」与磁盘/权限等安装内部故障（后者同样非零退出码）。
    Log('qtrading.setup-guard.refused reason=running-app');
    Result := False;
    Exit;
  end;
#if TargetVariant == "embedded-cpu" || TargetVariant == "embedded-cuda"
  // P1-11: sidecar 运行中（用户手动启动维护实例或异常残留）也拒绝安装，
  // 避免升级期间 sidecar 持有 PGDATA 文件锁导致 [UninstallRun] stop 失败
  if IsProcessRunning('qtrading-pg-sidecar.exe') then
  begin
    // 同上：静默模式不弹框，只返回拒绝（非零退出码）
    if not WizardSilent() then
      MsgBox('qTrading 数据库服务正在运行，请先关闭 qTrading 后再升级。', mbError, MB_OK);
    // 同上：受控日志行区分 sidecar 守卫拒绝（RUNNING-01）。
    Log('qtrading.setup-guard.refused reason=running-sidecar');
    Result := False;
    Exit;
  end;
#endif
  Result := True;
end;

#if TargetVariant == "embedded-cpu" || TargetVariant == "embedded-cuda"
// Check 函数：sidecar binary 存在时才执行 [UninstallRun] 中的 stop 命令
// 开发环境或 standard variant 升级到 embedded variants（无 sidecar binary）时不报错
function SidecarExists(): Boolean;
begin
  Result := FileExists(ExpandConstant('{app}\_internal\sidecars\qtrading-pg-sidecar.exe'));
end;
#endif

