//! 事件驱动的后台监听：复用服务端 `/api/stream` SSE 接收状态变化与更新事件，
//! 首连和变化才拉取 `/api/inbox`，空闲心跳不查库、不读更新文件、不启动更新命令。
use crate::{Config, inbox::{Item, Seen}, message, refresh_tray, update};
use std::{
    io::{BufRead, BufReader},
    sync::{Arc, Condvar, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager};
use tauri_plugin_notification::NotificationExt;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const READ_TIMEOUT: Duration = Duration::from_secs(45);
const RECONNECT_RETRY: Duration = Duration::from_secs(5);
const UPDATE_WAIT: Duration = Duration::from_secs(2);
const STOPPED_MIN_WAIT: Duration = Duration::from_secs(2);
const STOPPED_MAX_WAIT: Duration = Duration::from_secs(30);
const INBOX_RETRY_MAX: Duration = Duration::from_secs(30);
const MAX_INBOX_RETRIES: u32 = 6;

fn inbox_retry_delay(attempt: u32) -> Duration {
    Duration::from_secs(2 << attempt.min(4)).min(INBOX_RETRY_MAX)
}

/// 供主线程窗口重开或更新线程唤醒处于断线/停服等待中的监听线程。
pub struct Wake {
    notified: Mutex<bool>,
    cv: Condvar,
}

impl Wake {
    pub fn new() -> Self {
        Self { notified: Mutex::new(false), cv: Condvar::new() }
    }

    pub fn notify(&self) {
        *self.notified.lock().unwrap() = true;
        self.cv.notify_all();
    }

    pub fn wait_timeout(&self, dur: Duration) -> bool {
        let guard = self.notified.lock().unwrap();
        let (mut guard, _) = self.cv.wait_timeout_while(guard, dur, |v| !*v).unwrap();
        let woke = *guard;
        *guard = false;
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

fn apply_check_result(trigger: &Option<update::Trigger>, check: update::CheckResult) {
    let Some(t) = trigger else { return };
    if check.active && !check.paused {
        t.monitor_active();
    } else {
        t.stop_active_monitor();
    }
    if let Some(kind) = check.retry {
        t.schedule_retry(kind);
    } else if check.clear_retry {
        t.clear_retry();
    }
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
    fn spawn(app: AppHandle) -> Self {
        let inner = Arc::new(InboxSyncInner { state: Mutex::new(InboxSyncState::default()), cv: Condvar::new() });
        let worker = Arc::clone(&inner);
        thread::spawn(move || run_inbox_sync(app, worker));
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
        s.attempts = 0;
        s.deadline = None;
        s.seq = s.seq.wrapping_add(1);
        self.inner.cv.notify_all();
    }

    fn request(&self, ver: String, force: bool) {
        let mut s = self.inner.state.lock().unwrap();
        if !force && !s.pending && s.synced_ver.as_deref() == Some(ver.as_str()) {
            return;
        }
        s.target_ver = Some(ver);
        s.pending = true;
        s.attempts = 0;
        s.deadline = None;
        s.seq = s.seq.wrapping_add(1);
        self.inner.cv.notify_all();
    }
}

fn run_inbox_sync(app: AppHandle, inner: Arc<InboxSyncInner>) {
    let cfg = app.state::<Config>();
    let (mut seen, mut last) = (Seen::default(), None);
    loop {
        let (ver, req_seq, need_reload, reload_gen) = {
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
                break (s.target_ver.clone().unwrap_or_default(), s.seq, s.reload_on_sync, s.reload_gen);
            }
        };

        if cfg.stopped() {
            let mut s = inner.state.lock().unwrap();
            if s.seq == req_seq {
                s.pending = false;
                s.attempts = 0;
                s.deadline = None;
            }
            continue;
        }

        let mut reload = need_reload;
        let ok = sync_inbox(&app, &cfg, &mut seen, &mut last, &mut reload);

        let mut s = inner.state.lock().unwrap();
        if ok {
            if need_reload && !reload && s.reload_gen == reload_gen {
                s.reload_on_sync = false;
            }
            s.synced_ver = Some(ver);
            if s.seq == req_seq {
                s.pending = false;
                s.attempts = 0;
                s.deadline = None;
            }
        } else if s.seq == req_seq {
            s.attempts = s.attempts.saturating_add(1);
            if s.attempts <= MAX_INBOX_RETRIES {
                s.deadline = Some(Instant::now() + inbox_retry_delay(s.attempts - 1));
            } else {
                s.pending = false;
                s.deadline = None;
            }
        }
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

    let inbox_sync = InboxSync::spawn(app.clone());
    let updates = Arc::new(Mutex::new(update::Watch::new(&cfg)));
    let mut updating = false;
    let trigger = if cfg.bundle.is_some() {
        let wake_handle = app.clone();
        let t = update::Trigger::spawn(app.clone(), Arc::clone(&updates), move |outcome| {
            if outcome == update::Outcome::Running {
                wake_handle.state::<Wake>().notify();
            }
        });
        let check = updates.lock().unwrap().check(&app, &cfg);
        if check.paused {
            updating = true;
            inbox_sync.mark_reload();
        } else if check.active {
            t.monitor_active();
        } else {
            t.request();
        }
        Some(t)
    } else {
        None
    };

    let stream_agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_connect(Some(CONNECT_TIMEOUT))
        .timeout_recv_response(Some(CONNECT_TIMEOUT))
        .timeout_per_read(Some(READ_TIMEOUT))
        .proxy(None)
        .build()
        .into();

    let (mut missed, mut disconnected) = (0u32, false);
    let mut stopped_wait = STOPPED_MIN_WAIT;

    loop {
        if updating {
            let check = updates.lock().unwrap().check(&app, &cfg);
            apply_check_result(&trigger, check);
            if check.paused {
                wake.wait_timeout(UPDATE_WAIT);
                continue;
            }
            updating = false;
        }
        if disconnected && cfg.stopped() {
            missed = 0;
            if let Some(t) = &trigger {
                t.clear_retry();
            }
            if wake.wait_timeout(stopped_wait) {
                stopped_wait = STOPPED_MIN_WAIT;
            } else {
                stopped_wait = (stopped_wait * 2).min(STOPPED_MAX_WAIT);
            }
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
                stopped_wait = STOPPED_MIN_WAIT;
                if disconnected {
                    disconnected = false;
                    let check = updates.lock().unwrap().check(&app, &cfg);
                    apply_check_result(&trigger, check);
                    if check.paused {
                        updating = true;
                        inbox_sync.mark_reload();
                        inbox_sync.pause();
                        continue;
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
                            let force = !stream_synced;
                            stream_synced = true;
                            inbox_sync.request(ver, force);
                        }
                        SseEvent::Update(data) => {
                            let action = parse_update_action(&data);
                            if action.inspect_files {
                                let check = updates.lock().unwrap().check(&app, &cfg);
                                apply_check_result(&trigger, check);
                                if check.paused {
                                    updating = true;
                                    inbox_sync.mark_reload();
                                    inbox_sync.pause();
                                    break;
                                }
                                if action.waiting_fallback && !check.has_record && check.retry.is_none() && !check.clear_retry {
                                    if let Some(t) = &trigger {
                                        t.schedule_retry(update::RetryKind::Busy);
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
                if updating {
                    continue;
                }
                if cfg.stopped() {
                    continue;
                }
                let check = updates.lock().unwrap().check(&app, &cfg);
                apply_check_result(&trigger, check);
                if check.paused {
                    updating = true;
                    inbox_sync.mark_reload();
                    continue;
                }
                // 正常重启或瞬断：先短暂等待再重连，避免立刻误判崩溃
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
                apply_check_result(&trigger, check);
                if check.paused {
                    updating = true;
                    inbox_sync.mark_reload();
                    missed = 0;
                    continue;
                }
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
