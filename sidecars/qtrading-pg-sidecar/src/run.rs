//! `run` supervisor（pg_plan §7.2/§7.3）：常驻进程，stdout 第 1 行 ready JSON（§6.2）。
//!
//! 流程：维护锁 → preflight → binaries setup → initdb 守卫 → 密码 → initdb(Fresh) →
//! 安全基线 → stale pid 清理 → 启动（端口重试 ≤3）→ 健康检查 → create database →
//! runtime state(running) → ready JSON → 监督（父进程/postgres/磁盘）→ 分级停止。
//!
//! stdout 协议：ready JSON 前禁止任何 stdout 写入；运行期仅 warning/exit 事件 JSON-lines。

use crate::exit_codes;
use crate::lockfile::{AcquireError, MaintenanceLock};
use crate::password;
use crate::paths::Layout;
use crate::pgbin::{self, StopMode};
use crate::preflight;
use crate::process_identity;
use crate::protocol::{self, EventJson, ReadyJson};
use crate::setup::{self, DataDirState};
use crate::state::{self};
use crate::{cli, logging};
use postgresql_embedded::{PostgreSQL, Settings, SettingsBuilder};
use std::mem::ManuallyDrop;
use std::net::TcpListener;
use std::path::Path;
use std::time::Duration;

const MAX_PORT_ATTEMPTS: u8 = 3;

/// 启动后建立可验证集群身份的轮询预算：`postmaster.pid` 与 OS 进程证据在启动瞬间
/// 可能尚未就绪，超出预算即视为「无法证明归属」，绝不在无身份时进入监督（D02-09）。
const IDENTITY_ESTABLISH_TIMEOUT: Duration = Duration::from_secs(5);
/// 身份建立轮询间隔。
const IDENTITY_ESTABLISH_INTERVAL: Duration = Duration::from_millis(100);
/// 身份无法建立时的退出码：与 [`pgbin::graded_stop`] 的 `NoIdentity` 同码
/// （「实例已启动但无法安全停止」），保持 Python 侧 exit 20 的用户可见契约不变。
const IDENTITY_UNAVAILABLE_EXIT: u8 = exit_codes::STOP_FAILED;

pub(crate) fn pick_free_port(listen: &str) -> std::io::Result<u16> {
    let listener = TcpListener::bind((listen, 0))?;
    listener.local_addr().map(|a| a.port())
}

/// 受管 postgres 句柄：统一禁用 `postgresql_embedded::PostgreSQL` 的隐式 Drop。
///
/// 上游 `impl Drop for PostgreSQL`（crate 0.22）只检查 `data_dir/postmaster.pid` 是否存在，
/// 存在即无条件执行 `pg_ctl stop -m fast -w`，不做任何集群身份校验。于是当 pid 文件残留/
/// 被换成复用 PID（无关进程），或 `pgbin::graded_stop` 因身份失配按设计拒绝发信号时，
/// 作用域结束/显式 drop 仍会绕过 `ClusterIdentity` 向该 PID 发终止信号。
///
/// 因此所有实例句柄都以本类型持有：内部 `ManuallyDrop` 保证永不触发上游 Drop，停止的
/// 唯一路径是带身份校验的 [`pgbin::graded_stop`]。有意不提供 `into_inner`——把裸
/// `PostgreSQL` 交回调用方即重新打开该缺口。
///
/// 代价：`Settings` 随实例有意泄漏（每进程至多数个，随进程退出回收），以换取「绝无隐式
/// 信号」这一安全不变量。取消（future 被 drop）时实例可能残留，由下次 `run` 的活实例
/// 守卫或 `stop` 命令带身份清理，绝不隐式终止。
pub(crate) struct ManagedPg {
    inner: ManuallyDrop<PostgreSQL>,
}

impl ManagedPg {
    pub(crate) fn new(pg: PostgreSQL) -> Self {
        Self {
            inner: ManuallyDrop::new(pg),
        }
    }

    /// 启动实例（转发上游 `start`）。
    pub(crate) async fn start(&mut self) -> postgresql_embedded::Result<()> {
        self.inner.start().await
    }

    /// 仅解压/安装（转发上游 `setup`；`ensure_binaries` 使用）。
    pub(crate) async fn setup(&mut self) -> postgresql_embedded::Result<()> {
        self.inner.setup().await
    }

    /// 读取上游 settings（`setup` 后 `installation_dir` 可能被重写）。
    pub(crate) fn settings(&self) -> &Settings {
        self.inner.settings()
    }
}

/// crate 实例构造（run 与维护命令共用）：fsync 兜底（AI-21）+ trust_installation_dir
/// （install dir 已由 ensure_binaries 原子就绪；禁止 crate 再拼 `<dir>/<version>` 子目录）。
pub(crate) fn build_postgresql(
    layout: &Layout,
    listen: &str,
    username: &str,
    password: &str,
    port: u16,
) -> ManagedPg {
    let mut configuration = std::collections::HashMap::new();
    configuration.insert("fsync".to_string(), "on".to_string());
    let settings = SettingsBuilder::new()
        .installation_dir(layout.install_dir.clone())
        .data_dir(layout.data_dir.clone())
        .password_file(layout.password_file.clone())
        .host(listen.to_string())
        .port(port)
        .username(username.to_string())
        .password(password.to_string())
        .configuration(configuration)
        .timeout(Some(Duration::from_secs(300))) // Spike 实测：crate 默认超时在 Windows 首次启动不足
        .trust_installation_dir(true)
        .temporary(false)
        .build();
    ManagedPg::new(PostgreSQL::new(settings))
}

/// sidecar 运行期 UTC 时间戳（marker/state 用）。Howard Hinnant civil-from-days，与 build.rs 同款。
pub fn utc_now_iso8601() -> String {
    let epoch_secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let days = (epoch_secs / 86_400) as i64;
    let secs_of_day = epoch_secs % 86_400;
    let (h, m, s) = (
        secs_of_day / 3600,
        (secs_of_day % 3600) / 60,
        secs_of_day % 60,
    );
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let mo = if mp < 10 { mp + 3 } else { mp - 9 };
    let yr = if mo <= 2 { y + 1 } else { y };
    format!("{yr:04}-{mo:02}-{d:02}T{h:02}:{m:02}:{s:02}Z")
}

pub async fn run(args: cli::RunArgs) -> Result<(), u8> {
    // --listen 写入 postgresql.conf 受管块的单引号字面量，非法值可注入额外配置行。
    if !setup::listen_value_is_safe(&args.listen) {
        eprintln!(
            "[sidecar] --listen 非法（不得为空或含引号/反斜杠/控制字符，长度 ≤ 255）: {:?}",
            args.listen
        );
        return Err(exit_codes::ARGUMENT_ERROR);
    }
    let layout = Layout::from_data_dir(
        &args.data_dir,
        args.install_dir.as_deref(),
        args.password_file.as_deref(),
        args.log_file.as_deref(),
    );
    // D16-F01：进入锁/日志/preflight/清理前校验路径关系，禁止 install dir 与
    // PGDATA/runtime/password/log 重叠（含符号链接/junction/大小写别名）。
    if let Err(conflict) = layout.validate() {
        eprintln!("[sidecar] 路径配置冲突：{conflict}");
        return Err(exit_codes::ARGUMENT_ERROR);
    }
    // 标识符契约：新建集群（无 PG_VERSION）前置校验库名/超级用户名，保证后续
    // dump/restore/reset-password 的维护命令白名单一致；既有集群一律放行，
    // 避免存量非标名称被一刀切拒绝启动（数据仍可用，doctor 提示迁移路径）。
    validate_cluster_identifiers(&layout, &args.database, &args.username)?;
    logging::init(Some(&layout.sidecar_log));
    tracing::info!(
        "sidecar run starting, data_dir={}",
        layout.data_dir.display()
    );

    // 1. 维护锁（§13.3/§13.7.1：冲突 = 已有实例/维护进程占用）
    let _lock = match MaintenanceLock::try_acquire(&layout.lock_file) {
        Ok(l) => l,
        Err(AcquireError::Conflict) => {
            eprintln!(
                "[sidecar] 维护锁冲突：qTrading 或另一维护进程正在使用 {}；请勿重复启动",
                layout.data_dir.display()
            );
            return Err(exit_codes::LOCK_CONFLICT);
        }
        Err(AcquireError::Io(e)) => {
            eprintln!(
                "[sidecar] 维护锁获取失败 {}: {e}",
                layout.lock_file.display()
            );
            return Err(exit_codes::LOCK_CONFLICT);
        }
    };

    // 2. preflight 资源预检（§7.2，exit 15）
    if let Err(f) = preflight::run(&layout) {
        eprintln!("[sidecar] preflight [{}] {f}", f.check_name());
        return Err(exit_codes::PREFLIGHT_FAILED);
    }

    // 3. bundled binaries 原子 setup（§16.2，exit 10）
    setup::ensure_binaries(&layout, &|msg| tracing::info!("{msg}")).await?;

    // 4. initdb 红线守卫（§7.2 AI-16，exit 40）
    let dir_state = setup::guard_data_dir(&layout.data_dir)?;

    // 5. 密码（§7.4：Fresh 生成/复用；Existing 缺失 → exit 16，§13.7.8/§13.7.46）
    let password = match password::read_password_file(&layout.password_file) {
        Some(p) => p,
        None => match dir_state {
            DataDirState::Fresh => {
                let p = password::generate_password();
                password::write_password_file(&layout.password_file, &p).map_err(|e| {
                    eprintln!(
                        "[sidecar] password file 写入失败 {}: {e}",
                        layout.password_file.display()
                    );
                    exit_codes::PASSWORD_FAILED
                })?;
                p
            }
            DataDirState::Existing => {
                eprintln!(
                    "[sidecar] 密码文件缺失但 PGDATA 已存在（{}）：无法认证。\
                     若密码丢失请先走 reset-password 流程，禁止自动重置（§13.7.8）。",
                    layout.data_dir.display()
                );
                return Err(exit_codes::PASSWORD_FAILED);
            }
        },
    };
    logging::register_secret(&password);

    // 6. Fresh → initdb（exit 11）；安全基线幂等写入（Fresh/Existing 均执行，§13.7.33 漂移自修复）
    if dir_state == DataDirState::Fresh {
        tracing::info!("initdb --data-checksums initializing cluster");
        setup::run_initdb(&layout, &args.username, &password).await?;
    }
    if let Err(e) = setup::write_security_baseline(&layout.data_dir, &args.listen) {
        eprintln!("[sidecar] 安全基线写入失败: {e}");
        return Err(exit_codes::START_FAILED);
    }

    // 7. stale postmaster.pid 处理（§7.2）；活实例占用 PGDATA → exit 50
    if let Some(info) = pgbin::read_postmaster_pid(&layout.data_dir) {
        if pgbin::process_alive(info.pid) {
            eprintln!(
                "[sidecar] PostgreSQL 已运行于该 PGDATA (pid {})，禁止双实例启动。\n\
                 这通常是上次 sidecar 异常退出（崩溃/被 kill）后残留的 postgres 进程。\n\
                 请先执行 `qtrading-pg-sidecar stop --data-dir {}` 清理残留进程，再重试 run。",
                info.pid,
                layout.data_dir.display()
            );
            return Err(exit_codes::LOCK_CONFLICT);
        }
        tracing::warn!("stale postmaster.pid (pid {}) removed", info.pid);
        let _ = std::fs::remove_file(layout.data_dir.join("postmaster.pid"));
    }

    // 8. 启动（端口冲突重试 ≤3；crash recovery → exit 40；其余 exit 12）
    let (_instance, port) = start_with_retry(&layout, &args, &password).await?;
    // 句柄为 ManagedPg：离开作用域**不会**触发任何隐式 pg_ctl stop；本函数的停止唯一
    // 路径是第 14 步（及失败路径的 stop_after_failed_start）的 graded_stop。句柄绑定
    // 仅表示持有已启动实例的所有权。
    // 8.5 建立可验证集群身份（D02-09）：监督与分级停止都必须以身份为前提，建立失败即
    // 拒绝进入监督——绝不带着「失明的 PID」监督（否则关停必返 NoIdentity 并留下孤儿）。
    let pg_identity = establish_identity_or_refuse(&layout, IDENTITY_ESTABLISH_TIMEOUT).await?;
    let pg_pid = Some(pg_identity.pid);

    // 9. 健康检查（§7.5，exit 13；28P01 认证失败 → exit 16）。失败须清理已启动的 postgres。
    tracing::info!("running health check on {}:{}", args.listen, port);
    if let Err(code) = health_check(&layout, &args, &password, port).await {
        stop_after_failed_start(&layout, "health check failed").await;
        return Err(code);
    }
    tracing::info!("health check passed");

    // 9.5 kill fallback 后额外系统目录完整性检查（§7.3 / MAJ-1）
    // 上次 stop_mode=kill_fallback 时，crash recovery 可能掩盖数据页损坏；
    // 追加 pg_catalog 系统目录查询，任一失败或返回 0 → exit 13。
    {
        let prev_stop_mode = state::read(&layout.state_file)
            .and_then(|s| s.last_stop_mode)
            .unwrap_or_default();
        if prev_stop_mode == "kill_fallback" {
            tracing::warn!("上次停止模式为 kill_fallback，执行系统目录完整性检查（§7.3 / MAJ-1）");
            if let Err(code) = post_kill_fallback_check(&layout, &args, &password, port).await {
                stop_after_failed_start(&layout, "post kill_fallback check failed").await;
                return Err(code);
            }
            tracing::info!("系统目录完整性检查通过");
        }
    }

    // 10. create database（exit 14/16）
    tracing::info!("ensuring database '{}' exists", args.database);
    if let Err(code) = ensure_database(&layout, &args, &password, port).await {
        stop_after_failed_start(&layout, "create database failed").await;
        return Err(code);
    }
    tracing::info!("database '{}' ready", args.database);

    // 11. runtime state → running（继承 kill_fallback_count 历史，§13.7.48）
    {
        let mut st = state::read(&layout.state_file).unwrap_or_default();
        st.status = "running".to_string();
        st.postgres_version = Some(setup::bundled_pg_version().to_string());
        st.port = Some(port);
        st.postgres_pid = pg_pid;
        st.sidecar_pid = Some(std::process::id());
        st.started_at_utc = Some(utc_now_iso8601());
        st.last_start_error = None;
        st.data_checksums = pgbin::read_control_data(&layout.install_dir, &layout.data_dir)
            .map(|c| c.data_checksums);
        if let Err(e) = state::write(&layout.state_file, &st) {
            tracing::warn!("runtime state write failed: {e}");
        }
    }

    // 12. ready JSON：stdout 第一行且此前无任何 stdout 写入（§6.2）
    let ready = ReadyJson::new(
        setup::bundled_pg_version().to_string(),
        args.listen.clone(),
        port,
        args.database.clone(),
        args.username.clone(),
        layout.data_dir.to_string_lossy().replace('\\', "/"),
        pg_pid,
    );
    if protocol::print_json_line(&ready).is_err() {
        // stdout 管道已坏（父进程死亡）→ 无监督对象，停止 postgres 后退出
        stop_after_failed_start(&layout, "stdout pipe broken before ready").await;
        return Err(exit_codes::HEALTH_CHECK_FAILED);
    }
    tracing::info!(
        "ready on {}:{} (postgres pid {:?})",
        args.listen,
        port,
        pg_pid
    );

    // 13. 监督循环 → 结束原因
    let end = supervise(&layout, &args, &pg_identity).await;

    // 14. 分级停止（§7.3）+ state 收尾 + exit 事件（身份已建立，停止全程复核归属）
    let stop_outcome =
        pgbin::graded_stop(&layout.install_dir, &layout.data_dir, Some(&pg_identity)).await;
    {
        let mut st = state::read(&layout.state_file).unwrap_or_default();
        st.status = match &end {
            SuperviseEnd::PostgresDied => "failed".to_string(),
            SuperviseEnd::Shutdown(_) => if stop_outcome.stopped {
                "stopped"
            } else {
                "failed"
            }
            .to_string(),
        };
        if matches!(end, SuperviseEnd::PostgresDied) {
            st.last_start_error =
                Some("postgres process died unexpectedly during supervision".to_string());
        }
        if let Some(mode) = stop_outcome.mode {
            st.last_stop_mode = Some(mode.as_str().to_string());
            if mode == StopMode::KillFallback {
                st.kill_fallback_count += 1; // §13.7.48 异常终止累计
            } else if stop_outcome.stopped {
                st.kill_fallback_count = 0;
            }
        }
        st.postgres_pid = None;
        if let Err(e) = state::write(&layout.state_file, &st) {
            tracing::warn!("runtime state write failed: {e}");
        }
    }

    match end {
        SuperviseEnd::PostgresDied => {
            emit_event(EventJson::exit("postgres_died", exit_codes::POSTGRES_DIED));
            Err(exit_codes::POSTGRES_DIED)
        }
        SuperviseEnd::Shutdown(reason) => {
            if !stop_outcome.stopped {
                let why = stop_outcome
                    .failure
                    .as_ref()
                    .map_or_else(String::new, |f| f.to_string());
                eprintln!(
                    "[sidecar] postgres 未能停止（{why}）；不报告停止成功，请人工确认残留 postgres"
                );
                emit_event(EventJson::exit("stop_failed", exit_codes::STOP_FAILED));
                return Err(exit_codes::STOP_FAILED);
            }
            emit_event(EventJson::exit(reason, 0));
            Ok(())
        }
    }
}

enum SuperviseEnd {
    /// 父进程消失/信号 → graceful stop，exit 0
    Shutdown(&'static str),
    /// postgres 意外退出（不自动重启，§6.3）→ exit 60
    PostgresDied,
}

/// 监督期单次存活判定（pg_tick）。
///
/// `PID 存在` 不等于 `本 PGDATA 的 postmaster 仍存在`：PID 复用与陈旧 pid 文件都会
/// 让裸存活探测误判（D02-09）。判定因此基于 [`process_identity::verify_cluster_identity`]，
/// 并把「已退出」与「无法证明归属」严格区分开。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PgLiveness {
    /// 身份复核通过：仍是同一 postmaster。
    Alive,
    /// OS 层确认进程已不存在（含僵尸）。
    Died,
    /// 既无法确认存活也无法确认退出：继续监督但绝不发信号。
    Unverifiable,
}

fn classify_pg_liveness(result: Result<(), process_identity::IdentityError>) -> PgLiveness {
    match result {
        Ok(()) => PgLiveness::Alive,
        Err(e) if e.is_not_running() => PgLiveness::Died,
        Err(_) => PgLiveness::Unverifiable,
    }
}

/// 监督循环：父进程检测（stdin EOF 主用，--parent-pid 轮询辅助）+ postgres 存活 + 磁盘低水位告警。
///
/// postgres 存活判定使用启动期建立并复核过的 [`process_identity::ClusterIdentity`]，
/// 不再对裸 PID 做存活探测（D02-09）。
async fn supervise(
    layout: &Layout,
    args: &cli::RunArgs,
    pg_identity: &process_identity::ClusterIdentity,
) -> SuperviseEnd {
    use tokio::io::AsyncReadExt;

    // 父进程死亡 → stdin pipe 关闭 → 读到 EOF。读到数据忽略（协议未定输入）。
    let stdin_eof = async {
        let mut stdin = tokio::io::stdin();
        let mut buf = [0u8; 256];
        loop {
            match stdin.read(&mut buf).await {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
        }
    };
    tokio::pin!(stdin_eof);

    let sigterm = async {
        #[cfg(unix)]
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut s) => {
                s.recv().await;
            }
            Err(_) => std::future::pending::<()>().await,
        }
        #[cfg(not(unix))]
        std::future::pending::<()>().await
    };
    tokio::pin!(sigterm);

    let mut parent_tick = tokio::time::interval(Duration::from_millis(500));
    let mut pg_tick = tokio::time::interval(Duration::from_secs(1));
    let mut disk_tick = tokio::time::interval(Duration::from_secs(30));
    let mut identity_unverified = false;

    loop {
        tokio::select! {
            _ = &mut stdin_eof => {
                tracing::info!("parent pipe EOF (parent gone); graceful stop");
                return SuperviseEnd::Shutdown("parent_gone");
            }
            _ = tokio::signal::ctrl_c() => {
                tracing::info!("ctrl-c received; graceful stop");
                return SuperviseEnd::Shutdown("signal");
            }
            _ = &mut sigterm => {
                tracing::info!("SIGTERM received; graceful stop");
                return SuperviseEnd::Shutdown("signal");
            }
            _ = parent_tick.tick(), if args.parent_pid.is_some() => {
                if let Some(ppid) = args.parent_pid {
                    if !pgbin::process_alive(ppid) {
                        tracing::info!("parent pid {ppid} gone; graceful stop");
                        return SuperviseEnd::Shutdown("parent_gone");
                    }
                }
            }
            _ = pg_tick.tick() => {
                match classify_pg_liveness(process_identity::verify_cluster_identity(pg_identity)) {
                    PgLiveness::Alive => identity_unverified = false,
                    PgLiveness::Died => {
                        tracing::error!(
                            "postgres pid {} died unexpectedly (identity verified)",
                            pg_identity.pid
                        );
                        return SuperviseEnd::PostgresDied;
                    }
                    PgLiveness::Unverifiable => {
                        // 归属无法证明 ≠ 已退出：继续监督，但绝不发信号（关停阶段同样复核）；
                        // 只记一次，避免每秒刷屏。
                        if !identity_unverified {
                            tracing::error!(
                                "postgres pid {} identity unverifiable; supervising without any signal until identity is provable again",
                                pg_identity.pid
                            );
                            identity_unverified = true;
                        }
                    }
                }
            }
            _ = disk_tick.tick() => {
                if let Some(free) = preflight::free_space(&layout.data_dir) {
                    if free < preflight::RUNTIME_WARN_FREE_BYTES {
                        emit_event(EventJson::warning(
                            "disk_low",
                            format!("数据卷剩余空间 {}MB < 100MB，请尽快清理或备份（§13.7.5）", free / (1024 * 1024)),
                        ));
                    }
                }
            }
        }
    }
}

fn emit_event(mut event: EventJson) {
    event.message = logging::sanitize(&event.message);
    if let Err(e) = protocol::print_json_line(&event) {
        tracing::warn!("stdout event write failed: {e}");
    }
}

async fn start_with_retry(
    layout: &Layout,
    args: &cli::RunArgs,
    password: &str,
) -> Result<(ManagedPg, u16), u8> {
    let mut attempt = 0u8;
    loop {
        attempt += 1;
        let port = if args.port == 0 {
            pick_free_port(&args.listen).map_err(|e| {
                eprintln!("[sidecar] 随机端口分配失败: {e}");
                exit_codes::START_FAILED
            })?
        } else {
            args.port
        };
        // 清理历史 start.log，避免旧的端口冲突/recovery 特征干扰本次判定
        let _ = std::fs::remove_file(layout.data_dir.join("start.log"));

        let mut postgresql = build_postgresql(layout, &args.listen, &args.username, password, port);
        match postgresql.start().await {
            Ok(()) => {
                tracing::info!("postgres started on {}:{}", args.listen, port);
                return Ok((postgresql, port));
            }
            Err(e) => {
                // ManagedPg 不执行隐式停止：启动失败（如等待超时后 postgres 仍在 init）
                // 必须在这里按身份核验清理，且只有证明已停止才允许在同一 PGDATA 上重试。
                let stopped = stop_starting_instance(layout).await;
                if !stopped {
                    eprintln!(
                        "[sidecar] postgres start failed 且残留实例停止不可证明；\
                         禁止在同一 PGDATA 上重试或继续（避免叠加实例）：{}",
                        layout.data_dir.display()
                    );
                }
                if pgbin::start_log_indicates_recovery_failure(&layout.data_dir) {
                    eprintln!(
                        "[sidecar] crash recovery 失败（pg_control/WAL 损坏嫌疑，§13.7.36）：\
                         禁止自动 pg_resetwal；请运行 doctor 诊断并走恢复流程"
                    );
                    record_start_failure(layout, "crash recovery failed");
                    return Err(exit_codes::DATA_DIR_ABNORMAL);
                }
                if stopped
                    && pgbin::start_log_indicates_port_conflict(&layout.data_dir)
                    && args.port == 0
                    && attempt < MAX_PORT_ATTEMPTS
                {
                    tracing::warn!(
                        "port {port} 冲突，重新随机重试 ({attempt}/{MAX_PORT_ATTEMPTS})"
                    );
                    continue;
                }
                eprintln!("[sidecar] postgres start failed: {e}");
                record_start_failure(layout, &format!("start failed: {e}"));
                return Err(exit_codes::START_FAILED);
            }
        }
    }
}

/// 健康检查（§7.5）：select version() / current_database() / select 1。
async fn health_check(
    layout: &Layout,
    args: &cli::RunArgs,
    password: &str,
    port: u16,
) -> Result<(), u8> {
    for sql in ["select version()", "select current_database()", "select 1"] {
        pgbin::psql(
            &layout.install_dir,
            &args.listen,
            port,
            &args.username,
            "postgres",
            password,
            sql,
            Duration::from_secs(10),
        )
        .await
        .map_err(|e| {
            let msg = e.to_string();
            if msg.contains("28P01") || msg.contains("password authentication failed") {
                tracing::error!(
                    "认证失败（密码与 cluster 不匹配，§13.7.46）：\
                     改回原 data_dir、走 reset-password、或改用外置模式，三选一"
                );
                eprintln!(
                    "[sidecar] 认证失败（密码与 cluster 不匹配，§13.7.46）：\
                     改回原 data_dir、走 reset-password、或改用外置模式，三选一"
                );
                exit_codes::PASSWORD_FAILED
            } else {
                tracing::error!("health check failed ({sql}): {msg}");
                eprintln!("[sidecar] health check failed ({sql}): {msg}");
                exit_codes::HEALTH_CHECK_FAILED
            }
        })?;
    }
    Ok(())
}

/// kill fallback 后的系统目录完整性检查（§7.3 / MAJ-1）。
///
/// kill fallback (SIGQUIT) 导致 PostgreSQL 立即退出，crash recovery 重放 WAL
/// 可能让集群进入"in production"状态，但系统目录页损坏仍可能导致后续 SQL 失败。
/// 追加 pg_catalog 三张核心系统表存在性 + 非空检查：
/// - pg_database：数据库列表（至少含 postgres/template1）
/// - pg_namespace：命名空间（至少含 pg_catalog）
/// - pg_class：所有表/索引/视图元数据（至少含系统表本身）
///
/// 任一查询失败或返回 0 → exit 13（HEALTH_CHECK_FAILED）。
async fn post_kill_fallback_check(
    layout: &Layout,
    args: &cli::RunArgs,
    password: &str,
    port: u16,
) -> Result<(), u8> {
    // 使用 count(*) 而非存在性检查：count 返回数值，psql 输出可解析；
    // 0 行表示系统目录为空（极端损坏），同样视为失败。
    let checks: [(&str, &str); 3] = [
        ("pg_database", "select count(*) from pg_catalog.pg_database"),
        (
            "pg_namespace",
            "select count(*) from pg_catalog.pg_namespace",
        ),
        ("pg_class", "select count(*) from pg_catalog.pg_class"),
    ];
    for (name, sql) in checks {
        let out = pgbin::psql(
            &layout.install_dir,
            &args.listen,
            port,
            &args.username,
            "postgres",
            password,
            sql,
            Duration::from_secs(10),
        )
        .await
        .map_err(|e| {
            tracing::error!("kill fallback 后系统目录检查失败 ({name}): {e}（§7.3 / MAJ-1）");
            eprintln!("[sidecar] kill fallback 后系统目录检查失败 ({name}): {e}（§7.3 / MAJ-1）");
            exit_codes::HEALTH_CHECK_FAILED
        })?;
        // psql 输出形如 " count \n-------\n     N\n(1 row)"
        // 取输出中的数字部分（trim 后第一行非空数字）
        let count: i64 = out
            .lines()
            .map(|l| l.trim())
            .find(|l| !l.is_empty() && l.chars().all(|c| c.is_ascii_digit()))
            .and_then(|l| l.parse().ok())
            .unwrap_or(0);
        if count <= 0 {
            tracing::error!(
                "kill fallback 后系统目录 {name} 为空或损坏 (count={count})，\
                 禁止继续启动以免扩大损坏（§7.3 / MAJ-1）"
            );
            eprintln!(
                "[sidecar] kill fallback 后系统目录 {name} 为空或损坏 (count={count})，\
                 禁止继续启动以免扩大损坏（§7.3 / MAJ-1）"
            );
            return Err(exit_codes::HEALTH_CHECK_FAILED);
        }
        tracing::info!("系统目录 {name} count={count} OK");
    }
    Ok(())
}

/// SQL 字符串字面量（`standard_conforming_strings=on` 下仅需把 `'` 双写）。
fn sql_string_literal(value: &str) -> String {
    format!("'{}'", value.replace('\'', "''"))
}

/// SQL 标识符（双引号包裹，内部 `"` 双写）。`CREATE DATABASE` 的目标是标识符，
/// PostgreSQL 不接受绑定参数，只能按标识符规则转义。
fn sql_identifier(value: &str) -> String {
    format!("\"{}\"", value.replace('"', "\"\""))
}

/// 确保业务库存在（exit 14/16）。
///
/// 不走 `postgresql_embedded` 的 `database_exists/create_database`：crate 0.22 的
/// `get_pool()` 固定以 `BOOTSTRAP_SUPERUSER="postgres"` 连接（crate `postgresql.rs`），
/// 自定义 `--username` 的 cluster 上会因 role postgres 不存在而 28P01，导致启动失败。
/// 这里改为以 `--username` 直连 psql（与 initdb / 健康检查使用同一超级用户），
/// 默认 `postgres` 行为不变。
async fn ensure_database(
    layout: &Layout,
    args: &cli::RunArgs,
    password: &str,
    port: u16,
) -> Result<(), u8> {
    let classify = |e: pgbin::ToolError| -> u8 {
        let msg = e.to_string();
        if msg.contains("28P01") || msg.contains("password authentication failed") {
            tracing::error!("ensure_database auth failed: {msg}");
            eprintln!("[sidecar] auth failed: {msg}");
            exit_codes::PASSWORD_FAILED
        } else {
            tracing::error!("ensure_database failed: {msg}");
            eprintln!("[sidecar] create database failed: {msg}");
            exit_codes::CREATE_DATABASE_FAILED
        }
    };

    let exists_sql = format!(
        "select 1 from pg_database where datname = {}",
        sql_string_literal(&args.database)
    );
    let exists = pgbin::psql(
        &layout.install_dir,
        &args.listen,
        port,
        &args.username,
        "postgres",
        password,
        &exists_sql,
        Duration::from_secs(10),
    )
    .await
    .map_err(classify)?;
    if !exists.is_empty() {
        return Ok(());
    }
    let create_sql = format!("create database {}", sql_identifier(&args.database));
    pgbin::psql(
        &layout.install_dir,
        &args.listen,
        port,
        &args.username,
        "postgres",
        password,
        &create_sql,
        Duration::from_secs(30),
    )
    .await
    .map_err(classify)?;
    Ok(())
}

/// 新集群（`PG_VERSION` 不存在）前置校验库名/用户名标识符白名单。
///
/// 只有新建集群需要契约保证；既有集群可能由旧版 run 以非标名称创建（当时仅做
/// SQL 标识符转义），此时拒绝启动会锁死用户数据，故一律放行。
fn validate_cluster_identifiers(layout: &Layout, database: &str, username: &str) -> Result<(), u8> {
    if layout.data_dir.join("PG_VERSION").exists() {
        return Ok(());
    }
    crate::maint::validate_identifier(database, "数据库名")?;
    crate::maint::validate_identifier(username, "用户名")
}

/// 启动后阶段失败（健康检查/建库/stdout 断裂）的清理：仅经带身份校验的
/// [`pgbin::graded_stop`] 停止，停止结果不可证明时明确上报（绝不隐式发信号）。
/// 同时记录 start failure 到 state.json，供 doctor/用户排查（OBS-1）。
async fn stop_after_failed_start(layout: &Layout, err: &str) {
    if !stop_starting_instance(layout).await {
        tracing::error!("postgres stop after failed start not proven: {err}");
        eprintln!(
            "[sidecar] {err} 后 postgres 停止不可证明（身份校验未通过或进程仍存活）；\
             数据目录可能仍被占用，请运行 `qtrading-pg-sidecar stop --data-dir {}` 或 doctor 排查",
            layout.data_dir.display()
        );
    }
    record_start_failure(layout, err);
}

/// 启动过程可能遗留 postgres 时（启动失败/启动后阶段失败），仅经身份核验停止。
///
/// 返回 `true` 表示已证明停止（含「无存活 postgres 可停」）。`ManagedPg` 禁用了上游
/// 的隐式 `pg_ctl stop`，因此所有这类路径都必须显式经过本函数。
/// 身份无法证明但 PID 仍存活时 fail closed（不发送任何信号）并返回 `false`。
async fn stop_starting_instance(layout: &Layout) -> bool {
    let identity =
        match process_identity::capture_cluster_identity(&layout.data_dir, &layout.install_dir) {
            Ok(identity) => Some(identity),
            Err(e) => {
                // 无 pid 文件 / 进程已退出 → 无需发送信号。
                let no_live_pid = pgbin::read_postmaster_pid(&layout.data_dir)
                    .map(|info| !pgbin::process_alive(info.pid))
                    .unwrap_or(true);
                if no_live_pid {
                    tracing::warn!("no live postgres to stop ({e})");
                    return true;
                }
                // PID 存活却无法证明归属 → 绝不发送信号。
                tracing::error!("postgres identity unavailable while stopping instance: {e}");
                return false;
            }
        };
    let outcome =
        pgbin::graded_stop(&layout.install_dir, &layout.data_dir, identity.as_ref()).await;
    if !outcome.stopped {
        tracing::error!(
            "graded_stop could not prove postgres stopped: failure={:?}, mode={:?}",
            outcome.failure,
            outcome.mode
        );
    }
    outcome.stopped
}

/// 短轮询建立 postmaster 可验证身份（读 `postmaster.pid` + 复用 [`process_identity`] 归属校验）。
///
/// 启动瞬间 `postmaster.pid`/进程证据可能尚未落盘，故在 `timeout` 预算内以
/// [`IDENTITY_ESTABLISH_INTERVAL`] 重试；耗尽仍未建立即返回最后一次失败原因。
async fn establish_pg_identity(
    layout: &Layout,
    timeout: Duration,
) -> Result<process_identity::ClusterIdentity, process_identity::IdentityError> {
    let expected_exe = pgbin::tool_path(&layout.install_dir, "postgres");
    establish_pg_identity_with_exe(&layout.data_dir, &expected_exe, timeout).await
}

/// 底层入口：期望可执行文件路径可注入（与 [`process_identity::capture_with_expected_exe`]
/// 同款测试入口），避免单测依赖真实 bundled binaries。
async fn establish_pg_identity_with_exe(
    data_dir: &Path,
    expected_exe: &Path,
    timeout: Duration,
) -> Result<process_identity::ClusterIdentity, process_identity::IdentityError> {
    let deadline = std::time::Instant::now() + timeout;
    loop {
        let attempt = pgbin::read_postmaster_pid(data_dir)
            .ok_or(process_identity::IdentityError::NoPidFile)
            .and_then(|info| {
                process_identity::capture_with_expected_exe(data_dir, expected_exe, &info)
            });
        match attempt {
            Ok(identity) => return Ok(identity),
            Err(e) => {
                if std::time::Instant::now() >= deadline {
                    return Err(e);
                }
                tokio::time::sleep(IDENTITY_ESTABLISH_INTERVAL).await;
            }
        }
    }
}

/// 建立身份；失败即停止本次启动的实例（仅在能证明归属时）并以明确退出码拒绝进入监督。
///
/// D02-09：身份缺失时 `supervise` 会对 PID 失明、关停必返 `NoIdentity`（exit 20）并留下
/// 孤儿 postgres；因此在监督入口前置 fail closed。
async fn establish_identity_or_refuse(
    layout: &Layout,
    timeout: Duration,
) -> Result<process_identity::ClusterIdentity, u8> {
    match establish_pg_identity(layout, timeout).await {
        Ok(identity) => Ok(identity),
        Err(e) => {
            eprintln!(
                "[sidecar] 无法建立 postgres 集群身份：{e}。\
                 拒绝进入监督（未验证归属的 PID 不接收任何信号）；\
                 请运行 `qtrading-pg-sidecar stop --data-dir {}` 或 doctor 排查",
                layout.data_dir.display()
            );
            tracing::error!("postgres cluster identity not established: {e}");
            stop_after_failed_start(layout, "postgres cluster identity not established").await;
            Err(IDENTITY_UNAVAILABLE_EXIT)
        }
    }
}

fn record_start_failure(layout: &Layout, err: &str) {
    let mut st = state::read(&layout.state_file).unwrap_or_default();
    st.status = "failed".to_string();
    st.last_start_error = Some(err.chars().take(500).collect());
    let _ = state::write(&layout.state_file, &st);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utc_now_format_is_iso8601_z() {
        let ts = utc_now_iso8601();
        assert_eq!(ts.len(), 20);
        assert!(ts.ends_with('Z'));
        assert_eq!(&ts[4..5], "-");
        assert_eq!(&ts[10..11], "T");
    }

    #[test]
    fn free_port_is_bindable_and_nonzero() {
        let port = pick_free_port("127.0.0.1").unwrap();
        assert!(port > 0);
        // 返回的端口刚刚释放，通常可立即绑定（TOCTOU 可接受，真实冲突由启动重试兜底）
        assert!(TcpListener::bind(("127.0.0.1", port)).is_ok());
    }

    /// `sql_string_literal`：普通库名加单引号包裹，内部单引号双写防止逃逸。
    #[test]
    fn sql_string_literal_escapes_quotes() {
        assert_eq!(sql_string_literal("qtrading"), "'qtrading'");
        assert_eq!(sql_string_literal("a'b"), "'a''b'");
        assert_eq!(sql_string_literal("a''b"), "'a''''b'");
    }

    /// `sql_identifier`：双引号包裹，内部双引号双写（CREATE DATABASE 标识符规则）。
    #[test]
    fn sql_identifier_escapes_double_quotes() {
        assert_eq!(sql_identifier("qtrading"), "\"qtrading\"");
        assert_eq!(sql_identifier("a\"b"), "\"a\"\"b\"");
        assert_eq!(sql_identifier("a;drop"), "\"a;drop\"");
    }

    /// D1-02 回归：`ManagedPg` 离开作用域不得触发上游隐式 `pg_ctl stop`。
    ///
    /// 上游 `impl Drop for PostgreSQL` 只要 `postmaster.pid` 存在就会调用 `pg_ctl stop`
    /// （无身份校验）。这里用受控假 pg_ctl（把每次调用写入 marker）证明：即使 pid 文件
    /// 存在，ManagedPg 的 drop 也完全不碰 pg_ctl，停止只能走 graded_stop。
    #[cfg(unix)]
    #[test]
    fn managed_pg_drop_does_not_invoke_pg_ctl() {
        use std::os::unix::fs::PermissionsExt;

        let dir = std::env::temp_dir().join(format!("qts-managedpg-{}", std::process::id()));
        let data_dir = dir.join("data");
        let install_dir = dir.join("install");
        let bin = install_dir.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::create_dir_all(&data_dir).unwrap();
        let marker = dir.join("pg_ctl-invoked");
        let script = format!(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{marker}'\n",
            marker = marker.display()
        );
        let pg_ctl = bin.join("pg_ctl");
        std::fs::write(&pg_ctl, script).unwrap();
        std::fs::set_permissions(&pg_ctl, std::fs::Permissions::from_mode(0o755)).unwrap();

        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs();
        std::fs::write(
            data_dir.join("postmaster.pid"),
            format!(
                "{}\n{}\n{now}\n55432\n/tmp\n127.0.0.1\n",
                std::process::id(),
                data_dir.display()
            ),
        )
        .unwrap();

        let layout = Layout::from_data_dir(&data_dir, Some(&install_dir), None, None);
        // 用作用域结束代替 `drop(..)`：ManagedPg 不实现 Drop，显式 drop 会触发
        // clippy::drop_non_drop；作用域结束同样验证「离开作用域不碰 pg_ctl」。
        {
            let _instance =
                build_postgresql(&layout, "127.0.0.1", "postgres", "dummy-password", 55432);
        }
        assert!(
            !marker.exists(),
            "ManagedPg drop 不得调用 pg_ctl（隐式停止）；实际被调用"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 新集群前置校验标识符白名单；既有集群（PG_VERSION 存在）不得锁死用户数据。
    #[test]
    fn validate_cluster_identifiers_scope() {
        let root = std::env::temp_dir().join(format!("qts-run-ident-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let data_dir = root.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);

        // 新初始化集群（无 PG_VERSION）：非标名称拒绝
        assert_eq!(
            validate_cluster_identifiers(&layout, "my-db", "postgres"),
            Err(exit_codes::ARGUMENT_ERROR)
        );
        assert_eq!(
            validate_cluster_identifiers(&layout, "qtrading", "my-admin"),
            Err(exit_codes::ARGUMENT_ERROR)
        );
        assert_eq!(
            validate_cluster_identifiers(&layout, "qtrading", "postgres"),
            Ok(())
        );

        // 存量集群（PG_VERSION 存在）：放行，避免旧版创建的集群被一刀切拒绝启动
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        assert_eq!(
            validate_cluster_identifiers(&layout, "my-db", "my-admin"),
            Ok(())
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    // ---- D02-09：身份建立失败必须拒绝进入监督（不得对失明 PID 监督/停止） ----

    fn identity_test_layout(name: &str) -> (std::path::PathBuf, Layout) {
        let root =
            std::env::temp_dir().join(format!("qts-run-identity-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let data_dir = root.join("postgres/16/data");
        std::fs::create_dir_all(&data_dir).unwrap();
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        (root, layout)
    }

    /// 无 `postmaster.pid`（实例已退出/证据未落盘）→ 预算耗尽后拒绝进入监督，返回 exit 20。
    #[tokio::test]
    async fn identity_establishment_failure_refuses_supervision() {
        let (root, layout) = identity_test_layout("refuse");

        let code = establish_identity_or_refuse(&layout, Duration::from_millis(50))
            .await
            .err();
        assert_eq!(
            code,
            Some(exit_codes::STOP_FAILED),
            "身份无法建立时必须拒绝进入监督，并与 graded_stop 的 NoIdentity 同码"
        );
        let st = state::read(&layout.state_file).expect("拒绝路径必须记录启动失败");
        assert_eq!(st.status, "failed");
        assert_eq!(
            st.last_start_error.as_deref(),
            Some("postgres cluster identity not established")
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// 无 pid 文件时轮询到预算耗尽仍返回 `NoPidFile`（不伪造身份）。
    #[tokio::test]
    async fn establish_pg_identity_times_out_without_pidfile() {
        let (root, layout) = identity_test_layout("no-pidfile");
        let exe = pgbin::tool_path(&layout.install_dir, "postgres");

        let err = establish_pg_identity_with_exe(&layout.data_dir, &exe, Duration::from_millis(80))
            .await
            .unwrap_err();
        assert_eq!(err, process_identity::IdentityError::NoPidFile);

        let _ = std::fs::remove_dir_all(&root);
    }

    /// pid 文件指向的 PID 存在但不是本安装目录的 postgres → 身份建立失败（PID 复用/冒名）。
    #[tokio::test]
    async fn establish_pg_identity_rejects_foreign_pidfile() {
        let (root, layout) = identity_test_layout("foreign");
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64;
        std::fs::write(
            layout.data_dir.join("postmaster.pid"),
            format!(
                "{}\n{}\n{now}\n55432\n/tmp\n127.0.0.1\n",
                std::process::id(),
                layout.data_dir.display()
            ),
        )
        .unwrap();

        let exe = pgbin::tool_path(&layout.install_dir, "postgres");
        let err = establish_pg_identity_with_exe(&layout.data_dir, &exe, Duration::from_millis(50))
            .await
            .unwrap_err();
        assert!(
            matches!(
                err,
                process_identity::IdentityError::ExecutableMismatch { .. }
            ),
            "got {err}"
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// pid 文件延迟落盘：短轮询重试后成功建立身份（覆盖重试与成功路径）。
    #[cfg(unix)]
    #[tokio::test]
    async fn establish_pg_identity_retries_until_pidfile_appears() {
        use std::process::Stdio;

        let (root, layout) = identity_test_layout("retry");
        let data_dir = layout.data_dir.clone();
        let mut child = std::process::Command::new("/bin/sleep")
            .arg("60")
            .current_dir(&data_dir)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn postmaster-like helper");
        let pid = child.id();
        let real = process_identity::process_identity(pid).expect("helper identity");
        let pidfile = data_dir.join("postmaster.pid");
        let pidfile_dir = data_dir.clone();
        let writer = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            std::fs::write(
                pidfile,
                format!(
                    "{pid}\n{}\n{}\n55432\n/tmp\n127.0.0.1\n",
                    pidfile_dir.display(),
                    real.started_at
                ),
            )
        });

        let identity = establish_pg_identity_with_exe(
            &data_dir,
            Path::new("/bin/sleep"),
            Duration::from_secs(3),
        )
        .await
        .expect("延迟写入的 pid 文件必须在轮询预算内被采纳");
        assert_eq!(identity.pid, pid);

        writer.join().unwrap().expect("write pidfile");
        let _ = child.kill();
        let _ = child.wait();
        let _ = std::fs::remove_dir_all(&root);
    }
}
