//! 仅安装版。检查版本不占用读待办的线程，事务由独立更新器管理。
use super::Config;
use std::{
    fs,
    io::{self, Read, Write},
    os::{fd::{AsFd, OwnedFd}, unix::net::UnixStream},
    path::Path,
    process::{Command, Stdio},
    thread,
    time::Duration,
};
use tauri::{AppHandle, Manager};
use tauri_plugin_notification::NotificationExt;

const CHECK_INTERVAL: Duration = Duration::from_secs(600);

fn next_check(output: &[u8], misses: &mut u32) -> Duration {
    let result = serde_json::from_slice::<serde_json::Value>(output).unwrap_or_default();
    if matches!(result["status"].as_str(), Some("latest" | "waiting" | "skipped" | "running")) {
        *misses = 0;
        return CHECK_INTERVAL;
    }
    // 查询失败、命令没有输出或结果无法识别，依次等 1、2、4、8、10 分钟。
    let retry = Duration::from_secs(60 << (*misses).min(4));
    *misses = misses.saturating_add(1);
    retry.min(CHECK_INTERVAL)
}

pub fn schedule(app: AppHandle) {
    let cfg = app.state::<Config>();
    let mut misses = 0;
    let mut wait = Duration::from_secs(60);
    loop {
        thread::sleep(wait);
        if cfg.stopped() || cfg.home.join("data/update-active").exists() {
            wait = CHECK_INTERVAL;
            continue;
        }
        wait = match cfg.command().args(["update", "--auto"]).stdin(Stdio::null()).output() {
            Ok(output) => next_check(&output.stdout, &mut misses),
            Err(e) => {
                eprintln!("无法检查更新：{e}");
                next_check(&[], &mut misses)
            }
        };
    }
}

/// 进度由独立进程原子替换，停服期间也能看到。只提醒一次，包括重新打开 App 后。
pub struct Watch {
    notified: String,
    attempted: String,
    // 保持连接直到进程退出。即便退出耗时较长，也只会有一个接班进程。
    restarting: Option<UnixStream>,
}

impl Watch {
    pub fn new(cfg: &Config) -> Self {
        Self {
            notified: fs::read_to_string(cfg.home.join("data/update-notified")).unwrap_or_default(),
            attempted: String::new(),
            restarting: None,
        }
    }

    /// 返回是否应暂停访问服务。下载时继续读取待办。
    pub fn paused(&mut self, app: &AppHandle, cfg: &Config) -> bool {
        if self.restarting.is_some() {
            return true;
        }
        let Some(bundle) = &cfg.bundle else { return false };
        let data = cfg.home.join("data");
        let state: serde_json::Value =
            fs::read(data.join("update.json")).ok().and_then(|v| serde_json::from_slice(&v).ok()).unwrap_or_default();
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

        // 不能用 current_exe() 找新版，交换后旧进程可能仍指向已挪走的旧包。
        let runner = data.join("update-active");
        if runner.exists() {
            // guard 会在更新进程意外退出时负责恢复。
            return cfg.wait_update().is_err() && state["frozen"] == true;
        }
        let version = fs::read_to_string(bundle.runtime.join("VERSION")).unwrap_or_default();
        let target = version.trim();
        if target.is_empty() || runner.exists() {
            return false;
        }
        let marker = data.join("update-restart");
        if target == app.package_info().version.to_string() {
            self.attempted.clear();
            if marker.exists() {
                let _ = fs::remove_file(marker);
            }
            return false;
        }
        if self.attempted == target {
            return false;
        }
        self.attempted = target.into();
        let Some(contents) = bundle.runtime.parent().and_then(Path::parent) else { return false };
        match restart(app, &contents.join("MacOS/gatehelm"), &marker, target) {
            Ok(connection) => {
                self.restarting = Some(connection);
                app.exit(0);
                true
            }
            Err(e) => {
                eprintln!("Gatehelm 保持运行，未重启到 v{target}：{e}");
                false
            }
        }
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
