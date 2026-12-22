//! 离线维护命令（pg_plan §13.2）：doctor / dump / restore / maintenance-shell。
//!
//! - doctor：只读诊断（§13.5 诊断包数据源），输出 doctor JSON + issues 汇总，永不修改 PGDATA。
//! - dump：运行中实例直连 `pg_dump`（SQL 级，不占锁，§13.3 AI-28）；离线则持锁起临时实例。
//! - restore：恢复到新目录不覆盖原目录（§12.2），复用既有密码（AI-29），临时实例 + pg_restore；
//!   显式目标使用独立 runtime 时写入同一密码，保证目标布局可独立启动（D16-F05）。
//! - maintenance-shell：持锁起临时维护实例，输出脱敏连接信息，等用户结束后优雅停止。
//!
//! 恢复后 schema 停留于备份时点；Alembic 补平由 app 下次启动的既有迁移流程负责（Phase 2+，§12.2 step 7）。

use crate::cli;
use crate::commands::state_file_condition;
use crate::exit_codes;
use crate::lockfile::{AcquireError, MaintenanceLock};
use crate::logging;
use crate::password;
use crate::paths::Layout;
use crate::pgbin;
use crate::preflight;
use crate::process_identity;
use crate::protocol;
use crate::run;
use crate::setup::{self, DataDirState};
use crate::state;
use serde::Serialize;
use std::ffi::{OsStr, OsString};
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

const DUMP_TIMEOUT: Duration = Duration::from_secs(3600);
const LISTEN_LOCAL: &str = "127.0.0.1";
/// reset-password 临时 trust 窗口写入的 `pg_hba.conf` 内容（仅本机回环免密，D02-05）。
const TRUST_HBA: &str = "host all all 127.0.0.1/32 trust\n";
/// trust 窗口内使用的占位密码：trust 模式下 postgres 忽略 `PGPASSWORD`，不是真实凭据（R10）。
const TRUST_MODE_DUMMY_PASSWORD: &str = "reset-trust-bypass-not-verified";

/// SQL 标识符白名单：`[A-Za-z_][A-Za-z0-9_]*` 且长度 ≤ 63（PostgreSQL NAMEDATALEN-1）。
///
/// 会进入 SQL 文本的标识符（超级用户名 `ALTER USER <name> PASSWORD` 等）必须先经此
/// 校验，Python 侧同样校验；此处独立校验防止直接调用 CLI 绕过（R4：SQL 注入）。
pub(crate) fn validate_identifier(value: &str, what: &str) -> Result<(), u8> {
    if is_standard_identifier(value) {
        Ok(())
    } else {
        eprintln!("[sidecar] {what}非法（须为 [A-Za-z_][A-Za-z0-9_]*，长度 ≤ 63）: {value:?}");
        Err(exit_codes::ARGUMENT_ERROR)
    }
}

/// 标识符是否满足维护命令白名单（[`validate_identifier`] 与 doctor 兼容诊断共用同一判据）。
fn is_standard_identifier(value: &str) -> bool {
    let mut chars = value.chars();
    let first_ok = chars
        .next()
        .map(|c| c.is_ascii_alphabetic() || c == '_')
        .unwrap_or(false);
    let rest_ok = chars.all(|c| c.is_ascii_alphanumeric() || c == '_');
    first_ok && rest_ok && value.len() <= 63
}

/// dump 的标识符校验：库名/用户名只作为 argv 传给 `pg_dump`/`psql`（永不进入 SQL 文本），
/// 因此对存量集群的非标名称放行，仅拒绝空值与控制字符（换行/NUL 等）。
///
/// 这是存量非标名称集群的**导出迁移路径**：run 不再拒绝既有集群启动，dump 仍可导出，
/// 恢复/改密需要标准名称的集群（新集群由 run 前置白名单保证）。
fn validate_dump_identifier(value: &str, what: &str) -> Result<(), u8> {
    if !value.is_empty() && !value.chars().any(|c| c.is_control()) {
        Ok(())
    } else {
        eprintln!("[sidecar] {what}非法（不得为空或含控制字符）: {value:?}");
        Err(exit_codes::ARGUMENT_ERROR)
    }
}

/// 业务库名白名单（UIR-F16-002；库名会进入 `CREATE DATABASE "<name>"` 的 SQL 文本）。
fn validate_database_name(name: &str) -> Result<(), u8> {
    validate_identifier(name, "数据库名")
}

/// 超级用户名白名单校验（M23：reset-password 需按实例实际超级用户改密）。
///
/// 用户名会进入 `ALTER USER <name> PASSWORD ...` 的 SQL 文本，白名单校验是注入防护。
fn validate_username(name: &str) -> Result<(), u8> {
    validate_identifier(name, "用户名")
}

fn acquire_lock(layout: &Layout) -> Result<MaintenanceLock, u8> {
    match MaintenanceLock::try_acquire(&layout.lock_file) {
        Ok(l) => Ok(l),
        Err(AcquireError::Conflict) => {
            eprintln!(
                "[sidecar] 维护锁冲突：qTrading 或另一维护进程正在使用 {}；请先关闭后重试",
                layout.data_dir.display()
            );
            Err(exit_codes::LOCK_CONFLICT)
        }
        Err(AcquireError::Io(e)) => {
            eprintln!(
                "[sidecar] 维护锁获取失败 {}: {e}",
                layout.lock_file.display()
            );
            Err(exit_codes::LOCK_CONFLICT)
        }
    }
}

/// D16-F03 / D02-07：restore、maintenance-shell 等维护流程在 setup/initdb/目录切换
/// 或启动临时实例前，确认源 PGDATA 没有仍在运行的实例。
///
/// 维护锁只排除协作进程（qTrading / 其他 sidecar）。sidecar 崩溃或被 kill 后锁由
/// OS 释放，但 postgres 可能仍在运行；锁可获取 ≠ 源集群已停止。因此必须在任何
/// setup/initdb/目录切换前读取源 `postmaster.pid` 并复用 F02 的归属校验：
///
/// - 无 pid 文件 / PID 已不存在（含僵尸）→ 视为已停止，允许继续（原目录损坏也可恢复）；
/// - PID 仍存活且可证明属于本源 PGDATA → `LOCK_CONFLICT`，提示先 stop，不自动杀；
/// - PID 仍存活但无法证明归属 → fail closed，同样 `LOCK_CONFLICT`（绝不发送信号）。
///
/// 损坏目录中不可解析的 pid 文件按 fail closed 处理（D02-05）：文件存在说明上次实例未
/// 正常退出，无法证明其已停止时不得在其上启动第二实例；只有「文件不存在」才视为已停止
/// （原目录完全损坏、连 pid 文件都没有的恢复路径不受影响）。
fn ensure_source_cluster_idle(layout: &Layout, phase: &str) -> Result<(), u8> {
    let Some(info) = pgbin::read_postmaster_pid(&layout.data_dir) else {
        // D02-05：文件存在但首行不是合法 PID（截断/损坏）→ 无法证伪活实例，fail closed。
        if pid_file_present(&layout.data_dir) {
            eprintln!(
                "[sidecar] {phase}：postmaster.pid 存在但无法解析（PID 行缺失或非数字）：{}。\
                 无法证明该 PGDATA 没有活实例，按 fail closed 拒绝继续（exit {}）；\
                 请先执行 `qtrading-pg-sidecar doctor --data-dir` 确认实例状态，\
                 确认无 postgres 运行后人工移走该文件再重试",
                layout.data_dir.display(),
                exit_codes::LOCK_CONFLICT
            );
            return Err(exit_codes::LOCK_CONFLICT);
        }
        return Ok(());
    };
    if !pgbin::process_alive(info.pid) {
        tracing::warn!(
            "stale postmaster.pid (pid {}) ignored before maintenance ({phase})",
            info.pid
        );
        return Ok(());
    }

    let stop_hint = format!(
        "请先执行 `qtrading-pg-sidecar stop --data-dir {}`，确认实例已停止后重试",
        layout.data_dir.display()
    );
    match process_identity::capture_cluster_identity_from_info(
        &layout.data_dir,
        &layout.install_dir,
        &info,
    ) {
        Ok(identity) => {
            eprintln!(
                "[sidecar] {phase}：源 PGDATA 仍有 PostgreSQL 实例在运行（pid {}，启动于 {}）。\
                 本维护流程不会自动停止或切换正在使用的数据目录；{stop_hint}。",
                identity.pid, identity.postmaster_started_at
            );
            Err(exit_codes::LOCK_CONFLICT)
        }
        // 存活探测与身份读取之间进程已退出（含僵尸）：按已停止处理，绝不发送信号。
        Err(e) if e.is_not_running() => {
            tracing::warn!(
                "postgres pid {} exited during maintenance guard ({phase}): {e}",
                info.pid
            );
            Ok(())
        }
        Err(e) => {
            eprintln!(
                "[sidecar] {phase}：PID {} 在运行但无法证明其属于源 PGDATA {}（{e}）。\
                 本维护流程按 fail closed 拒绝继续，不会向该 PID 发送信号；{stop_hint}，\
                 或人工确认该进程归属后重试。",
                info.pid,
                layout.data_dir.display()
            );
            Err(exit_codes::LOCK_CONFLICT)
        }
    }
}

// ---- dump 输出所有权（D16-F06） ----
//
// 同一输出路径的并发 dump 必须互斥：即使在线 dump 不占 PGDATA 维护锁，也不能让两个
// 进程共用同一临时文件。使用输出旁路的独立锁文件（进程死亡自动释放），并为本次任务
// 申请唯一 `create_new` 临时路径；清理时只删除本任务临时文件。

const DUMP_OUTPUT_LOCK_SUFFIX: &str = ".lock";
const DUMP_PARTIAL_ATTEMPTS: u8 = 8;

/// 追加后缀到完整路径（保留非 UTF-8 路径，不做 display/format 有损转换）。
fn sibling_with_suffix(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_os_string();
    name.push(suffix);
    PathBuf::from(name)
}

fn output_lock_path(output: &Path) -> PathBuf {
    sibling_with_suffix(output, DUMP_OUTPUT_LOCK_SUFFIX)
}

/// 获取输出级排他锁（不占 PGDATA 维护锁）。
///
/// 冲突返回 `DUMP_RESTORE_FAILED` 而非维护锁 exit 50：调用方需要区分「qTrading 占用
/// PGDATA」与「另一个 dump 正在写同一输出文件」，且 Python 对 50 的提示是关闭应用。
fn acquire_output_lock(output: &Path) -> Result<MaintenanceLock, u8> {
    let lock_path = output_lock_path(output);
    match MaintenanceLock::try_acquire(&lock_path) {
        Ok(l) => Ok(l),
        Err(AcquireError::Conflict) => {
            eprintln!(
                "[sidecar] 输出锁冲突：另一个 dump 任务正在写同一备份文件 {}；请等待其完成或改用其他输出路径",
                output.display()
            );
            Err(exit_codes::DUMP_RESTORE_FAILED)
        }
        Err(AcquireError::Io(e)) => {
            eprintln!("[sidecar] 输出锁创建/获取失败 {}: {e}", lock_path.display());
            Err(exit_codes::DUMP_RESTORE_FAILED)
        }
    }
}

/// 最终备份已存在时拒绝（含目录与悬空符号链接），不无提示覆盖。
fn ensure_output_absent(output: &Path) -> Result<(), u8> {
    match std::fs::symlink_metadata(output) {
        Ok(_) => {
            eprintln!(
                "[sidecar] 备份输出已存在，拒绝覆盖（请改用新的输出路径或先自行移走旧备份）：{}",
                output.display()
            );
            Err(exit_codes::DUMP_RESTORE_FAILED)
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => {
            eprintln!("[sidecar] 无法检查备份输出路径 {}: {e}", output.display());
            Err(exit_codes::DUMP_RESTORE_FAILED)
        }
    }
}

/// 为本次 dump 独占一个唯一临时路径（同目录，保证 rename 不跨文件系统）。
///
/// 用 `create_new` 原子占名，拒绝复用 `<output>.partial` 这种共享固定名；名称以
/// `.partial` 结尾，崩溃残留仍可被 doctor 的 `dump_partials` 扫描识别。
fn claim_unique_partial(output: &Path) -> Result<PathBuf, u8> {
    let pid = std::process::id();
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    for attempt in 0..DUMP_PARTIAL_ATTEMPTS {
        let suffix = format!(".{pid}-{nanos}-{attempt}.partial");
        let path = sibling_with_suffix(output, &suffix);
        match std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
        {
            Ok(file) => {
                // 立即关闭句柄：pg_dump 会以自己的写句柄截断写入该文件。
                drop(file);
                return Ok(path);
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => {
                eprintln!("[sidecar] dump 临时文件创建失败 {}: {e}", path.display());
                return Err(exit_codes::DUMP_RESTORE_FAILED);
            }
        }
    }
    eprintln!(
        "[sidecar] 无法为备份生成唯一临时路径（同名冲突过多）：{}",
        output.display()
    );
    Err(exit_codes::DUMP_RESTORE_FAILED)
}

/// 本次 dump 的临时文件守卫：除成功改名外，任何提前返回/失败都删除本任务临时文件。
///
/// 只持有本任务经 `create_new` 独占的路径，绝不删除 `<output>.partial` 这类共享名。
struct PartialGuard {
    path: PathBuf,
    armed: bool,
}

impl PartialGuard {
    fn new(path: PathBuf) -> Self {
        Self { path, armed: true }
    }

    fn path(&self) -> &Path {
        &self.path
    }

    /// 临时文件已 rename 成最终文件，无需再清理。
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for PartialGuard {
    fn drop(&mut self) {
        if self.armed {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

fn load_password(layout: &Layout) -> Result<String, u8> {
    match password::read_password_file(&layout.password_file) {
        Some(p) => {
            logging::register_secret(&p);
            Ok(p)
        }
        None => {
            eprintln!(
                "[sidecar] 密码文件缺失（{}）：若密码丢失请先走 reset-password 流程（§13.7.8）",
                layout.password_file.display()
            );
            Err(exit_codes::PASSWORD_FAILED)
        }
    }
}

/// 测试注入：固定 restore/bak 时间戳（仅故障路径回归用，非法值忽略）。
///
/// 默认模式恢复目录名只含秒级时间戳，回归「时钟回拨/预存同名目录」需要可预期的名字；
/// 与 `QTRADING_PG_SIDECAR_INJECT_INITDB_FAIL` 同款 env override 模式（非 cfg(test)）。
const FORCE_RESTORE_TS_ENV: &str = "QTRADING_PG_SIDECAR_FORCE_RESTORE_TS";

fn injected_ts(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || !trimmed.chars().all(|c| c.is_ascii_alphanumeric()) {
        return None;
    }
    Some(trimmed.to_string())
}

/// 目录名用紧凑时间戳（`20260721T153000Z`）。
fn ts_compact() -> String {
    if let Ok(raw) = std::env::var(FORCE_RESTORE_TS_ENV) {
        if let Some(forced) = injected_ts(&raw) {
            return forced;
        }
    }
    run::utc_now_iso8601()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect()
}

// ---- doctor ----

#[derive(Serialize, Debug)]
struct Issue {
    code: &'static str,
    /// "error" = run 必然失败；"warning" = 可运行但需关注
    severity: &'static str,
    message: String,
}

#[derive(Serialize, Debug)]
struct DoctorJson {
    schema: &'static str,
    data_dir: String,
    initialized: bool,
    pg_version: Option<u32>,
    bundled_pg_major: Option<u32>,
    version_match: bool,
    critical_files_missing: Vec<String>,
    install_dir_complete: bool,
    missing_tools: Vec<String>,
    lock_held: bool,
    postmaster_pid: Option<u32>,
    postgres_alive: bool,
    /// 运行中实例的实际监听端口（来自 postmaster.pid，仅进程存活时取值）。
    /// 未运行 / pid 残留 / 端口缺失或非法时为 null（未知），不回退到配置端口。
    port: Option<u16>,
    stale_postmaster_pid: bool,
    cluster_state: Option<String>,
    control_data_readable: bool,
    data_checksums: Option<bool>,
    hba_matches_template: Option<bool>,
    managed_block_drift: Vec<String>,
    password_file_present: bool,
    password_file_perms_ok: bool,
    fs_kind: String,
    fs_supported: bool,
    free_bytes: Option<u64>,
    cloud_sync_feature: Option<String>,
    state_file: &'static str,
    runtime_status: Option<String>,
    last_start_error: Option<String>,
    last_stop_mode: Option<String>,
    kill_fallback_count: u32,
    /// §13.7.44 / §7.5 残留物扫描：兄弟目录中检测到的 `<data_dir_name>.restore-*` 目录。
    restore_residuals: Vec<String>,
    /// §13.7.44 / §7.5 残留物扫描：兄弟目录中检测到的 `*.partial` 文件（dump 中断残留）。
    dump_partials: Vec<String>,
    issues: Vec<Issue>,
}

/// 运行中 postmaster 的监听端口（可信运行态）。
///
/// 仅当 PostgreSQL 进程实际存活时取 `postmaster.pid` 中记录的端口；
/// 进程已死（pid 残留）、端口缺失或为 0 时返回 `None`（未知），
/// 不回退到任何配置端口（调用方不得用外置配置补位）。
fn runtime_port(pm: Option<&pgbin::PostmasterInfo>, postgres_alive: bool) -> Option<u16> {
    if !postgres_alive {
        return None;
    }
    pm.and_then(|i| i.port).filter(|p| *p > 0)
}

/// 组装 doctor 诊断 JSON（不写 stdout），供 CLI 输出与单测断言复用。
#[cfg(test)]
fn build_doctor_json(data_dir: &Path) -> DoctorJson {
    build_doctor_json_with_fs(data_dir, preflight::FsKind::from_env_override())
}

/// 同 [`build_doctor_json`]，但文件系统类型可由调用方注入（`None` = 实际探测）。
///
/// 生产路径经 `QTRADING_PG_SIDECAR_FORCE_FS_KIND` 覆盖；该 env 是进程全局状态，
/// 单测注入可避免并行测试串扰（见 preflight 的 env 覆盖测试）。
#[cfg(test)]
fn build_doctor_json_with_fs(
    data_dir: &Path,
    fs_override: Option<preflight::FsKind>,
) -> DoctorJson {
    let layout = Layout::from_data_dir(data_dir, None, None, None);
    build_doctor_json_for_layout(&layout, fs_override)
}

/// 按给定布局组装 doctor JSON（自定义 `--install-dir` 的诊断入口）。
fn build_doctor_json_for_layout(
    layout: &Layout,
    fs_override: Option<preflight::FsKind>,
) -> DoctorJson {
    let mut issues: Vec<Issue> = Vec::new();
    let error = |code: &'static str, message: String| Issue {
        code,
        severity: "error",
        message,
    };
    let warning = |code: &'static str, message: String| Issue {
        code,
        severity: "warning",
        message,
    };

    // -- 数据目录形态 --
    let initialized = layout.data_dir.join("PG_VERSION").exists();
    let nonempty = layout.data_dir.exists()
        && std::fs::read_dir(&layout.data_dir)
            .map(|mut r| r.next().is_some())
            .unwrap_or(false);
    if nonempty && !initialized {
        issues.push(error(
            "nonempty_no_pg_version",
            "数据目录非空但 PG_VERSION 缺失（initdb 中断残留或误指目录），run 将返回 exit 40"
                .into(),
        ));
    }
    let pg_version = setup::read_pg_major(&layout.data_dir);
    let bundled_major = setup::bundled_pg_major();
    let version_match = match (pg_version, bundled_major) {
        (Some(found), Some(want)) => found == want,
        (None, _) => !initialized, // 未初始化不算不匹配
        (Some(_), None) => true,   // bundled 版本未知时不判定不匹配
    };
    if initialized && !version_match {
        issues.push(error(
            "version_mismatch",
            format!("PG_VERSION 主版本 {pg_version:?} 与内置 PostgreSQL {bundled_major:?} 不匹配，需走迁移流程"),
        ));
    }
    let critical_files_missing: Vec<String> = if initialized {
        ["global/pg_control", "base", "postgresql.conf"]
            .iter()
            .filter(|f| !layout.data_dir.join(f).exists())
            .map(|f| f.to_string())
            .collect()
    } else {
        Vec::new()
    };
    if !critical_files_missing.is_empty() {
        issues.push(error(
            "critical_files_missing",
            format!(
                "关键文件缺失：{}（§13.7.37）",
                critical_files_missing.join(", ")
            ),
        ));
    }

    // -- install dir --
    let marker = layout.install_dir.join(setup::SETUP_COMPLETE_MARKER);
    let missing_tools: Vec<String> = pgbin::missing_tools(&layout.install_dir)
        .iter()
        .map(|s| s.to_string())
        .collect();
    let install_dir_complete = marker.exists() && missing_tools.is_empty();
    if !install_dir_complete {
        issues.push(warning(
            "install_incomplete",
            "install dir 缺少 .setup-complete 或关键工具，下次 run 将重做 setup（§16.2）".into(),
        ));
    }

    // -- 进程与锁 --
    let pm = pgbin::read_postmaster_pid(&layout.data_dir);
    let postgres_alive = pm.as_ref().is_some_and(|i| pgbin::process_alive(i.pid));
    // 实际监听端口只取可信运行态（进程存活时的 postmaster.pid），供 UI 状态面板展示
    let port = runtime_port(pm.as_ref(), postgres_alive);
    let stale_postmaster_pid = pm.is_some() && !postgres_alive;
    if stale_postmaster_pid {
        issues.push(warning(
            "stale_postmaster_pid",
            "postmaster.pid 残留但进程已死（sidecar 崩溃痕迹）；run/stop 会自动清理".into(),
        ));
    }
    let lock_held = MaintenanceLock::is_held(&layout.lock_file);

    // -- pg_control --
    let control = if initialized {
        pgbin::read_control_data(&layout.install_dir, &layout.data_dir)
    } else {
        None
    };
    let control_data_readable = !initialized || control.is_some();
    if initialized && control.is_none() {
        issues.push(error(
            "pg_control_unreadable",
            "pg_controldata 不可读（pg_control 损坏嫌疑，§13.7.36）；禁止 pg_resetwal，请从备份恢复".into(),
        ));
    }
    if let Some(c) = &control {
        if c.cluster_state != "shut down" && c.cluster_state != "in production" && !postgres_alive {
            issues.push(warning(
                "cluster_state_abnormal",
                format!(
                    "cluster state = \"{}\"（上次未干净关闭，下次启动将进入 crash recovery）",
                    c.cluster_state
                ),
            ));
        }
    }

    // -- 配置漂移（仅已初始化时评估） --
    let hba_matches = initialized.then(|| setup::hba_matches_template(&layout.data_dir));
    if hba_matches == Some(false) {
        issues.push(warning(
            "hba_drift",
            "pg_hba.conf 与 sidecar 模板不一致，下次 run 将重写（§13.7.33）".into(),
        ));
    }
    let managed_drift: Vec<String> = if initialized {
        setup::managed_block_drift(&layout.data_dir)
            .iter()
            .map(|s| s.to_string())
            .collect()
    } else {
        Vec::new()
    };
    if !managed_drift.is_empty() {
        issues.push(warning(
            "managed_block_drift",
            format!(
                "postgresql.conf 受管参数漂移：{}，下次 run 将自修复",
                managed_drift.join(", ")
            ),
        ));
    }

    // -- 密码文件 --
    let password_file_present = layout.password_file.exists();
    let password_file_perms_ok = password::password_file_perms_ok(&layout.password_file);
    if initialized && !password_file_present {
        issues.push(error(
            "password_file_missing",
            "密码文件缺失但 PGDATA 已存在（§13.7.8/§13.7.46），run 将返回 exit 16".into(),
        ));
    }
    if password_file_present && !password_file_perms_ok {
        issues.push(warning(
            "password_file_perms",
            "password file 权限过宽（Unix 要求 0600），preflight 将拒绝启动".into(),
        ));
    }

    // -- 环境 --
    let fs_kind = fs_override.unwrap_or_else(|| preflight::detect_fs_kind(&layout.data_dir));
    if !fs_kind.is_supported() {
        issues.push(error(
            "fs_unsupported",
            format!(
                "文件系统 {} 无可靠 fsync 语义，preflight 将拒绝启动（§13.7.43）",
                fs_kind.describe()
            ),
        ));
    }
    // D16-R03：无法确认卷类型时 preflight 仍放行（避免误拒绝），但必须在 doctor 中可见。
    if let preflight::FsKind::Unknown(raw) = &fs_kind {
        issues.push(warning(
            "fs_unverified",
            format!(
                "无法确认数据目录的文件系统类型（{raw}）；preflight 将放行但无法保证本地日志式 fsync 语义，请核对数据目录是否位于本地磁盘"
            ),
        ));
    }
    let abs = layout
        .data_dir
        .canonicalize()
        .unwrap_or_else(|_| layout.data_dir.clone());
    let cloud_sync_feature = preflight::detect_cloud_sync(&abs);
    if let Some(feature) = &cloud_sync_feature {
        issues.push(error(
            "cloud_sync_path",
            format!("数据目录位于网盘同步路径（{feature}），WAL 损坏风险，preflight 将拒绝启动"),
        ));
    }
    let free_bytes = preflight::free_space(&layout.data_dir);
    if let Some(free) = free_bytes {
        if free < preflight::MIN_FREE_BYTES {
            issues.push(error(
                "disk_low",
                format!(
                    "剩余空间 {}MB < 500MB，preflight 将拒绝启动（§13.7.5）",
                    free / (1024 * 1024)
                ),
            ));
        }
    }

    // -- runtime state --
    let (state_cond, st) = state_file_condition(layout);
    if state_cond == "corrupted" {
        issues.push(warning(
            "state_corrupted",
            "runtime state.json 损坏（不影响数据，run 将重建）；上次运行状态不可知".into(),
        ));
    }
    let kill_fallback_count = st.as_ref().map_or(0, |s| s.kill_fallback_count);
    if kill_fallback_count > 0 {
        issues.push(warning(
            "kill_fallback_history",
            format!("历史上发生过 {kill_fallback_count} 次 kill fallback 强制终止（§13.7.48），建议检查磁盘/杀软"),
        ));
    }
    let last_start_error = st.as_ref().and_then(|s| s.last_start_error.clone());
    if last_start_error.is_some() {
        issues.push(warning(
            "last_start_error",
            last_start_error.clone().unwrap_or_default(),
        ));
    }

    // §13.7.44 / §7.5 残留物扫描：兄弟目录中 `<data_dir_name>.restore-*` 与 `*.partial`
    // 由 dump/restore 中断产生，doctor 只读列出，不自动清理（用户确认后手动删除）。
    // D1-05：initdb 被强杀/断电遗留的明文 pwfile 同样只读上报（cleanup 由持锁启动路径完成）。
    let (restore_residuals, dump_partials, initdb_pwfiles) = scan_residuals(layout);
    if !restore_residuals.is_empty() {
        issues.push(warning(
            "restore_residual",
            format!(
                "检测到 restore 中断残留目录（§13.7.44）：{}；建议确认无重要数据后删除",
                restore_residuals.join(", ")
            ),
        ));
    }
    if !dump_partials.is_empty() {
        issues.push(warning(
            "dump_partial",
            format!(
                "检测到 dump 中断残留 .partial 文件（§13.7.44）：{}；建议删除",
                dump_partials.join(", ")
            ),
        ));
    }
    if !initdb_pwfiles.is_empty() {
        issues.push(warning(
            "initdb_pwfile_residual",
            format!(
                "检测到 initdb 中断遗留的临时明文密码文件（D1-05）：{}；下次持锁启动会自动清理，也可立即删除",
                initdb_pwfiles.join(", ")
            ),
        ));
    }

    DoctorJson {
        schema: protocol::DOCTOR_SCHEMA,
        data_dir: layout.data_dir.to_string_lossy().replace('\\', "/"),
        initialized,
        pg_version,
        bundled_pg_major: bundled_major,
        version_match,
        critical_files_missing,
        install_dir_complete,
        missing_tools,
        lock_held,
        postmaster_pid: pm.as_ref().map(|i| i.pid),
        postgres_alive,
        port,
        stale_postmaster_pid,
        cluster_state: control.as_ref().map(|c| c.cluster_state.clone()),
        control_data_readable,
        data_checksums: control.as_ref().map(|c| c.data_checksums),
        hba_matches_template: hba_matches,
        managed_block_drift: managed_drift,
        password_file_present,
        password_file_perms_ok,
        fs_kind: fs_kind.describe(),
        fs_supported: fs_kind.is_supported(),
        free_bytes,
        cloud_sync_feature,
        state_file: state_cond,
        runtime_status: st.as_ref().map(|s| s.status.clone()),
        last_start_error,
        last_stop_mode: st.as_ref().and_then(|s| s.last_stop_mode.clone()),
        kill_fallback_count,
        restore_residuals,
        dump_partials,
        issues,
    }
}

pub fn doctor(args: &cli::DoctorArgs) -> Result<(), u8> {
    logging::init(None);
    let layout = Layout::from_data_dir(&args.data_dir, args.install_dir.as_deref(), None, None);
    let mut json = build_doctor_json_for_layout(&layout, preflight::FsKind::from_env_override());
    append_identifier_compat_hint(
        &mut json,
        args.database.as_deref(),
        args.username.as_deref(),
    );
    protocol::print_json_line(&json).map_err(|e| {
        eprintln!("[sidecar] doctor JSON 输出失败: {e}");
        exit_codes::ARGUMENT_ERROR
    })
}

/// 存量集群标识符兼容提示（不改变退码，仅追加 warning issue）。
///
/// run 只对新建集群前置校验标识符白名单，既有集群一律放行（避免锁死数据）。
/// 调用方显式传入库名/用户名时，若它们不满足维护命令契约（restore/reset-password
/// 会把标识符拼入 SQL 文本），提示走 dump 导出 → 标准名称新集群 → restore 的迁移路径。
fn append_identifier_compat_hint(
    json: &mut DoctorJson,
    database: Option<&str>,
    username: Option<&str>,
) {
    if !json.initialized {
        return;
    }
    let mut legacy: Vec<String> = Vec::new();
    if let Some(db) = database {
        if !is_standard_identifier(db) {
            legacy.push(format!("库名 {db:?}"));
        }
    }
    if let Some(user) = username {
        if !is_standard_identifier(user) {
            legacy.push(format!("用户名 {user:?}"));
        }
    }
    if legacy.is_empty() {
        return;
    }
    json.issues.push(Issue {
        code: "legacy_identifier_contract",
        severity: "warning",
        message: format!(
            "{} 不符合维护命令标识符契约（须为 [A-Za-z_][A-Za-z0-9_]*，长度 ≤ 63）：\
             run 不会拒绝既有集群启动，dump 仍可导出；restore/reset-password 需标准名称，\
             请先 dump 导出，再用标准名称新建集群并 restore 导入，最后切换配置",
            legacy.join("、")
        ),
    });
}

/// 扫描 data_dir 兄弟目录中的 dump/restore 中断残留物（§13.7.44 / §7.5）+ initdb 明文
/// pwfile 残留（D1-05）。
///
/// - `<data_dir_name>.restore-*` 目录：restore 中断残留（`restore()` 失败路径已自清理，
///   但 sidecar 进程被 kill 时残留目录仍存在）
/// - `*.partial` 文件：dump 中断残留（`dump()` 失败路径已自清理，但同上）
/// - `<password_file>.pwinitdb`：initdb 被强杀/断电时遗留的**明文密码**文件（仅匹配
///   由 `layout.password_file` 派生的确切路径，不误报同目录其它文件）
///
/// 仅扫描 `data_dir.parent`：restore/dump 默认输出路径在兄弟目录中（§12.2 / §13.7.44），
/// 用户自定义路径（如 `~/backups/`）不在扫描范围内（YAGNI：扫描全盘不可行）。
/// 本函数只读上报，不删除任何文件。
fn scan_residuals(layout: &Layout) -> (Vec<String>, Vec<String>, Vec<String>) {
    let mut restore_residuals: Vec<String> = Vec::new();
    let mut dump_partials: Vec<String> = Vec::new();
    let mut initdb_pwfiles: Vec<String> = Vec::new();

    // initdb 临时明文 pwfile 残留：路径由 password 文件派生，与 data_dir 兄弟目录无关，
    // 故先独立探测（不受 data_dir parent / 名称解析的早退影响）。
    let pwfile = setup::initdb_pwfile_path(&layout.password_file);
    if std::fs::symlink_metadata(&pwfile).is_ok_and(|m| m.file_type().is_file()) {
        initdb_pwfiles.push(pwfile.to_string_lossy().replace('\\', "/"));
    }

    let data_dir = &layout.data_dir;
    let parent = match data_dir.parent() {
        Some(p) => p,
        None => return (restore_residuals, dump_partials, initdb_pwfiles),
    };
    let data_dir_name = match data_dir.file_name().and_then(|n| n.to_str()) {
        Some(n) => n,
        None => return (restore_residuals, dump_partials, initdb_pwfiles),
    };
    let restore_prefix = format!("{data_dir_name}.restore-");

    let entries = match std::fs::read_dir(parent) {
        Ok(r) => r,
        Err(_) => return (restore_residuals, dump_partials, initdb_pwfiles),
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = match entry.file_name().to_str() {
            Some(n) => n.to_string(),
            None => continue,
        };
        // restore 残留目录：兄弟目录匹配 `<data_dir_name>.restore-*` 模式
        if name.starts_with(&restore_prefix) && path.is_dir() {
            restore_residuals.push(path.to_string_lossy().replace('\\', "/"));
        }
        // dump 残留文件：兄弟文件匹配 `*.partial` 模式
        if name.ends_with(".partial") && path.is_file() {
            dump_partials.push(path.to_string_lossy().replace('\\', "/"));
        }
    }

    // initdb 临时明文 pwfile 残留已在上方独立探测（不受早退影响）。

    (restore_residuals, dump_partials, initdb_pwfiles)
}

// ---- 临时实例管理（dump 离线 / restore / maintenance-shell 共用） ----

struct TempInstance {
    /// 实例所有权句柄。`run::ManagedPg` 禁用了 crate 的隐式 Drop（上游 `impl Drop`
    /// 只要 `postmaster.pid` 存在就无身份校验地 `pg_ctl stop`），因此本字段离开作用域
    /// **不会**停止 postgres；停止唯一路径是 [`TempInstance::stop`] 内的
    /// [`pgbin::graded_stop`]（带 ClusterIdentity 校验）。
    #[allow(dead_code)]
    pg: run::ManagedPg,
    layout: Layout,
    port: u16,
    /// 启动后捕获的可验证身份；为 None 时 graded_stop 会 fail closed（不发送 PID 信号）。
    identity: Option<process_identity::ClusterIdentity>,
}

/// 临时实例启动失败：错误码 + 启动失败路径是否已证明实例停止。
///
/// `stop_failed` 为 true 时数据目录可能仍被 postgres 使用，调用方不得删除该目录
/// （restore 场景必须保留恢复成果供人工恢复/诊断）。
#[derive(Debug)]
struct TempStartError {
    code: u8,
    stop_failed: bool,
}

impl TempStartError {
    fn new(code: u8, stop_failed: bool) -> Self {
        Self { code, stop_failed }
    }
}

impl TempInstance {
    async fn start(layout: Layout, username: &str, password: &str) -> Result<Self, TempStartError> {
        let port = run::pick_free_port(LISTEN_LOCAL).map_err(|e| {
            eprintln!("[sidecar] 随机端口分配失败: {e}");
            TempStartError::new(exit_codes::START_FAILED, false)
        })?;
        let mut pg = run::build_postgresql(&layout, LISTEN_LOCAL, username, password, port);
        if let Err(e) = pg.start().await {
            eprintln!("[sidecar] 临时实例启动失败: {e}");
            // 启动失败也可能已留下 postgres（如启动等待超时）：尽力停止并据实传播。
            let (stopped, failure) = stop_failed_start_instance(&layout).await;
            if !stopped {
                let reason = failure.map_or_else(|| "unknown".to_string(), |f| f.to_string());
                eprintln!(
                    "[sidecar] 临时实例启动失败后未能停止（{reason}）；\
                     数据目录可能仍被 postgres 使用：{}",
                    layout.data_dir.display()
                );
            }
            return Err(TempStartError::new(exit_codes::START_FAILED, !stopped));
        }

        // pg.start() 返回时 postgres 可能仍在 init/recovery，需等 ready 再让调用方连入。
        // 主流程 run.rs 有 health_check 兜底；临时实例此处复用 psql 探测语义。
        let deadline = std::time::Instant::now() + Duration::from_secs(30);
        loop {
            match pgbin::psql(
                &layout.install_dir,
                LISTEN_LOCAL,
                port,
                username,
                "postgres",
                password,
                "select 1",
                Duration::from_secs(2),
            )
            .await
            {
                Ok(_) => break,
                Err(_) if std::time::Instant::now() < deadline => {
                    tokio::time::sleep(Duration::from_millis(200)).await;
                }
                Err(e) => {
                    eprintln!("[sidecar] 临时实例健康检查超时: {e}");
                    let (stopped, failure) = stop_failed_start_instance(&layout).await;
                    if !stopped {
                        let reason =
                            failure.map_or_else(|| "unknown".to_string(), |f| f.to_string());
                        eprintln!(
                            "[sidecar] 临时实例未能停止（{reason}）；数据目录可能仍被 postgres 使用：{}",
                            layout.data_dir.display()
                        );
                    }
                    return Err(TempStartError::new(exit_codes::START_FAILED, !stopped));
                }
            }
        }

        let identity = capture_temp_identity(&layout);
        Ok(Self {
            pg,
            layout,
            port,
            identity,
        })
    }

    /// 停止临时实例并**证明**其确实退出。
    ///
    /// 停止唯一来源是带身份校验的 [`pgbin::graded_stop`]；持有的 [`run::ManagedPg`] 不会
    /// 触发 crate 的隐式 `pg_ctl stop`，因此身份失配时绝不会退化为「按 pid 文件盲发信号」。
    /// 返回值必须由调用方传播为硬失败：无法证明停止即拒绝报告维护成功。
    async fn stop(self) -> Result<(), pgbin::StopFailure> {
        let pid = self.identity.as_ref().map(|i| i.pid);
        let started = std::time::Instant::now();
        let alive_before = pid.is_some_and(pgbin::process_alive);

        let outcome = pgbin::graded_stop(
            &self.layout.install_dir,
            &self.layout.data_dir,
            self.identity.as_ref(),
        )
        .await;

        // 夹带句柄随 self 释放且不执行任何停止动作；此处复核 graded_stop 之后的真实存活状态。
        let alive_after = match self.identity.as_ref() {
            Some(id) => process_identity::verify_cluster_identity(id).is_ok(),
            None => pid.is_some_and(pgbin::process_alive),
        };
        let elapsed = started.elapsed();

        if outcome.stopped && !alive_after {
            return Ok(());
        }

        let mode = outcome.mode_str().unwrap_or("none");
        let failure = outcome.failure.unwrap_or(pgbin::StopFailure::StillRunning);
        let pid_str = pid.map_or_else(|| "unknown".to_string(), |p| p.to_string());
        tracing::error!(
            "temp instance stop not proven: failure={failure}, mode={mode}, pid={pid_str}, \
             alive_before={alive_before}, alive_after={alive_after}, elapsed_ms={}",
            elapsed.as_millis()
        );
        eprintln!(
            "[sidecar] 临时实例停止失败：{failure}（mode={mode}, pid={pid_str}, \
             PG 存活：停止前={alive_before}, 停止后={alive_after}, 耗时 {}ms）；\
             停止结果不可证明，拒绝报告维护成功",
            elapsed.as_millis()
        );
        Err(failure)
    }
}

/// 捕获临时实例的可验证身份；失败时返回 None，graded_stop 将拒绝发送 PID 信号。
fn capture_temp_identity(layout: &Layout) -> Option<process_identity::ClusterIdentity> {
    let info = pgbin::read_postmaster_pid(&layout.data_dir)?;
    match process_identity::capture_cluster_identity_from_info(
        &layout.data_dir,
        &layout.install_dir,
        &info,
    ) {
        Ok(identity) => Some(identity),
        Err(e) => {
            eprintln!("[sidecar] 临时实例身份捕获失败 (pid {}): {e}", info.pid);
            None
        }
    }
}

/// 临时实例启动失败后的停止补偿：返回 (是否已证明停止, 未停止原因)。
///
/// 身份捕获失败时仍可区分两种情形：无 pid 文件 / PID 已不存在 → 已停止；
/// PID 仍存活却无法证明归属 → 未停止（fail closed，绝不发送信号）。
async fn stop_failed_start_instance(layout: &Layout) -> (bool, Option<pgbin::StopFailure>) {
    let identity = capture_temp_identity(layout);
    if identity.is_none() {
        let no_live_pid = pgbin::read_postmaster_pid(&layout.data_dir)
            .map(|info| !pgbin::process_alive(info.pid))
            .unwrap_or(true);
        let failure = if no_live_pid {
            None
        } else {
            Some(pgbin::StopFailure::NoIdentity)
        };
        return (no_live_pid, failure);
    }
    let outcome =
        pgbin::graded_stop(&layout.install_dir, &layout.data_dir, identity.as_ref()).await;
    (outcome.stopped, outcome.failure)
}

// ---- dump 实例状态判定（D07-002） ----
//
// `postmaster.pid` 存在不等于存在可用实例，活 PID 也不等于端口可信：
// - 文件缺失 → 无 PID，可离线；
// - PID 已不存在（含僵尸）→ 死 PID，pid 文件可证明 stale；
// - PID 存活且身份可证明、端口可信 → 在线；
// - PID 存活但身份不可证明 / 端口缺失、为 0、非法 / pid 文件存在却无法解析 → 拒绝，
//   保留 pid 文件（stop/restore 仍需这条线索），绝不在活实例上启动第二实例。

#[derive(Debug, PartialEq, Eq)]
enum DumpInstanceState {
    /// 可离线备份；`clear_stale_pid` 表示 pid 文件可证明为 stale（PID 已不存在）。
    Offline { clear_stale_pid: bool },
    /// 在线备份（PID 归属已证明，端口可信）。
    Online { port: u16 },
    /// 无法安全判定 → 拒绝；`String` 为面向用户的原因。
    Refuse(String),
}

/// 是否存在 `postmaster.pid` 条目（含空文件、不可解析/非 UTF-8 内容）。
fn pid_file_present(data_dir: &Path) -> bool {
    std::fs::symlink_metadata(data_dir.join("postmaster.pid")).is_ok()
}

/// 判定 dump 应走在线、离线还是拒绝（只读，不修改 pid 文件、不发送信号）。
fn classify_dump_instance(layout: &Layout) -> DumpInstanceState {
    let Some(info) = pgbin::read_postmaster_pid(&layout.data_dir) else {
        // 文件存在但首行不是合法 PID：无法证伪活实例，不能当作「无 PID」直接清理。
        return if pid_file_present(&layout.data_dir) {
            DumpInstanceState::Refuse(
                "postmaster.pid 存在但无法解析（PID 行缺失或非数字）。dump 不会删除无法证明 stale \
                 的 pid 文件；请先用 doctor 确认实例状态，确认无 postgres 运行后人工移走该文件再重试"
                    .into(),
            )
        } else {
            DumpInstanceState::Offline {
                clear_stale_pid: false,
            }
        };
    };
    if !pgbin::process_alive(info.pid) {
        return DumpInstanceState::Offline {
            clear_stale_pid: true,
        };
    }
    match process_identity::capture_cluster_identity_from_info(
        &layout.data_dir,
        &layout.install_dir,
        &info,
    ) {
        // 存活探测与身份读取之间进程已退出（含僵尸）：可证明 stale。
        Err(e) if e.is_not_running() => DumpInstanceState::Offline {
            clear_stale_pid: true,
        },
        Err(e) => DumpInstanceState::Refuse(format!(
            "PID {} 存活但无法证明其属于 {}（{e}）。stop 对无法证明归属的 PID 同样拒绝，\
             请先人工确认该进程归属后再重试",
            info.pid,
            layout.data_dir.display()
        )),
        Ok(_) => classify_proven_online(layout, &info),
    }
}

/// 身份已证明（PID 归属成立）后的端口分流：可信端口 → Online；
/// 端口缺失 / 为 0 / 非法 → Refuse（不回退任何配置端口，也不在活实例上起第二实例）。
fn classify_proven_online(layout: &Layout, info: &pgbin::PostmasterInfo) -> DumpInstanceState {
    match runtime_port(Some(info), true) {
        Some(port) => DumpInstanceState::Online { port },
        None => DumpInstanceState::Refuse(format!(
            "PID {} 存活且身份可证明，但 postmaster.pid 未记录可信端口（原始值 {:?}）。\
             请先执行 `qtrading-pg-sidecar stop --data-dir {}` 后重试",
            info.pid,
            info.port,
            layout.data_dir.display()
        )),
    }
}

/// 拒绝在活实例（或无法判定的状态）上备份：保留 pid 文件，返回 `LOCK_CONFLICT`。
fn refuse_dump(layout: &Layout, reason: &str) -> u8 {
    eprintln!(
        "[sidecar] 拒绝备份：{reason}。postmaster.pid 未被修改（{}），\
         也不会在活实例上启动第二实例。",
        layout.data_dir.display()
    );
    exit_codes::LOCK_CONFLICT
}

/// 离线 dump 前置准备（调用方必须已持有维护锁）：锁内重读状态，只清理可证明 stale 的 pid 文件。
fn prepare_offline_dump(layout: &Layout) -> Result<(), u8> {
    match classify_dump_instance(layout) {
        DumpInstanceState::Offline { clear_stale_pid } => {
            if clear_stale_pid {
                tracing::warn!("stale postmaster.pid removed before offline dump");
                let _ = std::fs::remove_file(layout.data_dir.join("postmaster.pid"));
            }
            Ok(())
        }
        DumpInstanceState::Online { .. } => Err(refuse_dump(
            layout,
            &format!(
                "维护锁内重读发现 PostgreSQL 实例在运行（判定离线期间状态已变化），\
                 离线备份的前提已不成立。请先执行 `qtrading-pg-sidecar stop --data-dir {}` 后重试",
                layout.data_dir.display()
            ),
        )),
        DumpInstanceState::Refuse(reason) => Err(refuse_dump(layout, &reason)),
    }
}

// ---- dump ----

pub async fn dump(args: cli::DumpArgs) -> Result<(), u8> {
    logging::init(None);
    // 存量集群可能使用非标库名/用户名（旧 run 无白名单）：dump 只把它们作为 argv
    // 传给 pg_dump/psql，放行以保证备份/导出迁移路径不被锁死。
    validate_dump_identifier(&args.database, "数据库名")?;
    validate_dump_identifier(&args.username, "用户名")?;
    let layout = Layout::from_data_dir(&args.data_dir, args.install_dir.as_deref(), None, None);

    if !layout.data_dir.join("PG_VERSION").exists() {
        eprintln!(
            "[sidecar] 数据目录未初始化，无可备份数据：{}",
            layout.data_dir.display()
        );
        return Err(exit_codes::DUMP_RESTORE_FAILED);
    }

    let output = &args.output;
    if let Some(parent) = output.parent() {
        std::fs::create_dir_all(parent).map_err(|e| {
            eprintln!("[sidecar] 备份输出目录创建失败 {}: {e}", parent.display());
            exit_codes::DUMP_RESTORE_FAILED
        })?;
    }

    // D16-F06: 先取输出级排他锁，再检查最终文件是否存在；锁覆盖整个 dump + rename 期间。
    // 该锁与 PGDATA 维护锁独立，在线 dump 仍不占维护锁（§13.3 AI-28）。
    let _output_lock = acquire_output_lock(output)?;
    ensure_output_absent(output)?;

    let password = load_password(&layout)?;

    // 输出先写唯一 .partial 再原子改名，避免半截备份被当作可用（§13.7.44 同源策略）。
    // 唯一 create_new 路径保证并发任务不会共用同一临时文件；清理只删除本任务文件。
    let mut partial = PartialGuard::new(claim_unique_partial(output)?);

    // 运行中实例：先证明 PID 归属与端口可信，再走 SQL 级直连（不占维护锁，§13.3 AI-28）；
    // 离线：持锁后**重读**状态，只清理可证明 stale 的 pid 文件，再起临时实例（D07-002）。
    let result = match classify_dump_instance(&layout) {
        DumpInstanceState::Online { port } => {
            tracing::info!("dump via running instance on port {port}");
            run_pg_dump(
                &layout.install_dir,
                port,
                &args.database,
                &args.username,
                &password,
                partial.path(),
            )
            .await
        }
        DumpInstanceState::Refuse(reason) => Err(refuse_dump(&layout, &reason)),
        DumpInstanceState::Offline { .. } => {
            let _lock = acquire_lock(&layout)?;
            prepare_offline_dump(&layout)?;
            // D02-05：上次 reset-password 被强杀会残留 `127.0.0.1/32 trust`，离线备份不得
            // 继承该配置拉起实例；与 run/restore 一致，先重写安全基线。
            ensure_offline_security_baseline(&layout)?;
            setup::ensure_binaries(&layout, &|msg| tracing::info!("{msg}")).await?;
            let instance = TempInstance::start(layout.clone(), &args.username, &password)
                .await
                .map_err(|e| e.code)?;
            let port = instance.port;
            let install_dir = instance.layout.install_dir.clone();
            let r = run_pg_dump(
                &install_dir,
                port,
                &args.database,
                &args.username,
                &password,
                partial.path(),
            )
            .await;
            match (r, instance.stop().await) {
                (Ok(()), Ok(())) => Ok(()),
                // 备份文件已完整生成，但临时实例停止不可证明：先原子改名保留备份成果，
                // 命令仍按停止失败硬返回（不得以 warning 掩盖停止失败）。
                (Ok(()), Err(failure)) => {
                    eprintln!(
                        "[sidecar] 临时实例停止失败（{failure}）；备份内容已完整生成，\
                         保留备份成果并改名为 {}，命令按停止失败返回",
                        args.output.display()
                    );
                    if let Err(e) = std::fs::rename(partial.path(), &args.output) {
                        eprintln!("[sidecar] 备份原子改名失败 {}: {e}", args.output.display());
                    } else {
                        partial.disarm();
                    }
                    Err(exit_codes::STOP_FAILED)
                }
                (Err(code), stop_result) => {
                    if let Err(failure) = stop_result {
                        eprintln!(
                            "[sidecar] pg_dump 失败（exit {code}）且临时实例停止失败（{failure}）"
                        );
                    }
                    Err(code)
                }
            }
        }
    };

    match result {
        Ok(()) => {
            // 锁内再次确认最终文件未被外部（不配合输出锁的）写入者创建；
            // 若已存在则保留对方文件，只清理本任务临时文件（由 PartialGuard 完成）。
            ensure_output_absent(output)?;
            std::fs::rename(partial.path(), output).map_err(|e| {
                eprintln!("[sidecar] 备份原子改名失败 {}: {e}", output.display());
                exit_codes::DUMP_RESTORE_FAILED
            })?;
            partial.disarm();
            eprintln!("[sidecar] 备份完成：{}", output.display());
            Ok(())
        }
        Err(code) => {
            if code == exit_codes::STOP_FAILED {
                // 停止失败时备份可能已完成（改名失败等）：不得删除唯一备份成果。
                if partial.path().exists() {
                    partial.disarm();
                    eprintln!("[sidecar] 备份保留于 {}", partial.path().display());
                }
            }
            Err(code)
        }
    }
}

async fn run_pg_dump(
    install_dir: &Path,
    port: u16,
    database: &str,
    username: &str,
    password: &str,
    output: &Path,
) -> Result<(), u8> {
    let port_s = port.to_string();
    let out_s = output.to_string_lossy().into_owned();
    let out = pgbin::run_tool(
        &pgbin::tool_path(install_dir, "pg_dump"),
        &[
            "-F",
            "c",
            "-f",
            &out_s,
            "-h",
            LISTEN_LOCAL,
            "-p",
            &port_s,
            "-U",
            username,
            "-d",
            database,
        ],
        &[("PGPASSWORD", password), ("PGCONNECT_TIMEOUT", "10")],
        DUMP_TIMEOUT,
    )
    .await
    .map_err(|e| {
        eprintln!("[sidecar] pg_dump 执行失败: {e}");
        exit_codes::DUMP_RESTORE_FAILED
    })?;
    if !out.success() {
        eprintln!(
            "[sidecar] pg_dump 失败 (code {:?}): {}",
            out.code,
            logging::sanitize(out.stderr.trim())
        );
        return Err(exit_codes::DUMP_RESTORE_FAILED);
    }
    Ok(())
}

// ---- restore ----

/// restore 成功后向 stdout 报告的目标目录（Python `EmbeddedPgMaintenanceService.restore`
/// 在未显式传 `--target-data-dir` 时以 `stdout.strip()` 取此值）。
fn restore_target_to_report(layout: &Layout, restore_dir: &Path, do_swap: bool) -> String {
    let target = if do_swap {
        &layout.data_dir
    } else {
        restore_dir
    };
    target.to_string_lossy().replace('\\', "/")
}

/// 恢复目录的 preflight 布局：与 [`restore_into`] 构造的 `restore_layout` 一致
/// （源 install dir + 源 password file），使磁盘空间/文件系统/网盘/密码权限检查
/// 落在「真正会写入 PGDATA 的目录」上（D02-09）。
fn restore_preflight_layout(layout: &Layout, restore_dir: &Path) -> Layout {
    Layout::from_data_dir(
        restore_dir,
        Some(&layout.install_dir),
        Some(&layout.password_file),
        None,
    )
}

// ---- 显式恢复目标的凭据供给（D16-F05） ----

/// 显式目标使用独立 runtime 时，恢复成功后必须把同一密码写入目标 runtime。
/// 结构持有目标维护锁直至 restore 结束，防止并发维护进程同时使用目标布局。
struct TargetCredentials {
    layout: Layout,
    _lock: MaintenanceLock,
}

/// 词法绝对化 + `.`/`..` 归一（不解析符号链接；供尚未创建的路径比较使用）。
fn normalize_path(path: &Path) -> PathBuf {
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir().map_or_else(|_| path.to_path_buf(), |cwd| cwd.join(path))
    };
    let mut out = PathBuf::new();
    for comp in absolute.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                match out.components().next_back() {
                    Some(Component::RootDir) | Some(Component::Prefix(_)) => continue,
                    _ => {}
                }
                if !out.pop() {
                    out.push(comp.as_os_str());
                }
            }
            _ => out.push(comp.as_os_str()),
        }
    }
    out
}

/// 解析到最近的已存在祖先后再拼回剩余组件：目标目录可能尚未创建，但父目录符号链接
/// 已存在的场景必须按真实位置比较，避免把凭据写进源 runtime 或源 PGDATA。
fn canonical_for_compare(path: &Path) -> PathBuf {
    let absolute = normalize_path(path);
    let mut suffix: Vec<OsString> = Vec::new();
    let mut probe = absolute.as_path();
    loop {
        if let Ok(mut resolved) = std::fs::canonicalize(probe) {
            for part in suffix.iter().rev() {
                resolved.push(part);
            }
            return resolved;
        }
        let Some(name) = probe.file_name() else {
            return absolute;
        };
        let Some(parent) = probe.parent() else {
            return absolute;
        };
        suffix.push(name.to_os_string());
        probe = parent;
    }
}

#[cfg(windows)]
fn os_component_eq(a: &OsStr, b: &OsStr) -> bool {
    // Windows 文件系统大小写不敏感；符号链接归一后仍须按平台语义比较。
    a.to_string_lossy()
        .eq_ignore_ascii_case(&b.to_string_lossy())
}

#[cfg(not(windows))]
fn os_component_eq(a: &OsStr, b: &OsStr) -> bool {
    a == b
}

fn paths_equal(a: &Path, b: &Path) -> bool {
    let (ca, cb) = (canonical_for_compare(a), canonical_for_compare(b));
    let mut ac = ca.components();
    let mut bc = cb.components();
    loop {
        match (ac.next(), bc.next()) {
            (None, None) => return true,
            (Some(x), Some(y)) if os_component_eq(x.as_os_str(), y.as_os_str()) => {}
            _ => return false,
        }
    }
}

fn is_within(child: &Path, ancestor: &Path) -> bool {
    let (cc, ca) = (
        canonical_for_compare(child),
        canonical_for_compare(ancestor),
    );
    let mut ac = ca.components();
    let mut cc = cc.components();
    loop {
        match ac.next() {
            None => return true,
            Some(ap) => match cc.next() {
                Some(cp) if os_component_eq(ap.as_os_str(), cp.as_os_str()) => {}
                _ => return false,
            },
        }
    }
}

fn is_data_dir_name(path: &Path) -> bool {
    let Some(name) = path.file_name() else {
        return false;
    };
    #[cfg(windows)]
    {
        name.to_string_lossy().eq_ignore_ascii_case("data")
    }
    #[cfg(not(windows))]
    {
        name == OsStr::new("data")
    }
}

/// 判定显式目标的凭据归属：
/// - 目标是源 PGDATA 的祖先或同一路径 → 拒绝（切换/清理会波及源数据，D02-09）；
/// - 与源布局共享 runtime（同级目录/符号链接归一后同一文件）→ `Ok(None)`，沿用源凭据；
/// - 独立 runtime → 只接受应用布局 `<data root>/data`，返回目标布局供后续加锁与写入；
/// - 目标位于源 PGDATA 内、命名不是 `data`、或与安装目录重叠 → 明确拒绝（exit 2）。
fn plan_explicit_target(layout: &Layout, target: &Path) -> Result<Option<Layout>, u8> {
    // 目标 PGDATA 由源 install dir 上的 initdb 建立（与 `restore_into` 一致），故目标布局
    // 沿用源安装目录；这样 `Layout::validate()` 才能发现「目标数据目录与安装目录重叠」。
    let target_layout = Layout::from_data_dir(target, Some(&layout.install_dir), None, None);
    // D02-09：反向包含——目标不得是源 PGDATA 的祖先（含同一路径）。必须置于共享 runtime
    // 早退之前：`<源 base17>` 这类祖先目录与源共享 runtime，若先按共享 runtime 放行，
    // 之后的恢复写入/清理会覆盖源数据目录的上层。
    if is_within(&layout.data_dir, &target_layout.data_dir) {
        eprintln!(
            "[sidecar] 目标目录是源 PGDATA 的祖先或同一路径，拒绝把恢复数据写入源数据目录上层：{}",
            target.display()
        );
        return Err(exit_codes::ARGUMENT_ERROR);
    }
    if paths_equal(&layout.password_file, &target_layout.password_file) {
        return Ok(None);
    }
    if is_within(&target_layout.data_dir, &layout.data_dir) {
        eprintln!(
            "[sidecar] 目标目录位于源 PGDATA 内，拒绝把恢复数据或凭据写入源数据目录：{}",
            target.display()
        );
        return Err(exit_codes::ARGUMENT_ERROR);
    }
    if !is_data_dir_name(&target_layout.data_dir) {
        let supported = target
            .parent()
            .map_or_else(|| PathBuf::from("<data root>/data"), |p| p.join("data"));
        eprintln!(
            "[sidecar] 显式目标布局不受支持：{}。独立 runtime 的恢复目标必须为 `<data root>/data`\
             （应用布局 `<app data>/postgres/<major>/data`，例如 {}）；\
             与源数据目录同级的目录可直接使用（共享 runtime）。",
            target.display(),
            supported.display()
        );
        return Err(exit_codes::ARGUMENT_ERROR);
    }
    // D02-09：目标布局自身也必须通过 install dir 重叠校验（install dir 与目标 PGDATA /
    // runtime / password / 日志相同或相互包含时，清理安装目录会波及目标数据）。
    if let Err(conflict) = target_layout.validate() {
        eprintln!("[sidecar] 目标布局路径冲突：{conflict}");
        return Err(exit_codes::ARGUMENT_ERROR);
    }
    Ok(Some(target_layout))
}

fn acquire_target_lock(target_layout: &Layout) -> Result<MaintenanceLock, u8> {
    match MaintenanceLock::try_acquire(&target_layout.lock_file) {
        Ok(lock) => Ok(lock),
        Err(AcquireError::Conflict) => {
            eprintln!(
                "[sidecar] 目标维护锁冲突：另一进程正在使用目标布局 {}；\
                 请先停止使用该目录的 qTrading/维护进程后重试",
                target_layout.data_dir.display()
            );
            Err(exit_codes::LOCK_CONFLICT)
        }
        Err(AcquireError::Io(e)) => {
            eprintln!(
                "[sidecar] 目标维护锁获取失败 {}: {e}",
                target_layout.lock_file.display()
            );
            Err(exit_codes::LOCK_CONFLICT)
        }
    }
}

/// 写入前校验目标 runtime 归属：拒绝符号链接 runtime/密码文件与任何已存在但
/// 不属于本次的凭据；同一密码允许重写（用于收紧权限/统一平台格式）。
fn verify_target_credentials(target_layout: &Layout, password: &str) -> Result<(), u8> {
    let runtime_dir = target_layout
        .password_file
        .parent()
        .unwrap_or(target_layout.data_dir.as_path());
    match std::fs::symlink_metadata(runtime_dir) {
        Ok(meta) if meta.file_type().is_symlink() => {
            eprintln!(
                "[sidecar] 目标 runtime 是符号链接，拒绝写入凭据：{}",
                runtime_dir.display()
            );
            return Err(exit_codes::PASSWORD_FAILED);
        }
        Ok(meta) if !meta.is_dir() => {
            eprintln!(
                "[sidecar] 目标 runtime 不是目录，拒绝写入凭据：{}",
                runtime_dir.display()
            );
            return Err(exit_codes::PASSWORD_FAILED);
        }
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => {
            eprintln!(
                "[sidecar] 目标 runtime 状态读取失败 {}: {e}",
                runtime_dir.display()
            );
            return Err(exit_codes::PASSWORD_FAILED);
        }
    }

    match std::fs::symlink_metadata(&target_layout.password_file) {
        Ok(meta) => {
            if meta.file_type().is_symlink() {
                eprintln!(
                    "[sidecar] 目标密码文件是符号链接，拒绝覆盖：{}",
                    target_layout.password_file.display()
                );
                return Err(exit_codes::PASSWORD_FAILED);
            }
            match password::read_password_file(&target_layout.password_file) {
                Some(existing) if existing == password => Ok(()),
                Some(_) => {
                    eprintln!(
                        "[sidecar] 目标 runtime 已有不属于本次恢复的凭据，拒绝覆盖：{}。\
                         如需复用该目标，请先确认其来源或改用新的应用布局目录。",
                        target_layout.password_file.display()
                    );
                    Err(exit_codes::PASSWORD_FAILED)
                }
                None => {
                    eprintln!(
                        "[sidecar] 目标密码文件存在但不可用（空/损坏/不可解密），拒绝覆盖：{}",
                        target_layout.password_file.display()
                    );
                    Err(exit_codes::PASSWORD_FAILED)
                }
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => {
            eprintln!(
                "[sidecar] 目标密码文件状态读取失败 {}: {e}",
                target_layout.password_file.display()
            );
            Err(exit_codes::PASSWORD_FAILED)
        }
    }
}

// ---- 恢复目录所有权（D07-006） ----

/// 默认恢复目录名的换名上限（`<data>.restore-<ts>` 被占时依次尝试 `-1`…）。
const RESTORE_DIR_ATTEMPTS: u8 = 16;

/// 恢复目录所有权：决定失败清理的范围，避免误删既有恢复成果。
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum DirOwnership {
    /// 本次进程用 `create_dir` 原子独占创建，失败时可整体删除。
    Created,
    /// 复用的既有空目录（显式目标）；失败只清空本次写入的条目，保留目录本身。
    AdoptedEmpty,
}

/// 本次 restore 的目标目录及其所有权（所有权随结果传递到清理路径）。
struct RestoreDir {
    path: PathBuf,
    ownership: DirOwnership,
}

/// 默认模式下原子独占申请 `<数据目录名>.restore-<ts>`。
///
/// 同名目录已存在时换名 `-1`、`-2`…，**绝不复用**既有目录：它可能是上次 exit 20
/// 保留的唯一恢复成果（时钟回拨或同一秒内重复 restore 也会撞名）。复用会让 initdb
/// 因目录非空失败，随后失败清理把该恢复点整体删除。
fn claim_default_restore_dir(base: &Path) -> Result<RestoreDir, u8> {
    for attempt in 0..RESTORE_DIR_ATTEMPTS {
        let path = if attempt == 0 {
            base.to_path_buf()
        } else {
            sibling_with_suffix(base, &format!("-{attempt}"))
        };
        match std::fs::create_dir(&path) {
            Ok(()) => {
                if attempt > 0 {
                    eprintln!(
                        "[sidecar] 默认恢复目录 {} 已存在，改用 {}（不复用既有目录）",
                        base.display(),
                        path.display()
                    );
                }
                return Ok(RestoreDir {
                    path,
                    ownership: DirOwnership::Created,
                });
            }
            // create_dir 对同名的目录/文件/符号链接（含悬空链接）均返回 AlreadyExists。
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => {
                eprintln!("[sidecar] 恢复目录创建失败 {}: {e}", path.display());
                return Err(exit_codes::DUMP_RESTORE_FAILED);
            }
        }
    }
    eprintln!(
        "[sidecar] 连续 {} 个默认恢复目录名均被占用，无法开始恢复：{}",
        RESTORE_DIR_ATTEMPTS,
        base.display()
    );
    Err(exit_codes::DUMP_RESTORE_FAILED)
}

/// 备份目录名的换名上限（`<data>.bak-<ts>` 被占时依次尝试 `-1`…）。
const BACKUP_DIR_ATTEMPTS: u8 = 16;

/// 选择本次切换可用的备份目录名：`<base>` 被占时换名 `-1`、`-2`…，
/// 返回首个 `symlink_metadata` 为 `NotFound` 的候选（D02-12）。
///
/// 目录/文件/符号链接（含悬空链接）都算占名——切换会把源 PGDATA 整体 rename 到该路径，
/// 复用既有 `.bak-*` 会覆盖/污染上一次恢复保留的原目录。同秒重复恢复或时钟回拨都会
/// 产生同名候选，必须与 `claim_default_restore_dir` 一样换名而不是硬拼。
fn pick_unused_backup_path(base: &Path) -> Result<PathBuf, u8> {
    for attempt in 0..BACKUP_DIR_ATTEMPTS {
        let candidate = if attempt == 0 {
            base.to_path_buf()
        } else {
            sibling_with_suffix(base, &format!("-{attempt}"))
        };
        match std::fs::symlink_metadata(&candidate) {
            // 已被目录/文件/符号链接（含悬空）占用：不得覆盖，继续换名。
            Ok(_) => continue,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                if attempt > 0 {
                    eprintln!(
                        "[sidecar] 备份目录 {} 已存在，改用 {}（不覆盖既有备份）",
                        base.display(),
                        candidate.display()
                    );
                }
                return Ok(candidate);
            }
            Err(e) => {
                eprintln!(
                    "[sidecar] 备份目录状态读取失败 {}: {e}",
                    candidate.display()
                );
                return Err(exit_codes::DUMP_RESTORE_FAILED);
            }
        }
    }
    eprintln!(
        "[sidecar] 连续 {} 个备份目录名均被占用，无法切换：{}",
        BACKUP_DIR_ATTEMPTS,
        base.display()
    );
    Err(exit_codes::DUMP_RESTORE_FAILED)
}

/// 申请显式恢复目标：不存在时原子创建；已存在时只接受真实空目录。
///
/// 拒绝符号链接别名（清理与写入会转发到链接目标）、非目录与非空目录（§12.2 不覆盖）。
fn claim_explicit_restore_dir(target: &Path) -> Result<RestoreDir, u8> {
    if let Some(parent) = target.parent() {
        if let Err(e) = std::fs::create_dir_all(parent) {
            eprintln!("[sidecar] 目标父目录创建失败 {}: {e}", parent.display());
            return Err(exit_codes::DUMP_RESTORE_FAILED);
        }
    }
    match std::fs::create_dir(target) {
        Ok(()) => Ok(RestoreDir {
            path: target.to_path_buf(),
            ownership: DirOwnership::Created,
        }),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
            let meta = match std::fs::symlink_metadata(target) {
                Ok(meta) => meta,
                Err(e) => {
                    eprintln!("[sidecar] 目标目录状态读取失败 {}: {e}", target.display());
                    return Err(exit_codes::DUMP_RESTORE_FAILED);
                }
            };
            if meta.file_type().is_symlink() {
                eprintln!(
                    "[sidecar] 目标目录是符号链接（别名可指向任意位置），拒绝恢复：{}",
                    target.display()
                );
                return Err(exit_codes::ARGUMENT_ERROR);
            }
            if !meta.is_dir() {
                eprintln!("[sidecar] 目标路径不是目录，拒绝恢复：{}", target.display());
                return Err(exit_codes::DUMP_RESTORE_FAILED);
            }
            match std::fs::read_dir(target) {
                Ok(entries) => {
                    if entries.into_iter().next().is_some() {
                        eprintln!(
                            "[sidecar] 目标目录非空，拒绝覆盖（§12.2 不覆盖原则）：{}",
                            target.display()
                        );
                        Err(exit_codes::DUMP_RESTORE_FAILED)
                    } else {
                        Ok(RestoreDir {
                            path: target.to_path_buf(),
                            ownership: DirOwnership::AdoptedEmpty,
                        })
                    }
                }
                Err(e) => {
                    eprintln!(
                        "[sidecar] 目标目录读取失败，拒绝覆盖 {}: {e}",
                        target.display()
                    );
                    Err(exit_codes::DUMP_RESTORE_FAILED)
                }
            }
        }
        Err(e) => {
            eprintln!("[sidecar] 恢复目录创建失败 {}: {e}", target.display());
            Err(exit_codes::DUMP_RESTORE_FAILED)
        }
    }
}

/// 清空目录内容但保留目录本身（复用既有空目录的失败清理）。
fn clear_dir_contents(dir: &Path) -> std::io::Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let path = entry?.path();
        let meta = std::fs::symlink_metadata(&path)?;
        if meta.is_dir() {
            std::fs::remove_dir_all(&path)?;
        } else {
            std::fs::remove_file(&path)?;
        }
    }
    Ok(())
}

/// 失败清理：只清理本次拥有的恢复目录。
///
/// - `Created`：删除本次独占创建的目录（含 initdb 残留）；
/// - `AdoptedEmpty`：清空本次写入的条目，保留用户目录本身。
///
/// 清理前确认路径仍是真实目录；若已被替换为符号链接则拒绝删除，避免把删除转发到
/// 链接目标（既有恢复点）。
fn cleanup_restore_dir(dir: &RestoreDir) {
    match std::fs::symlink_metadata(&dir.path) {
        Ok(meta) if meta.file_type().is_symlink() || !meta.is_dir() => {
            eprintln!(
                "[sidecar] 恢复目录已不是真实目录，拒绝清理：{}",
                dir.path.display()
            );
            return;
        }
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return,
        Err(e) => {
            eprintln!(
                "[sidecar] 恢复目录状态读取失败，跳过清理 {}: {e}",
                dir.path.display()
            );
            return;
        }
    }
    let result = match dir.ownership {
        DirOwnership::Created => std::fs::remove_dir_all(&dir.path),
        DirOwnership::AdoptedEmpty => clear_dir_contents(&dir.path),
    };
    if let Err(e) = result {
        eprintln!(
            "[sidecar] 恢复目录清理失败，请手动删除 {}: {e}",
            dir.path.display()
        );
    }
}

/// 恢复成功后再写凭据（避免失败恢复留下孤立凭据）；写入失败时清理本次恢复目录，
/// 不让目标停留在「有数据但无凭据」的不可用状态。重复校验缩小并发覆盖窗口。
fn finalize_target_credentials(
    credentials: &TargetCredentials,
    password: &str,
    restore_dir: &RestoreDir,
) -> Result<(), u8> {
    if let Err(code) = verify_target_credentials(&credentials.layout, password) {
        cleanup_restore_dir(restore_dir);
        return Err(code);
    }
    match password::write_password_file(&credentials.layout.password_file, password) {
        Ok(()) => {
            eprintln!(
                "[sidecar] 目标 runtime 已写入同一密码（未输出明文）：{}",
                credentials.layout.password_file.display()
            );
            Ok(())
        }
        Err(e) => {
            eprintln!(
                "[sidecar] 目标 runtime 密码文件写入失败 {}: {e}",
                credentials.layout.password_file.display()
            );
            cleanup_restore_dir(restore_dir);
            Err(exit_codes::PASSWORD_FAILED)
        }
    }
}

pub async fn restore(args: cli::RestoreArgs) -> Result<(), u8> {
    logging::init(None);
    validate_database_name(&args.database)?;
    // D02-12：用户名会进入 initdb -U 与连接串/psql 参数，入口先做白名单校验（加锁前，
    // 非法输入不产生任何副作用），与 reset-password / Python 侧校验保持一致。
    validate_username(&args.username)?;
    let layout = Layout::from_data_dir(&args.data_dir, args.install_dir.as_deref(), None, None);

    if !args.input.exists() {
        eprintln!("[sidecar] 备份文件不存在：{}", args.input.display());
        return Err(exit_codes::DUMP_RESTORE_FAILED);
    }
    let _lock = acquire_lock(&layout)?;
    // D16-F03：锁可获取只证明没有协作进程持锁（sidecar 崩溃会由 OS 释放），
    // 不代表源 PGDATA 的孤儿 postgres 已停止；任何 setup/initdb/切换前必须先校验。
    ensure_source_cluster_idle(&layout, "restore 开始前")?;
    let password = load_password(&layout)?;
    setup::ensure_binaries(&layout, &|msg| tracing::info!("{msg}")).await?;

    // §12.2：恢复到新目录。显式 --target-data-dir 时原目录完全不动；缺省时走原子切换。
    let ts = ts_compact();
    let mut target_credentials: Option<TargetCredentials> = None;
    let (restore_dir, do_swap) = match &args.target_data_dir {
        Some(target) => {
            // D16-F05：独立 runtime 的目标必须由本次恢复建立凭据，否则用户切到该布局后
            // run 只会读目标 runtime/password（缺失 → exit 16）。先校验布局归属并加锁，
            // 再动任何恢复目录。
            if let Some(target_layout) = plan_explicit_target(&layout, target)? {
                let lock = acquire_target_lock(&target_layout)?;
                verify_target_credentials(&target_layout, &password)?;
                target_credentials = Some(TargetCredentials {
                    layout: target_layout,
                    _lock: lock,
                });
            }
            (claim_explicit_restore_dir(target)?, false)
        }
        None => {
            let name = layout
                .data_dir
                .file_name()
                .unwrap_or_default()
                .to_string_lossy();
            let base = layout
                .data_dir
                .with_file_name(format!("{name}.restore-{ts}"));
            // 原子独占新目录；同名目录已存在时换名，绝不复用（可能是唯一恢复点）。
            (claim_default_restore_dir(&base)?, true)
        }
    };

    // D02-09：恢复目标必须过资源预检（磁盘空间 / 目录可写 / 文件系统 / 网盘同步路径）。
    // 显式 `--target-data-dir` 过去完全绕过 `preflight::run`（该函数仅在 `run` 路径被调用）。
    // 位置是硬约束：必须**在** `claim_*_restore_dir` **之后**、`restore_into` 之前——preflight
    // 的 `ensure_writable` 会 `create_dir_all`，提前调用会让「本次不存在→原子创建」的空目录
    // 变成「已存在→AdoptedEmpty」，改变失败清理的所有权语义。
    if let Err(f) = preflight::run(&restore_preflight_layout(&layout, &restore_dir.path)) {
        eprintln!("[sidecar] preflight [{}] {f}", f.check_name());
        cleanup_restore_dir(&restore_dir);
        return Err(exit_codes::PREFLIGHT_FAILED);
    }

    let outcome = restore_into(
        &layout,
        &restore_dir.path,
        &args.input,
        &args.database,
        &args.username,
        &password,
    )
    .await;
    if let Err(err) = outcome {
        if err.preserve_dir {
            // 停止结果不可证明：目录可能仍被 postgres 使用，且可能是唯一恢复成果。
            eprintln!(
                "[sidecar] 未切换目录：恢复目录保留于 {}（临时实例停止不可证明，禁止删除/切换）",
                restore_dir.path.display()
            );
        } else {
            // 只清理本次拥有的目录，既有 `.restore-*` 恢复点不受影响。
            cleanup_restore_dir(&restore_dir);
        }
        return Err(err.code);
    }

    if do_swap {
        // D16-F03：恢复耗时窗口内可能有外部 postgres 开始使用源 PGDATA（锁只约束
        // 协作进程）；切换前再次校验，失败时不改名、不创建 .bak，保留已完成的恢复目录。
        if let Err(code) = ensure_source_cluster_idle(&layout, "恢复目录切换前") {
            eprintln!(
                "[sidecar] 未切换目录：已完成的恢复目录保留于 {}，源 PGDATA 未改动；\
                 可人工处理或清理后重试",
                restore_dir.path.display()
            );
            return Err(code);
        }
        let name = layout
            .data_dir
            .file_name()
            .unwrap_or_default()
            .to_string_lossy();
        let bak_base = layout.data_dir.with_file_name(format!("{name}.bak-{ts}"));
        // D02-12：`.bak-<ts>` 可能被上次恢复/时钟回拨占用，硬拼会让 rename 失败；
        // 先选未占用的备份名，再交给原子切换（回滚与退出码契约不变）。
        let bak = pick_unused_backup_path(&bak_base).inspect_err(|_| {
            eprintln!(
                "[sidecar] 未切换目录：已完成的恢复目录保留于 {}，源 PGDATA 未改动",
                restore_dir.path.display()
            );
        })?;
        swap_restore_dir(&layout.data_dir, &restore_dir.path, &bak)?;
        // cluster 身份已更换：重置 state 避免残留旧实例的 running/port 误导 status
        let mut st = state::read(&layout.state_file).unwrap_or_default();
        st.status = "stopped".to_string();
        st.postgres_pid = None;
        st.port = None;
        st.postgres_version = Some(setup::bundled_pg_version().to_string());
        let _ = state::write(&layout.state_file, &st);
        eprintln!("[sidecar] 恢复完成，原目录保留于 {}", bak.display());
    } else {
        if let Some(credentials) = &target_credentials {
            finalize_target_credentials(credentials, &password, &restore_dir)?;
        }
        eprintln!(
            "[sidecar] 恢复完成：{}（原目录未改动）",
            restore_dir.path.display()
        );
    }

    let reported = restore_target_to_report(&layout, &restore_dir.path, do_swap);
    use std::io::Write as _;
    let mut stdout = std::io::stdout().lock();
    if let Err(e) = writeln!(stdout, "{reported}") {
        // 数据已成功恢复；stdout 断裂只影响调用方取目标路径，不改变恢复结果。
        tracing::warn!("restore target stdout write failed: {e}");
    }
    Ok(())
}

/// 把恢复目录原子切换为当前数据目录：原目录先改名为 `.bak-<ts>`，再改入恢复目录。
///
/// 任一步失败都不删除恢复目录（已完成的恢复成果）；第二次改名失败时尝试把原目录
/// 改回去，回滚失败则保留 `.bak-*` 供人工处理。
fn swap_restore_dir(data_dir: &Path, restore_dir: &Path, bak: &Path) -> Result<(), u8> {
    if data_dir.exists() {
        std::fs::rename(data_dir, bak).map_err(|e| {
            eprintln!(
                "[sidecar] 原目录改名失败（恢复原状需手动处理 {} 与 {}）: {e}",
                data_dir.display(),
                restore_dir.display()
            );
            exit_codes::DUMP_RESTORE_FAILED
        })?;
    }
    if let Err(e) = std::fs::rename(restore_dir, data_dir) {
        rollback_backup(bak, data_dir);
        eprintln!("[sidecar] 新目录切换失败（已尝试回滚）: {e}");
        return Err(exit_codes::DUMP_RESTORE_FAILED);
    }
    Ok(())
}

/// 切换失败时把 `.bak-*` 改回原数据目录；回滚本身失败不改动任何目录。
fn rollback_backup(bak: &Path, data_dir: &Path) {
    if !bak.exists() {
        return;
    }
    if let Err(e) = std::fs::rename(bak, data_dir) {
        eprintln!(
            "[sidecar] 回滚失败：原数据保留于 {}，请手动改回 {}: {e}",
            bak.display(),
            data_dir.display()
        );
    }
}

/// restore_into 失败信息：错误码 + 是否必须保留恢复目录。
///
/// 临时实例停止结果不可证明时，恢复目录可能仍被 postgres 使用；
/// 此时禁止目录切换且**不得删除**该目录（可能是唯一恢复成果）。
struct RestoreError {
    code: u8,
    preserve_dir: bool,
}

/// 在 restore_dir 上执行：initdb → 安全基线 → 临时实例 → create db → pg_restore → 健康检查。
/// 调用方必须已用独占方式申请好空的 restore_dir（`RestoreDir`），失败时由调用方按所有权清理。
async fn restore_into(
    layout: &Layout,
    restore_dir: &Path,
    input: &Path,
    database: &str,
    username: &str,
    password: &str,
) -> Result<(), RestoreError> {
    let restore_layout = Layout::from_data_dir(
        restore_dir,
        Some(&layout.install_dir),
        Some(&layout.password_file),
        None,
    );

    setup::run_initdb(&restore_layout, username, password)
        .await
        .map_err(|code| RestoreError {
            code,
            preserve_dir: false,
        })?;
    if let Err(e) = setup::write_security_baseline(restore_dir, LISTEN_LOCAL) {
        eprintln!("[sidecar] 安全基线写入失败: {e}");
        return Err(RestoreError {
            code: exit_codes::DUMP_RESTORE_FAILED,
            preserve_dir: false,
        });
    }

    let instance = TempInstance::start(restore_layout, username, password)
        .await
        .map_err(|e| RestoreError {
            code: e.code,
            preserve_dir: e.stop_failed,
        })?;
    let result = restore_via_instance(&instance, input, database, username, password).await;
    let stop_result = instance.stop().await;
    match (result, stop_result) {
        (Ok(()), Ok(())) => Ok(()),
        // 恢复本身成功但停止不可证明：返回 STOP_FAILED，禁止切换并保留恢复目录。
        (Ok(()), Err(_)) => Err(RestoreError {
            code: exit_codes::STOP_FAILED,
            preserve_dir: true,
        }),
        // 恢复失败且停止不可证明：保留目录（不得删除仍有进程使用的数据目录）。
        (Err(code), Err(_)) => Err(RestoreError {
            code,
            preserve_dir: true,
        }),
        (Err(code), Ok(())) => Err(RestoreError {
            code,
            preserve_dir: false,
        }),
    }
}

async fn restore_via_instance(
    instance: &TempInstance,
    input: &Path,
    database: &str,
    username: &str,
    password: &str,
) -> Result<(), u8> {
    let port_s = instance.port.to_string();
    let install_dir = &instance.layout.install_dir;

    // AI-29：既有密码认证新 cluster（initdb --pwfile 已注入同一密码）
    // 库名已由 validate_database_name 限定为安全标识符，双引号仅用于保留大小写。
    pgbin::psql(
        install_dir,
        LISTEN_LOCAL,
        instance.port,
        username,
        "postgres",
        password,
        &format!("CREATE DATABASE \"{database}\""),
        Duration::from_secs(30),
    )
    .await
    .map_err(|e| {
        eprintln!("[sidecar] 恢复实例建库失败: {e}");
        exit_codes::DUMP_RESTORE_FAILED
    })?;

    let in_s = input.to_string_lossy().into_owned();
    let out = pgbin::run_tool(
        &pgbin::tool_path(install_dir, "pg_restore"),
        &[
            "-h",
            LISTEN_LOCAL,
            "-p",
            &port_s,
            "-U",
            username,
            "-d",
            database,
            "--no-owner",
            "--no-privileges",
            &in_s,
        ],
        &[("PGPASSWORD", password), ("PGCONNECT_TIMEOUT", "10")],
        DUMP_TIMEOUT,
    )
    .await
    .map_err(|e| {
        eprintln!("[sidecar] pg_restore 执行失败: {e}");
        exit_codes::DUMP_RESTORE_FAILED
    })?;
    if !out.success() {
        eprintln!(
            "[sidecar] pg_restore 失败 (code {:?})：备份文件损坏或版本不兼容（§13.7.11）：{}",
            out.code,
            logging::sanitize(out.stderr.trim())
        );
        return Err(exit_codes::DUMP_RESTORE_FAILED);
    }

    pgbin::psql(
        install_dir,
        LISTEN_LOCAL,
        instance.port,
        username,
        database,
        password,
        "select 1",
        Duration::from_secs(15),
    )
    .await
    .map_err(|e| {
        eprintln!("[sidecar] 恢复后健康检查失败: {e}");
        exit_codes::DUMP_RESTORE_FAILED
    })?;
    Ok(())
}

// ---- maintenance-shell ----

/// maintenance-shell stdout 契约：Python `EmbeddedPgMaintenanceService.maintenance_shell`
/// 解析 `psql_path` / `connection_string_redacted`（连接串密码段固定 `***`，R9）。
#[derive(Serialize, Debug)]
struct MaintenanceShellJson {
    psql_path: String,
    connection_string_redacted: String,
}

fn maintenance_shell_json(
    install_dir: &Path,
    port: u16,
    username: &str,
    database: &str,
) -> MaintenanceShellJson {
    MaintenanceShellJson {
        psql_path: pgbin::tool_path(install_dir, "psql")
            .to_string_lossy()
            .into_owned(),
        // 用户名/库名须与实际临时实例一致，否则自定义部署下 stdout 连接串显示错误角色/库
        connection_string_redacted: format!(
            "postgresql://{username}:***@{LISTEN_LOCAL}:{port}/{database}"
        ),
    }
}

pub async fn maintenance_shell(args: cli::MaintenanceShellArgs) -> Result<(), u8> {
    logging::init(None);
    // D07-005：库名会进入连接串/psql 提示，先校验再获取维护锁（不在错误输入上产生副作用）
    validate_database_name(&args.database)?;
    // D02-12：用户名同样进入连接串/psql 提示与临时实例角色，与库名同点校验。
    validate_username(&args.username)?;
    let layout = Layout::from_data_dir(&args.data_dir, args.install_dir.as_deref(), None, None);

    let _lock = acquire_lock(&layout)?;
    match setup::guard_data_dir(&layout.data_dir)? {
        DataDirState::Existing => {}
        DataDirState::Fresh => {
            eprintln!(
                "[sidecar] 数据目录未初始化，无维护对象：{}",
                layout.data_dir.display()
            );
            return Err(exit_codes::DATA_DIR_ABNORMAL);
        }
    }
    // D02-07：维护锁只排除协作进程，sidecar 崩溃后锁由 OS 释放但 postgres 可能仍在运行。
    // 启动临时实例前必须确认源集群空闲：活 PID（含无法证明归属）→ LOCK_CONFLICT，
    // 不得进入 TempInstance::start；其启动失败分支会 graded_stop 停掉该活实例。
    ensure_source_cluster_idle(&layout, "maintenance-shell 开始前")?;
    if let Some(info) = pgbin::read_postmaster_pid(&layout.data_dir) {
        if pgbin::process_alive(info.pid) {
            // 守卫返回后到此处之间可能有外部实例写入新 pid（或 PID 被复用）：仍 fail closed，
            // 不清理、不启动，避免后续失败补偿误停不属于本次的实例。
            eprintln!(
                "[sidecar] maintenance-shell 开始前检测到 PID {} 存活，拒绝启动第二实例；\
                 请先执行 `qtrading-pg-sidecar stop --data-dir {}` 并确认实例已停止",
                info.pid,
                layout.data_dir.display()
            );
            return Err(exit_codes::LOCK_CONFLICT);
        }
        // 只有「PID 已死」可证明 pid 文件 stale 时才清理（与 reset-password 同款）；
        // 否则 pg_ctl start 会因残留 pid 文件拒绝启动。
        tracing::warn!(
            "stale postmaster.pid (pid {}) removed before maintenance-shell",
            info.pid
        );
        let _ = std::fs::remove_file(layout.data_dir.join("postmaster.pid"));
    }
    let password = load_password(&layout)?;
    // D02-05：启动临时维护实例前重写安全基线，避免以残留 `trust`（免密超级用户）配置拉起实例。
    ensure_offline_security_baseline(&layout)?;
    setup::ensure_binaries(&layout, &|msg| tracing::info!("{msg}")).await?;

    let username = args.username.as_str();
    let database = args.database.as_str();
    let instance = TempInstance::start(layout.clone(), username, &password)
        .await
        .map_err(|e| e.code)?;
    let info = maintenance_shell_json(&layout.install_dir, instance.port, username, database);
    if let Err(e) = protocol::print_json_line(&info) {
        // stdout 管道不可用：无法向调用方交付连接信息，停止临时实例后失败退出。
        eprintln!("[sidecar] maintenance-shell JSON 输出失败: {e}");
        if let Err(failure) = instance.stop().await {
            eprintln!("[sidecar] 维护实例停止失败（{failure}）；数据目录可能仍被 postgres 使用");
        }
        return Err(exit_codes::HEALTH_CHECK_FAILED);
    }
    let psql_path = pgbin::tool_path(&layout.install_dir, "psql");
    eprintln!("[sidecar] 维护实例已启动：");
    eprintln!(
        "  连接（脱敏）: postgresql://{username}:***@{LISTEN_LOCAL}:{}/{database}",
        instance.port
    );
    eprintln!(
        "  psql: {} -h {LISTEN_LOCAL} -p {} -U {username} -d {database}",
        psql_path.display(),
        instance.port
    );
    eprintln!(
        "  密码: 见 password file {}（权限 0600，禁止打印明文）",
        layout.password_file.display()
    );
    eprintln!("  完成后按 Enter 结束维护实例…");

    wait_for_enter().await;
    match instance.stop().await {
        Ok(()) => {
            eprintln!("[sidecar] 维护实例已停止");
            Ok(())
        }
        Err(failure) => {
            // 停止不可证明：不得打印「已停止」成功语义，按停止失败退出。
            eprintln!("[sidecar] 维护实例停止失败（{failure}）；不报告维护成功");
            Err(exit_codes::STOP_FAILED)
        }
    }
}

async fn wait_for_enter() {
    let mut stdin = tokio::io::stdin();
    wait_for_enter_reader(&mut stdin).await;
}

/// 读取 stdin 直到出现换行或 EOF/读取错误。抽成泛型以便测试用独立管道显式触发 EOF，
/// 不依赖进程全局 stdin 状态。
async fn wait_for_enter_reader<R: tokio::io::AsyncRead + Unpin>(reader: &mut R) {
    use tokio::io::AsyncReadExt;
    let mut buf = [0u8; 64];
    loop {
        match reader.read(&mut buf).await {
            Ok(0) => break, // EOF（管道/重定向场景）：直接结束，避免永久挂起
            Ok(n) => {
                if buf[..n].contains(&b'\n') {
                    break;
                }
            }
            Err(_) => break,
        }
    }
}

// ---- 临时 trust 窗口的安全收尾（D02-05） ----

/// 离线工具启动临时实例前重写安全基线（D02-05）。
///
/// 上一次 `reset-password` 若被强杀，`pg_hba.conf` 会永久滞留 `127.0.0.1/32 trust`；
/// 离线 `dump` / `maintenance-shell` 若直接拉起实例，等于开一个免密超级用户。因此与
/// `run` / `restore` 路径一致，启动临时实例前把 `pg_hba.conf` 与受管参数重写为安全基线。
fn ensure_offline_security_baseline(layout: &Layout) -> Result<(), u8> {
    setup::write_security_baseline(&layout.data_dir, LISTEN_LOCAL).map_err(|e| {
        eprintln!(
            "[sidecar] pg_hba.conf 安全基线重写失败（拒绝以可能残留 trust 的配置启动临时实例）{}: {e}",
            layout.data_dir.display()
        );
        exit_codes::DUMP_RESTORE_FAILED
    })
}

/// 仍可能存活的临时实例端口：停止不可证明时用于让内存中的 trust 规则失效。
fn live_temp_instance_port(layout: &Layout) -> Option<u16> {
    let info = pgbin::read_postmaster_pid(&layout.data_dir)?;
    if pgbin::process_alive(info.pid) {
        info.port
    } else {
        None
    }
}

/// 对仍存活的临时实例执行 `SELECT pg_reload_conf()`（D02-05）。
///
/// 磁盘上的 `pg_hba.conf` 已改回安全基线，但 postmaster 内存中的规则仍是 trust；不 reload
/// 等于留着一个免密超级用户，直到该实例下次启动。连接本身仍走 trust（reload 在当前会话
/// 内生效，后续新连接才按新规则认证）。
async fn reload_live_pg_conf(install_dir: &Path, port: u16, username: &str) -> bool {
    match pgbin::psql(
        install_dir,
        LISTEN_LOCAL,
        port,
        username,
        "postgres",
        TRUST_MODE_DUMMY_PASSWORD,
        "SELECT pg_reload_conf();",
        Duration::from_secs(15),
    )
    .await
    {
        Ok(_) => {
            eprintln!("[sidecar] 已对存活实例执行 pg_reload_conf()：内存中的 trust 规则已失效");
            true
        }
        Err(e) => {
            eprintln!(
                "[sidecar] 对存活实例执行 pg_reload_conf() 失败：{}；该实例内存中仍是 trust，\
                 请立即人工停止残留 postgres 后重试",
                logging::sanitize(&e.to_string())
            );
            false
        }
    }
}

/// 撤销临时 trust 窗口：先把磁盘 `pg_hba.conf` 写回安全基线，再让仍存活的实例重新加载配置。
///
/// `live` 为「停止结果不可证明」时存活实例的 `(install_dir, port)`；`None` 表示已证明停止。
/// 返回 `true` 表示磁盘配置已是安全基线；安全基线写入失败时回退为恢复 trust 之前的原内容。
async fn revoke_trust_window(
    layout: &Layout,
    username: &str,
    hba_guard: &mut HbaRestoreGuard,
    live: Option<(&Path, u16)>,
) -> bool {
    let secured = match setup::write_security_baseline(&layout.data_dir, LISTEN_LOCAL) {
        Ok(()) => {
            // 已写入新基线：抑制 Drop 覆盖回旧内容。
            hba_guard.disarm();
            true
        }
        Err(e) => {
            eprintln!(
                "[sidecar] pg_hba.conf 安全基线重写失败（{e}）；回退恢复 trust 窗口之前的 pg_hba.conf {}，\
                 请人工确认该文件不含 trust 规则",
                layout.data_dir.display()
            );
            hba_guard.restore_now();
            false
        }
    };
    if let Some((install_dir, port)) = live {
        reload_live_pg_conf(install_dir, port, username).await;
    }
    secured
}

/// trust 窗口被终止信号打断时的统一收尾：撤销 trust 并返回退出码（D02-05）。
///
/// `stopped` = 临时实例是否已证明停止；未停止时 `live_port` 指向仍存活的实例，用于
/// `pg_reload_conf()`。退出码：已停止 → 16（密码未重置）；未停止 → 20（停止不可证明）。
async fn abort_trust_window(
    layout: &Layout,
    username: &str,
    hba_guard: &mut HbaRestoreGuard,
    stopped: bool,
    live_port: Option<u16>,
) -> u8 {
    let live = if stopped {
        None
    } else {
        live_port.map(|port| (layout.install_dir.as_path(), port))
    };
    revoke_trust_window(layout, username, hba_guard, live).await;
    if stopped {
        exit_codes::PASSWORD_FAILED
    } else {
        exit_codes::STOP_FAILED
    }
}

/// trust 窗口的终止信号守卫：Ctrl-C（全平台）+ Unix `SIGTERM`。
///
/// Windows 没有可捕获的 SIGTERM 语义（`TerminateProcess` 无法拦截），只监听 Ctrl-C；
/// 强杀仍无法拦截，由下一次 `run` / `dump` / `maintenance-shell` 重写安全基线兜底。
struct TrustWindowSignals {
    #[cfg(unix)]
    sigterm: Option<tokio::signal::unix::Signal>,
}

impl TrustWindowSignals {
    fn new() -> Self {
        Self {
            #[cfg(unix)]
            sigterm: tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).ok(),
        }
    }

    /// 等待任一终止信号。
    ///
    /// 该 future 必须**只创建一个实例**并在 trust 窗口内复用（见 `reset_password`）：`tokio`
    /// 的 `ctrl_c()` 在首次轮询时才注册 OS 处理函数，反复重建会丢失两次轮询之间到达的信号。
    async fn recv(&mut self) {
        #[cfg(unix)]
        {
            let sigterm = async {
                match self.sigterm.as_mut() {
                    Some(s) => {
                        s.recv().await;
                    }
                    None => std::future::pending::<()>().await,
                }
            };
            tokio::select! {
                biased;
                _ = tokio::signal::ctrl_c() => {}
                _ = sigterm => {}
            }
        }
        #[cfg(not(unix))]
        {
            let _ = tokio::signal::ctrl_c().await;
        }
    }
}

// ---- reset-password ----

/// 通过临时 `pg_ctl` 启动的 postgres 实例 + 临时 trust pg_hba.conf 重置超级用户密码（§13.7.8）。
///
/// 历史方案 `postgres --single` 单用户模式在 Windows 上被 PostgreSQL 安全限制拒绝
/// （`check_root()` 检测到 admin 用户组成员身份即 exit 1；GitHub Actions Windows runner
/// 默认以 `runneradmin`/Administrators 组运行触发此限制）。`pg_ctl` 内部
/// `CreateRestrictedProcess` 降权后才能在 Windows admin 下启动 postgres 多用户模式。
///
/// 超级用户名取 `--username`（缺省 postgres，与 `run --username` /
/// `AppConfig.embedded_pg_username` 对齐）：自定义用户名 cluster 上 postgres 角色不存在，
/// 硬编码 postgres 会让 `ALTER USER` 作用在错误角色（M23）。
///
/// 流程：validate_username → acquire_lock → guard_data_dir（仅 Existing）→ 源集群空闲守卫
///       （D02-05，含损坏 postmaster.pid 的 fail-closed 拒止）→ stale pid 清理 → ensure_binaries →
///       临时改 pg_hba.conf 为 trust（仅 127.0.0.1；RAII guard 出错路径恢复，信号到达时
///       先停实例再恢复）→
///       启动临时 postgres 实例（复用 dump 离线 TempInstance 路径）→
///       psql 经 stdin 执行 `ALTER USER <username> PASSWORD '<new>'`（trust 模式无需密码，
///       SQL 不进 argv）→ 停止实例 → 重写 pg_hba.conf（scram-sha-256，新密码生效）→
///       写入新 password file。新密码在 psql 调用前即注册为 secret，错误输出显式脱敏。
///
/// exit code：
/// - 2 ARGUMENT_ERROR：用户名非法（白名单外的标识符，防 SQL 注入）
/// - 50 LOCK_CONFLICT：维护锁冲突（qTrading 运行中）/ PGDATA 已有活实例（含 pid 文件损坏）
/// - 40 DATA_DIR_ABNORMAL：数据目录未初始化
/// - 16 PASSWORD_FAILED：临时实例启动失败 / ALTER USER 失败 / password file 写入失败 /
///   收到终止信号且临时实例已证明停止
/// - 20 STOP_FAILED：停止不可证明（含收到终止信号时无法停止实例）
/// - 30 DUMP_RESTORE_FAILED：pg_hba.conf 重写失败
pub async fn reset_password(args: cli::ResetPasswordArgs) -> Result<(), u8> {
    logging::init(None);
    validate_username(&args.username)?;
    let layout = Layout::from_data_dir(&args.data_dir, args.install_dir.as_deref(), None, None);

    let _lock = acquire_lock(&layout)?;
    match setup::guard_data_dir(&layout.data_dir)? {
        DataDirState::Existing => {}
        DataDirState::Fresh => {
            eprintln!(
                "[sidecar] 数据目录未初始化，无密码可重置：{}",
                layout.data_dir.display()
            );
            return Err(exit_codes::DATA_DIR_ABNORMAL);
        }
    }
    // D02-05：复用 restore / maintenance-shell 的源集群空闲守卫（含「postmaster.pid 存在
    // 但无法解析」的 fail-closed 拒止），绝不在残留活实例上写 trust 并启动第二实例。
    ensure_source_cluster_idle(&layout, "reset-password 开始前")?;

    // stale postmaster.pid 清理（§7.2，与 run.rs/commands.rs stop 同款逻辑）
    // 临时实例启动前必须保证 PGDATA 无残留 pid 文件，否则 pg_ctl start 拒绝启动。
    if let Some(info) = pgbin::read_postmaster_pid(&layout.data_dir) {
        if pgbin::process_alive(info.pid) {
            // 守卫返回后到此处之间可能有外部实例写入新 pid（或 PID 被复用）：仍 fail closed。
            eprintln!(
                "[sidecar] PostgreSQL 已运行于该 PGDATA (pid {})，禁止 reset-password 并发操作。\n\
                 请先执行 `qtrading-pg-sidecar stop --data-dir {}` 清理残留进程，再重试 reset-password。",
                info.pid,
                layout.data_dir.display()
            );
            return Err(exit_codes::LOCK_CONFLICT);
        }
        tracing::warn!(
            "stale postmaster.pid (pid {}) removed before reset-password",
            info.pid
        );
        let _ = std::fs::remove_file(layout.data_dir.join("postmaster.pid"));
    }

    setup::ensure_binaries(&layout, &|msg| tracing::info!("{msg}")).await?;

    let new_pwd = password::generate_password();
    // R9：先注册新密码为 secret，确保后续任何日志/错误输出（含 ALTER USER 失败）
    // 在输出前都能被脱敏；注册时机早于凭据进入任何子进程或文件。
    logging::register_secret(&new_pwd);

    // 临时改 pg_hba.conf 为 trust（仅 127.0.0.1）：绕过密码认证以执行 ALTER USER。
    // 出错路径由 HbaRestoreGuard RAII 恢复原 pg_hba.conf；成功路径在 write_security_baseline
    // 重写后 disarm，避免恢复覆盖 scram-sha-256 新内容。
    let hba_path = layout.data_dir.join("pg_hba.conf");
    let mut hba_guard = HbaRestoreGuard::new(hba_path.clone());

    // D02-05：trust 窗口自写入 pg_hba.conf 即生效——任何 SIGINT / SIGTERM（Windows 仅
    // Ctrl-C）都必须先停实例再落回安全基线，否则进程被终止会让 pg_hba.conf 永久滞留 trust。
    // 信号 future 只建一次并在整个窗口内复用：`tokio::signal::ctrl_c()` 首次轮询才注册 OS
    // 处理函数，重建会丢失注册间隙内到达的信号。写入 trust 前先预轮询一次完成注册。
    let mut signals = TrustWindowSignals::new();
    let mut signal = std::pin::pin!(signals.recv());
    let signalled_early = std::future::poll_fn(|cx| {
        std::task::Poll::Ready(std::future::Future::poll(signal.as_mut(), cx).is_ready())
    })
    .await;
    if signalled_early {
        eprintln!("[sidecar] 收到终止信号：未进入临时 trust 窗口，密码未重置");
        return Err(exit_codes::PASSWORD_FAILED);
    }

    if let Err(e) = std::fs::write(&hba_path, TRUST_HBA) {
        eprintln!("[sidecar] pg_hba.conf 临时 trust 写入失败: {e}");
        return Err(exit_codes::PASSWORD_FAILED);
    }

    // 启动临时 postgres 实例（postgresql_embedded 内部 pg_ctl，Windows admin 也能启动）。
    // dummy 密码：trust 模式下 psql 健康检查不验证密码（PGPASSWORD 会被 postgres 忽略）。
    let start = TempInstance::start(layout.clone(), &args.username, TRUST_MODE_DUMMY_PASSWORD);
    tokio::pin!(start);
    let instance = tokio::select! {
        biased;
        _ = &mut signal => {
            eprintln!("[sidecar] 收到终止信号：停止启动中的临时实例并撤销临时 trust 配置");
            let (stopped, failure) = stop_failed_start_instance(&layout).await;
            if !stopped {
                let reason = failure.map_or_else(|| "unknown".to_string(), |f| f.to_string());
                eprintln!(
                    "[sidecar] 未能停止启动中的临时实例（{reason}）；数据目录可能仍被 postgres 使用"
                );
            }
            let live_port = live_temp_instance_port(&layout);
            return Err(
                abort_trust_window(&layout, &args.username, &mut hba_guard, stopped, live_port).await
            );
        }
        r = &mut start => match r {
            Ok(instance) => instance,
            Err(e) => {
                // 自定义用户名未与实例超级用户一致时，健康检查以该角色连接会一直失败（约 30s 后超时）。
                // 该错误码本身不区分原因，这里补一条与 --username 相关的可操作提示。
                eprintln!(
                    "[sidecar] 临时实例未能就绪：请确认 --username {} 与该数据目录的超级用户一致",
                    args.username
                );
                return Err(e.code);
            }
        }
    };
    let port = instance.port;
    let install_dir = instance.layout.install_dir.clone();

    // psql 经 stdin 执行 ALTER USER（trust 模式忽略 PGPASSWORD）：SQL 不进 argv，
    // 避免新密码出现在子进程命令行（R9）。
    // args.username 已过 validate_username 白名单（[A-Za-z_][A-Za-z0-9_]*, ≤63），可安全拼接。
    // 密码字符集仅 URL-unreserved（无 `$`），`$$...$$` dollar quoting 不会被密码破坏。
    let sql = format!("ALTER USER {} PASSWORD $${new_pwd}$$;", args.username);
    let alter = pgbin::psql_stdin(
        &install_dir,
        LISTEN_LOCAL,
        port,
        &args.username,
        "postgres",
        TRUST_MODE_DUMMY_PASSWORD,
        &sql,
        Duration::from_secs(10),
    );
    tokio::pin!(alter);

    // 改密窗口内的终止信号：先停实例（内存中的 trust 随实例消失），再恢复安全 pg_hba.conf。
    let alter_result = tokio::select! {
        biased;
        _ = &mut signal => {
            eprintln!("[sidecar] 收到终止信号：停止临时实例并撤销临时 trust 配置");
            let stop_result = instance.stop().await;
            if let Err(failure) = &stop_result {
                eprintln!("[sidecar] 临时实例停止失败（{failure}）；数据目录可能仍被 postgres 使用");
            }
            let stopped = stop_result.is_ok();
            return Err(
                abort_trust_window(&layout, &args.username, &mut hba_guard, stopped, Some(port)).await
            );
        }
        r = &mut alter => r,
    };

    // 无论 ALTER 成功与否都要停临时实例；停止结果不可证明时记录并传播硬失败。
    let stop_result = instance.stop().await;
    let stop_failed = stop_result.is_err();

    if let Err(e) = alter_result {
        // eprintln! 不经过 tracing sink，须显式 sanitize 后再输出。
        eprintln!("{}", alter_password_error_message(&args.username, &e));
        match &stop_result {
            // 已证明停止：内存中的 trust 随实例消失，Drop 恢复 trust 之前的 pg_hba.conf 即可。
            Ok(()) => {}
            Err(failure) => {
                // D02-05：实例仍存活且内存中是 trust——先恢复安全 pg_hba.conf，再让其重新加载。
                eprintln!(
                    "[sidecar] 临时实例停止失败（{failure}）；先恢复安全 pg_hba.conf 并对存活实例执行 pg_reload_conf()"
                );
                revoke_trust_window(
                    &layout,
                    &args.username,
                    &mut hba_guard,
                    Some((install_dir.as_path(), port)),
                )
                .await;
            }
        }
        return Err(exit_codes::PASSWORD_FAILED);
    }

    // 重写 pg_hba.conf（scram-sha-256，新密码生效，清除临时 trust 行）；停止失败时
    // 先落回安全基线，再让仍存活的实例重新加载，避免留一个内存为 trust 的超级用户（D02-05）。
    if let Err(failure) = &stop_result {
        eprintln!(
            "[sidecar] 临时实例停止失败（{failure}）；先恢复安全 pg_hba.conf 并对存活实例执行 pg_reload_conf()"
        );
    }
    let live = if stop_failed {
        Some((install_dir.as_path(), port))
    } else {
        None
    };
    let secured = revoke_trust_window(&layout, &args.username, &mut hba_guard, live).await;
    if !secured && !stop_failed {
        // 保持既有退出码契约：安全基线重写失败 → 30（停止失败优先按 20 返回）。
        return Err(exit_codes::DUMP_RESTORE_FAILED);
    }

    // 写入新 password file（权限 0600 on Unix）
    if let Err(e) = password::write_password_file(&layout.password_file, &new_pwd) {
        eprintln!(
            "[sidecar] 写入新 password file 失败 {}：{e}",
            layout.password_file.display()
        );
        return Err(exit_codes::PASSWORD_FAILED);
    }

    // 注册新密码为 secret（R9：防止后续日志/异常泄露）
    logging::register_secret(&new_pwd);

    // ALTER 已生效且 password file 已更新，集群与配置保持一致；但临时实例停止不可证明
    // 仍必须按硬失败返回，不得打印「密码已重置」的成功语义。
    if let Err(failure) = stop_result {
        eprintln!(
            "[sidecar] 密码已在集群与 password file 中更新，但临时实例停止失败（{failure}）；\
             不报告成功，请确认残留 postgres 后再重启 qTrading"
        );
        return Err(exit_codes::STOP_FAILED);
    }

    eprintln!("[sidecar] 密码已重置，请重启 qTrading");
    Ok(())
}

/// ALTER USER 失败信息（输出前显式脱敏；单独抽出以便测试公开输出不含密码）。
fn alter_password_error_message(username: &str, err: &pgbin::ToolError) -> String {
    format!(
        "[sidecar] ALTER USER {username} PASSWORD 失败（请确认 --username 与实例超级用户一致）: {}",
        logging::sanitize(&err.to_string())
    )
}

/// RAII guard：临时 trust pg_hba.conf 修改失败/出错路径下恢复原内容。
/// 成功路径由 write_security_baseline 重写 pg_hba.conf 后调 disarm() 抑制恢复。
struct HbaRestoreGuard {
    path: PathBuf,
    backup: Option<String>,
}

impl HbaRestoreGuard {
    fn new(path: PathBuf) -> Self {
        let backup = std::fs::read_to_string(&path).ok();
        Self { path, backup }
    }

    /// 成功路径调用：避免恢复覆盖 write_security_baseline 已写入的 scram-sha-256 内容。
    fn disarm(&mut self) {
        self.backup = None;
    }

    /// 立即恢复原内容并抑制后续 `Drop` 重复写入（D02-05）。
    ///
    /// 与 [`Self::disarm`] 同语义：两者都是「消费备份」的一次性操作，可重复调用；
    /// 先 `disarm()` 再调用即为 no-op，先调用再 `disarm()` 亦安全。
    fn restore_now(&mut self) {
        if let Some(content) = self.backup.take() {
            let _ = std::fs::write(&self.path, content);
        }
    }
}

impl Drop for HbaRestoreGuard {
    fn drop(&mut self) {
        if let Some(content) = self.backup.take() {
            let _ = std::fs::write(&self.path, content);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::DEFAULT_DATABASE;
    use crate::cli::DEFAULT_USERNAME;

    fn unique_tmp(name: &str) -> PathBuf {
        std::env::temp_dir().join(format!("qts-maint-test-{}-{}", std::process::id(), name))
    }

    /// 由 data_dir 派生默认布局（scan_residuals 需要 password 文件路径定位 pwfile 残留）。
    fn layout_for(data_dir: &Path) -> Layout {
        Layout::from_data_dir(data_dir, None, None, None)
    }

    /// 构造"已初始化"假 cluster 目录（仅文件骨架，不含真实 PG 数据）。
    fn make_fake_cluster(dir: &Path) {
        let pg_major = setup::bundled_pg_major().unwrap_or(16);
        std::fs::create_dir_all(dir.join("global")).unwrap();
        std::fs::create_dir_all(dir.join("base")).unwrap();
        std::fs::write(dir.join("PG_VERSION"), format!("{pg_major}\n")).unwrap();
        std::fs::write(dir.join("global/pg_control"), b"ctl").unwrap();
        std::fs::write(dir.join("postgresql.conf"), "# conf\n").unwrap();
    }

    /// 写真实格式的 postmaster.pid（PID / PGDATA / 启动时刻 / port / socket / listen）。
    fn write_postmaster_pid(data_dir: &Path, pid: u32, started_at: i64) {
        std::fs::create_dir_all(data_dir).unwrap();
        std::fs::write(
            data_dir.join("postmaster.pid"),
            format!(
                "{pid}\n{}\n{started_at}\n55432\n/tmp\n127.0.0.1\n",
                data_dir.display()
            ),
        )
        .unwrap();
    }

    fn sha256_file(path: &Path) -> Vec<u8> {
        use sha2::{Digest, Sha256};
        let bytes = std::fs::read(path).unwrap();
        Sha256::digest(bytes).to_vec()
    }

    /// reset-password 参数构造（默认用户名为 postgres，旧 CLI 语义）。
    fn reset_password_args(data_dir: PathBuf) -> cli::ResetPasswordArgs {
        cli::ResetPasswordArgs {
            data_dir,
            install_dir: None,
            username: DEFAULT_USERNAME.to_string(),
        }
    }

    /// 查找指定 issue code（不依赖 issues 数组顺序）。
    fn find_issue<'a>(doc: &'a DoctorJson, code: &str) -> Option<&'a Issue> {
        doc.issues.iter().find(|i| i.code == code)
    }

    /// 断言指定 issue 存在，且 severity 与诊断预期一致；message 不得为空。
    fn assert_issue<'a>(doc: &'a DoctorJson, code: &str, severity: &str) -> &'a Issue {
        let issue = find_issue(doc, code).unwrap_or_else(|| {
            panic!(
                "expected issue {code:?} with severity {severity:?}, got {:?}",
                doc.issues
            )
        });
        assert_eq!(issue.severity, severity, "issue {code:?} severity mismatch");
        assert!(!issue.message.is_empty(), "issue {code:?} message is empty");
        issue
    }

    /// 未初始化/无损坏场景的“健康结论”：不得出现任何 error 级诊断。
    ///
    /// `disk_low` 取决于运行测试的机器所在卷的剩余空间，无法在单测中固定，已有独立
    /// `fs_unsupported` / `disk_low` 用例覆盖；此处排除该环境相关 code，避免假失败。
    fn assert_no_error_issues(doc: &DoctorJson) {
        const ENV_DEPENDENT_CODES: [&str; 1] = ["disk_low"];
        let errors: Vec<_> = doc
            .issues
            .iter()
            .filter(|i| i.severity == "error" && !ENV_DEPENDENT_CODES.contains(&i.code))
            .map(|i| i.code)
            .collect();
        assert!(errors.is_empty(), "unexpected error issues: {errors:?}");
    }

    #[test]
    fn doctor_on_fresh_dir_reports_not_initialized() {
        let dir = unique_tmp("doctor-fresh");
        let data_dir = dir.join("postgres/16/data");
        // 注入 None：忽略并行测试可能设置的全局 FS 覆盖 env，验证实际探测路径。
        let doc = build_doctor_json_with_fs(&data_dir, None);

        assert_eq!(doc.schema, protocol::DOCTOR_SCHEMA);
        assert!(!doc.initialized);
        assert_eq!(doc.pg_version, None);
        assert!(doc.version_match, "未初始化不应判定版本不匹配");
        assert!(doc.critical_files_missing.is_empty());
        assert_eq!(doc.state_file, "missing");
        assert_eq!(doc.runtime_status, None);
        assert_eq!(doc.port, None, "无 postmaster.pid 时端口应未知");
        assert_eq!(doc.postmaster_pid, None);
        assert!(!doc.postgres_alive);
        assert!(doc.restore_residuals.is_empty());
        assert!(doc.dump_partials.is_empty());

        assert_issue(&doc, "install_incomplete", "warning");
        assert_no_error_issues(&doc);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-06：doctor 必须按 `--install-dir` 诊断，而不是默认 `<data_dir>/../install`。
    #[test]
    fn doctor_honours_custom_install_dir() {
        let dir = unique_tmp("doctor-custom-install");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let custom_install = dir.join("custom-install");
        std::fs::create_dir_all(custom_install.join("bin")).unwrap();
        for tool in pgbin::REQUIRED_TOOLS {
            std::fs::write(pgbin::tool_path(&custom_install, tool), b"x").unwrap();
        }
        std::fs::write(custom_install.join(setup::SETUP_COMPLETE_MARKER), b"{}").unwrap();

        let layout = Layout::from_data_dir(&data_dir, Some(&custom_install), None, None);
        let doc = build_doctor_json_for_layout(&layout, None);
        assert!(
            doc.install_dir_complete,
            "自定义 install dir 应被诊断采用: {:?}",
            doc.issues
        );
        assert!(find_issue(&doc, "install_incomplete").is_none());

        // 默认布局 <data_dir>/../install 不存在 → 仍应报告 install 不完整。
        let default_doc = build_doctor_json_with_fs(&data_dir, None);
        assert!(!default_doc.install_dir_complete);
        assert_issue(&default_doc, "install_incomplete", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_on_fake_cluster_ok() {
        let dir = unique_tmp("doctor-cluster");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let doc = build_doctor_json(&data_dir);

        assert!(doc.initialized);
        assert_eq!(doc.pg_version, setup::bundled_pg_major());
        assert_eq!(doc.bundled_pg_major, setup::bundled_pg_major());
        assert!(doc.version_match);
        assert!(doc.critical_files_missing.is_empty());

        // 假 cluster 无真实 pg_controldata 且缺密码文件：两类 error 必须经 issues 上报，
        // 而不是只靠 doctor() 返回 Ok 掩盖。
        assert_issue(&doc, "pg_control_unreadable", "error");
        assert_issue(&doc, "password_file_missing", "error");
        assert_issue(&doc, "install_incomplete", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_on_nonempty_without_pg_version_ok_but_issues() {
        // doctor 自身永不失败（exit 0），问题经 issues 数组上报
        let dir = unique_tmp("doctor-abnormal");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("random.txt"), "x").unwrap();
        let doc = build_doctor_json(&data_dir);

        assert!(!doc.initialized);
        assert_eq!(doc.pg_version, None);
        assert!(doc.critical_files_missing.is_empty());
        assert_issue(&doc, "nonempty_no_pg_version", "error");
        assert_issue(&doc, "install_incomplete", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn runtime_port_requires_alive_process_and_valid_port() {
        let info = pgbin::PostmasterInfo {
            pid: 1234,
            data_dir: Some(PathBuf::from("/x/data")),
            started_at: Some(1234567890),
            port: Some(55432),
        };
        // 进程存活 → 取 postmaster.pid 端口
        assert_eq!(runtime_port(Some(&info), true), Some(55432));
        // 进程已死（pid 残留）→ 未知，不得沿用旧端口
        assert_eq!(runtime_port(Some(&info), false), None);
        // 无 postmaster.pid → 未知
        assert_eq!(runtime_port(None, true), None);
        // 端口缺失 → 未知
        let no_port = pgbin::PostmasterInfo {
            pid: 1234,
            data_dir: Some(PathBuf::from("/x/data")),
            started_at: Some(1234567890),
            port: None,
        };
        assert_eq!(runtime_port(Some(&no_port), true), None);
        // 端口 0（非法）→ 未知，不当作有效端口
        let zero_port = pgbin::PostmasterInfo {
            pid: 1234,
            data_dir: Some(PathBuf::from("/x/data")),
            started_at: Some(1234567890),
            port: Some(0),
        };
        assert_eq!(runtime_port(Some(&zero_port), true), None);
    }

    #[test]
    fn validate_database_name_accepts_safe_identifiers() {
        // UIR-F16-002：库名透传前的白名单校验
        for name in ["qtrading", "stock_db", "StockDB2", "_internal", "a"] {
            assert_eq!(validate_database_name(name), Ok(()), "{name} 应被接受");
        }
        let max_len = "a".repeat(63);
        assert_eq!(validate_database_name(&max_len), Ok(()));
    }

    #[test]
    fn validate_database_name_rejects_unsafe() {
        // 空名 / 非 ASCII 首字符 / 非法字符 / 注入片段 / 超长
        for name in [
            "",
            "1abc",
            "-abc",
            "a b",
            "a-b",
            "a;drop",
            "a\"b",
            "对外库",
            "a'b",
        ] {
            assert_eq!(
                validate_database_name(name),
                Err(exit_codes::ARGUMENT_ERROR),
                "{name:?} 应被拒绝"
            );
        }
        assert_eq!(
            validate_database_name(&"a".repeat(64)),
            Err(exit_codes::ARGUMENT_ERROR)
        );
    }

    #[test]
    fn validate_dump_identifier_accepts_legacy_names() {
        // 存量集群可能由旧版 run 以非标名称创建：dump 仅作 argv 传递，放行以保证导出迁移
        assert_eq!(validate_dump_identifier("my-db", "数据库名"), Ok(()));
        assert_eq!(validate_dump_identifier("部门库", "数据库名"), Ok(()));
        // 空值与控制字符仍拒绝
        assert_eq!(
            validate_dump_identifier("", "数据库名"),
            Err(exit_codes::ARGUMENT_ERROR)
        );
        assert_eq!(
            validate_dump_identifier("bad\nname", "数据库名"),
            Err(exit_codes::ARGUMENT_ERROR)
        );
    }

    #[test]
    fn is_standard_identifier_matches_whitelist() {
        assert!(is_standard_identifier("qtrading"));
        assert!(is_standard_identifier("_x9"));
        assert!(!is_standard_identifier("my-db"));
        assert!(!is_standard_identifier("1db"));
        assert!(!is_standard_identifier(""));
        assert!(!is_standard_identifier(&"a".repeat(64)));
    }

    #[test]
    fn doctor_hints_legacy_identifier_contract() {
        let dir = unique_tmp("doctor-ident-legacy");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);

        let mut json = build_doctor_json(&data_dir);
        append_identifier_compat_hint(&mut json, Some("my-db"), Some("postgres"));
        let hint = json
            .issues
            .iter()
            .find(|i| i.code == "legacy_identifier_contract")
            .expect("存量非标库名应产生兼容迁移提示");
        assert_eq!(hint.severity, "warning");

        // 标准名称 / 未提供名称：不追加提示
        let mut ok = build_doctor_json(&data_dir);
        append_identifier_compat_hint(&mut ok, Some("qtrading"), Some("postgres"));
        assert!(ok
            .issues
            .iter()
            .all(|i| i.code != "legacy_identifier_contract"));
        append_identifier_compat_hint(&mut ok, None, None);
        assert!(ok
            .issues
            .iter()
            .all(|i| i.code != "legacy_identifier_contract"));

        // 未初始化目录：无存量集群，不提示
        let fresh = dir.join("postgres/17/data");
        let mut fresh_json = build_doctor_json(&fresh);
        append_identifier_compat_hint(&mut fresh_json, Some("my-db"), None);
        assert!(fresh_json
            .issues
            .iter()
            .all(|i| i.code != "legacy_identifier_contract"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn dump_rejects_invalid_database_name() {
        let dir = unique_tmp("dump-baddb");
        let data_dir = dir.join("postgres/16/data");
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: dir.join("out.dump"),
            database: "bad\nname".to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(dump(args).await, Err(exit_codes::ARGUMENT_ERROR));
        assert!(!dir.join("out.dump").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 存量非标库名不再被 dump 拒绝（导出迁移路径）；后续按未初始化目录失败。
    #[tokio::test]
    async fn dump_accepts_legacy_database_name() {
        let dir = unique_tmp("dump-legacydb");
        let data_dir = dir.join("postgres/16/data");
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: dir.join("out.dump"),
            database: "my-db".to_string(),
            username: "my-admin".to_string(),
        };
        assert_eq!(dump(args).await, Err(exit_codes::DUMP_RESTORE_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn restore_rejects_invalid_database_name() {
        let dir = unique_tmp("restore-baddb");
        let args = cli::RestoreArgs {
            data_dir: dir.join("postgres/16/data"),
            install_dir: None,
            input: dir.join("nope.dump"),
            target_data_dir: None,
            database: "a;drop".to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::ARGUMENT_ERROR));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-12：`restore --username` 白名单外的值在获取维护锁/创建恢复目录前即拒绝，
    /// 且不留下任何 `.restore-*` / `.bak-*` 副作用。
    #[tokio::test]
    async fn restore_rejects_invalid_username_before_lock() {
        for bad in ["", "bad;drop", "a b"] {
            let dir = unique_tmp("restore-baduser");
            let data_dir = dir.join("postgres/16/data");
            std::fs::create_dir_all(&data_dir).unwrap();
            std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
            let input = dir.join("in.dump");
            std::fs::write(&input, b"dump").unwrap();
            let layout = Layout::from_data_dir(&data_dir, None, None, None);

            let args = cli::RestoreArgs {
                data_dir: data_dir.clone(),
                install_dir: None,
                input,
                target_data_dir: None,
                database: DEFAULT_DATABASE.to_string(),
                username: bad.to_string(),
            };
            assert_eq!(
                restore(args).await,
                Err(exit_codes::ARGUMENT_ERROR),
                "{bad:?} 应被拒绝"
            );
            assert!(
                !MaintenanceLock::is_held(&layout.lock_file),
                "非法用户名不得获取维护锁"
            );
            let siblings: Vec<_> = std::fs::read_dir(&dir)
                .unwrap()
                .filter_map(|e| e.ok())
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .filter(|n| n.starts_with("data.restore-") || n.starts_with("data.bak-"))
                .collect();
            assert!(siblings.is_empty(), "非法用户名不得创建恢复/备份目录");

            let _ = std::fs::remove_dir_all(&dir);
        }
    }

    #[tokio::test]
    async fn dump_rejects_uninitialized_dir() {
        let dir = unique_tmp("dump-fresh");
        let data_dir = dir.join("postgres/16/data");
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: dir.join("out.dump"),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(dump(args).await, Err(exit_codes::DUMP_RESTORE_FAILED));
        assert!(!dir.join("out.dump").exists());
        assert!(!dir.join("out.dump.partial").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn dump_rejects_missing_password() {
        let dir = unique_tmp("dump-nopw");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: dir.join("out.dump"),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(dump(args).await, Err(exit_codes::PASSWORD_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F06: 最终备份已存在 → 明确拒绝，旧文件内容不变，且不产生 .partial 残留。
    #[tokio::test]
    async fn dump_rejects_existing_output_without_overwriting() {
        let dir = unique_tmp("dump-existing-output");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let output = dir.join("existing.dump");
        std::fs::write(&output, b"old backup").unwrap();
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: output.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(dump(args).await, Err(exit_codes::DUMP_RESTORE_FAILED));
        assert_eq!(std::fs::read(&output).unwrap(), b"old backup");
        assert!(
            std::fs::read_dir(&dir)
                .unwrap()
                .flatten()
                .all(|e| !e.file_name().to_string_lossy().ends_with(".partial")),
            "拒绝覆盖时不得残留 .partial"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F06: 失败路径只清理本任务临时文件，不删除历史共享 `<output>.partial`。
    #[tokio::test]
    async fn dump_failure_preserves_foreign_partial() {
        let dir = unique_tmp("dump-foreign-partial");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let output = dir.join("out.dump");
        let foreign_partial = sibling_with_suffix(&output, ".partial");
        std::fs::write(&foreign_partial, b"foreign partial").unwrap();
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: output.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        // 密码缺失 → 失败返回，且不得删掉非本次任务的 `.partial`
        assert_eq!(dump(args).await, Err(exit_codes::PASSWORD_FAILED));
        assert_eq!(
            std::fs::read(&foreign_partial).unwrap(),
            b"foreign partial",
            "其他任务的 partial 不得被删除"
        );
        assert!(!output.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- D07-002: dump 不得把活 PID / 不可信端口当作离线 ----

    fn dump_args(data_dir: PathBuf, output: PathBuf) -> cli::DumpArgs {
        cli::DumpArgs {
            data_dir,
            install_dir: None,
            output,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        }
    }

    fn write_pidfile_raw(data_dir: &Path, content: &str) {
        std::fs::create_dir_all(data_dir).unwrap();
        std::fs::write(data_dir.join("postmaster.pid"), content).unwrap();
    }

    /// 让 `install_dir/bin/postgres` 指向当前测试进程，使本进程可被证明为该 PGDATA 的 postmaster。
    #[cfg(unix)]
    fn link_install_postgres(install_dir: &Path) {
        std::fs::create_dir_all(install_dir.join("bin")).unwrap();
        std::os::unix::fs::symlink(
            std::env::current_exe().unwrap(),
            install_dir.join("bin/postgres"),
        )
        .unwrap();
    }

    /// 断言 dump 被拒绝且 pid 文件逐字节不变、未创建任何启动痕迹（未尝试第二实例）。
    async fn assert_dump_refused_keeping_pidfile(dir: &Path, data_dir: &Path, content: &str) {
        let layout = Layout::from_data_dir(data_dir, None, None, None);
        assert_eq!(
            dump(dump_args(data_dir.to_path_buf(), dir.join("out.dump"))).await,
            Err(exit_codes::LOCK_CONFLICT)
        );
        assert_eq!(
            std::fs::read(data_dir.join("postmaster.pid")).unwrap(),
            content.as_bytes(),
            "拒绝时不得删除/改写 postmaster.pid"
        );
        assert!(!data_dir.join("start.log").exists(), "不得尝试启动临时实例");
        assert!(
            !layout.install_dir.join("bin/initdb").exists(),
            "不得解压/准备第二实例的 binaries"
        );
        assert!(!dir.join("out.dump").exists());
        assert!(
            std::fs::read_dir(dir)
                .unwrap()
                .flatten()
                .all(|e| !e.file_name().to_string_lossy().ends_with(".partial")),
            "拒绝时不得残留 .partial"
        );
    }

    /// 截断为三行的 postmaster.pid（缺端口）+ 活 PID → 拒绝，不清 pid 文件。
    #[cfg(unix)]
    #[tokio::test]
    async fn dump_refuses_alive_instance_with_truncated_pidfile() {
        let dir = unique_tmp("dump-live-truncated");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        link_install_postgres(&layout.install_dir);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let content = format!(
            "{}\n{}\n1234567890\n",
            std::process::id(),
            data_dir.display()
        );
        write_pidfile_raw(&data_dir, &content);

        assert_dump_refused_keeping_pidfile(&dir, &data_dir, &content).await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 端口行非法（非数字）→ 拒绝，不回退任何配置端口。
    #[cfg(unix)]
    #[tokio::test]
    async fn dump_refuses_alive_instance_with_bad_port_line() {
        let dir = unique_tmp("dump-live-badport");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        link_install_postgres(&layout.install_dir);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let content = format!(
            "{}\n{}\n1234567890\nnot-a-port\n/tmp\n127.0.0.1\n",
            std::process::id(),
            data_dir.display()
        );
        write_pidfile_raw(&data_dir, &content);

        assert_dump_refused_keeping_pidfile(&dir, &data_dir, &content).await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 端口为 0 → 语义等同「端口未知」，拒绝而非当作在线。
    #[cfg(unix)]
    #[tokio::test]
    async fn dump_refuses_alive_instance_with_port_zero() {
        let dir = unique_tmp("dump-live-port0");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        link_install_postgres(&layout.install_dir);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let content = format!(
            "{}\n{}\n1234567890\n0\n/tmp\n127.0.0.1\n",
            std::process::id(),
            data_dir.display()
        );
        write_pidfile_raw(&data_dir, &content);

        assert_dump_refused_keeping_pidfile(&dir, &data_dir, &content).await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// pid 文件存在但无法解析 → fail closed，不当作「无 PID」直接离线。
    #[tokio::test]
    async fn dump_refuses_unparsable_pidfile() {
        let dir = unique_tmp("dump-unparsable-pid");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let content = "not-a-pid\nsomewhere\n1234567890\n";
        write_pidfile_raw(&data_dir, content);

        assert_dump_refused_keeping_pidfile(&dir, &data_dir, content).await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 分类：无 PID / 死 PID / 不可解析 / 活但证据不足 的区分。
    #[test]
    fn classify_dump_instance_distinguishes_pid_states() {
        let dir = unique_tmp("dump-classify");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);

        assert_eq!(
            classify_dump_instance(&layout),
            DumpInstanceState::Offline {
                clear_stale_pid: false
            },
            "无 pid 文件 → 离线"
        );

        write_postmaster_pid(&data_dir, 4_000_000, 1_234_567_890);
        assert_eq!(
            classify_dump_instance(&layout),
            DumpInstanceState::Offline {
                clear_stale_pid: true
            },
            "死 PID → 可信 stale"
        );

        write_pidfile_raw(&data_dir, "garbage\n");
        assert!(
            matches!(
                classify_dump_instance(&layout),
                DumpInstanceState::Refuse(_)
            ),
            "不可解析 pid 文件 → 拒绝"
        );

        write_postmaster_pid(&data_dir, std::process::id(), 1_234_567_890);
        assert!(
            matches!(
                classify_dump_instance(&layout),
                DumpInstanceState::Refuse(_)
            ),
            "活 PID 但无法证明归属（install 无可执行文件）→ 拒绝"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 分类：活且可证明归属时，只有可信端口才允许在线；缺端口/0/非法端口一律拒绝。
    ///
    /// 注：单测进程自身无法证明归属（可执行文件/工作目录均非该安装的 postgres），
    /// 故「身份不可证明的活 PID → Refuse」经 classify_dump_instance 断言；
    /// 「身份已证明后的端口分流」经 classify_proven_online 直接验证。
    /// （身份证明依赖 unix 专属测试辅助 link_install_postgres，故本测试仅 unix。）
    #[cfg(unix)]
    #[test]
    fn classify_dump_instance_requires_trusted_port_for_online() {
        let dir = unique_tmp("dump-classify-port");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        link_install_postgres(&layout.install_dir);
        let pid = std::process::id();
        let row = |port: &str| {
            format!(
                "{pid}\n{}\n1234567890\n{port}\n/tmp\n127.0.0.1\n",
                data_dir.display()
            )
        };

        // 活 PID 但身份不可证明（假启动时刻 + 非本安装可执行文件）→ Refuse，
        // 不得当作离线，也不得当作在线（D07-002 fail-closed）。
        write_pidfile_raw(&data_dir, &row("55432"));
        assert!(
            matches!(
                classify_dump_instance(&layout),
                DumpInstanceState::Refuse(_)
            ),
            "身份不可证明的活 PID 必须 Refuse"
        );

        // 身份已证明后的端口分流：可信端口 → Online；0/非法/缺失 → Refuse。
        let info_with_port = |port: &str| {
            write_pidfile_raw(&data_dir, &row(port));
            pgbin::read_postmaster_pid(&data_dir).expect("pid 文件应可解析")
        };
        assert_eq!(
            classify_proven_online(&layout, &info_with_port("55432")),
            DumpInstanceState::Online { port: 55432 }
        );
        for port in ["0", "not-a-port", ""] {
            assert!(
                matches!(
                    classify_proven_online(&layout, &info_with_port(port)),
                    DumpInstanceState::Refuse(_)
                ),
                "端口 {port:?} 不可信时不得走在线/离线"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 锁内准备只清理可证明 stale 的 pid 文件；活但证据不足时保留（供 stop/restore 使用）。
    #[test]
    fn prepare_offline_dump_clears_only_provably_stale_pidfile() {
        let dir = unique_tmp("dump-offline-prepare");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);

        write_postmaster_pid(&data_dir, 4_000_000, 1_234_567_890);
        assert_eq!(prepare_offline_dump(&layout), Ok(()));
        assert!(
            !data_dir.join("postmaster.pid").exists(),
            "死 PID 的 stale 文件应被清理"
        );

        let content = format!(
            "{}\n{}\n1234567890\n55432\n/tmp\n127.0.0.1\n",
            std::process::id(),
            data_dir.display()
        );
        write_pidfile_raw(&data_dir, &content);
        assert_eq!(
            prepare_offline_dump(&layout),
            Err(exit_codes::LOCK_CONFLICT)
        );
        assert_eq!(
            std::fs::read(data_dir.join("postmaster.pid")).unwrap(),
            content.as_bytes(),
            "活但证据不足时不得清理 pid 文件"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn output_lock_path_is_sibling_and_preserves_path() {
        let output = PathBuf::from("/tmp/备份.dump");
        let lock = output_lock_path(&output);
        assert_eq!(lock, PathBuf::from("/tmp/备份.dump.lock"));
        assert_ne!(lock, output);
    }

    /// 唯一临时路径必须每次 create_new 成功，且都以 `.partial` 结尾供 doctor 扫描。
    #[test]
    fn claim_unique_partial_creates_distinct_files() {
        let dir = unique_tmp("dump-unique-partial");
        std::fs::create_dir_all(&dir).unwrap();
        let output = dir.join("backup.dump");
        let first = claim_unique_partial(&output).unwrap();
        let second = claim_unique_partial(&output).unwrap();
        assert_ne!(first, second);
        assert!(first.exists() && second.exists());
        for path in [&first, &second] {
            assert_ne!(path, &output);
            assert!(path.to_string_lossy().ends_with(".partial"));
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 守卫只删除自己 create_new 的文件，不碰同目录其他 partial。
    #[test]
    fn partial_guard_removes_only_own_file() {
        let dir = unique_tmp("dump-partial-guard");
        std::fs::create_dir_all(&dir).unwrap();
        let output = dir.join("backup.dump");
        let own = claim_unique_partial(&output).unwrap();
        let foreign = dir.join("other.dump.partial");
        std::fs::write(&foreign, b"foreign").unwrap();
        {
            let _guard = PartialGuard::new(own.clone());
        }
        assert!(!own.exists(), "本任务临时文件应被清理");
        assert!(foreign.exists(), "他人 partial 不得被清理");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 输出锁为跨进程排他（Windows 为句柄级语义，同进程第二句柄不作为证据）。
    #[test]
    fn output_lock_conflict_cross_process() {
        if let Ok(p) = std::env::var("QTS_DUMP_OUTPUT_LOCK_CHILD") {
            let output = PathBuf::from(p);
            assert_eq!(
                acquire_output_lock(&output).err(),
                Some(exit_codes::DUMP_RESTORE_FAILED),
                "子进程应观察到输出锁冲突"
            );
            return;
        }
        let dir = unique_tmp("dump-output-lock-cross");
        std::fs::create_dir_all(&dir).unwrap();
        let output = dir.join("shared.dump");
        let _held = acquire_output_lock(&output).unwrap();
        let exe = std::env::current_exe().unwrap();
        let out = std::process::Command::new(exe)
            .args([
                "maint::tests::output_lock_conflict_cross_process",
                "--exact",
                "--nocapture",
            ])
            .env("QTS_DUMP_OUTPUT_LOCK_CHILD", &output)
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "子进程输出锁冲突探测失败 (code {:?}):\nstdout: {}\nstderr: {}",
            out.status.code(),
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr),
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 不同输出路径使用不同锁文件，可并行。
    #[test]
    fn different_outputs_have_independent_locks() {
        let dir = unique_tmp("dump-lock-independent");
        std::fs::create_dir_all(&dir).unwrap();
        let _first = acquire_output_lock(&dir.join("a.dump")).unwrap();
        let _second = acquire_output_lock(&dir.join("b.dump")).unwrap();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn restore_rejects_missing_input() {
        let dir = unique_tmp("restore-noinput");
        let args = cli::RestoreArgs {
            data_dir: dir.join("postgres/16/data"),
            install_dir: None,
            input: dir.join("nope.dump"),
            target_data_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::DUMP_RESTORE_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn restore_rejects_nonempty_target() {
        let dir = unique_tmp("restore-nonempty");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        // 与源数据目录同级的目录共享 runtime（D16-F05 兼容路径），此处只验证非空拒绝
        let target = dir.join("postgres/16/restored");
        std::fs::create_dir_all(&target).unwrap();
        std::fs::write(target.join("x"), "y").unwrap();
        // 密码文件需存在以越过 load_password
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let args = cli::RestoreArgs {
            data_dir,
            install_dir: None,
            input,
            target_data_dir: Some(target),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::DUMP_RESTORE_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- D07-006 恢复目录独占申请与失败清理所有权 ----

    #[test]
    fn injected_ts_requires_ascii_alnum() {
        assert_eq!(
            injected_ts(" 20260101T000000Z "),
            Some("20260101T000000Z".to_string())
        );
        assert_eq!(injected_ts(""), None);
        assert_eq!(injected_ts("2026-01-01"), None);
        assert_eq!(injected_ts("../../etc"), None);
    }

    /// 时钟回拨/上次 exit 20 保留的同名目录必须被跳过，绝不复用后再被失败清理删除。
    #[test]
    fn claim_default_restore_dir_skips_existing_recovery_point() {
        let dir = unique_tmp("d07006-claim-default");
        let base = dir.join("data.restore-20260101T000000Z");
        std::fs::create_dir_all(&base).unwrap();
        std::fs::write(base.join("keep"), b"recovery").unwrap();

        let claimed = claim_default_restore_dir(&base).unwrap();
        assert_eq!(claimed.ownership, DirOwnership::Created);
        assert_eq!(
            claimed.path,
            dir.join("data.restore-20260101T000000Z-1"),
            "同名目录存在时必须换名"
        );
        assert!(claimed.path.is_dir());

        // 本次恢复失败（模拟 initdb 非空失败后的清理）：只删除 -1，既有恢复点不变。
        cleanup_restore_dir(&claimed);
        assert!(!claimed.path.exists(), "本次创建的目录应被清理");
        assert_eq!(
            std::fs::read(base.join("keep")).unwrap(),
            b"recovery",
            "既有恢复点内容不得被改动"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 并发申请同一 base：`create_dir` 原子占名保证每个进程/线程拿到不同目录。
    #[test]
    fn claim_default_restore_dir_is_exclusive_under_race() {
        let dir = unique_tmp("d07006-claim-race");
        std::fs::create_dir_all(&dir).unwrap();
        let base = dir.join("data.restore-20260101T000000Z");

        let handles: Vec<_> = (0..8)
            .map(|_| {
                let base = base.clone();
                std::thread::spawn(move || claim_default_restore_dir(&base))
            })
            .collect();
        let claimed: Vec<RestoreDir> = handles
            .into_iter()
            .map(|h| h.join().unwrap().expect("每个申请都应成功"))
            .collect();

        let mut paths: Vec<_> = claimed.iter().map(|d| d.path.clone()).collect();
        paths.sort();
        paths.dedup();
        assert_eq!(paths.len(), 8, "并发申请必须各自独占不同目录");
        assert!(
            claimed.iter().all(|d| d.path.is_dir()),
            "每个申请都应真实创建目录"
        );

        for d in &claimed {
            cleanup_restore_dir(d);
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 占名者是符号链接（含悬空）：不得复用，也不得删除链接或其目标。
    #[cfg(unix)]
    #[test]
    fn claim_default_restore_dir_skips_symlink_occupant() {
        use std::os::unix::fs::symlink;

        let dir = unique_tmp("d07006-claim-symlink");
        let base = dir.join("data.restore-20260101T000000Z");
        let real = dir.join("real-recovery");
        std::fs::create_dir_all(&real).unwrap();
        std::fs::write(real.join("keep"), b"recovery").unwrap();
        symlink(&real, &base).unwrap();

        let claimed = claim_default_restore_dir(&base).unwrap();
        assert_eq!(claimed.path, dir.join("data.restore-20260101T000000Z-1"));
        assert!(
            std::fs::symlink_metadata(&base)
                .unwrap()
                .file_type()
                .is_symlink(),
            "既有符号链接不得被替换"
        );
        assert_eq!(std::fs::read(real.join("keep")).unwrap(), b"recovery");

        cleanup_restore_dir(&claimed);
        assert!(std::fs::symlink_metadata(&base)
            .unwrap()
            .file_type()
            .is_symlink());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-12：`<data>.bak-<ts>` 已被既有备份占用时必须换名到 `-1`，既有备份不被动。
    #[test]
    fn pick_unused_backup_path_skips_existing_backup() {
        let dir = unique_tmp("d0212-pick-bak");
        let base = dir.join("data.bak-20260101T000000Z");
        std::fs::create_dir_all(&base).unwrap();
        std::fs::write(base.join("keep"), b"original").unwrap();

        let picked = pick_unused_backup_path(&base).unwrap();
        assert_eq!(picked, dir.join("data.bak-20260101T000000Z-1"));
        assert!(!picked.exists(), "选中的备份路径必须尚不存在");
        assert_eq!(
            std::fs::read(base.join("keep")).unwrap(),
            b"original",
            "既有备份不得被改动"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-12：符号链接（含悬空）也算占名，不得把源目录 rename 到链接目标上。
    #[cfg(unix)]
    #[test]
    fn pick_unused_backup_path_skips_symlink_occupant() {
        use std::os::unix::fs::symlink;

        let dir = unique_tmp("d0212-pick-symlink");
        let base = dir.join("data.bak-20260101T000000Z");
        let real = dir.join("real-backup");
        std::fs::create_dir_all(&real).unwrap();
        std::fs::write(real.join("keep"), b"original").unwrap();
        symlink(&real, &base).unwrap();

        let picked = pick_unused_backup_path(&base).unwrap();
        assert_eq!(picked, dir.join("data.bak-20260101T000000Z-1"));
        assert!(
            std::fs::symlink_metadata(&base)
                .unwrap()
                .file_type()
                .is_symlink(),
            "既有符号链接不得被替换"
        );
        assert_eq!(std::fs::read(real.join("keep")).unwrap(), b"original");

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-12：`-1..-15` 全被占用时在切换前失败（exit 30），不触碰源数据目录。
    #[test]
    fn pick_unused_backup_path_errors_when_exhausted() {
        let dir = unique_tmp("d0212-pick-exhausted");
        let base = dir.join("data.bak-20260101T000000Z");
        for attempt in 0..BACKUP_DIR_ATTEMPTS {
            let candidate = if attempt == 0 {
                base.clone()
            } else {
                sibling_with_suffix(&base, &format!("-{attempt}"))
            };
            std::fs::create_dir_all(&candidate).unwrap();
        }

        assert_eq!(
            pick_unused_backup_path(&base),
            Err(exit_codes::DUMP_RESTORE_FAILED)
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-12：同秒重复恢复时，选中 `-1` 备份名后原子切换仍成功，既有 `.bak` 不动。
    #[test]
    fn swap_restore_dir_uses_picked_backup_when_timestamp_collides() {
        let dir = unique_tmp("d0212-swap-picked");
        let data_dir = dir.join("data");
        let restore_dir = dir.join("data.restore-20260101T000000Z");
        let bak_base = dir.join("data.bak-20260101T000000Z");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::create_dir_all(&restore_dir).unwrap();
        std::fs::create_dir_all(&bak_base).unwrap();
        std::fs::write(data_dir.join("marker"), b"source").unwrap();
        std::fs::write(restore_dir.join("marker"), b"restored").unwrap();
        std::fs::write(bak_base.join("marker"), b"old-bak").unwrap();

        let bak = pick_unused_backup_path(&bak_base).unwrap();
        assert_eq!(bak, dir.join("data.bak-20260101T000000Z-1"));
        assert_eq!(swap_restore_dir(&data_dir, &restore_dir, &bak), Ok(()));

        assert_eq!(std::fs::read(data_dir.join("marker")).unwrap(), b"restored");
        assert_eq!(std::fs::read(bak.join("marker")).unwrap(), b"source");
        assert_eq!(
            std::fs::read(bak_base.join("marker")).unwrap(),
            b"old-bak",
            "既有备份必须原地保留"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn claim_explicit_restore_dir_adopts_empty_and_rejects_nonempty() {
        let dir = unique_tmp("d07006-claim-explicit");
        std::fs::create_dir_all(&dir).unwrap();
        let target = dir.join("second/postgres/16/data");

        // 不存在：连同父目录原子创建，所有权归本次。
        let created = claim_explicit_restore_dir(&target).unwrap();
        assert_eq!(created.ownership, DirOwnership::Created);
        assert!(target.is_dir());
        cleanup_restore_dir(&created);
        assert!(!target.exists());

        // 已存在空目录：接管（AdoptedEmpty），失败清理保留目录本身。
        std::fs::create_dir_all(&target).unwrap();
        let adopted = claim_explicit_restore_dir(&target).unwrap();
        assert_eq!(adopted.ownership, DirOwnership::AdoptedEmpty);
        std::fs::write(target.join("initdb-leftover"), b"x").unwrap();
        cleanup_restore_dir(&adopted);
        assert!(target.is_dir(), "既有空目录不得被删除");
        assert!(
            std::fs::read_dir(&target).unwrap().next().is_none(),
            "只清理本次写入的内容"
        );

        // 非空：不覆盖。
        std::fs::write(target.join("foreign"), b"y").unwrap();
        assert_eq!(
            claim_explicit_restore_dir(&target).err(),
            Some(exit_codes::DUMP_RESTORE_FAILED)
        );
        assert!(target.join("foreign").exists());

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 显式目标为符号链接（别名）→ 入口拒绝，不写不删链接目标。
    #[cfg(unix)]
    #[test]
    fn claim_explicit_restore_dir_rejects_symlink_alias() {
        use std::os::unix::fs::symlink;

        let dir = unique_tmp("d07006-explicit-symlink");
        let real = dir.join("second/postgres/16/real");
        std::fs::create_dir_all(&real).unwrap();
        std::fs::write(real.join("keep"), b"recovery").unwrap();
        let target = dir.join("second/postgres/16/data");
        symlink(&real, &target).unwrap();

        assert_eq!(
            claim_explicit_restore_dir(&target).err(),
            Some(exit_codes::ARGUMENT_ERROR)
        );
        assert!(std::fs::symlink_metadata(&target)
            .unwrap()
            .file_type()
            .is_symlink());
        assert_eq!(std::fs::read(real.join("keep")).unwrap(), b"recovery");

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 清理前若路径已被替换为符号链接，拒绝删除（避免把删除转发到链接目标）。
    #[cfg(unix)]
    #[test]
    fn cleanup_restore_dir_refuses_symlink_path() {
        use std::os::unix::fs::symlink;

        let dir = unique_tmp("d07006-cleanup-symlink");
        let owned = dir.join("data.restore-20260101T000000Z");
        std::fs::create_dir_all(&owned).unwrap();
        let real = dir.join("real-recovery");
        std::fs::create_dir_all(&real).unwrap();
        std::fs::write(real.join("keep"), b"recovery").unwrap();

        std::fs::remove_dir(&owned).unwrap();
        symlink(&real, &owned).unwrap();
        let claimed = RestoreDir {
            path: owned.clone(),
            ownership: DirOwnership::Created,
        };
        cleanup_restore_dir(&claimed);
        assert!(
            std::fs::symlink_metadata(&owned)
                .unwrap()
                .file_type()
                .is_symlink(),
            "符号链接不得被清理"
        );
        assert_eq!(std::fs::read(real.join("keep")).unwrap(), b"recovery");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `.bak-*` 占名时切换失败：源目录与恢复目录都必须原地保留。
    #[test]
    fn swap_restore_dir_failure_preserves_restore_dir_and_source() {
        let dir = unique_tmp("d07006-swap-bak-occupied");
        let data_dir = dir.join("data");
        let restore_dir = dir.join("data.restore-20260101T000000Z");
        let bak = dir.join("data.bak-20260101T000000Z");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::create_dir_all(&restore_dir).unwrap();
        std::fs::create_dir_all(&bak).unwrap();
        std::fs::write(data_dir.join("marker"), b"source").unwrap();
        std::fs::write(restore_dir.join("marker"), b"restored").unwrap();
        std::fs::write(bak.join("marker"), b"old-bak").unwrap();

        assert_eq!(
            swap_restore_dir(&data_dir, &restore_dir, &bak),
            Err(exit_codes::DUMP_RESTORE_FAILED)
        );
        assert_eq!(std::fs::read(data_dir.join("marker")).unwrap(), b"source");
        assert_eq!(
            std::fs::read(restore_dir.join("marker")).unwrap(),
            b"restored",
            "切换失败不得删除已完成的恢复目录"
        );
        assert_eq!(
            std::fs::read(bak.join("marker")).unwrap(),
            b"old-bak",
            "既有 .bak 不得被覆盖"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 第二次改名失败（恢复目录不存在）→ 回滚把原目录改回，源目录不丢。
    #[test]
    fn swap_restore_dir_rolls_back_when_restore_dir_missing() {
        let dir = unique_tmp("d07006-swap-rollback");
        let data_dir = dir.join("data");
        let restore_dir = dir.join("data.restore-20260101T000000Z");
        let bak = dir.join("data.bak-20260101T000000Z");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("marker"), b"source").unwrap();

        assert_eq!(
            swap_restore_dir(&data_dir, &restore_dir, &bak),
            Err(exit_codes::DUMP_RESTORE_FAILED)
        );
        assert_eq!(
            std::fs::read(data_dir.join("marker")).unwrap(),
            b"source",
            "回滚后源目录必须恢复"
        );
        assert!(!bak.exists(), "回滚成功后 .bak 不再存在");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 回滚本身失败：保留 `.bak-*` 供人工处理，不删除、不 panic。
    #[test]
    fn rollback_backup_failure_keeps_bak() {
        let dir = unique_tmp("d07006-rollback-fail");
        let data_dir = dir.join("data");
        let bak = dir.join("data.bak-20260101T000000Z");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::create_dir_all(&bak).unwrap();
        std::fs::write(data_dir.join("marker"), b"occupied").unwrap();
        std::fs::write(bak.join("marker"), b"source").unwrap();

        rollback_backup(&bak, &data_dir);
        assert_eq!(std::fs::read(data_dir.join("marker")).unwrap(), b"occupied");
        assert_eq!(
            std::fs::read(bak.join("marker")).unwrap(),
            b"source",
            "回滚失败时原数据仍保留于 .bak"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- D16-F05 显式目标布局与凭据归属（纯文件系统，不启动 PG） ----

    #[test]
    fn plan_explicit_target_shares_runtime_for_sibling_and_accepts_app_layout() {
        let dir = unique_tmp("f05-plan");
        let source = Layout::from_data_dir(&dir.join("postgres/16/data"), None, None, None);

        // 同级目录共享 runtime：沿用源凭据，不产生额外写入
        let sibling = dir.join("postgres/16/restored");
        assert!(plan_explicit_target(&source, &sibling).unwrap().is_none());

        // 独立应用布局 `<data root>/data`：需要为本次恢复建立凭据
        let target = dir.join("second/postgres/16/data");
        let planned = plan_explicit_target(&source, &target).unwrap().unwrap();
        assert_eq!(planned.data_dir, target);
        assert_eq!(
            planned.password_file,
            dir.join("second/postgres/16/runtime/password")
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn plan_explicit_target_rejects_unsupported_layout_and_source_pgdata() {
        let dir = unique_tmp("f05-plan-reject");
        let source = Layout::from_data_dir(&dir.join("postgres/16/data"), None, None, None);

        // 任意布局（命名不是 `data`，且 runtime 与源无关）→ 明确拒绝
        let arbitrary = dir.join("restored");
        assert_eq!(
            plan_explicit_target(&source, &arbitrary).err(),
            Some(exit_codes::ARGUMENT_ERROR)
        );

        // 目标位于源 PGDATA 内 → 拒绝把数据/凭据写进源数据目录
        let inside = source.data_dir.join("nested/data");
        assert_eq!(
            plan_explicit_target(&source, &inside).err(),
            Some(exit_codes::ARGUMENT_ERROR)
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- D02-09：显式目标的反向包含与 install dir 重叠 ----

    /// 目标是源 PGDATA 的祖先或同一路径 → 拒绝（此时与源共享 runtime，必须在早退前拦截）。
    #[test]
    fn plan_explicit_target_rejects_ancestor_or_same_source_pgdata() {
        let dir = unique_tmp("d0209-ancestor");
        let source = Layout::from_data_dir(&dir.join("postgres/16/data"), None, None, None);
        std::fs::create_dir_all(&source.data_dir).unwrap();

        for ancestor in [
            dir.clone(),
            dir.join("postgres"),
            dir.join("postgres/16"),
            source.data_dir.clone(),
        ] {
            assert_eq!(
                plan_explicit_target(&source, &ancestor).err(),
                Some(exit_codes::ARGUMENT_ERROR),
                "目标 {:?} 是源 PGDATA 的祖先/同一路径，必须拒绝",
                ancestor
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 目标与安装目录重叠 → 拒绝（两个方向：目标在 install dir 内 / install dir 在目标内）。
    #[test]
    fn plan_explicit_target_rejects_install_dir_overlap() {
        // 默认布局：目标 PGDATA 位于源 install dir 内（恢复数据/清理会波及二进制目录）
        let dir = unique_tmp("d0209-install-inside");
        let source = Layout::from_data_dir(&dir.join("postgres/16/data"), None, None, None);
        std::fs::create_dir_all(&source.install_dir).unwrap();
        assert_eq!(
            plan_explicit_target(&source, &source.install_dir.join("data")).err(),
            Some(exit_codes::ARGUMENT_ERROR)
        );
        let _ = std::fs::remove_dir_all(&dir);

        // 自定义 --install-dir：安装目录位于目标数据目录内（清理目标目录会波及二进制）
        let custom = unique_tmp("d0209-install-holder");
        let source = Layout::from_data_dir(
            &custom.join("postgres/16/data"),
            Some(&custom.join("data/bin")),
            None,
            None,
        );
        std::fs::create_dir_all(&source.install_dir).unwrap();
        assert_eq!(
            plan_explicit_target(&source, &custom.join("data")).err(),
            Some(exit_codes::ARGUMENT_ERROR)
        );
        let _ = std::fs::remove_dir_all(&custom);
    }

    #[test]
    fn verify_target_credentials_rejects_foreign_credentials_without_overwrite() {
        let dir = unique_tmp("f05-verify");
        let target = Layout::from_data_dir(&dir.join("second/postgres/16/data"), None, None, None);
        password::write_password_file(&target.password_file, "OtherPwd-1_2.3~").unwrap();
        let before = std::fs::read(&target.password_file).unwrap();

        assert_eq!(
            verify_target_credentials(&target, "SourcePwd-1_2.3~"),
            Err(exit_codes::PASSWORD_FAILED)
        );
        assert_eq!(
            std::fs::read(&target.password_file).unwrap(),
            before,
            "无关凭据不得被覆盖"
        );

        // 同一密码允许重写（用于统一平台格式/收紧权限）
        assert_eq!(
            verify_target_credentials(&target, "OtherPwd-1_2.3~"),
            Ok(())
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn verify_target_credentials_rejects_unusable_or_symlinked_files() {
        let dir = unique_tmp("f05-verify-bad");
        let target = Layout::from_data_dir(&dir.join("second/postgres/16/data"), None, None, None);
        std::fs::create_dir_all(target.password_file.parent().unwrap()).unwrap();

        // 空/损坏的密码文件不可覆盖（可能是别的实例残留）
        std::fs::write(&target.password_file, "  \n").unwrap();
        assert_eq!(
            verify_target_credentials(&target, "SourcePwd-1_2.3~"),
            Err(exit_codes::PASSWORD_FAILED)
        );
        std::fs::remove_file(&target.password_file).unwrap();

        // Windows 无法在非特权测试中创建符号链接，仅 Unix 覆盖符号链接拒绝路径
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;

            let real = dir.join("real-password");
            std::fs::write(&real, "RealPwd-1_2.3~").unwrap();
            symlink(&real, &target.password_file).unwrap();
            assert_eq!(
                verify_target_credentials(&target, "SourcePwd-1_2.3~"),
                Err(exit_codes::PASSWORD_FAILED),
                "符号链接密码文件不得被覆盖"
            );
            std::fs::remove_file(&target.password_file).unwrap();

            let runtime = target.password_file.parent().unwrap();
            std::fs::remove_dir(runtime).unwrap();
            let real_runtime = dir.join("real-runtime");
            std::fs::create_dir_all(&real_runtime).unwrap();
            symlink(&real_runtime, runtime).unwrap();
            assert_eq!(
                verify_target_credentials(&target, "SourcePwd-1_2.3~"),
                Err(exit_codes::PASSWORD_FAILED),
                "符号链接 runtime 不得被写入"
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn restore_rejects_target_with_existing_credentials() {
        let dir = unique_tmp("f05-restore-conflict");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "SourcePwd-1_2.3~").unwrap();

        let target = dir.join("second/postgres/16/data");
        let target_layout = Layout::from_data_dir(&target, None, None, None);
        password::write_password_file(&target_layout.password_file, "OtherPwd-1_2.3~").unwrap();
        let before = std::fs::read(&target_layout.password_file).unwrap();

        let args = cli::RestoreArgs {
            data_dir,
            install_dir: None,
            input,
            target_data_dir: Some(target),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::PASSWORD_FAILED));
        assert_eq!(
            std::fs::read(&target_layout.password_file).unwrap(),
            before,
            "目标已有无关凭据时必须拒绝且不覆盖"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn restore_rejects_unsupported_target_layout_before_side_effects() {
        let dir = unique_tmp("f05-restore-layout");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "SourcePwd-1_2.3~").unwrap();

        let target = dir.join("restored");
        let args = cli::RestoreArgs {
            data_dir,
            install_dir: None,
            input,
            target_data_dir: Some(target.clone()),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::ARGUMENT_ERROR));
        assert!(!target.exists(), "拒绝时不得创建目标目录");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn restore_lock_conflict() {
        let dir = unique_tmp("restore-lock");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let _lock = MaintenanceLock::try_acquire(&layout.lock_file).unwrap();
        let args = cli::RestoreArgs {
            data_dir,
            install_dir: None,
            input,
            target_data_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::LOCK_CONFLICT));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F03：无 pid 文件 / PID 已死的 stale 文件不阻止恢复（原目录损坏仍可恢复）。
    #[test]
    fn source_guard_allows_absent_or_stale_pidfile() {
        let dir = unique_tmp("source-guard-stale");
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        // 无 postmaster.pid
        assert_eq!(ensure_source_cluster_idle(&layout, "test"), Ok(()));

        // stale postmaster.pid（PID 不存在）
        write_postmaster_pid(&data_dir, 4_000_000, 1_234_567_890);
        assert_eq!(ensure_source_cluster_idle(&layout, "test"), Ok(()));
        assert!(
            data_dir.join("postmaster.pid").exists(),
            "守卫不得删除/改写源 postmaster.pid"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F03：PID 存活但无法证明属于本源 PGDATA → fail closed（exit 50）。
    #[test]
    fn source_guard_rejects_unverifiable_live_pid() {
        let dir = unique_tmp("source-guard-unverifiable");
        let data_dir = dir.join("postgres/16/data");
        write_postmaster_pid(&data_dir, std::process::id(), 1_784_505_600);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        assert_eq!(
            ensure_source_cluster_idle(&layout, "test"),
            Err(exit_codes::LOCK_CONFLICT)
        );
        assert!(data_dir.join("postmaster.pid").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F03：pid 文件 PID 存活且可证明归属（install/bin/postgres 指向本测试进程
    /// 可执行文件）→ 仍拒绝，且不发送任何信号。
    #[cfg(unix)]
    #[test]
    fn source_guard_rejects_verified_live_instance() {
        use std::os::unix::fs::symlink;

        let dir = unique_tmp("source-guard-live");
        let data_dir = dir.join("postgres/16/data");
        write_postmaster_pid(&data_dir, std::process::id(), 1_784_505_600);
        let bin = dir.join("postgres/16/install/bin");
        std::fs::create_dir_all(&bin).unwrap();
        symlink(std::env::current_exe().unwrap(), bin.join("postgres")).unwrap();

        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        assert_eq!(
            ensure_source_cluster_idle(&layout, "test"),
            Err(exit_codes::LOCK_CONFLICT)
        );
        assert!(data_dir.join("postmaster.pid").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：postmaster.pid 存在但无法解析（截断/损坏）→ fail closed（exit 50），
    /// 且不删除 pid 文件（保留诊断线索）。
    #[test]
    fn source_guard_rejects_corrupt_pidfile() {
        let dir = unique_tmp("source-guard-corrupt");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let pid_file = data_dir.join("postmaster.pid");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);

        std::fs::write(&pid_file, "not-a-pid\n").unwrap();
        assert_eq!(
            ensure_source_cluster_idle(&layout, "test"),
            Err(exit_codes::LOCK_CONFLICT),
            "PID 行非数字必须 fail closed"
        );

        // 空文件（启动瞬间被截断）同样无法证伪活实例
        std::fs::write(&pid_file, "").unwrap();
        assert_eq!(
            ensure_source_cluster_idle(&layout, "test"),
            Err(exit_codes::LOCK_CONFLICT),
            "空 pid 文件必须 fail closed"
        );
        assert!(pid_file.exists(), "损坏的 pid 文件必须保留供诊断");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：reset-password 复用源集群守卫——损坏 pid 文件时不进入临时 trust 窗口。
    #[tokio::test]
    async fn reset_password_rejects_corrupt_pidfile_before_trust_window() {
        let dir = unique_tmp("reset-pwd-corrupt-pid");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let hba_path = data_dir.join("pg_hba.conf");
        std::fs::write(&hba_path, "host all all 127.0.0.1/32 scram-sha-256\n").unwrap();
        std::fs::write(data_dir.join("postmaster.pid"), "garbage\n").unwrap();

        let result = reset_password(reset_password_args(data_dir.clone())).await;
        assert_eq!(result, Err(exit_codes::LOCK_CONFLICT));
        let hba = std::fs::read_to_string(&hba_path).unwrap();
        assert!(!hba.contains("trust"), "不得写入临时 trust 配置: {hba}");
        assert!(data_dir.join("postmaster.pid").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：maintenance-shell 同样在损坏 pid 文件上 fail closed（守卫复用，不进临时实例）。
    #[tokio::test]
    async fn maintenance_shell_rejects_corrupt_pidfile() {
        let dir = unique_tmp("maint-shell-corrupt-pid");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        std::fs::write(data_dir.join("postmaster.pid"), "garbage\n").unwrap();
        let args = cli::MaintenanceShellArgs {
            data_dir: data_dir.clone(),
            install_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(
            maintenance_shell(args).await,
            Err(exit_codes::LOCK_CONFLICT)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：残留 trust 时离线工具必须重写安全基线（dump 离线分支 / maintenance-shell 共用）。
    #[test]
    fn offline_security_baseline_overwrites_residual_trust() {
        let dir = unique_tmp("offline-baseline");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let hba_path = data_dir.join("pg_hba.conf");
        std::fs::write(&hba_path, TRUST_HBA).unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);

        assert_eq!(ensure_offline_security_baseline(&layout), Ok(()));
        let hba = std::fs::read_to_string(&hba_path).unwrap();
        assert!(!hba.contains("trust"), "残留 trust 必须被清除: {hba}");
        assert!(hba.contains("scram-sha-256"), "必须写入 scram 基线: {hba}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：`restore_now()` 立即恢复；备份消费后 Drop 不再覆盖后续内容，可重复调用。
    #[test]
    fn hba_guard_restore_now_restores_and_disarms_drop() {
        let dir = unique_tmp("hba-restore-now");
        std::fs::create_dir_all(&dir).unwrap();
        let hba_path = dir.join("pg_hba.conf");
        std::fs::write(&hba_path, "host all all 127.0.0.1/32 scram-sha-256\n").unwrap();
        let mut guard = HbaRestoreGuard::new(hba_path.clone());
        std::fs::write(&hba_path, TRUST_HBA).unwrap();

        guard.restore_now();
        assert!(!std::fs::read_to_string(&hba_path)
            .unwrap()
            .contains("trust"));
        // 重复调用为 no-op（备份已被消费）
        guard.restore_now();

        std::fs::write(&hba_path, "# rewritten after restore\n").unwrap();
        drop(guard);
        assert_eq!(
            std::fs::read_to_string(&hba_path).unwrap(),
            "# rewritten after restore\n",
            "restore_now 之后 Drop 不得再次覆盖"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：`disarm()` 之后 `restore_now()` 为 no-op（两者互斥语义一致）。
    #[test]
    fn hba_guard_restore_now_after_disarm_is_noop() {
        let dir = unique_tmp("hba-restore-now-disarmed");
        std::fs::create_dir_all(&dir).unwrap();
        let hba_path = dir.join("pg_hba.conf");
        std::fs::write(&hba_path, "original content\n").unwrap();
        let mut guard = HbaRestoreGuard::new(hba_path.clone());
        guard.disarm();
        std::fs::write(&hba_path, "new baseline\n").unwrap();
        guard.restore_now();
        assert_eq!(
            std::fs::read_to_string(&hba_path).unwrap(),
            "new baseline\n",
            "disarm 后 restore_now 不得恢复旧内容"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：终止信号收尾——已证明停止时只恢复安全基线并返回 16（密码未重置）。
    #[tokio::test]
    async fn abort_trust_window_restores_baseline_when_instance_stopped() {
        let dir = unique_tmp("abort-trust-window");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let hba_path = data_dir.join("pg_hba.conf");
        std::fs::write(&hba_path, TRUST_HBA).unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let mut guard = HbaRestoreGuard::new(hba_path.clone());

        let code = abort_trust_window(&layout, "postgres", &mut guard, true, None).await;
        assert_eq!(code, exit_codes::PASSWORD_FAILED);
        let hba = std::fs::read_to_string(&hba_path).unwrap();
        assert!(!hba.contains("trust"), "必须恢复安全基线: {hba}");
        drop(guard);
        assert!(
            !std::fs::read_to_string(&hba_path)
                .unwrap()
                .contains("trust"),
            "Drop 不得回滚安全基线"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：存活实例端口探测——只认「pid 文件可解析且 PID 存活」。
    #[test]
    fn live_temp_instance_port_requires_alive_pidfile() {
        let dir = unique_tmp("live-temp-port");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        // 无 pid 文件
        assert_eq!(live_temp_instance_port(&layout), None);
        // PID 存活（本测试进程）且记录端口
        write_postmaster_pid(&data_dir, std::process::id(), 1_784_505_600);
        assert_eq!(live_temp_instance_port(&layout), Some(55432));
        // PID 已死 → None
        write_postmaster_pid(&data_dir, 4_000_000, 1_234_567_890);
        assert_eq!(live_temp_instance_port(&layout), None);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：安全基线写入失败时回退恢复 trust 之前的 pg_hba.conf，且不谎报已恢复。
    #[tokio::test]
    async fn revoke_trust_window_falls_back_when_baseline_write_fails() {
        let dir = unique_tmp("revoke-fallback");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let hba_path = data_dir.join("pg_hba.conf");
        std::fs::write(&hba_path, "host all all 127.0.0.1/32 scram-sha-256\n").unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let mut guard = HbaRestoreGuard::new(hba_path.clone());
        // 用同名目录占位，使 write_security_baseline 的整文件写入与回退恢复都失败。
        std::fs::remove_file(&hba_path).unwrap();
        std::fs::create_dir(&hba_path).unwrap();

        let secured = revoke_trust_window(&layout, "postgres", &mut guard, None).await;
        assert!(!secured, "基线写入失败必须返回 false");
        assert!(hba_path.is_dir(), "失败路径不得清除原路径");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：离线工具的安全基线写入失败必须硬失败（不得以残留 trust 启动实例）。
    #[test]
    fn offline_security_baseline_write_failure_is_hard_error() {
        let dir = unique_tmp("offline-baseline-fail");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        // 目录占位 pg_hba.conf → 整文件写入失败
        std::fs::create_dir(data_dir.join("pg_hba.conf")).unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        assert_eq!(
            ensure_offline_security_baseline(&layout),
            Err(exit_codes::DUMP_RESTORE_FAILED)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：存活实例 reload 失败（psql 不可用）→ 返回 false，不 panic、不假装成功。
    #[tokio::test]
    async fn reload_live_pg_conf_reports_failure_without_panicking() {
        let dir = unique_tmp("reload-live-fail");
        std::fs::create_dir_all(&dir).unwrap();
        assert!(!reload_live_pg_conf(&dir, 1, "postgres").await);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-05：信号收尾时实例停止不可证明 → 退出码 20（不得报「密码已重置」）。
    #[tokio::test]
    async fn abort_trust_window_returns_stop_failed_when_not_stopped() {
        let dir = unique_tmp("abort-trust-window-live");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let hba_path = data_dir.join("pg_hba.conf");
        std::fs::write(&hba_path, TRUST_HBA).unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let mut guard = HbaRestoreGuard::new(hba_path.clone());

        // live_port=None：不做 reload，但磁盘仍须落回安全基线，退出码为 20。
        let code = abort_trust_window(&layout, "postgres", &mut guard, false, None).await;
        assert_eq!(code, exit_codes::STOP_FAILED);
        let hba = std::fs::read_to_string(&hba_path).unwrap();
        assert!(!hba.contains("trust"), "必须恢复安全基线: {hba}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F03：restore 在密码检查/解包/initdb 前就拒绝活实例，且不创建任何
    /// `.restore-*` / `.bak-*` 目录、不改动源 pid 文件。
    #[tokio::test]
    async fn restore_rejects_live_source_before_any_side_effect() {
        let dir = unique_tmp("restore-live-source");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        let data_dir = dir.join("postgres/16/data");
        write_postmaster_pid(&data_dir, std::process::id(), 1_784_505_600);
        // 故意不写 password file：须先命中活实例守卫（exit 50），而非密码错误（exit 16）。
        let args = cli::RestoreArgs {
            data_dir: data_dir.clone(),
            install_dir: None,
            input,
            target_data_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::LOCK_CONFLICT));

        let parent = data_dir.parent().unwrap();
        let stray: Vec<_> = std::fs::read_dir(parent)
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.starts_with("data.restore-") || n.starts_with("data.bak-"))
            .collect();
        assert!(stray.is_empty(), "拒绝路径不得创建恢复目录: {stray:?}");
        assert!(data_dir.join("postmaster.pid").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-F03：stale（PID 已死）pgdata 不触发活实例拒绝，继续走既有密码前置检查。
    #[tokio::test]
    async fn restore_allows_stale_dead_pid_then_checks_password() {
        let dir = unique_tmp("restore-stale-pid");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        let data_dir = dir.join("postgres/16/data");
        write_postmaster_pid(&data_dir, 4_000_000, 1_234_567_890);
        let args = cli::RestoreArgs {
            data_dir: data_dir.clone(),
            install_dir: None,
            input,
            target_data_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::PASSWORD_FAILED));
        assert!(data_dir.join("postmaster.pid").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn reset_password_rejects_uninitialized_dir() {
        let dir = unique_tmp("resetpw-fresh");
        let data_dir = dir.join("postgres/16/data");
        let args = reset_password_args(data_dir);
        assert_eq!(
            reset_password(args).await,
            Err(exit_codes::DATA_DIR_ABNORMAL)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn reset_password_lock_conflict() {
        let dir = unique_tmp("resetpw-lock");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let _lock = MaintenanceLock::try_acquire(&layout.lock_file).unwrap();
        let args = reset_password_args(data_dir.clone());
        assert_eq!(reset_password(args).await, Err(exit_codes::LOCK_CONFLICT));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `validate_username`：自定义超级用户名（合法标识符）通过，供 reset-password 透传。
    #[test]
    fn validate_username_accepts_safe_identifiers() {
        for name in ["postgres", "qtrading", "stock_admin", "_svc", "a"] {
            assert_eq!(validate_username(name), Ok(()), "{name} 应被接受");
        }
        assert_eq!(validate_username(&"a".repeat(63)), Ok(()));
    }

    /// `validate_username`：白名单外（空 / 注入片段 / 引号 / 非 ASCII / 超长）一律拒绝，
    /// 防止 `ALTER USER <name>` 拼接 SQL 时被注入（R4）。
    #[test]
    fn validate_username_rejects_unsafe() {
        for name in [
            "",
            "1abc",
            "a-b",
            "a b",
            "a;drop",
            "a\"b",
            "a'b",
            "对外用户",
            "postgres $$",
        ] {
            assert_eq!(
                validate_username(name),
                Err(exit_codes::ARGUMENT_ERROR),
                "{name:?} 应被拒绝"
            );
        }
        assert_eq!(
            validate_username(&"a".repeat(64)),
            Err(exit_codes::ARGUMENT_ERROR)
        );
    }

    /// `reset_password` 错误路径：非法用户名在获取维护锁前即被拒绝（exit 2），
    /// 且不触碰 PGDATA / 密码文件。
    #[tokio::test]
    async fn reset_password_rejects_invalid_username() {
        let dir = unique_tmp("resetpw-badname");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let original = std::fs::read_to_string(&layout.password_file).unwrap();

        let args = cli::ResetPasswordArgs {
            data_dir: data_dir.clone(),
            install_dir: None,
            username: "bad;drop".to_string(),
        };
        assert_eq!(reset_password(args).await, Err(exit_codes::ARGUMENT_ERROR));
        // 密码文件未被改写（未进入临时实例 / ALTER USER 流程）
        let after = std::fs::read_to_string(&layout.password_file).unwrap();
        assert_eq!(after, original, "非法用户名不得改动密码文件");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 合成哨兵密码：ALTER USER 失败信息在公开输出前显式脱敏（R9）。
    #[test]
    fn alter_password_error_message_sanitizes_registered_secret() {
        const SENTINEL: &str = "SynthSentinel-Pwd-0_1.~Za";
        logging::register_secret(SENTINEL);
        let err = pgbin::ToolError::Io(std::io::Error::other(format!(
            "psql stderr echo: ALTER USER postgres PASSWORD $$...$$; {SENTINEL}"
        )));
        let msg = alter_password_error_message("postgres", &err);
        assert!(!msg.contains(SENTINEL), "公开错误输出泄露哨兵密码");
        assert!(msg.contains("***"), "注册 secret 应被脱敏为 ***");
        assert!(
            msg.contains("ALTER USER postgres PASSWORD"),
            "保留可操作上下文"
        );
    }

    #[test]
    fn ts_compact_is_dir_safe() {
        let ts = ts_compact();
        assert!(ts.ends_with('Z'));
        assert!(ts.chars().all(|c| c.is_ascii_alphanumeric()));
    }

    /// D1-05: initdb 被强杀/断电遗留的临时明文 pwfile 被 scan_residuals 识别。
    #[test]
    fn scan_residuals_detects_initdb_pwfile() {
        let dir = unique_tmp("scan-pwinitdb");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let layout = layout_for(&data_dir);
        std::fs::create_dir_all(layout.password_file.parent().unwrap()).unwrap();
        let pwfile = setup::initdb_pwfile_path(&layout.password_file);
        std::fs::write(&pwfile, b"plaintext-pwd").unwrap();

        let (_restore_residuals, _dump_partials, initdb_pwfiles) = scan_residuals(&layout);
        assert_eq!(initdb_pwfiles.len(), 1);
        assert!(initdb_pwfiles[0].ends_with("password.pwinitdb"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D1-05: doctor 以 warning 上报 initdb 明文 pwfile 残留，且只读不清理。
    #[test]
    fn doctor_reports_initdb_pwfile_residual() {
        let dir = unique_tmp("doctor-pwinitdb");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = layout_for(&data_dir);
        std::fs::create_dir_all(layout.password_file.parent().unwrap()).unwrap();
        let pwfile = setup::initdb_pwfile_path(&layout.password_file);
        std::fs::write(&pwfile, b"plaintext-pwd").unwrap();

        let doc = build_doctor_json(&data_dir);
        assert_issue(&doc, "initdb_pwfile_residual", "warning");
        assert!(pwfile.exists(), "doctor 只读，不得清理残留");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// §13.7.44 / §7.5 残留物扫描：`<data_dir_name>.restore-*` 兄弟目录被识别为残留。
    #[test]
    fn scan_residuals_detects_restore_sibling_dir() {
        let dir = unique_tmp("scan-restore");
        let data_dir = dir.join("data");
        std::fs::create_dir_all(&data_dir).unwrap();
        // 创建两个 restore 残留目录（不同时间戳），位于 data_dir 的兄弟目录
        let residual1 = dir.join("data.restore-20260723T120000Z");
        let residual2 = dir.join("data.restore-20260723T130000Z");
        std::fs::create_dir_all(&residual1).unwrap();
        std::fs::create_dir_all(&residual2).unwrap();
        // 写入部分文件模拟半截状态
        std::fs::write(residual1.join("PG_VERSION"), b"16\n").unwrap();

        let (restore_residuals, dump_partials, _initdb_pwfiles) =
            scan_residuals(&layout_for(&data_dir));
        assert_eq!(restore_residuals.len(), 2, "should detect 2 residual dirs");
        assert!(
            restore_residuals
                .iter()
                .all(|p| p.contains("data.restore-")),
            "all residuals should match pattern: {restore_residuals:?}"
        );
        assert!(dump_partials.is_empty(), "no dump partial expected");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// §13.7.44 / §7.5 残留物扫描：`*.partial` 兄弟文件被识别为 dump 中断残留。
    #[test]
    fn scan_residuals_detects_dump_partial_file() {
        let dir = unique_tmp("scan-partial");
        let data_dir = dir.join("data");
        std::fs::create_dir_all(&data_dir).unwrap();
        // 创建 dump 残留文件（位于 data_dir 的兄弟目录）
        let partial = dir.join("weekly_backup.dump.partial");
        std::fs::write(&partial, b"half dump").unwrap();
        // 非 .partial 后缀的文件不应被识别
        let normal = dir.join("weekly_backup.dump");
        std::fs::write(&normal, b"full dump").unwrap();

        let (restore_residuals, dump_partials, _initdb_pwfiles) =
            scan_residuals(&layout_for(&data_dir));
        assert!(restore_residuals.is_empty(), "no restore residual expected");
        assert_eq!(dump_partials.len(), 1, "should detect 1 partial file");
        assert!(
            dump_partials[0].ends_with("weekly_backup.dump.partial"),
            "partial path mismatch: {}",
            dump_partials[0]
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// §13.7.44 / §7.5 残留物扫描：兄弟目录中无残留时返回空。
    #[test]
    fn scan_residuals_clean_dir_returns_empty() {
        let dir = unique_tmp("scan-clean");
        let data_dir = dir.join("data");
        std::fs::create_dir_all(&data_dir).unwrap();
        // 仅创建正常文件（非 .partial / 非 restore-*）
        std::fs::write(dir.join("readme.txt"), b"hi").unwrap();
        std::fs::write(dir.join("backup.dump"), b"full").unwrap();

        let (restore_residuals, dump_partials, _initdb_pwfiles) =
            scan_residuals(&layout_for(&data_dir));
        assert!(restore_residuals.is_empty());
        assert!(dump_partials.is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// §13.7.44 / §7.5 残留物扫描：`<data_dir_name>.bak-*` 兄弟目录不应被识别为 restore 残留
    /// （bak 目录是 restore 成功后的正常备份，非中断残留）。
    #[test]
    fn scan_residuals_ignores_bak_sibling_dirs() {
        let dir = unique_tmp("scan-bak");
        let data_dir = dir.join("data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let bak = dir.join("data.bak-20260723T120000Z");
        std::fs::create_dir_all(&bak).unwrap();

        let (restore_residuals, dump_partials, _initdb_pwfiles) =
            scan_residuals(&layout_for(&data_dir));
        assert!(
            restore_residuals.is_empty(),
            "bak dirs should not be reported as restore residuals: {restore_residuals:?}"
        );
        assert!(dump_partials.is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- P3-Rust-Coverage-D38: 补充 maint.rs 分支覆盖 ----

    /// `load_password` 成功路径：password file 存在 → 返回密码字符串并注册 secret。
    #[test]
    fn load_password_returns_password_when_file_exists() {
        let dir = unique_tmp("loadpw-ok");
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let pwd = load_password(&layout).expect("password should load");
        assert_eq!(pwd, "TestPwd-1_2.3~xxxx");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `load_password` 失败路径：password file 缺失 → 返回 PASSWORD_FAILED (16)。
    #[test]
    fn load_password_fails_when_file_missing() {
        let dir = unique_tmp("loadpw-miss");
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        assert_eq!(load_password(&layout), Err(exit_codes::PASSWORD_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `load_password` 失败路径：password file 为空 → read_password_file 返回 None → PASSWORD_FAILED。
    #[test]
    fn load_password_fails_when_file_empty() {
        let dir = unique_tmp("loadpw-empty");
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        std::fs::create_dir_all(layout.password_file.parent().unwrap()).unwrap();
        std::fs::write(&layout.password_file, "  \n").unwrap();
        assert_eq!(load_password(&layout), Err(exit_codes::PASSWORD_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// maintenance-shell stdout 契约：psql 路径 + 脱敏连接串（密码段固定 `***`）。
    #[test]
    fn maintenance_shell_json_redacts_password() {
        let info = maintenance_shell_json(
            Path::new("/x/install"),
            55432,
            DEFAULT_USERNAME,
            DEFAULT_DATABASE,
        );
        let v = serde_json::to_value(&info).unwrap();
        assert!(v["psql_path"].as_str().unwrap().contains("psql"));
        assert_eq!(
            v["connection_string_redacted"],
            "postgresql://postgres:***@127.0.0.1:55432/qtrading"
        );
        assert!(v["connection_string_redacted"]
            .as_str()
            .unwrap()
            .contains(":***@"));
        // 自定义用户名/库名部署：stdout 连接串须与实际实例角色/库一致
        let info = maintenance_shell_json(Path::new("/x/install"), 55432, "qtrading", "stock_db");
        let v = serde_json::to_value(&info).unwrap();
        assert_eq!(
            v["connection_string_redacted"],
            "postgresql://qtrading:***@127.0.0.1:55432/stock_db"
        );
    }

    /// restore stdout 契约：原子切换后报告当前数据目录，显式目标模式报告新目录。
    #[test]
    fn restore_target_to_report_selects_active_data_dir() {
        let layout = Layout::from_data_dir(Path::new("/x/postgres/16/data"), None, None, None);
        let restore_dir = Path::new("/x/postgres/16/data.restore-T");
        assert_eq!(
            restore_target_to_report(&layout, restore_dir, true),
            "/x/postgres/16/data"
        );
        assert_eq!(
            restore_target_to_report(&layout, restore_dir, false),
            "/x/postgres/16/data.restore-T"
        );
        // 统一使用 '/'，Windows 路径亦不例外（调用方按字符串取路径）
        assert_eq!(
            restore_target_to_report(
                &Layout::from_data_dir(Path::new(r"C:\x\data"), None, None, None),
                Path::new(r"C:\x\new"),
                false
            ),
            "C:/x/new"
        );
    }

    /// `HbaRestoreGuard`：构造时备份原内容，drop 时恢复（未 disarm 路径）。
    #[test]
    fn hba_restore_guard_restores_on_drop_without_disarm() {
        let dir = unique_tmp("hba-restore");
        std::fs::create_dir_all(&dir).unwrap();
        let hba_path = dir.join("pg_hba.conf");
        std::fs::write(&hba_path, "original content\n").unwrap();
        {
            let _guard = HbaRestoreGuard::new(hba_path.clone());
            // 修改文件内容模拟 trust 写入
            std::fs::write(&hba_path, "modified trust content\n").unwrap();
            // guard 离开作用域时 drop 应恢复 original content
        }
        let restored = std::fs::read_to_string(&hba_path).unwrap();
        assert_eq!(
            restored, "original content\n",
            "guard should restore original content on drop without disarm"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `HbaRestoreGuard`：disarm 后 drop 不恢复（成功路径，避免覆盖新 baseline）。
    #[test]
    fn hba_restore_guard_disarm_prevents_restore_on_drop() {
        let dir = unique_tmp("hba-disarm");
        std::fs::create_dir_all(&dir).unwrap();
        let hba_path = dir.join("pg_hba.conf");
        std::fs::write(&hba_path, "original content\n").unwrap();
        {
            let mut guard = HbaRestoreGuard::new(hba_path.clone());
            std::fs::write(&hba_path, "new scram-sha-256 baseline\n").unwrap();
            guard.disarm();
            // disarm 后 drop 不应恢复
        }
        let after = std::fs::read_to_string(&hba_path).unwrap();
        assert_eq!(
            after, "new scram-sha-256 baseline\n",
            "disarm should prevent restore on drop"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `HbaRestoreGuard`：构造时文件不存在（backup=None），drop 不写入任何内容。
    #[test]
    fn hba_restore_guard_no_backup_does_nothing_on_drop() {
        let dir = unique_tmp("hba-nobackup");
        std::fs::create_dir_all(&dir).unwrap();
        let hba_path = dir.join("pg_hba.conf");
        // 文件不存在时构造 guard
        {
            let _guard = HbaRestoreGuard::new(hba_path.clone());
            // drop 时 backup=None，不应创建文件
        }
        assert!(
            !hba_path.exists(),
            "guard with no backup should not create file on drop"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：已初始化但关键文件缺失（global/pg_control 缺失）→ 触发 critical_files_missing error。
    /// doctor 永远返回 Ok(())，但诊断结论必须经 DoctorJson.issues 验证，不能只验证不 panic。
    #[test]
    fn doctor_on_init_dir_with_missing_critical_files_ok() {
        let dir = unique_tmp("doctor-missing-critical");
        let data_dir = dir.join("postgres/16/data");
        // PG_VERSION 存在但 global/pg_control 缺失
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        std::fs::create_dir_all(data_dir.join("base")).unwrap();
        std::fs::write(data_dir.join("postgresql.conf"), "# conf\n").unwrap();
        // 故意不创建 global/pg_control
        let doc = build_doctor_json(&data_dir);
        assert!(doc.initialized);
        assert_eq!(doc.critical_files_missing, vec!["global/pg_control"]);
        assert_issue(&doc, "critical_files_missing", "error");
        assert_issue(&doc, "pg_control_unreadable", "error");
        assert_issue(&doc, "password_file_missing", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：postmaster.pid 残留但进程已死（stale_postmaster_pid warning 分支），
    /// 且残留端口不得作为运行态端口（unknown）。
    #[test]
    fn doctor_detects_stale_postmaster_pid() {
        let dir = unique_tmp("doctor-stale-pid");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        // 写入一个几乎不可能存活的 PID（与 pgbin.rs 测试同款），并附旧端口 55432
        std::fs::write(
            data_dir.join("postmaster.pid"),
            "4000000\n/x/data\n1784505600\n55432\n/tmp\n127.0.0.1\n",
        )
        .unwrap();
        let doc = build_doctor_json(&data_dir);

        assert_eq!(doc.postmaster_pid, Some(4000000));
        assert!(!doc.postgres_alive);
        assert!(doc.stale_postmaster_pid);
        assert_eq!(doc.port, None, "进程已死时不得沿用 postmaster.pid 旧端口");
        assert_issue(&doc, "stale_postmaster_pid", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：runtime state.json 损坏 → state_corrupted warning 分支。
    #[test]
    fn doctor_detects_corrupted_state_file() {
        let dir = unique_tmp("doctor-corrupt-state");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        // 写入损坏的 state.json（位于 runtime/state.json）
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        std::fs::create_dir_all(layout.state_file.parent().unwrap()).unwrap();
        std::fs::write(&layout.state_file, "{not valid json").unwrap();
        let doc = build_doctor_json(&data_dir);

        assert_eq!(doc.state_file, "corrupted");
        assert_eq!(doc.runtime_status, None, "损坏 state 的运行态应未知");
        assert_issue(&doc, "state_corrupted", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：state.json 含 kill_fallback_count > 0 → kill_fallback_history warning 分支。
    #[test]
    fn doctor_reports_kill_fallback_history() {
        let dir = unique_tmp("doctor-kill-fallback");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let st = state::RuntimeState {
            kill_fallback_count: 2,
            last_start_error: Some("test start error".to_string()),
            ..Default::default()
        };
        state::write(&layout.state_file, &st).unwrap();
        let doc = build_doctor_json(&data_dir);

        assert_eq!(doc.state_file, "ok");
        assert_eq!(doc.runtime_status, Some("stopped".to_string()));
        assert_eq!(doc.kill_fallback_count, 2);
        assert_eq!(doc.last_start_error, Some("test start error".to_string()));
        assert_issue(&doc, "kill_fallback_history", "warning");
        assert_issue(&doc, "last_start_error", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：PG_VERSION 与 bundled 主版本不匹配 → version_mismatch error 分支。
    /// 必须构造与 bundled 实际主版本不同的值（旧测试写死 16 恰与 bundled 相同，未命中分支）。
    #[test]
    fn doctor_detects_pg_version_mismatch() {
        let dir = unique_tmp("doctor-version-mismatch");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(data_dir.join("global")).unwrap();
        std::fs::create_dir_all(data_dir.join("base")).unwrap();
        let bundled = setup::bundled_pg_major().expect("bundled PostgreSQL major version");
        let mismatched = if bundled == 16 { 15 } else { 16 };
        std::fs::write(data_dir.join("PG_VERSION"), format!("{mismatched}\n")).unwrap();
        std::fs::write(data_dir.join("global/pg_control"), b"ctl").unwrap();
        std::fs::write(data_dir.join("postgresql.conf"), "# conf\n").unwrap();
        let doc = build_doctor_json(&data_dir);

        assert_eq!(doc.pg_version, Some(mismatched));
        assert_eq!(doc.bundled_pg_major, Some(bundled));
        assert!(!doc.version_match);
        assert_issue(&doc, "version_mismatch", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：已初始化但 password file 存在 → password_file_present/perms 校验路径覆盖。
    #[test]
    fn doctor_with_password_file_present() {
        let dir = unique_tmp("doctor-with-pw");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        let doc = build_doctor_json(&data_dir);

        assert!(doc.password_file_present);
        assert!(doc.password_file_perms_ok);
        assert!(find_issue(&doc, "password_file_missing").is_none());
        assert!(find_issue(&doc, "password_file_perms").is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `scan_residuals`：data_dir 无 parent（根路径场景）→ 返回空 Vec 不 panic。
    #[test]
    fn scan_residuals_handles_root_path() {
        // 根路径"/"或"C:\"的 parent 为 None；用 Path::new("/") 构造
        let root = Path::new(if cfg!(windows) { "C:\\" } else { "/" });
        // 不实际写文件，仅验证 parent=None 分支不 panic
        let (restore, partials, _initdb_pwfiles) = scan_residuals(&layout_for(root));
        assert!(restore.is_empty());
        assert!(partials.is_empty());
    }

    /// `scan_residuals`：data_dir 名称不可解析为 str（非 Unicode 字节）→ 返回空不 panic。
    /// Unix 平台才能构造非 Unicode 路径；Windows 跳过。scan_residuals 在 file_name
    /// 解析为 None 时即 return，不会 read_dir，故无需在文件系统创建非 UTF-8 目录
    /// （macOS APFS 会拒绝非 UTF-8 文件名，OS error 92: Illegal byte sequence）。
    #[cfg(unix)]
    #[test]
    fn scan_residuals_handles_non_utf8_data_dir_name() {
        use std::os::unix::ffi::OsStringExt;
        let non_utf8 = std::ffi::OsString::from_vec(vec![0xFF, 0xFE, 0xFD]);
        let data_dir = std::env::temp_dir().join(non_utf8);
        let (restore, partials, _initdb_pwfiles) = scan_residuals(&layout_for(&data_dir));
        assert!(restore.is_empty(), "non-utf8 name should be skipped");
        assert!(partials.is_empty());
    }

    /// `acquire_lock` 错误路径：lock_file 路径不可创建（父目录是文件）→ LOCK_CONFLICT。
    #[test]
    fn acquire_lock_fails_when_parent_is_file() {
        let dir = unique_tmp("acquire-lock-fail");
        std::fs::create_dir_all(&dir).unwrap();
        // 创建一个文件作为 lock_file 的"父目录"
        let blocker = dir.join("blocker");
        std::fs::write(&blocker, b"i am a file").unwrap();
        // lock_file 路径为 blocker/lock → 父目录 blocker 是文件，create_dir_all 失败
        let data_dir = dir.join("postgres/16/data");
        let mut layout = Layout::from_data_dir(&data_dir, None, None, None);
        layout.lock_file = blocker.join("lock");
        match acquire_lock(&layout) {
            Err(code) => assert_eq!(code, exit_codes::LOCK_CONFLICT),
            Ok(_) => panic!("acquire_lock should fail when parent is a file"),
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `dump` 错误路径：output 父目录创建失败 → DUMP_RESTORE_FAILED。
    #[tokio::test]
    async fn dump_fails_when_output_parent_uncreateable() {
        let dir = unique_tmp("dump-output-fail");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        // output 路径的父目录为一个已存在的文件
        let blocker = dir.join("blocker");
        std::fs::write(&blocker, b"file").unwrap();
        let args = cli::DumpArgs {
            data_dir,
            install_dir: None,
            output: blocker.join("out.dump"),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(dump(args).await, Err(exit_codes::DUMP_RESTORE_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `restore` 错误路径：密码文件缺失 → PASSWORD_FAILED（在 acquire_lock 之后）。
    #[tokio::test]
    async fn restore_fails_when_password_missing() {
        let dir = unique_tmp("restore-nopw");
        let input = dir.join("in.dump");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&input, b"dump").unwrap();
        let data_dir = dir.join("postgres/16/data");
        // 故意不写 password file
        let args = cli::RestoreArgs {
            data_dir,
            install_dir: None,
            input,
            target_data_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(restore(args).await, Err(exit_codes::PASSWORD_FAILED));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `reset_password` 错误路径：PGDATA 已初始化但有活实例（postmaster.pid 含活 PID）
    /// → LOCK_CONFLICT。此处用本进程 PID 模拟"活 postgres"。
    #[tokio::test]
    async fn reset_password_rejects_alive_postgres() {
        let dir = unique_tmp("resetpw-alive");
        let data_dir = dir.join("postgres/16/data");
        // 必须先建立完整 cluster（含 global/pg_control / base / postgresql.conf），
        // 否则 guard_data_dir 会先返回 DATA_DIR_ABNORMAL(40) 而非 LOCK_CONFLICT(50)
        make_fake_cluster(&data_dir);
        // 写入本进程 PID 作为"活" postgres
        let own_pid = std::process::id();
        std::fs::write(
            data_dir.join("postmaster.pid"),
            format!("{own_pid}\n/x/data\n1784505600\n55432\n/tmp\n127.0.0.1\n"),
        )
        .unwrap();
        let args = reset_password_args(data_dir);
        assert_eq!(reset_password(args).await, Err(exit_codes::LOCK_CONFLICT));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `maintenance_shell` 错误路径：未初始化目录 → DATA_DIR_ABNORMAL。
    #[tokio::test]
    async fn maintenance_shell_rejects_uninitialized_dir() {
        let dir = unique_tmp("shell-fresh");
        let data_dir = dir.join("postgres/16/data");
        let args = cli::MaintenanceShellArgs {
            data_dir,
            install_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(
            maintenance_shell(args).await,
            Err(exit_codes::DATA_DIR_ABNORMAL)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `maintenance_shell` 错误路径：锁冲突 → LOCK_CONFLICT。
    #[tokio::test]
    async fn maintenance_shell_lock_conflict() {
        let dir = unique_tmp("shell-lock");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let _lock = MaintenanceLock::try_acquire(&layout.lock_file).unwrap();
        let args = cli::MaintenanceShellArgs {
            data_dir,
            install_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(
            maintenance_shell(args).await,
            Err(exit_codes::LOCK_CONFLICT)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `maintenance-shell` 非法/空库名 → 参数错误，且不获取维护锁、不启动实例（D07-005）。
    #[tokio::test]
    async fn maintenance_shell_rejects_invalid_database_before_side_effects() {
        for bad in ["", "bad name", "a;drop"] {
            let dir = unique_tmp("shell-baddb");
            let data_dir = dir.join("postgres/16/data");
            std::fs::create_dir_all(&data_dir).unwrap();
            std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
            let layout = Layout::from_data_dir(&data_dir, None, None, None);
            let args = cli::MaintenanceShellArgs {
                data_dir,
                install_dir: None,
                database: bad.to_string(),
                username: DEFAULT_USERNAME.to_string(),
            };
            assert_eq!(
                maintenance_shell(args).await,
                Err(exit_codes::ARGUMENT_ERROR),
                "{bad:?} 应被拒绝"
            );
            assert!(
                !MaintenanceLock::is_held(&layout.lock_file),
                "非法库名不得获取维护锁"
            );
            let _ = std::fs::remove_dir_all(&dir);
        }
    }

    /// D02-12：`maintenance-shell --username` 白名单外的值在获取维护锁/启动临时实例前拒绝，
    /// 连接串与 psql 提示不得被非法用户名破坏。
    #[tokio::test]
    async fn maintenance_shell_rejects_invalid_username_before_side_effects() {
        for bad in ["", "bad;drop", "a b"] {
            let dir = unique_tmp("shell-baduser");
            let data_dir = dir.join("postgres/16/data");
            std::fs::create_dir_all(&data_dir).unwrap();
            std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
            let layout = Layout::from_data_dir(&data_dir, None, None, None);
            let args = cli::MaintenanceShellArgs {
                data_dir,
                install_dir: None,
                database: DEFAULT_DATABASE.to_string(),
                username: bad.to_string(),
            };
            assert_eq!(
                maintenance_shell(args).await,
                Err(exit_codes::ARGUMENT_ERROR),
                "{bad:?} 应被拒绝"
            );
            assert!(
                !MaintenanceLock::is_held(&layout.lock_file),
                "非法用户名不得获取维护锁"
            );
            let _ = std::fs::remove_dir_all(&dir);
        }
    }

    /// D02-07：`maintenance-shell` 开始前遇活实例（无法证明归属的活 PID）→ LOCK_CONFLICT，
    /// 不改写/删除 pid 文件，也不进入 `TempInstance::start`（其失败补偿会 graded_stop 活实例）。
    #[tokio::test]
    async fn maintenance_shell_rejects_alive_postgres_without_removing_pid() {
        let dir = unique_tmp("shell-alive");
        let data_dir = dir.join("postgres/16/data");
        // 必须先建立完整 cluster，否则 guard_data_dir 先返回 DATA_DIR_ABNORMAL(40)。
        make_fake_cluster(&data_dir);
        write_postmaster_pid(&data_dir, std::process::id(), 1_784_505_600);
        let pid_path = data_dir.join("postmaster.pid");
        let before = std::fs::read(&pid_path).unwrap();

        let args = cli::MaintenanceShellArgs {
            data_dir: data_dir.clone(),
            install_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        assert_eq!(
            maintenance_shell(args).await,
            Err(exit_codes::LOCK_CONFLICT),
            "活实例必须 fail closed，不得启动第二实例或停止它"
        );
        assert_eq!(
            std::fs::read(&pid_path).unwrap(),
            before,
            "拒绝路径不得改写/删除源 postmaster.pid"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D02-07：可证明 stale（PID 已死）的 pid 文件在启动前被清理，随后进入既有密码前置检查。
    #[tokio::test]
    async fn maintenance_shell_clears_stale_dead_pid_then_checks_password() {
        let dir = unique_tmp("shell-stale");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        write_postmaster_pid(&data_dir, 4_000_000, 1_234_567_890);

        let args = cli::MaintenanceShellArgs {
            data_dir: data_dir.clone(),
            install_dir: None,
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        // 故意不写 password file：清理 stale pid 后应停在密码前置检查（exit 16），
        // 证明守卫已放行而不是停留在 LOCK_CONFLICT。
        assert_eq!(
            maintenance_shell(args).await,
            Err(exit_codes::PASSWORD_FAILED)
        );
        assert!(
            !data_dir.join("postmaster.pid").exists(),
            "PID 已死可证明 stale 时必须清理 pid 文件，否则 pg_ctl start 会拒绝启动"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- P3-Rust-Coverage-D38: 补充 doctor 残留物报告与边界分支 ----

    /// doctor：data_dir 兄弟目录含 `.restore-*` 残留 + `.partial` 文件 →
    /// 触发 restore_residual + dump_partial warning 分支（lines 338-355）。
    #[test]
    fn doctor_reports_residuals_and_partials() {
        let dir = unique_tmp("doctor-residuals");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        // scan_residuals 扫描 data_dir.parent()（即 dir/postgres/16/），
        // data_dir 的 file_name = "data"，残留目录需命名为 "data.restore-*"
        let parent = data_dir.parent().unwrap(); // dir/postgres/16/
        let restore_residual = parent.join("data.restore-20260728T120000Z");
        std::fs::create_dir_all(&restore_residual).unwrap();
        let partial_file = parent.join("backup.dump.partial");
        std::fs::write(&partial_file, b"half dump").unwrap();
        let doc = build_doctor_json(&data_dir);

        // 残留物必须出现在 JSON 中，且以 warning 上报（doctor 只读列出，不自动清理）。
        assert_eq!(
            doc.restore_residuals,
            vec![restore_residual.to_string_lossy().replace('\\', "/")]
        );
        assert_eq!(
            doc.dump_partials,
            vec![partial_file.to_string_lossy().replace('\\', "/")]
        );
        assert_issue(&doc, "restore_residual", "warning");
        assert_issue(&doc, "dump_partial", "warning");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：password_file 存在但权限过宽（Unix 0644）→ password_file_perms warning。
    /// Windows 无文件权限模型，此测试仅在 Unix 验证。
    #[cfg(unix)]
    #[test]
    fn doctor_reports_password_file_perms_on_unix() {
        use std::os::unix::fs::PermissionsExt;
        let dir = unique_tmp("doctor-pw-perms");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        // 改为 0644（权限过宽，非 0600）
        std::fs::set_permissions(
            &layout.password_file,
            std::fs::Permissions::from_mode(0o644),
        )
        .unwrap();
        let doc = build_doctor_json(&data_dir);

        // 文件存在但权限过宽：present=true、perms_ok=false，且只报 perms warning。
        assert!(doc.password_file_present);
        assert!(!doc.password_file_perms_ok);
        assert_issue(&doc, "password_file_perms", "warning");
        assert!(
            find_issue(&doc, "password_file_missing").is_none(),
            "文件存在时不得误报缺失"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `scan_residuals`：parent 目录不可读（不存在）→ 返回空 Vec 不 panic。
    /// data_dir 的 parent 不存在时 read_dir 返回 Err → 走 line 422 分支。
    #[test]
    fn scan_residuals_parent_not_found_returns_empty() {
        // 构造一个 parent 不存在的 data_dir 路径
        let dir = unique_tmp("scan-noparent");
        let nonexistent_parent = dir.join("nonexistent-parent");
        let data_dir = nonexistent_parent.join("data");
        // 不创建 nonexistent_parent，read_dir 会失败
        let (restore, partials, _initdb_pwfiles) = scan_residuals(&layout_for(&data_dir));
        assert!(restore.is_empty(), "should return empty on read_dir error");
        assert!(partials.is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `wait_for_enter_reader`：独立 stdin 管道显式关闭写端（EOF）→ 必须在时限内返回，
    /// 而不是永久挂起。使用 `tokio::io::duplex` 构造独立管道，不依赖进程全局 stdin/TTY。
    #[tokio::test]
    async fn wait_for_enter_reader_returns_on_eof() {
        let (mut reader, writer) = tokio::io::duplex(64);
        drop(writer); // 显式关闭写端 → 读端后续 read 返回 Ok(0)
        let result =
            tokio::time::timeout(Duration::from_secs(1), wait_for_enter_reader(&mut reader)).await;
        assert!(
            result.is_ok(),
            "stdin EOF 后 wait_for_enter_reader 应在时限内返回，实际超时"
        );
    }

    /// `wait_for_enter_reader`：读到换行即返回，不依赖 EOF（写端保持打开）。
    #[tokio::test]
    async fn wait_for_enter_reader_returns_on_newline() {
        use tokio::io::AsyncWriteExt;
        let (mut reader, mut writer) = tokio::io::duplex(64);
        writer.write_all(b"\n").await.unwrap();
        let result =
            tokio::time::timeout(Duration::from_secs(1), wait_for_enter_reader(&mut reader)).await;
        assert!(
            result.is_ok(),
            "读到换行后 wait_for_enter_reader 应在时限内返回，实际超时"
        );
        drop(writer);
    }

    /// `wait_for_enter_reader`：既无换行也未 EOF 时不得提前返回（反证上两个用例非空断言）。
    #[tokio::test]
    async fn wait_for_enter_reader_blocks_without_newline_or_eof() {
        use tokio::io::AsyncWriteExt;
        let (mut reader, mut writer) = tokio::io::duplex(64);
        writer.write_all(b"abc").await.unwrap();
        let result = tokio::time::timeout(
            Duration::from_millis(200),
            wait_for_enter_reader(&mut reader),
        )
        .await;
        assert!(
            result.is_err(),
            "未出现换行/EOF 时 wait_for_enter_reader 不应返回"
        );
        drop(writer);
    }

    /// doctor：数据目录非空 + PG_VERSION 存在但 global/pg_control 缺失 →
    /// critical_files_missing + pg_control_unreadable 双 error 分支（组合覆盖）。
    #[test]
    fn doctor_missing_pg_control_with_version() {
        let dir = unique_tmp("doctor-no-control");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        std::fs::create_dir_all(data_dir.join("base")).unwrap();
        std::fs::write(data_dir.join("postgresql.conf"), "# conf\n").unwrap();
        // 故意不创建 global/pg_control
        let doc = build_doctor_json(&data_dir);
        assert_eq!(doc.critical_files_missing, vec!["global/pg_control"]);
        assert_issue(&doc, "critical_files_missing", "error");
        assert_issue(&doc, "pg_control_unreadable", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：数据目录非空 + PG_VERSION 存在但 base 缺失 →
    /// critical_files_missing 包含 "base" 分支。
    #[test]
    fn doctor_missing_base_dir_with_version() {
        let dir = unique_tmp("doctor-no-base");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(data_dir.join("global")).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        std::fs::write(data_dir.join("global/pg_control"), b"ctl").unwrap();
        std::fs::write(data_dir.join("postgresql.conf"), "# conf\n").unwrap();
        // 故意不创建 base 目录
        let doc = build_doctor_json(&data_dir);
        assert_eq!(doc.critical_files_missing, vec!["base"]);
        assert_issue(&doc, "critical_files_missing", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：数据目录非空 + PG_VERSION 存在但 postgresql.conf 缺失 →
    /// critical_files_missing 包含 "postgresql.conf" 分支。
    #[test]
    fn doctor_missing_postgresql_conf_with_version() {
        let dir = unique_tmp("doctor-no-conf");
        let data_dir = dir.join("postgres/16/data");
        std::fs::create_dir_all(data_dir.join("global")).unwrap();
        std::fs::create_dir_all(data_dir.join("base")).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        std::fs::write(data_dir.join("global/pg_control"), b"ctl").unwrap();
        // 故意不创建 postgresql.conf
        let doc = build_doctor_json(&data_dir);
        assert_eq!(doc.critical_files_missing, vec!["postgresql.conf"]);
        assert_issue(&doc, "critical_files_missing", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- P3-Rust-Coverage-D38: doctor env override + cloud sync 分支 ----

    /// doctor：文件系统不受支持（FAT32）→ fs_supported=false + fs_unsupported error。
    /// 生产路径经 `FsKind::from_env_override()`（由 preflight 单测覆盖解析）；此处注入
    /// 判定结果，避免进程全局 env 与并行测试串扰（R7 测试隔离）。
    #[test]
    fn doctor_reports_unsupported_filesystem_as_error() {
        let dir = unique_tmp("doctor-fat32");
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let doc = build_doctor_json_with_fs(&data_dir, Some(preflight::FsKind::Fat32));
        assert!(!doc.fs_supported);
        assert_eq!(doc.fs_kind, "FAT32/vFAT");
        assert_issue(&doc, "fs_unsupported", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// doctor：data_dir 路径含 "onedrive" → cloud_sync_path error 分支（lines 295-298）。
    #[test]
    fn doctor_with_cloud_sync_path() {
        let dir = unique_tmp("doctor-onedrive");
        // 路径含 "onedrive" 触发 detect_cloud_sync
        let data_dir = dir.join("onedrive/postgres/16/data");
        make_fake_cluster(&data_dir);
        let doc = build_doctor_json(&data_dir);
        assert_eq!(doc.cloud_sync_feature.as_deref(), Some("onedrive"));
        assert_issue(&doc, "cloud_sync_path", "error");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// D16-Q01 契约回归：`DoctorJson` 实际序列化字段集合必须等于
    /// `REQUIRED_MIRRORED_FIELDS`（18）+ `ALLOWED_RUST_ONLY_FIELDS`（15），共 33 个。
    ///
    /// Python 侧契约脚本只解析源码文本（`check_doctor_schema.py`），本测试从 serde
    /// 序列化结果取真实 wire 字段，防止结构体字段名/数量漂移未被脚本捕获。
    #[test]
    fn doctor_wire_fields_match_q01_dto_contract() {
        use std::collections::BTreeSet;

        // 与 scripts/check_doctor_schema.py 的 REQUIRED_MIRRORED_FIELDS 保持一致。
        const REQUIRED_MIRRORED: [&str; 18] = [
            "schema",
            "data_dir",
            "initialized",
            "pg_version",
            "bundled_pg_major",
            "version_match",
            "critical_files_missing",
            "install_dir_complete",
            "missing_tools",
            "lock_held",
            "postgres_alive",
            "port",
            "state_file",
            "runtime_status",
            "last_start_error",
            "issues",
            "restore_residuals",
            "dump_partials",
        ];
        // 与 scripts/check_doctor_schema.py 的 ALLOWED_RUST_ONLY_FIELDS 键集合保持一致。
        const RUST_ONLY: [&str; 15] = [
            "cloud_sync_feature",
            "cluster_state",
            "control_data_readable",
            "data_checksums",
            "free_bytes",
            "fs_kind",
            "fs_supported",
            "hba_matches_template",
            "kill_fallback_count",
            "last_stop_mode",
            "managed_block_drift",
            "password_file_perms_ok",
            "password_file_present",
            "postmaster_pid",
            "stale_postmaster_pid",
        ];

        let required: BTreeSet<&str> = REQUIRED_MIRRORED.into_iter().collect();
        let rust_only: BTreeSet<&str> = RUST_ONLY.into_iter().collect();
        assert_eq!(
            required.len(),
            REQUIRED_MIRRORED.len(),
            "REQUIRED 存在重复字段"
        );
        assert_eq!(rust_only.len(), RUST_ONLY.len(), "RUST_ONLY 存在重复字段");
        assert!(required.is_disjoint(&rust_only), "两张契约表字段不得重叠");

        let dir = unique_tmp("doctor-wire-fields");
        let data_dir = dir.join("postgres/16/data");
        let doc = build_doctor_json(&data_dir);
        let value = serde_json::to_value(&doc).expect("DoctorJson 必须可序列化");
        let actual: BTreeSet<String> = value
            .as_object()
            .expect("doctor JSON 必须是对象")
            .keys()
            .cloned()
            .collect();
        let expected: BTreeSet<String> = required
            .iter()
            .chain(rust_only.iter())
            .map(|s| s.to_string())
            .collect();
        assert_eq!(actual, expected, "DoctorJson wire 字段集合偏离 Q01 契约");
        assert_eq!(actual.len(), 33, "DoctorJson 应为 18 + 15 = 33 个字段");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 健康 cluster（完整 install + 安全基线 + 0600 密码 + 干净停止态）：
    /// doctor 的最终结论必须是「无任何诊断」，不能只验证 `doctor()` 返回 Ok。
    ///
    /// 仅 Unix：用 shell 脚本模拟 `pg_controldata` 输出（Windows 无 shebang 脚本执行语义）。
    #[cfg(unix)]
    #[test]
    fn doctor_reports_healthy_cluster_without_issues() {
        use std::collections::BTreeSet;
        use std::os::unix::fs::PermissionsExt;

        let dir = unique_tmp("doctor-healthy");
        let _ = std::fs::remove_dir_all(&dir);
        let data_dir = dir.join("postgres/16/data");
        make_fake_cluster(&data_dir);
        let layout = Layout::from_data_dir(&data_dir, None, None, None);

        // install dir 完整（marker + 全部必需工具），pg_controldata 返回干净关闭状态。
        std::fs::create_dir_all(layout.install_dir.join("bin")).unwrap();
        std::fs::write(
            layout.install_dir.join(setup::SETUP_COMPLETE_MARKER),
            b"{\"postgres_version\":\"test\"}",
        )
        .unwrap();
        let ctl_script = "#!/bin/sh\necho 'Database cluster state: shut down'\n\
                          echo 'Data page checksum version: 0'\n";
        for name in pgbin::REQUIRED_TOOLS {
            let path = pgbin::tool_path(&layout.install_dir, name);
            if *name == "pg_controldata" {
                std::fs::write(&path, ctl_script).unwrap();
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
            } else {
                std::fs::write(&path, b"fake tool").unwrap();
            }
        }

        // 与 run 相同的安全基线 + 0600 密码文件 → 无 hba/managed/password 告警。
        setup::write_security_baseline(&data_dir, "127.0.0.1").unwrap();
        password::write_password_file(&layout.password_file, "TestPwd-1_2.3~xxxx").unwrap();
        state::write(&layout.state_file, &state::RuntimeState::default()).unwrap();

        let doc = build_doctor_json_with_fs(&data_dir, None);
        assert!(doc.initialized);
        assert!(doc.install_dir_complete);
        assert!(doc.control_data_readable);
        assert_eq!(doc.cluster_state.as_deref(), Some("shut down"));
        assert_eq!(doc.data_checksums, Some(false));
        assert_eq!(doc.hba_matches_template, Some(true));
        assert!(doc.managed_block_drift.is_empty());
        assert!(doc.password_file_present);
        assert!(doc.password_file_perms_ok);
        assert!(!doc.postgres_alive);
        assert!(!doc.stale_postmaster_pid);
        assert_eq!(doc.state_file, "ok");
        assert_eq!(doc.runtime_status.as_deref(), Some("stopped"));

        // 健康结论：除机器相关的 disk_low（卷剩余空间）外，不得有任何 issue。
        const ENV_DEPENDENT_CODES: [&str; 1] = ["disk_low"];
        let env_dependent: BTreeSet<&str> = ENV_DEPENDENT_CODES.into_iter().collect();
        let unexpected: Vec<&str> = doc
            .issues
            .iter()
            .filter(|i| !env_dependent.contains(i.code))
            .map(|i| i.code)
            .collect();
        assert!(
            unexpected.is_empty(),
            "健康 cluster 不应产生诊断 issues，实际: {unexpected:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // ---- P3-Rust-Coverage-D38: PG-starting 成功路径测试 ----

    /// PG-starting 测试串行化锁：避免端口/锁/PGDATA 冲突。
    static PG_TEST_MUTEX: std::sync::Mutex<()> = std::sync::Mutex::new(());

    /// 设置真实 PG 实例所需的目录结构与 binaries：
    /// ensure_binaries + write_password_file + run_initdb + write_security_baseline。
    /// 返回 (layout, password, dir) — dir 用于测试后清理。
    async fn setup_pg_layout(test_name: &str) -> (Layout, String, PathBuf) {
        setup_pg_layout_with(test_name, DEFAULT_USERNAME).await
    }

    /// 同 `setup_pg_layout`，但可指定 initdb 超级用户名（M23：自定义用户名 cluster）。
    async fn setup_pg_layout_with(test_name: &str, username: &str) -> (Layout, String, PathBuf) {
        let dir = unique_tmp(test_name);
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let password = "TestPwd-1_2.3~xxxx".to_string();

        setup::ensure_binaries(&layout, &|_| {}).await.unwrap();
        password::write_password_file(&layout.password_file, &password).unwrap();
        setup::run_initdb(&layout, username, &password)
            .await
            .unwrap();
        setup::write_security_baseline(&data_dir, LISTEN_LOCAL).unwrap();

        (layout, password, dir)
    }

    /// `dump` 在线路径（PG 运行中）：TempInstance::start → dump 检测在线 → run_pg_dump → 原子改名。
    /// 覆盖 TempInstance::start/stop、dump 在线分支、run_pg_dump、结果处理。
    /// `await_holding_lock`：PG_TEST_MUTEX 是测试串行化锁，非生产代码，持有锁 await 不会死锁。
    #[tokio::test]
    #[allow(clippy::await_holding_lock)]
    async fn dump_succeeds_with_running_instance() {
        let _guard = PG_TEST_MUTEX.lock().unwrap();
        let (layout, password, dir) = setup_pg_layout("dump-online").await;

        let instance = TempInstance::start(layout.clone(), DEFAULT_USERNAME, &password)
            .await
            .expect("TempInstance start failed");
        // run_pg_dump 连接 `qtrading` 库，必须在 dump 前创建（run.rs ensure_database 等价）
        pgbin::psql(
            &instance.layout.install_dir,
            LISTEN_LOCAL,
            instance.port,
            DEFAULT_USERNAME,
            "postgres",
            &password,
            "CREATE DATABASE qtrading;",
            // 与生产 restore 路径（`Duration::from_secs(30)`）对齐，避免 CI 慢机上的 10s 超时 flaky
            Duration::from_secs(30),
        )
        .await
        .expect("CREATE DATABASE qtrading failed");

        let dump_path = layout.data_dir.parent().unwrap().join("test.dump");
        let args = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: dump_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let result = dump(args).await;
        let hash_after_first = if dump_path.exists() {
            Some(sha256_file(&dump_path))
        } else {
            None
        };

        // D16-F06: 同一输出再次 dump → 明确拒绝，已成功备份的 hash 保持不变
        let second_args = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: dump_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let second = dump(second_args).await;

        // D16-F06: 两个在线 dump 并发写同一新输出 → 输出级锁使一方明确拒绝
        let concurrent_path = layout.data_dir.parent().unwrap().join("concurrent.dump");
        let concurrent_a = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: concurrent_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let concurrent_b = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: concurrent_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let (concurrent_first, concurrent_second) =
            tokio::join!(dump(concurrent_a), dump(concurrent_b));
        let results = [concurrent_first, concurrent_second];
        let ok_count = results.iter().filter(|r| r.is_ok()).count();
        let rejected_count = results
            .iter()
            .filter(|r| r.as_ref().err() == Some(&exit_codes::DUMP_RESTORE_FAILED))
            .count();
        let concurrent_hash = if concurrent_path.exists() {
            Some(sha256_file(&concurrent_path))
        } else {
            None
        };

        // D16-F06: 不同输出路径使用独立输出锁，两个在线 dump 可真正并行成功
        let parallel_a_path = layout.data_dir.parent().unwrap().join("parallel-a.dump");
        let parallel_b_path = layout.data_dir.parent().unwrap().join("parallel-b.dump");
        let parallel_a = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: parallel_a_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let parallel_b = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: parallel_b_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let (parallel_a_result, parallel_b_result) =
            tokio::join!(dump(parallel_a), dump(parallel_b));

        // D16-F06: 失败的任务只清理自己的唯一临时文件，不删除其他任务的 partial
        let failure_dir = dir.join("failure-case");
        std::fs::create_dir_all(&failure_dir).unwrap();
        let failure_output = failure_dir.join("fail.dump");
        let foreign_partial = sibling_with_suffix(&failure_output, ".partial");
        std::fs::write(&foreign_partial, b"foreign partial").unwrap();
        let failure_args = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: failure_output.clone(),
            database: "no_such_database".to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let failure_result = dump(failure_args).await;

        instance
            .stop()
            .await
            .expect("temp instance stop must be proven");

        assert!(result.is_ok(), "dump should succeed: {:?}", result.err());
        assert!(
            dump_path.exists(),
            "dump file should exist at {dump_path:?}"
        );
        assert_eq!(second, Err(exit_codes::DUMP_RESTORE_FAILED));
        assert_eq!(
            hash_after_first.as_ref().map(|_| sha256_file(&dump_path)),
            hash_after_first,
            "成功备份在返回后不得被并发任务改写"
        );
        assert_eq!(ok_count, 1, "并发同目标 dump 应恰好一方成功: {results:?}");
        assert_eq!(rejected_count, 1, "另一方应明确拒绝（exit 30）");
        assert!(concurrent_path.exists(), "成功方的最终备份应存在");
        assert_eq!(
            concurrent_hash
                .as_ref()
                .map(|_| sha256_file(&concurrent_path)),
            concurrent_hash,
            "并发完成后成功文件 hash 不得变化"
        );
        assert!(parallel_a_result.is_ok(), "不同输出的 dump A 应并行成功");
        assert!(parallel_b_result.is_ok(), "不同输出的 dump B 应并行成功");
        assert!(parallel_a_path.exists() && parallel_b_path.exists());
        assert_eq!(
            failure_result,
            Err(exit_codes::DUMP_RESTORE_FAILED),
            "连接不存在的库应失败"
        );
        assert_eq!(
            std::fs::read(&foreign_partial).unwrap(),
            b"foreign partial",
            "失败任务不得删除其他任务的 partial"
        );
        let remaining_partials: Vec<_> = std::fs::read_dir(&failure_dir)
            .unwrap()
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().ends_with(".partial"))
            .map(|e| e.file_name())
            .collect();
        assert_eq!(
            remaining_partials,
            vec![foreign_partial.file_name().unwrap().to_os_string()],
            "失败任务应只清理自己的唯一临时文件"
        );
        assert!(
            std::fs::read_dir(layout.data_dir.parent().unwrap())
                .unwrap()
                .flatten()
                .all(|e| !e.file_name().to_string_lossy().ends_with(".partial")),
            "成功/拒绝路径均不得残留 .partial"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `restore` 成功路径（target_data_dir 模式，不交换目录）：
    /// 启动 PG → dump → 停止 → restore 到独立应用布局 `<root>/postgres/16/data`
    /// → 验证 target 含 PG_VERSION、目标 runtime 已写入同一密码、源凭据未被改动。
    /// 覆盖 D16-F05 的目标布局规划/加锁/凭据写入与 restore_via_instance。
    /// `await_holding_lock`：PG_TEST_MUTEX 是测试串行化锁，非生产代码，持有锁 await 不会死锁。
    #[tokio::test]
    #[allow(clippy::await_holding_lock)]
    async fn restore_succeeds_with_target_data_dir() {
        let _guard = PG_TEST_MUTEX.lock().unwrap();
        let (layout, password, dir) = setup_pg_layout("restore-target").await;
        let source_password_before = std::fs::read(&layout.password_file).unwrap();

        // 1. 启动 PG 并 dump（在线路径，不占锁）
        let instance = TempInstance::start(layout.clone(), DEFAULT_USERNAME, &password)
            .await
            .expect("TempInstance start failed");
        // dump 需要连接 qtrading 库，先创建
        pgbin::psql(
            &instance.layout.install_dir,
            LISTEN_LOCAL,
            instance.port,
            DEFAULT_USERNAME,
            "postgres",
            &password,
            "CREATE DATABASE qtrading;",
            // 与生产 restore 路径（`Duration::from_secs(30)`）对齐，避免 CI 慢机上的 10s 超时 flaky
            Duration::from_secs(30),
        )
        .await
        .expect("CREATE DATABASE qtrading failed");
        let dump_path = layout.data_dir.parent().unwrap().join("test.dump");
        let dump_args = cli::DumpArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            output: dump_path.clone(),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let dump_result = dump(dump_args).await;
        instance
            .stop()
            .await
            .expect("temp instance stop must be proven");
        assert!(dump_result.is_ok(), "dump should succeed first");
        assert!(dump_path.exists(), "dump file should exist");

        // 2. restore 到独立应用布局（do_swap=false，不交换目录；runtime 与源不同）
        let target = dir.join("second/postgres/16/data");
        let restore_args = cli::RestoreArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            input: dump_path.clone(),
            target_data_dir: Some(target.clone()),
            database: DEFAULT_DATABASE.to_string(),
            username: DEFAULT_USERNAME.to_string(),
        };
        let restore_result = restore(restore_args).await;

        assert!(
            restore_result.is_ok(),
            "restore should succeed: {:?}",
            restore_result.err()
        );
        assert!(
            target.join("PG_VERSION").exists(),
            "target should be initialized"
        );

        // 3. D16-F05：目标布局必须能独立启动 —— runtime/password 存在且为同一密码
        let target_layout = Layout::from_data_dir(&target, None, None, None);
        assert_eq!(
            password::read_password_file(&target_layout.password_file).as_deref(),
            Some(password.as_str()),
            "目标 runtime 必须写入同一密码"
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&target_layout.password_file)
                .unwrap()
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o600, "目标密码文件权限必须为 0600");
        }

        // 4. 源凭据保持原样（不得被改写/重新加密）
        assert_eq!(
            std::fs::read(&layout.password_file).unwrap(),
            source_password_before,
            "源密码文件不得被修改"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `reset_password` 成功路径：
    /// 启动 PG → 停止 → reset_password → 验证 password file 内容变更。
    /// 覆盖 reset_password 完整成功路径（trust HBA → TempInstance → ALTER USER → 重写 HBA）。
    /// `await_holding_lock`：PG_TEST_MUTEX 是测试串行化锁，非生产代码，持有锁 await 不会死锁。
    #[tokio::test]
    #[allow(clippy::await_holding_lock)]
    async fn reset_password_succeeds_with_pg_instance() {
        let _guard = PG_TEST_MUTEX.lock().unwrap();
        let (layout, password, dir) = setup_pg_layout("resetpw-ok").await;

        // 读取旧密码（F5：Windows 加密文件经 read_password_file 解密为明文）
        let old_pwd = password::read_password_file(&layout.password_file)
            .expect("old password should be readable");

        // 启动并停止 PG（确保 PGDATA 可用，lock 可获取）
        let instance = TempInstance::start(layout.clone(), DEFAULT_USERNAME, &password)
            .await
            .expect("TempInstance start failed");
        instance
            .stop()
            .await
            .expect("temp instance stop must be proven");

        // 调用 reset_password
        let args = reset_password_args(layout.data_dir.clone());
        let result = reset_password(args).await;

        assert!(
            result.is_ok(),
            "reset_password should succeed: {:?}",
            result.err()
        );

        // 验证密码已变更（F5：经 read_password_file 解密，取明文比较）
        let new_pwd = password::read_password_file(&layout.password_file)
            .expect("new password should be readable");
        assert_ne!(new_pwd, old_pwd, "password should be rotated");
        assert!(!new_pwd.is_empty(), "new password should not be empty");

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `reset_password` 成功路径（自定义超级用户名，M23）：
    /// initdb 以 `qtrading` 为超级用户建 cluster → `reset-password --username qtrading`
    /// → 密码轮换。若仍硬编码 postgres（角色不存在），临时实例健康检查失败 exit 12。
    /// `await_holding_lock`：PG_TEST_MUTEX 是测试串行化锁，非生产代码，持有锁 await 不会死锁。
    #[tokio::test]
    #[allow(clippy::await_holding_lock)]
    async fn reset_password_succeeds_with_custom_username() {
        let _guard = PG_TEST_MUTEX.lock().unwrap();
        const CUSTOM_USER: &str = "qtrading";
        let (layout, _password, dir) = setup_pg_layout_with("resetpw-custom", CUSTOM_USER).await;

        let old_pwd = password::read_password_file(&layout.password_file)
            .expect("old password should be readable");

        let args = cli::ResetPasswordArgs {
            data_dir: layout.data_dir.clone(),
            install_dir: None,
            username: CUSTOM_USER.to_string(),
        };
        let result = reset_password(args).await;
        assert!(
            result.is_ok(),
            "reset_password --username {CUSTOM_USER} should succeed: {:?}",
            result.err()
        );

        let new_pwd = password::read_password_file(&layout.password_file)
            .expect("new password should be readable");
        assert_ne!(
            new_pwd, old_pwd,
            "password should be rotated for custom superuser"
        );
        assert!(!new_pwd.is_empty(), "new password should not be empty");

        let _ = std::fs::remove_dir_all(&dir);
    }
}
