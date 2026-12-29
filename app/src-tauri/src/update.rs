//! 仅安装版。检查版本不占用读待办的线程，事务由独立更新器管理。
use super::Config;
use std::{
    fs,
    io::{self, Read, Write},
    os::{fd::{AsFd, OwnedFd}, unix::net::UnixStream},
    path::Path,
    process::{Command, Stdio},
    sync::{Arc, Condvar, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager};
use tauri_plugin_notification::NotificationExt;

const CHECK_INTERVAL: Duration = Duration::from_secs(600);
const ACTIVE_CHECK_INTERVAL: Duration = Duration::from_secs(5);

fn retry_delay(attempts: u32) -> Duration {
    Duration::from_secs(60 << attempts.min(4)).min(CHECK_INTERVAL)
}

#[allow(dead_code)]
fn next_check(output: &[u8], misses: &mut u32) -> Duration {
    let result = serde_json::from_slice::<serde_json::Value>(output).unwrap_or_default();
    if matches!(result["status"].as_str(), Some("latest" | "waiting" | "skipped" | "running")) {
        *misses = 0;
        return CHECK_INTERVAL;
    }
    // 查询失败、命令没有输出或结果无法识别，依次等 1、2、4、8、10 分钟。
    let retry = retry_delay(*misses);
    *misses = misses.saturating_add(1);
    retry
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Running,
    Waiting,
    Idle,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RetryKind {
    Busy,
    Failure,
}

#[derive(Clone, Copy, Debug)]
struct ScheduledRetry {
    kind: RetryKind,
    deadline: Instant,
}

#[derive(Default)]
struct TriggerState {
    immediate: bool,
    retry: Option<ScheduledRetry>,
    active_deadline: Option<Instant>,
    failure_attempts: u32,
    busy_attempts: u32,
    /// 每次外部事件或任务开始递增，避免较晚退出的 CLI 覆盖较新的外部事件。
    generation: u64,
}

struct TriggerInner {
    state: Mutex<TriggerState>,
    cv: Condvar,
}

fn next_retry_deadline(s: &mut TriggerState, kind: RetryKind) -> Instant {
    let counter = match kind {
        RetryKind::Busy => {
            s.failure_attempts = 0;
            &mut s.busy_attempts
        }
        RetryKind::Failure => {
            s.busy_attempts = 0;
            &mut s.failure_attempts
        }
    };
    let delay = retry_delay(*counter);
    *counter = counter.saturating_add(1);
    Instant::now() + delay
}

/// 事件驱动的自动更新触发器：仅在启动、发布完成、主动检查、更新进行中或有待重试更新时工作；
/// 退避以 10 分钟封顶且不因次数用尽放弃，直到成功、已最新、跳过、不可重试或停服即停，空闲无定时器。
pub struct Trigger {
    inner: Arc<TriggerInner>,
}

impl Trigger {
    pub fn spawn(app: AppHandle, watch: Arc<Mutex<Watch>>, on_outcome: impl Fn(Outcome) + Send + 'static) -> Self {
        let inner = Arc::new(TriggerInner { state: Mutex::new(TriggerState::default()), cv: Condvar::new() });
        let worker = Arc::clone(&inner);
        thread::spawn(move || run_triggered(app, watch, worker, on_outcome));
        Self { inner }
    }

    pub fn request(&self) {
        let mut s = self.inner.state.lock().unwrap();
        s.immediate = true;
        s.retry = None;
        s.failure_attempts = 0;
        s.busy_attempts = 0;
        s.generation = s.generation.wrapping_add(1);
        self.inner.cv.notify_all();
    }

    pub fn schedule_retry(&self, kind: RetryKind) {
        let mut s = self.inner.state.lock().unwrap();
        if s.immediate || s.retry.is_some_and(|r| r.kind == kind) {
            return;
        }
        let deadline = next_retry_deadline(&mut s, kind);
        s.retry = Some(ScheduledRetry { kind, deadline });
        s.generation = s.generation.wrapping_add(1);
        self.inner.cv.notify_all();
    }

    pub fn clear_retry(&self) {
        let mut s = self.inner.state.lock().unwrap();
        s.retry = None;
        s.active_deadline = None;
        s.failure_attempts = 0;
        s.busy_attempts = 0;
        s.generation = s.generation.wrapping_add(1);
        self.inner.cv.notify_all();
    }

    /// 仅在 `update-active` 存在且更新进行中时开启低频核对，不递增代次以免打断在途结果。
    pub fn monitor_active(&self) {
        let mut s = self.inner.state.lock().unwrap();
        s.active_deadline = Some(Instant::now() + ACTIVE_CHECK_INTERVAL);
        self.inner.cv.notify_all();
    }

    pub fn stop_active_monitor(&self) {
        let mut s = self.inner.state.lock().unwrap();
        if s.active_deadline.take().is_some() {
            self.inner.cv.notify_all();
        }
    }
}

fn parse_outcome(output: &[u8]) -> Outcome {
    let result = serde_json::from_slice::<serde_json::Value>(output).unwrap_or_default();
    match result["status"].as_str() {
        Some("running") => Outcome::Running,
        Some("waiting") => Outcome::Waiting,
        Some("latest" | "skipped" | "success" | "manual") => Outcome::Idle,
        Some("failed") if result["retry"] != true => Outcome::Idle,
        _ => Outcome::Failed,
    }
}

enum TriggerWork {
    RunAuto { run_gen: u64, immediate: bool },
    CheckActive { run_gen: u64 },
}

fn run_triggered(app: AppHandle, watch: Arc<Mutex<Watch>>, inner: Arc<TriggerInner>, on_outcome: impl Fn(Outcome)) {
    let cfg = app.state::<Config>();
    loop {
        let work = {
            let mut s = inner.state.lock().unwrap();
            loop {
                if s.immediate {
                    s.immediate = false;
                    s.retry = None;
                    s.generation = s.generation.wrapping_add(1);
                    break TriggerWork::RunAuto { run_gen: s.generation, immediate: true };
                }
                let now = Instant::now();
                let next_active = s.active_deadline;
                let next_retry = s.retry.map(|r| r.deadline);
                match (next_active, next_retry) {
                    (Some(ad), _) if now >= ad => {
                        s.active_deadline = None;
                        s.generation = s.generation.wrapping_add(1);
                        break TriggerWork::CheckActive { run_gen: s.generation };
                    }
                    (_, Some(rd)) if now >= rd => {
                        s.retry = None;
                        s.generation = s.generation.wrapping_add(1);
                        break TriggerWork::RunAuto { run_gen: s.generation, immediate: false };
                    }
                    (Some(ad), Some(rd)) => {
                        let (guard, _) = inner.cv.wait_timeout(s, ad.min(rd) - now).unwrap();
                        s = guard;
                    }
                    (Some(ad), None) => {
                        let (guard, _) = inner.cv.wait_timeout(s, ad - now).unwrap();
                        s = guard;
                    }
                    (None, Some(rd)) => {
                        let (guard, _) = inner.cv.wait_timeout(s, rd - now).unwrap();
                        s = guard;
                    }
                    (None, None) => {
                        s = inner.cv.wait(s).unwrap();
                    }
                }
            }
        };

        match work {
            TriggerWork::CheckActive { run_gen } => {
                if cfg.stopped() {
                    let mut s = inner.state.lock().unwrap();
                    if s.generation == run_gen {
                        s.retry = None;
                        s.active_deadline = None;
                        s.failure_attempts = 0;
                        s.busy_attempts = 0;
                    }
                    continue;
                }
                let check = watch.lock().unwrap().check(&app, &cfg);
                let mut s = inner.state.lock().unwrap();
                if s.generation == run_gen {
                    s.active_deadline = check.active.then(|| Instant::now() + ACTIVE_CHECK_INTERVAL);
                    if let Some(kind) = check.retry {
                        if !s.immediate && !s.retry.is_some_and(|r| r.kind == kind) {
                            let deadline = next_retry_deadline(&mut s, kind);
                            s.retry = Some(ScheduledRetry { kind, deadline });
                        }
                    } else if check.clear_retry {
                        s.retry = None;
                        s.failure_attempts = 0;
                        s.busy_attempts = 0;
                    }
                }
            }
            TriggerWork::RunAuto { run_gen, immediate } => {
                if cfg.stopped() {
                    let mut s = inner.state.lock().unwrap();
                    if s.generation == run_gen {
                        s.retry = None;
                        s.active_deadline = None;
                        s.failure_attempts = 0;
                        s.busy_attempts = 0;
                    }
                    continue;
                }
                if cfg.home.join("data/update-active").exists() {
                    let check = watch.lock().unwrap().check(&app, &cfg);
                    if check.paused || check.active {
                        let mut s = inner.state.lock().unwrap();
                        if s.generation == run_gen {
                            s.active_deadline = check.active.then(|| Instant::now() + ACTIVE_CHECK_INTERVAL);
                            if check.clear_retry {
                                s.retry = None;
                                s.failure_attempts = 0;
                                s.busy_attempts = 0;
                            }
                        }
                        continue;
                    }
                    if !immediate {
                        let mut s = inner.state.lock().unwrap();
                        if s.generation == run_gen {
                            s.active_deadline = None;
                            if let Some(kind) = check.retry {
                                let deadline = next_retry_deadline(&mut s, kind);
                                s.retry = Some(ScheduledRetry { kind, deadline });
                                continue;
                            }
                            if check.clear_retry {
                                s.retry = None;
                                s.failure_attempts = 0;
                                s.busy_attempts = 0;
                                continue;
                            }
                        }
                    }
                }

                let outcome = match cfg.command().args(["update", "--auto"]).stdin(Stdio::null()).output() {
                    Ok(output) => parse_outcome(&output.stdout),
                    Err(e) => {
                        eprintln!("无法检查更新：{e}");
                        Outcome::Failed
                    }
                };

                {
                    let mut s = inner.state.lock().unwrap();
                    if s.generation == run_gen {
                        match outcome {
                            Outcome::Running => {
                                // 保留重试计数，若下载后复查忙碌或停服前失败可继续退避，并开启更新中低频核对。
                                s.retry = None;
                                s.active_deadline = Some(Instant::now() + ACTIVE_CHECK_INTERVAL);
                            }
                            Outcome::Idle => {
                                s.retry = None;
                                s.active_deadline = None;
                                s.failure_attempts = 0;
                                s.busy_attempts = 0;
                            }
                            Outcome::Waiting => {
                                s.active_deadline = None;
                                let deadline = next_retry_deadline(&mut s, RetryKind::Busy);
                                s.retry = Some(ScheduledRetry { kind: RetryKind::Busy, deadline });
                            }
                            Outcome::Failed => {
                                s.active_deadline = None;
                                let deadline = next_retry_deadline(&mut s, RetryKind::Failure);
                                s.retry = Some(ScheduledRetry { kind: RetryKind::Failure, deadline });
                            }
                        }
                    }
                }

                on_outcome(outcome);
            }
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct CheckResult {
    pub paused: bool,
    pub active: bool,
    pub retry: Option<RetryKind>,
    pub clear_retry: bool,
    pub has_record: bool,
}

/// 进度由独立进程原子替换，停服期间也能看到。只提醒一次，包括重新打开 App 后。
pub struct Watch {
    notified: String,
    attempted: String,
    // 保持连接直到进程退出。即便退出耗时较长，也只会有一个接班进程。
    restarting: Option<UnixStream>,
    handled_update: Option<(u64, String)>,
}

impl Watch {
    pub fn new(cfg: &Config) -> Self {
        let data = cfg.home.join("data");
        let handled_update = fs::read(data.join("update.json"))
            .ok()
            .and_then(|v| serde_json::from_slice::<serde_json::Value>(&v).ok())
            .and_then(|v| Some((v["updatedAt"].as_u64()?, v["status"].as_str()?.to_string())));
        Self {
            notified: fs::read_to_string(data.join("update-notified")).unwrap_or_default(),
            attempted: String::new(),
            restarting: None,
            handled_update,
        }
    }

    /// 检查更新状态：决定是否暂停访问服务、是否处于更新中、是否需要重启，以及是否应安排/取消自动更新重试。
    pub fn check(&mut self, app: &AppHandle, cfg: &Config) -> CheckResult {
        if self.restarting.is_some() {
            return CheckResult { paused: true, ..Default::default() };
        }
        let Some(bundle) = &cfg.bundle else { return CheckResult::default() };
        let data = cfg.home.join("data");
        // 不能用 current_exe() 找新版，交换后旧进程可能仍指向已挪走的旧包。
        let runner = data.join("update-active");
        let had_runner = runner.exists();
        let guard_err = if had_runner {
            // guard 会在更新进程意外退出时负责恢复。
            cfg.wait_update().is_err()
        } else {
            false
        };

        // 在 guard 之后读取状态，确保进程中断恢复出的 failed/manual/success 当次即生效。
        let state: serde_json::Value =
            fs::read(data.join("update.json")).ok().and_then(|v| serde_json::from_slice(&v).ok()).unwrap_or_default();
        let has_record = state.is_object() && !state.as_object().is_none_or(|m| m.is_empty());
        if state["auto"] == true && state["retry"] != true && matches!(state["status"].as_str(), Some("failed" | "manual")) {
            if let Some(target) = state["target"].as_str().filter(|v| *v != self.notified) {
                let text = if state["status"] == "manual" {
                    "请运行 ap update --status 查看恢复步骤。"
                } else {
                    "已恢复旧版，等待更新的版本。"
                };
                if let Err(e) = app.notification().builder().title(format!("Gatehelm 自动更新到 v{target} 失败")).body(text).show() {
                    eprintln!("通知发送失败：{e}");
                }
                self.notified = target.into();
                let _ = fs::write(data.join("update-notified"), target);
            }
        }

        if runner.exists() {
            let active_guard = !had_runner || guard_err;
            let paused = active_guard && state["frozen"] == true;
            let active = active_guard && matches!(state["status"].as_str(), None | Some("running"));
            let mut clear_retry = false;
            if state["status"] == "manual" {
                let key = state["updatedAt"]
                    .as_u64()
                    .and_then(|at| state["status"].as_str().map(|st| (at, st.to_string())));
                if let Some(k) = key {
                    if self.handled_update.as_ref() != Some(&k) {
                        self.handled_update = Some(k);
                        clear_retry = true;
                    }
                }
            }
            return CheckResult { paused, active, retry: None, clear_retry, has_record };
        }
        let version = fs::read_to_string(bundle.runtime.join("VERSION")).unwrap_or_default();
        let target = version.trim();
        if !target.is_empty() && !runner.exists() {
            let marker = data.join("update-restart");
            if target == app.package_info().version.to_string() {
                self.attempted.clear();
                if marker.exists() {
                    let _ = fs::remove_file(marker);
                }
            } else if self.attempted != target {
                self.attempted = target.into();
                if let Some(contents) = bundle.runtime.parent().and_then(Path::parent) {
                    match restart(app, &contents.join("MacOS/gatehelm"), &marker, target) {
                        Ok(connection) => {
                            self.restarting = Some(connection);
                            app.exit(0);
                            return CheckResult { paused: true, active: false, clear_retry: true, retry: None, has_record };
                        }
                        Err(e) => {
                            eprintln!("Gatehelm 保持运行，未重启到 v{target}：{e}");
                        }
                    }
                }
            }
        }

        let key = state["updatedAt"]
            .as_u64()
            .and_then(|at| state["status"].as_str().map(|st| (at, st.to_string())));
        let mut retry = None;
        let mut clear_retry = false;
        if let Some(k) = key {
            if self.handled_update.as_ref() != Some(&k) {
                self.handled_update = Some(k);
                if state["auto"] == true {
                    match state["status"].as_str() {
                        Some("waiting") => retry = Some(RetryKind::Busy),
                        Some("failed") if state["retry"] == true => retry = Some(RetryKind::Failure),
                        Some("failed" | "manual" | "success") => clear_retry = true,
                        _ => {}
                    }
                } else if matches!(state["status"].as_str(), Some("manual" | "success")) {
                    clear_retry = true;
                }
            }
        }
        CheckResult { paused: false, active: false, retry, clear_retry, has_record }
    }
}

fn restart(app: &AppHandle, binary: &Path, marker: &Path, target: &str) -> io::Result<UnixStream> {
    // 安装包内的版本号可能和二进制不符。先记下目标，跨进程也只尝试一次。
    match fs::read_to_string(marker) {
        Ok(v) if v.trim() == target => return Err(io::Error::other("已重启过，运行版本仍与安装包不一致")),
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
        _ => {}
    }
    fs::write(marker, target)?;

    let w = app.get_webview_window("main").ok_or_else(|| io::Error::other("找不到主窗口"))?;
    let mut command = Command::new(binary);
    command.arg("--update-restart");
    if !w.is_visible().unwrap_or(false) || w.is_minimized().unwrap_or(false) {
        command.arg("--hidden");
    } else if !w.is_focused().unwrap_or(false) {
        command.arg("--background");
    }

    // 直接启动新版。等它建好窗口和菜单栏再退出，启动失败或超时则保留旧进程。
    let (mut connection, child_end) = UnixStream::pair()?;
    connection.set_read_timeout(Some(Duration::from_secs(30)))?;
    let mut child = command.stdin(Stdio::from(OwnedFd::from(child_end))).spawn()?;
    drop(command);
    if let Err(e) = connection.read_exact(&mut [0]) {
        let _ = child.kill();
        let _ = child.wait();
        return Err(e);
    }
    Ok(connection)
}

/// 新进程在注册单实例插件前等旧进程退出，否则会被当成唤起请求。
pub fn take_over() -> io::Result<()> {
    let mut connection = UnixStream::from(io::stdin().as_fd().try_clone_to_owned()?);
    connection.write_all(&[1])?;
    io::copy(&mut connection, &mut io::sink())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failed_checks_retry_soon_then_back_off() {
        let mut misses = 0;
        let mut wait = |output: &str| next_check(output.as_bytes(), &mut misses).as_secs();
        let failed = r#"{"status":"unavailable","message":"查询超时"}"#;
        let waits: Vec<u64> = (0..8).map(|_| wait(failed)).collect();
        assert!(waits[0] <= 90 && waits.is_sorted() && waits[7] == 600, "{waits:?}");
        for quiet in ["latest", "waiting", "skipped", "running"] {
            assert_eq!(wait(&format!(r#"{{"status":"{quiet}"}}"#)), 600, "{quiet}");
        }
        assert!(wait("") <= 90, "命令没有结果也算失败，并从头计数");
    }
}
