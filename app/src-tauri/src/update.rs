//! 仅安装版。检查版本不占用读待办的线程，事务由独立更新器管理。
use super::{
    Config,
    event_watch::{
        FileStamp, Kqueue, LockWatcher, ProcWatch, TOKEN_LOCK, TOKEN_PROC, TOKEN_ROUTE, TOKEN_VNODE_DIR,
        TOKEN_VNODE_FILE, TOKEN_WAKE, VNODE_DIR_FLAGS, VNODE_FILE_FLAGS, Waker, drain_route_changed,
    },
};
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

#[allow(dead_code)]
const CHECK_INTERVAL: Duration = Duration::from_secs(600);
/// 收到内核路由/网卡变化后短窗去抖，待 IP 与默认路由稳定再触发一次补试（非轮询）。
const ROUTE_SETTLE: Duration = Duration::from_secs(2);
/// 仅对确实可重试且本机无恢复信号的失败，以及无结束信号的只读命令忙碌，
/// 允许内存中最多三次补试，间隔 60、120、240 秒，耗尽即停。
const BOUNDED_RETRY_DELAYS: [Duration; 3] = [
    Duration::from_secs(60),
    Duration::from_secs(120),
    Duration::from_secs(240),
];
/// kqueue 创建失败时的有界内存重试退避，仅重试 kqueue() 系统调用，不探盘、不空转。
const KQUEUE_RETRY_DELAYS: [Duration; 3] = [
    Duration::from_secs(1),
    Duration::from_secs(2),
    Duration::from_secs(4),
];

#[allow(dead_code)]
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
pub enum BusyKind {
    /// 流水线/部署/集成等长忙碌：依赖 SSE 业务变化事件唤醒，不设内存定时器。
    Workload,
    /// 其他更新准备进程占用 update.lock：依赖 flock 释放通知唤醒，不设内存定时器。
    UpdateLock,
    /// 其他命令正在执行（含无结束信号的只读命令）：使用与远端短时故障相同的 60/120/240 秒有界预算。
    Command,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Running,
    Waiting(BusyKind),
    Idle,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RetryKind {
    Busy(BusyKind),
    Failure,
}

impl RetryKind {
    pub fn is_busy(self) -> bool {
        matches!(self, Self::Busy(_))
    }
}

fn classify_busy(msg: &str) -> BusyKind {
    if msg.contains("其他更新正在准备中") {
        BusyKind::UpdateLock
    } else if msg.contains("其他命令正在执行") {
        BusyKind::Command
    } else {
        BusyKind::Workload
    }
}

fn same_retry_bucket(existing: Option<RetryKind>, incoming: RetryKind) -> bool {
    existing == Some(incoming)
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct UpdateWatchTarget {
    pub pid: Option<u32>,
    pub runner_stamp: FileStamp,
    pub state_stamp: FileStamp,
    /// 活跃更新或终态清理阶段需要同时监听更新进程退出/锁释放；manual 状态下仅监听文件变化。
    pub watch_proc: bool,
    pub rechecked_dead_pid: bool,
}

impl UpdateWatchTarget {
    pub fn same_snapshot(&self, other: &Self) -> bool {
        self.pid == other.pid
            && self.runner_stamp == other.runner_stamp
            && self.state_stamp == other.state_stamp
            && self.watch_proc == other.watch_proc
    }
}

#[derive(Default)]
struct TriggerState {
    kqueue_waker: Option<Waker>,
    immediate: bool,
    explicit_request: bool,
    check_active_now: bool,
    in_flight_auto: bool,
    /// 在途调用或活跃更新监听期间收到的 SSE 业务状态变化（合并为单次脏标记）。
    state_change_dirty: bool,
    /// 在途调用期间收到的断线重连恢复信号。
    recovery_dirty: bool,
    /// 在途调用期间由 Watch::check 捕获到的待重试结果，避免极短更新提前退出时丢重试。
    in_flight_retry: Option<RetryKind>,
    pending_retry: Option<RetryKind>,
    /// 当前故障周期已消耗的内存有界补试次数（上限 3 次：60、120、240 秒）。
    failure_budget_used: u32,
    /// 当前只读命令忙碌周期已消耗的内存有界补试次数（上限 3 次：60、120、240 秒）。
    command_busy_budget_used: u32,
    /// 下一次内存有界补试截止时间；次数用尽、长忙碌或空闲时为 None。
    retry_deadline: Option<Instant>,
    rechecked_lock_busy: bool,
    inbox_sync_seq: u64,
    active_watch: Option<UpdateWatchTarget>,
    /// 主监听线程正处于冻结/接班暂停态；期间暂缓自动补试执行，但不清空原到期时间与预算。
    update_paused: bool,
    /// 每次外部事件或任务开始递增，避免较晚退出的 CLI 覆盖较新的外部事件。
    generation: u64,
}

impl TriggerState {
    fn update_in_progress(&self) -> bool {
        self.active_watch.is_some() || self.update_paused
    }

    fn reset_all_retry(&mut self) {
        self.pending_retry = None;
        self.retry_deadline = None;
        self.failure_budget_used = 0;
        self.command_busy_budget_used = 0;
        self.state_change_dirty = false;
        self.recovery_dirty = false;
        self.in_flight_retry = None;
        self.rechecked_lock_busy = false;
    }

    fn arm_retry(&mut self, kind: RetryKind) {
        self.pending_retry = Some(kind);
        self.rechecked_lock_busy = false;
        match kind {
            RetryKind::Failure => {
                let used = self.failure_budget_used as usize;
                if used < BOUNDED_RETRY_DELAYS.len() {
                    self.retry_deadline = Some(Instant::now() + BOUNDED_RETRY_DELAYS[used]);
                    self.failure_budget_used += 1;
                } else {
                    self.retry_deadline = None;
                }
            }
            RetryKind::Busy(BusyKind::Command) => {
                let used = self.command_busy_budget_used as usize;
                if used < BOUNDED_RETRY_DELAYS.len() {
                    self.retry_deadline = Some(Instant::now() + BOUNDED_RETRY_DELAYS[used]);
                    self.command_busy_budget_used += 1;
                } else {
                    self.retry_deadline = None;
                }
            }
            RetryKind::Busy(BusyKind::Workload | BusyKind::UpdateLock) => {
                self.retry_deadline = None;
            }
        }
    }

    fn arm_or_keep_retry(&mut self, kind: RetryKind) {
        let now = Instant::now();
        // 同一故障/只读忙碌若已有尚未到期的定时预算，保持原截止时间与剩余次数，不被无关事件刷新。
        if same_retry_bucket(self.pending_retry, kind) && self.retry_deadline.is_some_and(|dl| dl > now) {
            self.pending_retry = Some(kind);
            self.rechecked_lock_busy = false;
            return;
        }
        self.arm_retry(kind);
    }
}

struct TriggerInner {
    state: Mutex<TriggerState>,
    cv: Condvar,
}

impl TriggerInner {
    fn notify(&self, waker: Option<Waker>) {
        self.cv.notify_all();
        if let Some(w) = waker {
            w.wake();
        }
    }
}

/// 事件驱动的自动更新触发器：
/// - 更新进行中及终态清理期通过 macOS kqueue 监听 update-active/update.json 变化、进程退出与锁释放，
///   直到 update-active 真正移除才结束监控，不依赖单次 SSE 通知；
/// - 长忙碌依赖 SSE 业务状态变化事件合并唤醒，锁占用依赖 flock 释放唤醒；
/// - 对确实可重试且本机无恢复信号的失败及无结束信号的只读命令忙碌，仅在内存中允许最多 3 次补试
///   （60/120/240 秒），耗尽即停，并同时响应 PF_ROUTE、update-proxy、SSE 重连与用户唤起；
/// - kqueue 创建失败不 panic、不退线程、不空转，可自动或在后续事件时恢复。
#[derive(Clone)]
pub struct Trigger {
    inner: Arc<TriggerInner>,
}

impl Trigger {
    pub fn spawn(app: AppHandle, watch: Arc<Mutex<Watch>>, on_outcome: impl Fn(Outcome) + Send + 'static) -> Self {
        let kq = match Kqueue::new() {
            Ok(kq) => Some(kq),
            Err(e) => {
                eprintln!("创建更新事件队列失败，将使用内存事件等待并在后续重试恢复：{e}");
                None
            }
        };
        let mut init = TriggerState::default();
        init.kqueue_waker = kq.as_ref().map(Kqueue::waker);
        let inner = Arc::new(TriggerInner { state: Mutex::new(init), cv: Condvar::new() });
        let worker = Arc::clone(&inner);
        thread::spawn(move || run_triggered(app, watch, kq, worker, on_outcome));
        Self { inner }
    }

    pub fn request(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            s.immediate = true;
            s.explicit_request = true;
            s.reset_all_retry();
            s.generation = s.generation.wrapping_add(1);
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    /// 原子应用 `Watch::check` 结果：同步暂停态/活跃监控及待补试登记，监听更新期间只暂缓执行、不清空原到期时间。
    pub fn apply_check(&self, check: &CheckResult) {
        let notify = {
            let mut s = self.inner.state.lock().unwrap();
            let mut changed = false;
            let mut was_watching = false;
            if check.paused {
                if !s.update_paused || s.active_watch.is_some() || s.check_active_now {
                    if !s.update_paused {
                        s.state_change_dirty = false;
                    }
                    s.update_paused = true;
                    s.active_watch = None;
                    s.check_active_now = false;
                    changed = true;
                }
            } else {
                if s.update_paused {
                    s.update_paused = false;
                    changed = true;
                }
                if let Some(target) = check.target.clone() {
                    update_active_target(&mut s.active_watch, Some(target));
                    changed = true;
                } else {
                    was_watching = s.active_watch.take().is_some();
                    if was_watching || s.check_active_now {
                        s.check_active_now = false;
                        changed = true;
                    }
                }
            }
            if let Some(kind) = check.retry {
                if !s.immediate && !s.update_in_progress() {
                    if s.in_flight_auto {
                        s.in_flight_retry = Some(kind);
                    } else if was_watching && kind.is_busy() && s.state_change_dirty {
                        s.state_change_dirty = false;
                        s.recovery_dirty = false;
                        s.pending_retry = Some(kind);
                        s.rechecked_lock_busy = false;
                        s.immediate = true;
                        s.explicit_request = false;
                        s.generation = s.generation.wrapping_add(1);
                        changed = true;
                    } else if !same_retry_bucket(s.pending_retry, kind) {
                        s.arm_retry(kind);
                        s.state_change_dirty = false;
                        s.recovery_dirty = false;
                        s.generation = s.generation.wrapping_add(1);
                        changed = true;
                    }
                }
            } else if check.clear_retry {
                s.reset_all_retry();
                s.generation = s.generation.wrapping_add(1);
                changed = true;
            }
            if changed { Some(s.kqueue_waker.clone()) } else { None }
        };
        if let Some(wake) = notify {
            self.inner.notify(wake);
        }
    }

    pub fn schedule_retry(&self, kind: RetryKind) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            if s.immediate || s.update_in_progress() {
                return;
            }
            if s.in_flight_auto {
                s.in_flight_retry = Some(kind);
                return;
            }
            if same_retry_bucket(s.pending_retry, kind) {
                // 合并同一故障或同类忙碌：不刷新预算，不重设截止时间，不重复唤醒。
                return;
            }
            s.arm_retry(kind);
            s.state_change_dirty = false;
            s.recovery_dirty = false;
            s.generation = s.generation.wrapping_add(1);
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    /// 清除待补试状态与内存重试预算；不清除仍在盘上的 `active_watch` 监控。
    pub fn clear_retry(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            s.reset_all_retry();
            s.generation = s.generation.wrapping_add(1);
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    /// 更新进行中或清理窗口期绑定最新快照并交由 kqueue 监听文件变化与进程退出；
    /// 期间仅暂缓自动补试执行，不清空原到期时间与已用次数，不递增代次以免打断在途结果。
    pub fn monitor_active(&self, mut target: UpdateWatchTarget) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            if let Some(prev) = &s.active_watch {
                if prev.same_snapshot(&target) {
                    target.rechecked_dead_pid = prev.rechecked_dead_pid;
                }
            }
            s.update_paused = false;
            s.active_watch = Some(target);
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    pub fn stop_active_monitor(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            if s.active_watch.take().is_some() || s.check_active_now || s.update_paused {
                s.check_active_now = false;
                s.update_paused = false;
                s.kqueue_waker.clone()
            } else {
                return;
            }
        };
        self.inner.notify(wake);
    }

    /// SSE 业务状态变化（部署/流水线/集成推进或完成）：
    /// 在途调用或活跃更新期先合并记脏，待返回等待态后立刻补试一次；已处于忙碌等待时直接唤醒。
    pub fn on_state_change(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            if s.update_in_progress() || s.in_flight_auto {
                s.state_change_dirty = true;
                return;
            }
            if !s.pending_retry.is_some_and(RetryKind::is_busy) || s.immediate {
                return;
            }
            s.immediate = true;
            s.explicit_request = false;
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    /// `/api/inbox` 首读/补读完成：仅消除只读/瞬时命令冲突引起的忙碌等待。
    pub fn on_inbox_synced(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            s.inbox_sync_seq = s.inbox_sync_seq.wrapping_add(1);
            if s.pending_retry != Some(RetryKind::Busy(BusyKind::Command)) || s.update_in_progress() {
                return;
            }
            if s.in_flight_auto {
                s.state_change_dirty = true;
                return;
            }
            if s.immediate {
                return;
            }
            s.immediate = true;
            s.explicit_request = false;
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    /// SSE 断线重连成功：若有待补试的繁忙或失败更新，立即重检一次（不刷新预算）。
    pub fn on_reconnect(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            if s.update_in_progress() {
                return;
            }
            if s.in_flight_auto {
                s.recovery_dirty = true;
                return;
            }
            if s.pending_retry.is_none() || s.immediate {
                return;
            }
            s.immediate = true;
            s.explicit_request = false;
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }

    /// 用户主动打开/重开桌面窗口：若有待补试的更新，顺势重试一次（不刷新预算）；正常空闲不触发。
    pub fn on_user_wake(&self) {
        let wake = {
            let mut s = self.inner.state.lock().unwrap();
            if s.pending_retry.is_none() || s.update_in_progress() || s.in_flight_auto || s.immediate {
                return;
            }
            s.immediate = true;
            s.explicit_request = false;
            s.kqueue_waker.clone()
        };
        self.inner.notify(wake);
    }
}

fn parse_outcome(output: &[u8]) -> Outcome {
    let result = serde_json::from_slice::<serde_json::Value>(output).unwrap_or_default();
    let msg = result["message"].as_str().unwrap_or("");
    match result["status"].as_str() {
        Some("running") => Outcome::Running,
        Some("waiting") => Outcome::Waiting(classify_busy(msg)),
        Some("latest" | "skipped" | "success" | "manual") => Outcome::Idle,
        Some("failed") if result["retry"] != true => Outcome::Idle,
        _ => Outcome::Failed,
    }
}

enum TriggerWork {
    RunAuto { run_gen: u64, explicit_request: bool, start_inbox_seq: u64, consumed_deadline: Option<Instant> },
    CheckActive { run_gen: u64 },
}

struct TriggerKqueue {
    kq: Option<Kqueue>,
    retry_used: u32,
    retry_deadline: Option<Instant>,
}

impl TriggerKqueue {
    fn new(kq: Option<Kqueue>) -> Self {
        let retry_deadline = if kq.is_none() {
            Some(Instant::now() + KQUEUE_RETRY_DELAYS[0])
        } else {
            None
        };
        Self { kq, retry_used: if retry_deadline.is_some() { 1 } else { 0 }, retry_deadline }
    }

    fn try_recover(&mut self, inner: &Arc<TriggerInner>) -> bool {
        if self.kq.is_some() {
            return true;
        }
        match Kqueue::new() {
            Ok(fresh) => {
                let waker = fresh.waker();
                self.kq = Some(fresh);
                self.retry_used = 0;
                self.retry_deadline = None;
                inner.state.lock().unwrap().kqueue_waker = Some(waker);
                true
            }
            Err(_) => {
                let now = Instant::now();
                if self.retry_deadline.is_some_and(|dl| dl <= now) {
                    let idx = self.retry_used as usize;
                    if idx < KQUEUE_RETRY_DELAYS.len() {
                        self.retry_deadline = Some(now + KQUEUE_RETRY_DELAYS[idx]);
                        self.retry_used += 1;
                    } else {
                        self.retry_deadline = None;
                    }
                }
                false
            }
        }
    }

    fn mark_broken(&mut self, inner: &Arc<TriggerInner>) {
        self.kq = None;
        inner.state.lock().unwrap().kqueue_waker = None;
        self.retry_used = 1;
        self.retry_deadline = Some(Instant::now() + KQUEUE_RETRY_DELAYS[0]);
    }
}

fn earliest_deadline(a: Option<Instant>, b: Option<Instant>) -> Option<Instant> {
    match (a, b) {
        (Some(x), Some(y)) => Some(x.min(y)),
        (Some(x), None) | (None, Some(x)) => Some(x),
        (None, None) => None,
    }
}

fn pop_ready_work(s: &mut TriggerState, now: Instant) -> Option<TriggerWork> {
    if s.immediate {
        let explicit_request = s.explicit_request;
        let start_inbox_seq = s.inbox_sync_seq;
        s.immediate = false;
        s.explicit_request = false;
        s.state_change_dirty = false;
        s.recovery_dirty = false;
        s.in_flight_retry = None;
        s.in_flight_auto = true;
        s.generation = s.generation.wrapping_add(1);
        return Some(TriggerWork::RunAuto {
            run_gen: s.generation,
            explicit_request,
            start_inbox_seq,
            consumed_deadline: None,
        });
    }
    if s.check_active_now && !s.update_paused {
        s.check_active_now = false;
        s.generation = s.generation.wrapping_add(1);
        return Some(TriggerWork::CheckActive { run_gen: s.generation });
    }
    if !s.update_in_progress() && s.retry_deadline.is_some_and(|dl| dl <= now) {
        let start_inbox_seq = s.inbox_sync_seq;
        let consumed_deadline = s.retry_deadline.take();
        s.state_change_dirty = false;
        s.recovery_dirty = false;
        s.in_flight_retry = None;
        s.in_flight_auto = true;
        s.generation = s.generation.wrapping_add(1);
        return Some(TriggerWork::RunAuto {
            run_gen: s.generation,
            explicit_request: false,
            start_inbox_seq,
            consumed_deadline,
        });
    }
    None
}

fn wait_for_next_work(
    cfg: &Config,
    tkq: &mut TriggerKqueue,
    inner: &Arc<TriggerInner>,
    lock_watcher: &LockWatcher,
) -> TriggerWork {
    let data = cfg.home.join("data");
    let runner = data.join("update-active");
    let state_path = data.join("update.json");
    let proxy_path = data.join("update-proxy");
    let lock_path = data.join("update.lock");

    loop {
        if tkq.kq.is_none() {
            let _ = tkq.try_recover(inner);
        }

        if tkq.kq.is_none() {
            // kqueue 不可用时降级为纯内存 Condvar 等待：继续服务显式事件与有界重试，不探盘、不空转。
            let mut s = inner.state.lock().unwrap();
            let now = Instant::now();
            if let Some(work) = pop_ready_work(&mut s, now) {
                return work;
            }
            let retry_dl = if !s.update_in_progress() { s.retry_deadline } else { None };
            let next_dl = earliest_deadline(retry_dl, tkq.retry_deadline);
            match next_dl {
                Some(dl) if dl > now => {
                    drop(inner.cv.wait_timeout(s, dl - now).unwrap());
                }
                Some(_) => {}
                None => {
                    drop(inner.cv.wait(s).unwrap());
                }
            }
            continue;
        }

        let (update_paused, active_watch, pending_retry, retry_deadline, rechecked_lock_busy) = {
            let mut s = inner.state.lock().unwrap();
            if let Some(work) = pop_ready_work(&mut s, Instant::now()) {
                return work;
            }
            (s.update_paused, s.active_watch.clone(), s.pending_retry, s.retry_deadline, s.rechecked_lock_busy)
        };

        let Some(kq) = tkq.kq.as_ref() else { continue };
        let mut watched_fds: Vec<OwnedFd> = Vec::new();
        let mut watched_pid: Option<u32> = None;
        let mut route_fd: Option<OwnedFd> = None;
        let mut route_debounce: Option<Instant> = None;
        let mut proxy_stamp = FileStamp::default();
        let mut idle_runner_stamp = FileStamp::default();
        let mut idle_state_stamp = FileStamp::default();

        if update_paused {
            // 主监听线程正接管冻结/接班暂停态，触发器纯阻塞等待解除暂停，不重复监听也不探盘。
        } else if let Some(target) = &active_watch {
            let dir_to_watch = if data.exists() { data.as_path() } else { cfg.home.as_path() };
            if let Some(fd) = kq.watch_vnode(dir_to_watch, VNODE_DIR_FLAGS, TOKEN_VNODE_DIR) {
                watched_fds.push(fd);
            }
            if let Some(fd) = kq.watch_vnode(&runner, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
                watched_fds.push(fd);
            }
            if let Some(fd) = kq.watch_vnode(&state_path, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
                watched_fds.push(fd);
            }
            let mut check_now = false;
            if target.watch_proc {
                let proc_res = match target.pid {
                    Some(pid) => kq.watch_proc_exit(pid, TOKEN_PROC),
                    None => ProcWatch::Unavailable,
                };
                match proc_res {
                    ProcWatch::Watching => watched_pid = target.pid,
                    ProcWatch::AlreadyExited | ProcWatch::Unavailable => {
                        if !lock_watcher.watch_release(&lock_path, kq.lock_waker()) && !target.rechecked_dead_pid {
                            let mut s = inner.state.lock().unwrap();
                            if let Some(aw) = &mut s.active_watch {
                                if aw.same_snapshot(target) {
                                    aw.rechecked_dead_pid = true;
                                    s.check_active_now = true;
                                    check_now = true;
                                }
                            }
                        }
                    }
                }
            }
            // 注册后再比对元数据，消除检查与注册窗口之间的丢事件竞态。
            if !check_now && (FileStamp::of(&runner) != target.runner_stamp || FileStamp::of(&state_path) != target.state_stamp) {
                let mut s = inner.state.lock().unwrap();
                s.check_active_now = true;
                check_now = true;
            }
            if check_now {
                if let Some(pid) = watched_pid {
                    kq.unwatch_proc_exit(pid);
                }
                continue;
            }
        } else if pending_retry == Some(RetryKind::Failure) {
            proxy_stamp = FileStamp::of(&proxy_path);
            idle_runner_stamp = FileStamp::of(&runner);
            idle_state_stamp = FileStamp::of(&state_path);
            let dir_to_watch = if data.exists() { data.as_path() } else { cfg.home.as_path() };
            if let Some(fd) = kq.watch_vnode(dir_to_watch, VNODE_DIR_FLAGS, TOKEN_VNODE_DIR) {
                watched_fds.push(fd);
            }
            if let Some(fd) = kq.watch_vnode(&proxy_path, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
                watched_fds.push(fd);
            }
            if let Some(fd) = kq.watch_vnode(&state_path, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
                watched_fds.push(fd);
            }
            route_fd = kq.watch_route(TOKEN_ROUTE);
            if FileStamp::of(&proxy_path) != proxy_stamp {
                let mut s = inner.state.lock().unwrap();
                if s.pending_retry == Some(RetryKind::Failure) {
                    s.immediate = true;
                    s.explicit_request = false;
                }
                continue;
            }
            if FileStamp::of(&runner) != idle_runner_stamp || FileStamp::of(&state_path) != idle_state_stamp {
                let mut s = inner.state.lock().unwrap();
                s.check_active_now = true;
                continue;
            }
        } else if let Some(RetryKind::Busy(busy_kind)) = pending_retry {
            idle_runner_stamp = FileStamp::of(&runner);
            idle_state_stamp = FileStamp::of(&state_path);
            let dir_to_watch = if data.exists() { data.as_path() } else { cfg.home.as_path() };
            if let Some(fd) = kq.watch_vnode(dir_to_watch, VNODE_DIR_FLAGS, TOKEN_VNODE_DIR) {
                watched_fds.push(fd);
            }
            if let Some(fd) = kq.watch_vnode(&runner, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
                watched_fds.push(fd);
            }
            if let Some(fd) = kq.watch_vnode(&state_path, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
                watched_fds.push(fd);
            }
            if busy_kind == BusyKind::UpdateLock
                && !lock_watcher.watch_release(&lock_path, kq.lock_waker())
                && !rechecked_lock_busy
            {
                let mut s = inner.state.lock().unwrap();
                if s.pending_retry == Some(RetryKind::Busy(BusyKind::UpdateLock)) {
                    s.rechecked_lock_busy = true;
                    s.immediate = true;
                    s.explicit_request = false;
                }
                continue;
            }
            if FileStamp::of(&runner) != idle_runner_stamp || FileStamp::of(&state_path) != idle_state_stamp {
                let mut s = inner.state.lock().unwrap();
                s.check_active_now = true;
                continue;
            }
        }

        let active_retry_deadline = if !update_paused && active_watch.is_none() { retry_deadline } else { None };
        let mut kq_broken = false;

        // 在当前监听配置下持续阻塞，直到目标状态变化、收到唤醒或内存有界补试到期。
        loop {
            let next_dl = earliest_deadline(route_debounce, active_retry_deadline);
            let timeout = next_dl.map(|dl| dl.saturating_duration_since(Instant::now()));
            let tokens = match kq.wait(timeout) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("更新事件队列等待失败，切回内存等待并重试恢复：{e}");
                    kq_broken = true;
                    break;
                }
            };
            if tokens.is_empty() {
                let now = Instant::now();
                if route_debounce.is_some_and(|dl| dl <= now) {
                    let mut s = inner.state.lock().unwrap();
                    if s.pending_retry == Some(RetryKind::Failure) && !s.update_in_progress() {
                        s.immediate = true;
                        s.explicit_request = false;
                    }
                    break;
                }
                if active_retry_deadline.is_some_and(|dl| dl <= now) {
                    break;
                }
                continue;
            }

            let mut rearm = false;
            for tok in tokens {
                match tok {
                    TOKEN_WAKE => {
                        rearm = true;
                    }
                    TOKEN_PROC => {
                        watched_pid = None;
                        let mut s = inner.state.lock().unwrap();
                        s.check_active_now = true;
                        rearm = true;
                    }
                    TOKEN_LOCK => {
                        let mut s = inner.state.lock().unwrap();
                        if s.active_watch.is_some() {
                            s.check_active_now = true;
                        } else if !s.update_paused && s.pending_retry == Some(RetryKind::Busy(BusyKind::UpdateLock)) {
                            s.immediate = true;
                            s.explicit_request = false;
                        }
                        rearm = true;
                    }
                    TOKEN_VNODE_FILE => {
                        if active_watch.is_some() {
                            let mut s = inner.state.lock().unwrap();
                            s.check_active_now = true;
                            rearm = true;
                        } else if pending_retry == Some(RetryKind::Failure) {
                            let mut s = inner.state.lock().unwrap();
                            if FileStamp::of(&proxy_path) != proxy_stamp {
                                if s.pending_retry == Some(RetryKind::Failure) && !s.update_in_progress() {
                                    s.immediate = true;
                                    s.explicit_request = false;
                                }
                            } else {
                                s.check_active_now = true;
                            }
                            rearm = true;
                        } else if pending_retry.is_some_and(RetryKind::is_busy) {
                            let mut s = inner.state.lock().unwrap();
                            s.check_active_now = true;
                            rearm = true;
                        }
                    }
                    TOKEN_VNODE_DIR => {
                        if let Some(target) = &active_watch {
                            if FileStamp::of(&runner) != target.runner_stamp
                                || FileStamp::of(&state_path) != target.state_stamp
                            {
                                let mut s = inner.state.lock().unwrap();
                                s.check_active_now = true;
                                rearm = true;
                            }
                        } else if pending_retry == Some(RetryKind::Failure) {
                            if FileStamp::of(&proxy_path) != proxy_stamp {
                                let mut s = inner.state.lock().unwrap();
                                if s.pending_retry == Some(RetryKind::Failure) && !s.update_in_progress() {
                                    s.immediate = true;
                                    s.explicit_request = false;
                                }
                                rearm = true;
                            } else if FileStamp::of(&runner) != idle_runner_stamp
                                || FileStamp::of(&state_path) != idle_state_stamp
                            {
                                let mut s = inner.state.lock().unwrap();
                                s.check_active_now = true;
                                rearm = true;
                            }
                        } else if pending_retry.is_some_and(RetryKind::is_busy) {
                            if FileStamp::of(&runner) != idle_runner_stamp
                                || FileStamp::of(&state_path) != idle_state_stamp
                            {
                                let mut s = inner.state.lock().unwrap();
                                s.check_active_now = true;
                                rearm = true;
                            }
                        }
                    }
                    TOKEN_ROUTE => {
                        if let Some(fd) = &route_fd {
                            if drain_route_changed(fd) && route_debounce.is_none() {
                                route_debounce = Some(Instant::now() + ROUTE_SETTLE);
                            }
                        }
                    }
                    _ => {}
                }
            }
            if rearm {
                break;
            }
        }

        if let Some(pid) = watched_pid {
            kq.unwatch_proc_exit(pid);
        }
        drop(route_fd);
        drop(watched_fds);
        if kq_broken {
            tkq.mark_broken(inner);
        }
    }
}

fn update_active_target(slot: &mut Option<UpdateWatchTarget>, incoming: Option<UpdateWatchTarget>) {
    *slot = match (slot.take(), incoming) {
        (Some(prev), Some(mut next)) => {
            if prev.same_snapshot(&next) {
                next.rechecked_dead_pid = prev.rechecked_dead_pid;
            }
            Some(next)
        }
        (_, next) => next,
    };
}

fn run_triggered(
    app: AppHandle,
    watch: Arc<Mutex<Watch>>,
    kq: Option<Kqueue>,
    inner: Arc<TriggerInner>,
    on_outcome: impl Fn(Outcome),
) {
    let cfg = app.state::<Config>();
    let mut tkq = TriggerKqueue::new(kq);
    let lock_watcher = LockWatcher::default();
    loop {
        let work = wait_for_next_work(&cfg, &mut tkq, &inner, &lock_watcher);
        match work {
            TriggerWork::CheckActive { run_gen } => {
                if cfg.stopped() {
                    let mut s = inner.state.lock().unwrap();
                    if s.generation == run_gen {
                        s.active_watch = None;
                        s.reset_all_retry();
                    }
                    continue;
                }
                let check = watch.lock().unwrap().check(&app, &cfg);
                let wake_watch = check.paused;
                {
                    let mut s = inner.state.lock().unwrap();
                    if s.generation == run_gen {
                        if check.target.is_some() {
                            // 只要 update-active 仍在盘上，继续监听到清理标记真正移除；
                            // 期间保留原待补试到期时间与预算；若冻结但主监听仍在 SSE 中，同时唤醒 watch::run 接管暂停态。
                            if !s.update_paused {
                                update_active_target(&mut s.active_watch, check.target);
                            }
                            if check.clear_retry {
                                s.reset_all_retry();
                            }
                        } else {
                            let was_watching = s.active_watch.take().is_some();
                            if let Some(kind) = check.retry {
                                if !s.immediate {
                                    if was_watching && kind.is_busy() && s.state_change_dirty {
                                        s.state_change_dirty = false;
                                        s.pending_retry = Some(kind);
                                        s.immediate = true;
                                        s.explicit_request = false;
                                    } else if !same_retry_bucket(s.pending_retry, kind) {
                                        s.arm_retry(kind);
                                        s.state_change_dirty = false;
                                        s.recovery_dirty = false;
                                    }
                                }
                            } else if check.clear_retry {
                                s.reset_all_retry();
                            }
                        }
                    }
                }
                if wake_watch {
                    on_outcome(Outcome::Running);
                }
            }
            TriggerWork::RunAuto { run_gen, explicit_request, start_inbox_seq, consumed_deadline } => {
                if cfg.stopped() {
                    let mut s = inner.state.lock().unwrap();
                    s.in_flight_auto = false;
                    if s.generation == run_gen {
                        s.active_watch = None;
                        s.reset_all_retry();
                    }
                    continue;
                }
                if cfg.home.join("data/update-active").exists() {
                    let check = watch.lock().unwrap().check(&app, &cfg);
                    if check.paused || check.target.is_some() {
                        let mut s = inner.state.lock().unwrap();
                        s.in_flight_auto = false;
                        if s.generation == run_gen {
                            if check.target.is_some() && !s.update_paused {
                                update_active_target(&mut s.active_watch, check.target);
                            } else if check.target.is_none() {
                                s.active_watch = None;
                            }
                            if check.clear_retry {
                                s.reset_all_retry();
                            } else if s.retry_deadline.is_none() && s.pending_retry.is_some() {
                                // 未实际执行自动补试（让位于进行中的更新），保留原到期时间待清理后合并补试一次。
                                s.retry_deadline = consumed_deadline;
                            }
                        }
                        if check.paused {
                            on_outcome(Outcome::Running);
                        }
                        continue;
                    }
                    if !explicit_request {
                        let mut s = inner.state.lock().unwrap();
                        if s.generation == run_gen {
                            s.active_watch = None;
                            if let Some(kind) = check.retry {
                                s.in_flight_auto = false;
                                s.arm_or_keep_retry(kind);
                                continue;
                            }
                            if check.clear_retry {
                                s.in_flight_auto = false;
                                s.reset_all_retry();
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

                // 刚进入 running 时立刻做一次核对以获取 PID 与文件快照，随后完全由 kqueue 事件驱动。
                let post_running_check = if outcome == Outcome::Running && !cfg.stopped() {
                    Some(watch.lock().unwrap().check(&app, &cfg))
                } else {
                    None
                };

                {
                    let mut s = inner.state.lock().unwrap();
                    s.in_flight_auto = false;
                    if s.generation == run_gen {
                        match outcome {
                            Outcome::Running => {
                                let is_manual_active =
                                    post_running_check.as_ref().is_some_and(|c| c.target.is_some() && !c.is_auto);
                                if is_manual_active {
                                    // 并发撞上手动更新进行中：只挂接监控并暂缓执行，不清空原自动补试与到期时间。
                                    if let Some(check) = post_running_check {
                                        if !s.update_paused {
                                            update_active_target(&mut s.active_watch, check.target);
                                        }
                                        if check.clear_retry {
                                            s.reset_all_retry();
                                        } else if s.retry_deadline.is_none() && s.pending_retry.is_some() {
                                            s.retry_deadline = consumed_deadline;
                                        }
                                    }
                                } else {
                                    // 保留当前故障/忙碌预算计数，避免下载反复失败时无限重启循环。
                                    s.pending_retry = None;
                                    s.retry_deadline = None;
                                    s.state_change_dirty = false;
                                    s.recovery_dirty = false;
                                    s.rechecked_lock_busy = false;
                                    let in_flight_retry = s.in_flight_retry.take();
                                    if let Some(check) = post_running_check {
                                        if check.target.is_some() {
                                            if !s.update_paused {
                                                update_active_target(&mut s.active_watch, check.target);
                                            }
                                            if check.clear_retry {
                                                s.reset_all_retry();
                                            }
                                        } else {
                                            s.active_watch = None;
                                            if let Some(kind) = check.retry.or(in_flight_retry) {
                                                s.arm_retry(kind);
                                            } else if check.clear_retry {
                                                s.reset_all_retry();
                                            }
                                        }
                                    }
                                }
                            }
                            Outcome::Idle => {
                                s.active_watch = None;
                                s.reset_all_retry();
                            }
                            Outcome::Waiting(busy_kind) => {
                                s.active_watch = None;
                                s.in_flight_retry = None;
                                let kind = RetryKind::Busy(busy_kind);
                                let inbox_finished_during_run =
                                    busy_kind == BusyKind::Command && s.inbox_sync_seq != start_inbox_seq;
                                let had_event =
                                    s.state_change_dirty || s.recovery_dirty || inbox_finished_during_run;
                                s.state_change_dirty = false;
                                s.recovery_dirty = false;
                                if had_event {
                                    s.pending_retry = Some(kind);
                                    s.rechecked_lock_busy = false;
                                    s.immediate = true;
                                    s.explicit_request = false;
                                } else {
                                    s.arm_or_keep_retry(kind);
                                }
                            }
                            Outcome::Failed => {
                                s.active_watch = None;
                                s.in_flight_retry = None;
                                s.state_change_dirty = false;
                                let had_recovery = s.recovery_dirty;
                                s.recovery_dirty = false;
                                if had_recovery {
                                    s.pending_retry = Some(RetryKind::Failure);
                                    s.rechecked_lock_busy = false;
                                    s.immediate = true;
                                    s.explicit_request = false;
                                } else {
                                    s.arm_or_keep_retry(RetryKind::Failure);
                                }
                            }
                        }
                    }
                }

                on_outcome(outcome);
            }
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CheckResult {
    pub paused: bool,
    pub active: bool,
    pub is_auto: bool,
    pub retry: Option<RetryKind>,
    pub clear_retry: bool,
    pub has_record: bool,
    pub target: Option<UpdateWatchTarget>,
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
        let state_path = data.join("update.json");
        let mut runner_stamp = FileStamp::of(&runner);
        let had_runner = runner_stamp.exists;
        let guard_err = if had_runner {
            // guard 会在更新进程意外退出时负责恢复。
            let err = cfg.wait_update().is_err();
            runner_stamp = FileStamp::of(&runner);
            err
        } else {
            false
        };

        // 仅在仍存在 update-active 时取 state_stamp，避免无更新记录时的额外 stat，并确保读取窗口内的新写入会被 kqueue 捕获。
        let state_stamp = if runner_stamp.exists { FileStamp::of(&state_path) } else { FileStamp::default() };
        // 在 guard 之后读取状态，确保进程中断恢复出的 failed/manual/success 当次即生效。
        let state: serde_json::Value =
            fs::read(&state_path).ok().and_then(|v| serde_json::from_slice(&v).ok()).unwrap_or_default();
        let is_auto = state["auto"] == true;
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

        if runner_stamp.exists {
            let active_guard = !had_runner || guard_err;
            let paused = active_guard && state["frozen"] == true;
            let active = active_guard && matches!(state["status"].as_str(), None | Some("running"));
            let watch_proc = active_guard && state["status"] != "manual";
            let pid = state["pid"].as_u64().and_then(|v| u32::try_from(v).ok()).filter(|&p| p > 0);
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
            let target = Some(UpdateWatchTarget {
                pid,
                runner_stamp,
                state_stamp,
                watch_proc,
                rechecked_dead_pid: false,
            });
            return CheckResult { paused, active, is_auto, retry: None, clear_retry, has_record, target };
        }
        let version = fs::read_to_string(bundle.runtime.join("VERSION")).unwrap_or_default();
        let target = version.trim();
        if !target.is_empty() && !runner_stamp.exists {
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
                            return CheckResult {
                                paused: true,
                                active: false,
                                is_auto,
                                clear_retry: true,
                                retry: None,
                                has_record,
                                target: None,
                            };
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
                if is_auto {
                    match state["status"].as_str() {
                        Some("waiting") => {
                            let msg = state["message"].as_str().unwrap_or("");
                            retry = Some(RetryKind::Busy(classify_busy(msg)));
                        }
                        Some("failed") if state["retry"] == true => retry = Some(RetryKind::Failure),
                        Some("failed" | "manual" | "success") => clear_retry = true,
                        _ => {}
                    }
                } else if matches!(state["status"].as_str(), Some("manual" | "success"))
                    || (state["status"] == "failed" && state["retry"] != true)
                {
                    clear_retry = true;
                }
            }
        }
        CheckResult { paused: false, active: false, is_auto, retry, clear_retry, has_record, target: None }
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
