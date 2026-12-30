//! macOS 原生事件监听原语：基于 kqueue（EVFILT_VNODE / EVFILT_PROC / EVFILT_READ / EVFILT_USER）、
//! PF_ROUTE 路由变化套接字与一次性 flock 释放通知，避免停服等待、更新中与失败重试的定时探盘或轮询。
use std::{
    ffi::{CString, c_int, c_void},
    fs, io,
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd, RawFd},
        unix::{ffi::OsStrExt, fs::MetadataExt},
    },
    path::Path,
    ptr,
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

const EVFILT_READ: i16 = -1;
const EVFILT_VNODE: i16 = -4;
const EVFILT_PROC: i16 = -5;
const EVFILT_USER: i16 = -10;

const EV_ADD: u16 = 0x0001;
const EV_DELETE: u16 = 0x0002;
const EV_ENABLE: u16 = 0x0004;
const EV_ONESHOT: u16 = 0x0010;
const EV_CLEAR: u16 = 0x0020;

pub const NOTE_DELETE: u32 = 0x0001;
pub const NOTE_WRITE: u32 = 0x0002;
pub const NOTE_EXTEND: u32 = 0x0004;
pub const NOTE_RENAME: u32 = 0x0020;
pub const NOTE_REVOKE: u32 = 0x0040;
const NOTE_EXIT: u32 = 0x8000_0000;
const NOTE_TRIGGER: u32 = 0x0100_0000;

pub const VNODE_DIR_FLAGS: u32 = NOTE_WRITE | NOTE_DELETE | NOTE_RENAME | NOTE_REVOKE;
/// 仅监听内容修改、截断、删除与改名，排除 NOTE_ATTRIB 以避免 macOS 异步写入 com.apple.provenance 等扩展属性误唤醒。
pub const VNODE_FILE_FLAGS: u32 = NOTE_WRITE | NOTE_EXTEND | NOTE_DELETE | NOTE_RENAME | NOTE_REVOKE;
pub const VNODE_STOPPED_FLAGS: u32 = NOTE_DELETE | NOTE_RENAME | NOTE_REVOKE;

const O_RDONLY: c_int = 0x0000;
const O_NONBLOCK: c_int = 0x0004;
const O_EVTONLY: c_int = 0x8000;
const O_CLOEXEC: c_int = 0x0100_0000;

const F_SETFD: c_int = 2;
const FD_CLOEXEC: c_int = 1;
const F_GETFL: c_int = 3;
const F_SETFL: c_int = 4;

const LOCK_SH: c_int = 0x01;
const LOCK_NB: c_int = 0x04;

const PF_ROUTE: c_int = 17;
const SOCK_RAW: c_int = 3;

const RTM_ADD: u8 = 1;
const RTM_DELETE: u8 = 2;
const RTM_CHANGE: u8 = 3;
const RTM_NEWADDR: u8 = 12;
const RTM_DELADDR: u8 = 13;
const RTM_IFINFO: u8 = 14;

const EINTR: i32 = 4;
const ESRCH: i32 = 3;
const EWOULDBLOCK: i32 = 35;

const WAKE_IDENT: usize = 1;
const LOCK_IDENT: usize = 2;

pub const TOKEN_WAKE: usize = 1;
pub const TOKEN_VNODE_DIR: usize = 2;
pub const TOKEN_VNODE_FILE: usize = 6;
pub const TOKEN_PROC: usize = 3;
pub const TOKEN_ROUTE: usize = 4;
pub const TOKEN_LOCK: usize = 5;

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct KEvent {
    ident: usize,
    filter: i16,
    flags: u16,
    fflags: u32,
    data: isize,
    udata: *mut c_void,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Timespec {
    tv_sec: i64,
    tv_nsec: i64,
}

const _: () = assert!(std::mem::size_of::<KEvent>() == 32);
const _: () = assert!(std::mem::size_of::<Timespec>() == 16);

unsafe extern "C" {
    fn kqueue() -> c_int;
    fn kevent(
        kq: c_int,
        changelist: *const KEvent,
        nchanges: c_int,
        eventlist: *mut KEvent,
        nevents: c_int,
        timeout: *const Timespec,
    ) -> c_int;
    fn open(path: *const std::ffi::c_char, oflag: c_int, ...) -> c_int;
    fn fcntl(fd: c_int, cmd: c_int, ...) -> c_int;
    fn flock(fd: c_int, operation: c_int) -> c_int;
    fn socket(domain: c_int, ty: c_int, protocol: c_int) -> c_int;
    fn read(fd: c_int, buf: *mut c_void, nbyte: usize) -> isize;
}

/// 路径的元数据快照，用于过滤同目录无关文件变化，避免误触发 guard 或读盘。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct FileStamp {
    pub exists: bool,
    dev: u64,
    ino: u64,
    len: u64,
    mtime_sec: i64,
    mtime_nsec: i64,
}

impl FileStamp {
    pub fn of(path: &Path) -> Self {
        match fs::symlink_metadata(path) {
            Ok(m) => Self {
                exists: true,
                dev: m.dev(),
                ino: m.ino(),
                len: m.len(),
                mtime_sec: m.mtime(),
                mtime_nsec: m.mtime_nsec(),
            },
            Err(_) => Self::default(),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProcWatch {
    Watching,
    AlreadyExited,
    Unavailable,
}

/// 跨线程安全唤醒句柄；持有 Arc<OwnedFd> 防止 kqueue 关闭后发生 fd 复用竞态。
#[derive(Clone)]
pub struct Waker {
    kq: Arc<OwnedFd>,
    ident: usize,
    token: usize,
}

impl Waker {
    pub fn wake(&self) {
        let ev = KEvent {
            ident: self.ident,
            filter: EVFILT_USER,
            flags: 0,
            fflags: NOTE_TRIGGER,
            data: 0,
            udata: self.token as *mut c_void,
        };
        unsafe {
            let _ = kevent(self.kq.as_raw_fd(), &ev, 1, ptr::null_mut(), 0, ptr::null());
        }
    }
}

pub struct Kqueue {
    fd: Arc<OwnedFd>,
}

impl Kqueue {
    pub fn new() -> io::Result<Self> {
        let raw = unsafe { kqueue() };
        if raw < 0 {
            return Err(io::Error::last_os_error());
        }
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        set_cloexec(fd.as_raw_fd());
        let regs = [
            KEvent {
                ident: WAKE_IDENT,
                filter: EVFILT_USER,
                flags: EV_ADD | EV_ENABLE | EV_CLEAR,
                fflags: 0,
                data: 0,
                udata: TOKEN_WAKE as *mut c_void,
            },
            KEvent {
                ident: LOCK_IDENT,
                filter: EVFILT_USER,
                flags: EV_ADD | EV_ENABLE | EV_CLEAR,
                fflags: 0,
                data: 0,
                udata: TOKEN_LOCK as *mut c_void,
            },
        ];
        let rc = unsafe { kevent(fd.as_raw_fd(), regs.as_ptr(), regs.len() as c_int, ptr::null_mut(), 0, ptr::null()) };
        if rc < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self { fd: Arc::new(fd) })
    }

    pub fn waker(&self) -> Waker {
        Waker { kq: Arc::clone(&self.fd), ident: WAKE_IDENT, token: TOKEN_WAKE }
    }

    pub fn lock_waker(&self) -> Waker {
        Waker { kq: Arc::clone(&self.fd), ident: LOCK_IDENT, token: TOKEN_LOCK }
    }

    /// 以 O_EVTONLY 打开路径并注册 EVFILT_VNODE；返回 OwnedFd，丢弃即自动解除监听。
    pub fn watch_vnode(&self, path: &Path, fflags: u32, token: usize) -> Option<OwnedFd> {
        let cpath = CString::new(path.as_os_str().as_bytes()).ok()?;
        let raw = unsafe { open(cpath.as_ptr(), O_EVTONLY | O_CLOEXEC) };
        if raw < 0 {
            return None;
        }
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        let ev = KEvent {
            ident: fd.as_raw_fd() as usize,
            filter: EVFILT_VNODE,
            flags: EV_ADD | EV_ENABLE | EV_CLEAR,
            fflags,
            data: 0,
            udata: token as *mut c_void,
        };
        let rc = unsafe { kevent(self.fd.as_raw_fd(), &ev, 1, ptr::null_mut(), 0, ptr::null()) };
        if rc < 0 {
            return None;
        }
        Some(fd)
    }

    /// 监听进程退出（EVFILT_PROC / NOTE_EXIT，一次性触发）。进程已退出时返回 AlreadyExited。
    /// 传入 nevents=0，避免误消费队列中已到达的 EVFILT_USER/EVFILT_VNODE 事件。
    pub fn watch_proc_exit(&self, pid: u32, token: usize) -> ProcWatch {
        if pid == 0 || pid == std::process::id() {
            return ProcWatch::Unavailable;
        }
        let ev = KEvent {
            ident: pid as usize,
            filter: EVFILT_PROC,
            flags: EV_ADD | EV_ENABLE | EV_ONESHOT,
            fflags: NOTE_EXIT,
            data: 0,
            udata: token as *mut c_void,
        };
        let rc = unsafe { kevent(self.fd.as_raw_fd(), &ev, 1, ptr::null_mut(), 0, ptr::null()) };
        if rc < 0 {
            let err = io::Error::last_os_error().raw_os_error().unwrap_or_default();
            return if err == ESRCH { ProcWatch::AlreadyExited } else { ProcWatch::Unavailable };
        }
        ProcWatch::Watching
    }

    pub fn unwatch_proc_exit(&self, pid: u32) {
        if pid == 0 {
            return;
        }
        let ev = KEvent {
            ident: pid as usize,
            filter: EVFILT_PROC,
            flags: EV_DELETE,
            fflags: 0,
            data: 0,
            udata: ptr::null_mut(),
        };
        unsafe {
            let _ = kevent(self.fd.as_raw_fd(), &ev, 1, ptr::null_mut(), 0, ptr::null());
        }
    }

    /// 监听 macOS 内核路由/网卡/睡眠恢复事件（PF_ROUTE 非阻塞套接字）。
    pub fn watch_route(&self, token: usize) -> Option<OwnedFd> {
        let raw = unsafe { socket(PF_ROUTE, SOCK_RAW, 0) };
        if raw < 0 {
            return None;
        }
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        set_cloexec(fd.as_raw_fd());
        set_nonblock(fd.as_raw_fd());
        let ev = KEvent {
            ident: fd.as_raw_fd() as usize,
            filter: EVFILT_READ,
            flags: EV_ADD | EV_ENABLE | EV_CLEAR,
            fflags: 0,
            data: 0,
            udata: token as *mut c_void,
        };
        let rc = unsafe { kevent(self.fd.as_raw_fd(), &ev, 1, ptr::null_mut(), 0, ptr::null()) };
        if rc < 0 {
            return None;
        }
        Some(fd)
    }

    /// 阻塞等待任意事件或超时；timeout 为 None 时完全由内核事件唤醒，无定时采样。
    /// 超时返回 `Ok(vec![])`；内核调用出错时返回 `Err`，避免调用方在坏句柄上空转。
    pub fn wait(&self, timeout: Option<Duration>) -> io::Result<Vec<usize>> {
        let deadline = timeout.map(|d| Instant::now() + d);
        let mut events = [KEvent::default(); 16];
        loop {
            let ts_val;
            let ts_ptr = match deadline {
                None => ptr::null(),
                Some(end) => {
                    let rem = end.saturating_duration_since(Instant::now());
                    ts_val = Timespec { tv_sec: rem.as_secs() as i64, tv_nsec: rem.subsec_nanos() as i64 };
                    &ts_val as *const Timespec
                }
            };
            let n = unsafe {
                kevent(self.fd.as_raw_fd(), ptr::null(), 0, events.as_mut_ptr(), events.len() as c_int, ts_ptr)
            };
            if n < 0 {
                let err = io::Error::last_os_error();
                if err.raw_os_error() == Some(EINTR) {
                    continue;
                }
                return Err(err);
            }
            if n == 0 {
                return Ok(vec![]);
            }
            let mut tokens = Vec::with_capacity(n as usize);
            for ev in &events[..n as usize] {
                tokens.push(ev.udata as usize);
            }
            return Ok(tokens);
        }
    }
}

/// 排空 PF_ROUTE 套接字并判断是否存在真实的网络/路由/接口/地址变化。
pub fn drain_route_changed(fd: &OwnedFd) -> bool {
    let mut buf = [0u8; 4096];
    let mut changed = false;
    loop {
        let n = unsafe { read(fd.as_raw_fd(), buf.as_mut_ptr() as *mut c_void, buf.len()) };
        if n <= 0 {
            break;
        }
        if n >= 4 {
            let rtm_type = buf[3];
            if matches!(rtm_type, RTM_ADD | RTM_DELETE | RTM_CHANGE | RTM_NEWADDR | RTM_DELADDR | RTM_IFINFO) {
                changed = true;
            }
        }
    }
    changed
}

#[derive(Default)]
struct LockWatchState {
    in_flight: bool,
    waker: Option<Waker>,
}

/// 跨调用复用的排他锁释放监听器：在途等待线程始终唤醒最新注册的 Waker，
/// 避免 kqueue 切换或重建后锁释放通知落到已废弃队列导致漏恢复。
#[derive(Clone, Default)]
pub struct LockWatcher {
    inner: Arc<Mutex<LockWatchState>>,
}

impl LockWatcher {
    /// 仅当目标锁文件当前被其他进程独占持有（LOCK_EX）时，确保有一次性内核阻塞等待器；
    /// 锁释放后立即关闭句柄（不长期占锁）并唤醒当前 waker。若无人持锁则返回 false，避免空转。
    pub fn watch_release(&self, path: &Path, waker: Waker) -> bool {
        let Ok(cpath) = CString::new(path.as_os_str().as_bytes()) else {
            return false;
        };
        let raw = unsafe { open(cpath.as_ptr(), O_RDONLY | O_CLOEXEC) };
        if raw < 0 {
            return false;
        }
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        let try_rc = unsafe { flock(fd.as_raw_fd(), LOCK_SH | LOCK_NB) };
        if try_rc == 0 {
            // 无人持有排他锁，立即释放句柄，不空转。
            drop(fd);
            return false;
        }
        let err = io::Error::last_os_error().raw_os_error().unwrap_or_default();
        if err != EWOULDBLOCK {
            drop(fd);
            return false;
        }
        {
            let mut state = self.inner.lock().unwrap();
            state.waker = Some(waker);
            if state.in_flight {
                // 已有等待器在内核阻塞中，已将其唤醒目标更新为当前 waker，不重复拉起线程。
                drop(fd);
                return true;
            }
            state.in_flight = true;
        }
        let inner = Arc::clone(&self.inner);
        let spawned = thread::Builder::new().spawn(move || {
            let rc = loop {
                let r = unsafe { flock(fd.as_raw_fd(), LOCK_SH) };
                if r < 0 && io::Error::last_os_error().raw_os_error() == Some(EINTR) {
                    continue;
                }
                break r;
            };
            // 立刻关闭 fd 释放共享锁，避免干扰后续更新进程获取排他锁。
            drop(fd);
            let target = {
                let mut state = inner.lock().unwrap();
                state.in_flight = false;
                state.waker.take()
            };
            if rc == 0 {
                if let Some(w) = target {
                    w.wake();
                }
            }
        });
        if spawned.is_err() {
            let mut state = self.inner.lock().unwrap();
            state.in_flight = false;
            state.waker = None;
            return false;
        }
        true
    }
}

fn set_cloexec(fd: RawFd) {
    unsafe {
        let _ = fcntl(fd, F_SETFD, FD_CLOEXEC);
    }
}

fn set_nonblock(fd: RawFd) {
    unsafe {
        let flags = fcntl(fd, F_GETFL);
        if flags >= 0 {
            let _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK);
        }
    }
}
