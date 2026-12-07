//! status / stop / version 命令（pg_plan §6.1）。
//!
//! - status：只读诊断（state.json + postmaster.pid 活性 + 锁探测），输出 status JSON。
//! - stop：PGDATA 级操作，须持有维护锁（sidecar 运行中 → exit 50，提示先关闭 qTrading）。
//! - version：构建元数据 + 自 sha256（§15.3/§15.7，`--json` 输出 version JSON）。

use crate::exit_codes;
use crate::lockfile::{AcquireError, MaintenanceLock};
use crate::logging;
use crate::paths::Layout;
use crate::pgbin::{self, StopMode};
use crate::process_identity;
use crate::protocol;
use crate::state;
use serde::Serialize;
use sha2::Digest;
use std::path::Path;

// ---- status ----

#[derive(Serialize, Debug)]
struct StatusJson {
    schema: &'static str,
    data_dir: String,
    /// "running" | "stopped" | "failed" | "not_initialized"
    status: String,
    postgres_version: Option<String>,
    port: Option<u16>,
    postgres_pid: Option<u32>,
    postgres_alive: bool,
    sidecar_pid: Option<u32>,
    started_at_utc: Option<String>,
    last_stop_mode: Option<String>,
    kill_fallback_count: u32,
    last_start_error: Option<String>,
    data_checksums: Option<bool>,
    /// 维护锁被持有 = sidecar 或维护进程活跃中
    lock_held: bool,
    /// "ok" | "missing" | "corrupted"
    state_file: &'static str,
}

/// state.json 三态判定：缺失与损坏对调用方语义不同（doctor 报告依据）。
pub(crate) fn state_file_condition(layout: &Layout) -> (&'static str, Option<state::RuntimeState>) {
    if !layout.state_file.exists() {
        return ("missing", None);
    }
    match state::read(&layout.state_file) {
        Some(st) => ("ok", Some(st)),
        None => ("corrupted", None),
    }
}

/// 对外状态判定：进程活性优先于 state.json（sidecar 崩溃后 state 可能仍为 running，
/// 直接透传会把已停止的实例误报为 running）。
fn derive_status(
    postgres_alive: bool,
    initialized: bool,
    state: Option<&state::RuntimeState>,
) -> String {
    if postgres_alive {
        return "running".to_string();
    }
    if !initialized {
        return "not_initialized".to_string();
    }
    match state.map(|s| s.status.as_str()) {
        Some("running") => "stopped".to_string(),
        Some(other) => other.to_string(),
        None => "stopped".to_string(),
    }
}

/// 组装 status JSON（不写 stdout），供 CLI 输出与单测断言复用。
fn build_status_json(data_dir: &Path, install_dir: Option<&Path>) -> StatusJson {
    let layout = Layout::from_data_dir(data_dir, install_dir, None, None);
    let (state_cond, st) = state_file_condition(&layout);
    let pm = pgbin::read_postmaster_pid(&layout.data_dir);
    let alive = pm.as_ref().is_some_and(|i| pgbin::process_alive(i.pid));
    let initialized = layout.data_dir.join("PG_VERSION").exists();

    let status_str = derive_status(alive, initialized, st.as_ref());

    // 活实例以 postmaster.pid 为准（sidecar 崩溃后 state 可能滞后）；否则回退 state.json
    let (port, pid) = if alive {
        (
            pm.as_ref()
                .and_then(|i| i.port)
                .or(st.as_ref().and_then(|s| s.port)),
            pm.as_ref().map(|i| i.pid),
        )
    } else {
        (st.as_ref().and_then(|s| s.port), None)
    };

    StatusJson {
        schema: protocol::STATUS_SCHEMA,
        data_dir: layout.data_dir.to_string_lossy().replace('\\', "/"),
        status: status_str,
        postgres_version: st.as_ref().and_then(|s| s.postgres_version.clone()),
        port,
        postgres_pid: pid,
        postgres_alive: alive,
        sidecar_pid: st.as_ref().and_then(|s| s.sidecar_pid),
        started_at_utc: st.as_ref().and_then(|s| s.started_at_utc.clone()),
        last_stop_mode: st.as_ref().and_then(|s| s.last_stop_mode.clone()),
        kill_fallback_count: st.as_ref().map_or(0, |s| s.kill_fallback_count),
        last_start_error: st.as_ref().and_then(|s| s.last_start_error.clone()),
        data_checksums: st.as_ref().and_then(|s| s.data_checksums),
        lock_held: MaintenanceLock::is_held(&layout.lock_file),
        state_file: state_cond,
    }
}

pub fn status(data_dir: &Path, install_dir: Option<&Path>) -> Result<(), u8> {
    let json = build_status_json(data_dir, install_dir);
    protocol::print_json_line(&json).map_err(|e| {
        eprintln!("[sidecar] status JSON 输出失败: {e}");
        exit_codes::ARGUMENT_ERROR
    })
}

// ---- stop ----

/// 未运行/真 stale：清理 postmaster.pid 与崩溃残留的 running state。
fn cleanup_stale(layout: &Layout, pid: Option<u32>) -> Result<(), u8> {
    if let Some(pid) = pid {
        tracing::warn!("stale postmaster.pid removed (pid {pid})");
        let _ = std::fs::remove_file(layout.data_dir.join("postmaster.pid"));
    }
    if let Some(mut st) = state::read(&layout.state_file) {
        if st.status == "running" {
            st.status = "stopped".to_string();
            st.postgres_pid = None;
            let _ = state::write(&layout.state_file, &st);
        }
    }
    eprintln!("[sidecar] PostgreSQL 未在运行");
    Ok(())
}

pub async fn stop(data_dir: &Path, install_dir: Option<&Path>) -> Result<(), u8> {
    let layout = Layout::from_data_dir(data_dir, install_dir, None, None);
    logging::init(Some(&layout.sidecar_log));

    // PGDATA 级操作：sidecar（qTrading 运行中）持锁 → 拒绝越权停止（§13.3）
    let _lock = match MaintenanceLock::try_acquire(&layout.lock_file) {
        Ok(l) => l,
        Err(AcquireError::Conflict) => {
            eprintln!(
                "[sidecar] qTrading 或维护进程正在使用 {}；请先正常关闭 qTrading（其 sidecar 会负责停止 PostgreSQL）",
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

    let pm = pgbin::read_postmaster_pid(&layout.data_dir);
    match pm {
        Some(info) if pgbin::process_alive(info.pid) => {
            // PID 存在不等于归属：先构造可验证身份（PGDATA + 启动时刻 + OS 创建时刻/可执行路径）。
            let identity = match process_identity::capture_cluster_identity_from_info(
                &layout.data_dir,
                &layout.install_dir,
                &info,
            ) {
                Ok(id) => id,
                // 存活探测与身份读取之间进程已退出（含僵尸）→ 真 stale，走幂等清理。
                Err(e) if e.is_not_running() => return cleanup_stale(&layout, Some(info.pid)),
                Err(e) => {
                    eprintln!(
                        "[sidecar] 拒绝停止：无法证明 PID {} 属于 {}（{e}）。",
                        info.pid,
                        layout.data_dir.display()
                    );
                    eprintln!(
                        "[sidecar] 不会向该 PID 发送任何信号；已保留 postmaster.pid 供诊断。\
                         请确认该进程归属后再人工处理。"
                    );
                    return Err(exit_codes::STOP_FAILED);
                }
            };

            let outcome =
                pgbin::graded_stop(&layout.install_dir, &layout.data_dir, Some(&identity)).await;
            let mut st = state::read(&layout.state_file).unwrap_or_default();
            if let Some(mode) = outcome.mode {
                st.last_stop_mode = Some(mode.as_str().to_string());
                if mode == StopMode::KillFallback {
                    st.kill_fallback_count += 1;
                } else if outcome.stopped {
                    st.kill_fallback_count = 0;
                }
            }
            if outcome.stopped {
                st.status = "stopped".to_string();
                st.postgres_pid = None;
                if let Err(e) = state::write(&layout.state_file, &st) {
                    tracing::warn!("runtime state write failed: {e}");
                }
                match outcome.mode_str() {
                    Some(mode) => eprintln!(
                        "[sidecar] PostgreSQL 已停止 (mode={mode}, pid={})",
                        info.pid
                    ),
                    None => eprintln!("[sidecar] PostgreSQL 未在运行"),
                }
                Ok(())
            } else {
                st.status = "failed".to_string();
                let _ = state::write(&layout.state_file, &st);
                if let Some(failure) = &outcome.failure {
                    eprintln!(
                        "[sidecar] stop 失败：{failure} (pid {})；已保留 postmaster.pid 供诊断",
                        info.pid
                    );
                } else {
                    eprintln!(
                        "[sidecar] stop 失败：kill fallback 未能终止 postgres (pid {})",
                        info.pid
                    );
                }
                Err(exit_codes::STOP_FAILED)
            }
        }
        // 未运行：清理 stale postmaster.pid（sidecar 崩溃残留），保证下次可启动
        other => cleanup_stale(&layout, other.as_ref().map(|i| i.pid)),
    }
}

// ---- version ----

#[derive(Serialize, Debug)]
struct VersionJson {
    schema: &'static str,
    sidecar_version: &'static str,
    protocol_version: &'static str,
    target: &'static str,
    profile: &'static str,
    git_sha: &'static str,
    rustc_version: &'static str,
    postgresql_embedded_version: &'static str,
    postgres_version: &'static str,
    postgres_binary_source: &'static str,
    license: &'static str,
    build_time_utc: &'static str,
    build_time_unix: u64,
    self_sha256: Option<String>,
}

fn build_version_json() -> VersionJson {
    VersionJson {
        schema: protocol::VERSION_SCHEMA,
        sidecar_version: env!("CARGO_PKG_VERSION"),
        protocol_version: protocol::PROTOCOL_VERSION,
        target: env!("SIDECAR_TARGET"),
        profile: env!("SIDECAR_PROFILE"),
        git_sha: env!("SIDECAR_GIT_SHA"),
        rustc_version: env!("SIDECAR_RUSTC_VERSION"),
        postgresql_embedded_version: env!("SIDECAR_CRATE_VERSION"),
        postgres_version: env!("SIDECAR_POSTGRES_VERSION"),
        postgres_binary_source: "theseus-bundled",
        license: "PostgreSQL",
        build_time_utc: env!("SIDECAR_BUILD_TIME_UTC"),
        build_time_unix: env!("SIDECAR_BUILD_TIME_UNIX").parse().unwrap_or(0),
        self_sha256: self_sha256(),
    }
}

/// 运行时自哈希：供 §15.3 manifest 校验与 §7.2 Python 侧启动前校验复用。
fn self_sha256() -> Option<String> {
    let exe = std::env::current_exe().ok()?;
    let bytes = std::fs::read(exe).ok()?;
    let digest = sha2::Sha256::digest(&bytes);
    let mut hex = String::with_capacity(digest.len() * 2);
    for b in digest {
        hex.push_str(&format!("{b:02x}"));
    }
    Some(hex)
}

pub fn version(json: bool) -> Result<(), u8> {
    let v = build_version_json();
    if json {
        return protocol::print_json_line(&v).map_err(|e| {
            eprintln!("[sidecar] version JSON 输出失败: {e}");
            exit_codes::ARGUMENT_ERROR
        });
    }
    println!("qtrading-pg-sidecar {}", v.sidecar_version);
    println!("protocol: {}", v.protocol_version);
    println!(
        "postgres: {} ({})",
        v.postgres_version, v.postgres_binary_source
    );
    println!("target: {} ({})", v.target, v.profile);
    println!("git: {}", v.git_sha);
    println!("rustc: {}", v.rustc_version);
    println!("postgresql_embedded: {}", v.postgresql_embedded_version);
    println!("built: {}", v.build_time_utc);
    if let Some(sha) = &v.self_sha256 {
        println!("sha256: {sha}");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unique_tmp(name: &str) -> std::path::PathBuf {
        std::env::temp_dir().join(format!("qts-cmd-test-{}-{}", std::process::id(), name))
    }

    #[test]
    fn state_file_condition_tri_state() {
        let dir = unique_tmp("tri");
        let layout = Layout::from_data_dir(&dir.join("postgres/16/data"), None, None, None);
        assert_eq!(state_file_condition(&layout).0, "missing");
        std::fs::create_dir_all(layout.state_file.parent().unwrap()).unwrap();
        std::fs::write(&layout.state_file, "{bad json").unwrap();
        assert_eq!(state_file_condition(&layout).0, "corrupted");
        state::write(&layout.state_file, &state::RuntimeState::default()).unwrap();
        let (cond, st) = state_file_condition(&layout);
        assert_eq!(cond, "ok");
        assert_eq!(st.unwrap().status, "stopped");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn derive_status_does_not_trust_stale_running_state() {
        let running = state::RuntimeState {
            status: "running".into(),
            ..Default::default()
        };
        // sidecar 崩溃残留：state=running 但 postgres 已死 → 不得再报 running
        assert_eq!(derive_status(false, true, Some(&running)), "stopped");
        assert_eq!(derive_status(true, true, Some(&running)), "running");
        // 未初始化优先
        assert_eq!(
            derive_status(false, false, Some(&running)),
            "not_initialized"
        );
        // 其他状态原样透传
        let failed = state::RuntimeState {
            status: "failed".into(),
            ..Default::default()
        };
        assert_eq!(derive_status(false, true, Some(&failed)), "failed");
        assert_eq!(derive_status(false, true, None), "stopped");
    }

    #[test]
    fn status_json_schema_on_fresh_dir() {
        // fresh 目录：not_initialized，无 state，无锁；所有运行态字段应为未知（None/false）。
        let dir = unique_tmp("status-fresh");
        let data_dir = dir.join("postgres/16/data");
        let json = build_status_json(&data_dir, None);
        assert_eq!(json.schema, protocol::STATUS_SCHEMA);
        assert_eq!(json.status, "not_initialized");
        assert!(!json.postgres_alive);
        assert!(!json.lock_held);
        assert_eq!(json.state_file, "missing");
        assert!(json.postgres_version.is_none());
        assert!(json.port.is_none());
        assert!(json.postgres_pid.is_none());
        assert!(json.sidecar_pid.is_none());
        assert!(json.started_at_utc.is_none());
        assert!(json.last_stop_mode.is_none());
        assert!(json.last_start_error.is_none());
        assert!(json.data_checksums.is_none());
        assert_eq!(json.kill_fallback_count, 0);
        assert!(
            json.data_dir.ends_with("postgres/16/data"),
            "data_dir 应为规范化路径: {}",
            json.data_dir
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn status_json_reports_corrupted_state_and_pid_residue_as_unknown_runtime() {
        // state 损坏 + postmaster.pid 残留但进程已死 → 运行态字段必须保持未知，不得冒用旧值。
        let dir = unique_tmp("status-corrupt");
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        std::fs::create_dir_all(&data_dir).unwrap();
        std::fs::write(data_dir.join("PG_VERSION"), "16\n").unwrap();
        std::fs::create_dir_all(layout.state_file.parent().unwrap()).unwrap();
        std::fs::write(&layout.state_file, "{bad json").unwrap();
        std::fs::write(
            data_dir.join("postmaster.pid"),
            "4000000\n/x/data\n1784505600\n55432\n/tmp\n127.0.0.1\n",
        )
        .unwrap();

        let json = build_status_json(&data_dir, None);
        assert_eq!(json.state_file, "corrupted");
        assert_eq!(json.status, "stopped");
        assert!(!json.postgres_alive);
        assert!(json.port.is_none(), "进程已死时端口应未知: {:?}", json.port);
        assert!(json.postgres_pid.is_none());
        assert!(json.postgres_version.is_none());
        assert!(json.last_start_error.is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn stop_on_fresh_dir_is_noop_ok() {
        let dir = unique_tmp("stop-noop");
        let data_dir = dir.join("postgres/16/data");
        assert!(stop(&data_dir, None).await.is_ok());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn stop_conflict_when_lock_held() {
        let dir = unique_tmp("stop-conflict");
        let data_dir = dir.join("postgres/16/data");
        let layout = Layout::from_data_dir(&data_dir, None, None, None);
        let _lock = MaintenanceLock::try_acquire(&layout.lock_file).unwrap();
        assert_eq!(stop(&data_dir, None).await, Err(exit_codes::LOCK_CONFLICT));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn version_json_contains_build_metadata() {
        let v = build_version_json();
        let json = serde_json::to_value(&v).unwrap();
        assert_eq!(json["schema"], protocol::VERSION_SCHEMA);
        assert_eq!(json["protocol_version"], "v1");
        assert_eq!(json["postgres_version"], crate::setup::bundled_pg_version());
        assert_eq!(json["license"], "PostgreSQL");
        assert_eq!(json["postgres_binary_source"], "theseus-bundled");
        assert!(json["build_time_unix"].as_u64().unwrap() > 0);
        assert!(!json["git_sha"].as_str().unwrap().is_empty());
        assert!(!json["target"].as_str().unwrap().is_empty());
        // 自 sha256：测试进程可读取自身 exe
        let sha = json["self_sha256"].as_str().unwrap();
        assert_eq!(sha.len(), 64);
        assert!(sha.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn version_plain_and_json_both_ok() {
        assert!(version(false).is_ok());
        assert!(version(true).is_ok());
    }

    #[test]
    fn self_sha256_stable_within_process() {
        assert_eq!(self_sha256(), self_sha256());
    }
}
