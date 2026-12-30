//! 事件驱动的后台监听：复用服务端 `/api/stream` SSE 接收状态变化与更新事件，
//! 停服与更新暂停通过 macOS kqueue 文件/进程事件阻塞等待，静止期间无探盘与重复启动。
use crate::{
    Config,
    event_watch::{
        FileStamp, Kqueue, LockWatcher, ProcWatch, TOKEN_LOCK, TOKEN_PROC, TOKEN_VNODE_DIR, TOKEN_VNODE_FILE,
        TOKEN_WAKE, VNODE_DIR_FLAGS, VNODE_FILE_FLAGS, VNODE_STOPPED_FLAGS, Waker,
    },
    inbox::{Item, Seen},
    message, refresh_tray, update,
};
use std::{
    io::{BufRead, BufReader},
    os::fd::OwnedFd,
    path::Path,
    sync::{Arc, Condvar, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager};
use tauri_plugin_notification::NotificationExt;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const READ_TIMEOUT: Duration = Duration::from_secs(45);
const RECONNECT_RETRY: Duration = Duration::from_secs(5);
const INBOX_RETRY_MAX: Duration = Duration::from_secs(30);
const MAX_INBOX_RETRIES: u32 = 6;
/// kqueue 创建失败时的有界内存重试退避，仅重试 kqueue() 系统调用，不探盘、不空转。
const KQUEUE_RETRY_DELAYS: [Duration; 3] = [
    Duration::from_secs(1),
    Duration::from_secs(2),
    Duration::from_secs(4),
];

fn inbox_retry_delay(attempt: u32) -> Duration {
    Duration::from_secs(2 << attempt.min(4)).min(INBOX_RETRY_MAX)
}

type UserWakeHook = Arc<dyn Fn() + Send + Sync>;

#[derive(Default)]
struct WakeInner {
    notified: bool,
    kqueue_waker: Option<Waker>,
    user_hook: Option<UserWakeHook>,
}

/// 供主线程窗口重开或更新线程唤醒处于断线/停服/更新等待中的监听线程。
pub struct Wake {
    inner: Mutex<WakeInner>,
    cv: Condvar,
}

struct WakeGuard<'a> {
    wake: &'a Wake,
}

impl Drop for WakeGuard<'_> {
    fn drop(&mut self) {
        self.wake.inner.lock().unwrap().kqueue_waker = None;
    }
}

impl Wake {
    pub fn new() -> Self {
        Self { inner: Mutex::new(WakeInner::default()), cv: Condvar::new() }
    }

    pub fn notify(&self) {
        let waker = {
            let mut s = self.inner.lock().unwrap();
            s.notified = true;
            s.kqueue_waker.clone()
        };
        self.cv.notify_all();
        if let Some(w) = waker {
            w.wake();
        }
    }

    /// 用户主动唤起桌面窗口：同时唤醒监听线程并通知待补试的更新触发器。
    pub fn notify_user(&self) {
        let (waker, hook) = {
            let mut s = self.inner.lock().unwrap();
            s.notified = true;
            (s.kqueue_waker.clone(), s.user_hook.clone())
        };
        self.cv.notify_all();
        if let Some(w) = waker {
            w.wake();
        }
        if let Some(h) = hook {
            h();
        }
    }

    fn set_user_hook(&self, hook: impl Fn() + Send + Sync + 'static) {
        self.inner.lock().unwrap().user_hook = Some(Arc::new(hook));
    }

    fn attach_waker(&self, waker: Waker) -> WakeGuard<'_> {
        let already = {
            let mut s = self.inner.lock().unwrap();
            s.kqueue_waker = Some(waker.clone());
            s.notified
        };
        if already {
            waker.wake();
        }
        WakeGuard { wake: self }
    }

    fn take_notified(&self) -> bool {
        let mut s = self.inner.lock().unwrap();
        std::mem::take(&mut s.notified)
    }

    pub fn wait(&self) {
        let guard = self.inner.lock().unwrap();
        let mut guard = self.cv.wait_while(guard, |s| !s.notified).unwrap();
        guard.notified = false;
    }

    pub fn wait_timeout(&self, dur: Duration) -> bool {
        let guard = self.inner.lock().unwrap();
        let (mut guard, _) = self.cv.wait_timeout_while(guard, dur, |s| !s.notified).unwrap();
        let woke = guard.notified;
        guard.notified = false;
        woke
    }
}

#[derive(Debug, PartialEq, Eq)]
enum SseEvent {
    Change(String),
    Update(String),
}

#[derive(Default)]
struct SseParser {
    event: String,
    data: String,
    has_data: bool,
}

impl SseParser {
    fn push_line(&mut self, raw: &str) -> Option<SseEvent> {
        let line = raw.trim_end_matches(['\r', '\n']);
        if line.is_empty() {
            let had_data = self.has_data;
            self.has_data = false;
            let event = std::mem::take(&mut self.event);
            let data = std::mem::take(&mut self.data);
            if !had_data {
                return None;
            }
            return match event.as_str() {
                "change" => Some(SseEvent::Change(data)),
                "update" => Some(SseEvent::Update(data)),
                _ => None,
            };
        }
        if line.starts_with(':') {
            return None;
        }
        let (field, rest) = match line.split_once(':') {
            Some((k, v)) => (k, v.strip_prefix(' ').unwrap_or(v)),
            None => (line, ""),
        };
        match field {
            "event" => {
                self.event.clear();
                self.event.push_str(rest);
            }
            "data" => {
                if self.has_data {
                    self.data.push('\n');
                }
                self.data.push_str(rest);
                self.has_data = true;
            }
            _ => {}
        }
        None
    }
}

#[derive(Clone, Copy, Debug, Default)]
struct UpdateAction {
    trigger_auto: bool,
    inspect_files: bool,
    waiting_fallback: bool,
    clear_retry: bool,
}

fn parse_update_action(data: &str) -> UpdateAction {
    let val = serde_json::from_str::<serde_json::Value>(data).unwrap_or_default();
    let reason = val["reason"].as_str().unwrap_or("");
    UpdateAction {
        trigger_auto: matches!(reason, "release" | "check"),
        inspect_files: matches!(reason, "running" | "success" | "failed" | "manual" | "waiting"),
        waiting_fallback: reason == "waiting",
        clear_retry: matches!(reason, "success" | "manual"),
    }
}

fn apply_check_result(trigger: &Option<update::Trigger>, check: &update::CheckResult) {
    let Some(t) = trigger else { return };
    t.apply_check(check);
}

fn sync_inbox(
    app: &AppHandle,
    cfg: &Config,
    seen: &mut Seen,
    last: &mut Option<Vec<Item>>,
    reload_window: &mut bool,
) -> bool {
    let Some(items) = cfg.inbox() else { return false };
    if *reload_window {
        *reload_window = false;
        if let Some(w) = app.get_webview_window("main") {
            let _ = w.reload();
        }
    }
    for x in seen.update(&items) {
        if let Err(e) = app.notification().builder().title(&x.title).body(&x.text).show() {
            eprintln!("通知发送失败：{e}");
        }
    }
    if last.as_ref() != Some(&items) {
        *last = Some(items.clone());
        let h = app.clone();
        let _ = app.run_on_main_thread(move || refresh_tray(&h, items));
    }
    true
}

#[derive(Default)]
struct InboxSyncState {
    target_ver: Option<String>,
    synced_ver: Option<String>,
    pending: bool,
    notify_update: bool,
    reload_on_sync: bool,
    reload_gen: u64,
    attempts: u32,
    deadline: Option<Instant>,
    seq: u64,
}

struct InboxSyncInner {
    state: Mutex<InboxSyncState>,
    cv: Condvar,
}

/// 独立待办同步线程：首连与变化后立即拉取，失败时按有上限退避补读，成功即停，空闲无请求。
struct InboxSync {
    inner: Arc<InboxSyncInner>,
}

impl InboxSync {
    fn spawn(app: AppHandle, on_synced: Option<Arc<dyn Fn() + Send + Sync>>) -> Self {
        let inner = Arc::new(InboxSyncInner { state: Mutex::new(InboxSyncState::default()), cv: Condvar::new() });
        let worker = Arc::clone(&inner);
        thread::spawn(move || run_inbox_sync(app, worker, on_synced));
        Self { inner }
    }

    fn mark_reload(&self) {
        let mut s = self.inner.state.lock().unwrap();
        s.reload_on_sync = true;
        s.reload_gen = s.reload_gen.wrapping_add(1);
    }

    fn pause(&self) {
        let mut s = self.inner.state.lock().unwrap();
        s.pending = false;
        s.notify_update = false;
        s.attempts = 0;
        s.deadline = None;
        s.seq = s.seq.wrapping_add(1);
        self.inner.cv.notify_all();
    }

    fn request(&self, ver: String, force: bool, notify_update: bool) {
        let mut s = self.inner.state.lock().unwrap();
        if !force && !s.pending && s.synced_ver.as_deref() == Some(ver.as_str()) {
            return;
        }
        s.target_ver = Some(ver);
        s.notify_update = if s.pending { s.notify_update || notify_update } else { notify_update };
        s.pending = true;
        s.attempts = 0;
        s.deadline = None;
        s.seq = s.seq.wrapping_add(1);
        self.inner.cv.notify_all();
    }
}

fn run_inbox_sync(app: AppHandle, inner: Arc<InboxSyncInner>, on_synced: Option<Arc<dyn Fn() + Send + Sync>>) {
    let cfg = app.state::<Config>();
    let (mut seen, mut last) = (Seen::default(), None);
    loop {
        let (ver, req_seq, need_reload, reload_gen, notify_update) = {
            let mut s = inner.state.lock().unwrap();
            loop {
                if !s.pending {
                    s = inner.cv.wait(s).unwrap();
                    continue;
                }
                if let Some(deadline) = s.deadline {
                    let now = Instant::now();
                    if now < deadline {
                        let (guard, _) = inner.cv.wait_timeout(s, deadline - now).unwrap();
                        s = guard;
                        continue;
                    }
                }
                break (
                    s.target_ver.clone().unwrap_or_default(),
                    s.seq,
                    s.reload_on_sync,
                    s.reload_gen,
                    s.notify_update,
                );
            }
        };

        if cfg.stopped() {
            let mut s = inner.state.lock().unwrap();
            if s.seq == req_seq {
                s.pending = false;
                s.notify_update = false;
                s.attempts = 0;
                s.deadline = None;
            }
            continue;
        }

        let mut reload = need_reload;
        let ok = sync_inbox(&app, &cfg, &mut seen, &mut last, &mut reload);

        {
            let mut s = inner.state.lock().unwrap();
            if ok {
                if need_reload && !reload && s.reload_gen == reload_gen {
                    s.reload_on_sync = false;
                }
                s.synced_ver = Some(ver);
                if s.seq == req_seq {
                    s.pending = false;
                    s.notify_update = false;
                    s.attempts = 0;
                    s.deadline = None;
                }
            } else if s.seq == req_seq {
                s.attempts = s.attempts.saturating_add(1);
                if s.attempts <= MAX_INBOX_RETRIES {
                    s.deadline = Some(Instant::now() + inbox_retry_delay(s.attempts - 1));
                } else {
                    s.pending = false;
                    s.notify_update = false;
                    s.deadline = None;
                }
            }
        }
        if ok && notify_update {
            if let Some(cb) = &on_synced {
                cb();
            }
        }
    }
}

/// 确保长期复用的 kqueue 可用；若创建失败，仅对 kqueue() 做有界内存退避重试（不读盘、不空转），
/// 仍失败时纯内存阻塞至下次唤醒再尝试恢复，不以定时探盘兜底。
fn ensure_watch_kqueue(kq: &mut Option<Kqueue>, wake: &Wake) -> bool {
    if kq.is_some() {
        return true;
    }
    if let Ok(fresh) = Kqueue::new() {
        *kq = Some(fresh);
        return true;
    }
    for delay in KQUEUE_RETRY_DELAYS {
        if wake.wait_timeout(delay) {
            if let Ok(fresh) = Kqueue::new() {
                *kq = Some(fresh);
                return true;
            }
            return false;
        }
        if let Ok(fresh) = Kqueue::new() {
            *kq = Some(fresh);
            return true;
        }
    }
    eprintln!("创建事件监听队列失败，已停止定时探盘，等待显式唤醒后恢复");
    wake.wait();
    if let Ok(fresh) = Kqueue::new() {
        *kq = Some(fresh);
        return true;
    }
    false
}

/// 明确停服期间通过长期复用的 macOS kqueue 监听 `data/stopped` 与 `data/` 目录变化；静止无探盘。
fn wait_while_stopped(data_dir: &Path, wake: &Wake, kq: &mut Option<Kqueue>) {
    let stopped_path = data_dir.join("stopped");
    let mut vnode_retries = 0usize;
    loop {
        if !ensure_watch_kqueue(kq, wake) {
            if !stopped_path.exists() {
                return;
            }
            continue;
        }
        let Some(kq_ref) = kq.as_ref() else { continue };
        let _guard = wake.attach_waker(kq_ref.waker());
        let mut fds: Vec<OwnedFd> = Vec::new();
        if let Some(fd) = kq_ref.watch_vnode(data_dir, VNODE_DIR_FLAGS, TOKEN_VNODE_DIR) {
            fds.push(fd);
        }
        if let Some(fd) = kq_ref.watch_vnode(&stopped_path, VNODE_STOPPED_FLAGS, TOKEN_VNODE_FILE) {
            fds.push(fd);
        }
        let stamp = FileStamp::of(&stopped_path);
        if !stamp.exists {
            return;
        }
        let mut broken_kq = false;
        if fds.is_empty() && vnode_retries < KQUEUE_RETRY_DELAYS.len() {
            let delay = KQUEUE_RETRY_DELAYS[vnode_retries];
            vnode_retries += 1;
            match kq_ref.wait(Some(delay)) {
                Ok(tokens) => {
                    if tokens.contains(&TOKEN_WAKE) {
                        wake.take_notified();
                        if !stopped_path.exists() {
                            return;
                        }
                    }
                }
                Err(e) => {
                    eprintln!("停服事件监听等待失败，准备重建队列：{e}");
                    broken_kq = true;
                }
            }
            drop(fds);
            drop(_guard);
            if broken_kq {
                *kq = None;
            }
            continue;
        }
        if !fds.is_empty() {
            vnode_retries = 0;
        }
        loop {
            let tokens = match kq_ref.wait(None) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("停服事件监听等待失败，准备重建队列：{e}");
                    broken_kq = true;
                    break;
                }
            };
            let mut rearm = false;
            for tok in tokens {
                match tok {
                    TOKEN_WAKE => {
                        wake.take_notified();
                        if !stopped_path.exists() {
                            return;
                        }
                        if fds.is_empty() {
                            vnode_retries = 0;
                            rearm = true;
                        }
                    }
                    TOKEN_VNODE_FILE | TOKEN_VNODE_DIR => {
                        let now = FileStamp::of(&stopped_path);
                        if !now.exists {
                            return;
                        }
                        if now != stamp {
                            rearm = true;
                        }
                    }
                    _ => {}
                }
            }
            if rearm {
                break;
            }
        }
        drop(fds);
        drop(_guard);
        if broken_kq {
            *kq = None;
        }
    }
}

/// 更新冻结/手工恢复期间通过长期复用的 kqueue 监听 `update-active` / `update.json`、更新进程退出与锁释放；静止无探盘。
fn wait_paused_update(
    home: &Path,
    target: &mut update::UpdateWatchTarget,
    wake: &Wake,
    kq: &mut Option<Kqueue>,
    lock_watcher: &LockWatcher,
) {
    let data_dir = home.join("data");
    let runner = data_dir.join("update-active");
    let state_path = data_dir.join("update.json");
    let lock_path = data_dir.join("update.lock");
    if !ensure_watch_kqueue(kq, wake) {
        return;
    }
    let Some(kq_ref) = kq.as_ref() else { return };
    let _guard = wake.attach_waker(kq_ref.waker());
    let mut fds: Vec<OwnedFd> = Vec::new();
    let dir_to_watch = if data_dir.exists() { data_dir.as_path() } else { home };
    if let Some(fd) = kq_ref.watch_vnode(dir_to_watch, VNODE_DIR_FLAGS, TOKEN_VNODE_DIR) {
        fds.push(fd);
    }
    if let Some(fd) = kq_ref.watch_vnode(&runner, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
        fds.push(fd);
    }
    if let Some(fd) = kq_ref.watch_vnode(&state_path, VNODE_FILE_FLAGS, TOKEN_VNODE_FILE) {
        fds.push(fd);
    }

    let mut watched_pid: Option<u32> = None;
    if target.watch_proc {
        let proc_res = match target.pid {
            Some(pid) => kq_ref.watch_proc_exit(pid, TOKEN_PROC),
            None => ProcWatch::Unavailable,
        };
        match proc_res {
            ProcWatch::Watching => watched_pid = target.pid,
            ProcWatch::AlreadyExited | ProcWatch::Unavailable => {
                if !lock_watcher.watch_release(&lock_path, kq_ref.lock_waker()) && !target.rechecked_dead_pid {
                    target.rechecked_dead_pid = true;
                    return;
                }
            }
        }
    }

    if FileStamp::of(&runner) != target.runner_stamp || FileStamp::of(&state_path) != target.state_stamp {
        if let Some(pid) = watched_pid {
            kq_ref.unwatch_proc_exit(pid);
        }
        return;
    }

    loop {
        let tokens = match kq_ref.wait(None) {
            Ok(t) => t,
            Err(e) => {
                eprintln!("更新暂停监听等待失败，准备重建队列：{e}");
                break;
            }
        };
        for tok in tokens {
            match tok {
                TOKEN_PROC | TOKEN_LOCK | TOKEN_VNODE_FILE => {
                    if let Some(pid) = watched_pid {
                        kq_ref.unwatch_proc_exit(pid);
                    }
                    return;
                }
                TOKEN_VNODE_DIR => {
                    if FileStamp::of(&runner) != target.runner_stamp || FileStamp::of(&state_path) != target.state_stamp
                    {
                        if let Some(pid) = watched_pid {
                            kq_ref.unwatch_proc_exit(pid);
                        }
                        return;
                    }
                }
                TOKEN_WAKE => {
                    wake.take_notified();
                    if FileStamp::of(&runner) != target.runner_stamp || FileStamp::of(&state_path) != target.state_stamp
                    {
                        if let Some(pid) = watched_pid {
                            kq_ref.unwatch_proc_exit(pid);
                        }
                        return;
                    }
                }
                _ => {}
            }
        }
    }
    if let Some(pid) = watched_pid {
        kq_ref.unwatch_proc_exit(pid);
    }
    drop(fds);
    drop(_guard);
    *kq = None;
}

fn merge_paused_target(
    prev: Option<update::UpdateWatchTarget>,
    next: Option<update::UpdateWatchTarget>,
) -> Option<update::UpdateWatchTarget> {
    match (prev, next) {
        (Some(old), Some(mut fresh)) => {
            if old.same_snapshot(&fresh) {
                fresh.rechecked_dead_pid = old.rechecked_dead_pid;
            }
            Some(fresh)
        }
        (_, fresh) => fresh,
    }
}

/// 后台线程：等服务就绪后打开看板，随后通过 `/api/stream` 事件驱动同步待办与更新状态。
pub fn run(app: AppHandle) {
    let cfg = app.state::<Config>();
    let wake = app.state::<Wake>();
    while let Err(e) = cfg.wait_update().and_then(|_| cfg.bootstrap_if_needed(&|text, detail| message(&app, text, detail))) {
        eprintln!("运行环境没有准备好：{e}");
        message(&app, "运行环境没有准备好，30 秒后重试", &e);
        thread::sleep(Duration::from_secs(30));
    }
    while let Err(e) = cfg.start() {
        message(&app, "平台服务没有启动，10 秒后重试", &e);
        thread::sleep(Duration::from_secs(10));
    }
    if let (Some(w), Ok(url)) = (app.get_webview_window("main"), cfg.base.parse()) {
        let _ = w.navigate(url);
    }

    let updates = Arc::new(Mutex::new(update::Watch::new(&cfg)));
    let mut paused_update: Option<Option<update::UpdateWatchTarget>> = None;
    let trigger = if cfg.bundle.is_some() {
        let wake_handle = app.clone();
        let t = update::Trigger::spawn(app.clone(), Arc::clone(&updates), move |outcome| {
            if outcome == update::Outcome::Running {
                wake_handle.state::<Wake>().notify();
            }
        });
        let user_trigger = t.clone();
        wake.set_user_hook(move || user_trigger.on_user_wake());
        Some(t)
    } else {
        None
    };

    let inbox_cb: Option<Arc<dyn Fn() + Send + Sync>> = trigger.as_ref().map(|t| {
        let cb_t = t.clone();
        Arc::new(move || cb_t.on_inbox_synced()) as Arc<dyn Fn() + Send + Sync>
    });
    let inbox_sync = InboxSync::spawn(app.clone(), inbox_cb);

    let (mut missed, mut disconnected, mut service_disconnected, mut resumed_from_pause) = (0u32, false, false, false);
    if let Some(t) = &trigger {
        let check = updates.lock().unwrap().check(&app, &cfg);
        if check.paused {
            t.apply_check(&check);
            paused_update = Some(check.target);
            resumed_from_pause = true;
            inbox_sync.mark_reload();
        } else if let Some(target) = check.target {
            t.monitor_active(target);
        } else {
            t.request();
        }
    }

    let stream_agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_connect(Some(CONNECT_TIMEOUT))
        .timeout_recv_response(Some(CONNECT_TIMEOUT))
        .timeout_per_read(Some(READ_TIMEOUT))
        .proxy(None)
        .build()
        .into();

    // 启动时创建并长期复用单个 kqueue 与锁释放监听器，避免反复建队列与跨调用丢锁通知。
    let mut kq = match Kqueue::new() {
        Ok(k) => Some(k),
        Err(e) => {
            eprintln!("创建主监听事件队列失败，将在进入等待时重试恢复：{e}");
            None
        }
    };
    let pause_lock_watcher = LockWatcher::default();
    let mut last_change_ver: Option<String> = None;

    loop {
        if let Some(paused_slot) = &mut paused_update {
            if let Some(target) = paused_slot {
                wait_paused_update(&cfg.home, target, &wake, &mut kq, &pause_lock_watcher);
            } else {
                // 已触发接班重启，纯内存静默等待旧进程退出，不再重复探测。
                wake.wait();
                continue;
            }
            let prev = paused_slot.take();
            let check = updates.lock().unwrap().check(&app, &cfg);
            apply_check_result(&trigger, &check);
            if check.paused {
                *paused_slot = merge_paused_target(prev, check.target);
                continue;
            }
            paused_update = None;
        }
        if disconnected && cfg.stopped() {
            missed = 0;
            service_disconnected = false;
            resumed_from_pause = false;
            if let Some(t) = &trigger {
                t.clear_retry();
                t.stop_active_monitor();
            }
            wait_while_stopped(&cfg.home.join("data"), &wake, &mut kq);
            continue;
        }
        let response = stream_agent
            .get(format!("{}/api/stream", cfg.base))
            .header("Accept", "text/event-stream")
            .header("Cache-Control", "no-cache")
            .call();
        match response {
            Ok(resp) => {
                missed = 0;
                let notify_reconnect = service_disconnected;
                let suppress_initial_inbox_wake = resumed_from_pause && !service_disconnected;
                service_disconnected = false;
                resumed_from_pause = false;
                if disconnected {
                    let check = updates.lock().unwrap().check(&app, &cfg);
                    apply_check_result(&trigger, &check);
                    if check.paused {
                        paused_update = Some(check.target);
                        service_disconnected = notify_reconnect;
                        resumed_from_pause = !notify_reconnect;
                        inbox_sync.mark_reload();
                        inbox_sync.pause();
                        continue;
                    }
                    if notify_reconnect {
                        if let Some(t) = &trigger {
                            t.on_reconnect();
                        }
                    }
                }
                let mut reader = BufReader::new(resp.into_body().into_reader());
                let mut parser = SseParser::default();
                let mut stream_synced = false;
                let mut line = String::new();
                loop {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) | Err(_) => break,
                        Ok(_) => {}
                    }
                    let Some(event) = parser.push_line(&line) else { continue };
                    match event {
                        SseEvent::Change(ver) => {
                            let first = !stream_synced;
                            stream_synced = true;
                            let version_changed =
                                last_change_ver.as_deref().is_some_and(|prev| prev != ver.as_str());
                            last_change_ver = Some(ver.clone());
                            let notify_update = !(first && suppress_initial_inbox_wake);
                            inbox_sync.request(ver, first, notify_update);
                            if !first || version_changed {
                                if let Some(t) = &trigger {
                                    t.on_state_change();
                                }
                            }
                        }
                        SseEvent::Update(data) => {
                            let action = parse_update_action(&data);
                            if action.inspect_files {
                                let check = updates.lock().unwrap().check(&app, &cfg);
                                apply_check_result(&trigger, &check);
                                if check.paused {
                                    paused_update = Some(check.target);
                                    inbox_sync.mark_reload();
                                    inbox_sync.pause();
                                    break;
                                }
                                if action.waiting_fallback && !check.has_record && check.retry.is_none() && !check.clear_retry {
                                    if let Some(t) = &trigger {
                                        t.schedule_retry(update::RetryKind::Busy(update::BusyKind::Workload));
                                    }
                                }
                            }
                            if action.clear_retry {
                                if let Some(t) = &trigger {
                                    t.clear_retry();
                                }
                            }
                            if action.trigger_auto {
                                if let Some(t) = &trigger {
                                    t.request();
                                }
                            }
                        }
                    }
                }
                disconnected = true;
                inbox_sync.pause();
                if paused_update.is_some() {
                    // 自身因更新冻结主动断开 SSE，不视为服务故障后的恢复重连。
                    resumed_from_pause = true;
                    continue;
                }
                if cfg.stopped() {
                    continue;
                }
                let check = updates.lock().unwrap().check(&app, &cfg);
                apply_check_result(&trigger, &check);
                if check.paused {
                    paused_update = Some(check.target);
                    resumed_from_pause = true;
                    inbox_sync.mark_reload();
                    continue;
                }
                // 正常重启或瞬断：先短暂等待再重连，避免立刻误判崩溃，且不新增额外文件探测
                service_disconnected = true;
                resumed_from_pause = false;
                missed = 1;
                wake.wait_timeout(RECONNECT_RETRY);
            }
            Err(_) => {
                disconnected = true;
                inbox_sync.pause();
                if cfg.stopped() {
                    continue;
                }
                let check = updates.lock().unwrap().check(&app, &cfg);
                apply_check_result(&trigger, &check);
                if check.paused {
                    paused_update = Some(check.target);
                    resumed_from_pause = true;
                    inbox_sync.mark_reload();
                    missed = 0;
                    continue;
                }
                service_disconnected = true;
                resumed_from_pause = false;
                missed += 1;
                // 连续约 15 秒没有响应才拉起，避免和正常重启冲突
                if missed >= 3 {
                    missed = 0;
                    if let Err(e) = cfg.start() {
                        eprintln!("拉起服务失败：{e}");
                    }
                    continue;
                }
                wake.wait_timeout(RECONNECT_RETRY);
            }
        }
    }
}
