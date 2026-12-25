//! 桌面外壳：拉起后台服务、显示看板、菜单栏待办数、系统通知。业务规则都在后台服务里。
//! 两种运行方式：本机开发直接用仓库里的代码；安装版自带代码，首次启动在用户目录里初始化环境。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod inbox;

use inbox::{Item, List, Seen, board_url};
use std::{
    ffi::OsString,
    fs,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::Mutex,
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tauri::{
    AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder, WindowEvent,
    image::Image,
    menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem},
    tray::TrayIconBuilder,
    webview::NewWindowResponse,
};
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_opener::OpenerExt;

const WEBSITE: &str = "https://chentaoyu.github.io/gatehelm/";
const UV_INSTALLER: &str = "https://astral.sh/uv/install.sh";
/// 命令行包装脚本里的标记，与服务端 clients.py 一致。没有标记的同名文件是用户自己的，覆盖前先改名保留。
const MARKER: &str = "# gatehelm-shim";
/// 发布前测试版写过的标记：认作自己的脚本，并换成新标记
const OLD_MARKER: &str = "# gatehelm-managed";
/// 开发模式的仓库目录。发布构建（scripts/release.sh 设置 GATEHELM_DIST）不带打包机路径。
const BUILT_ROOT: Option<&str> =
    if option_env!("GATEHELM_DIST").is_some() { None } else { Some(concat!(env!("CARGO_MANIFEST_DIR"), "/../..")) };

struct Config {
    /// 数据目录，即服务的 AP_HOME
    home: PathBuf,
    ap: PathBuf,
    base: String,
    /// 安装版才有
    bundle: Option<Bundle>,
}

struct Bundle {
    /// App 随包带的代码和静态文件
    runtime: PathBuf,
    /// 用户主目录
    user: PathBuf,
}

/// 菜单里的待办，点击时按序号查找对应页面
struct Todo(Mutex<Vec<Item>>);

impl Config {
    fn load(resource_dir: Option<PathBuf>) -> Self {
        Self::detect(resource_dir, |k| std::env::var(k).ok().filter(|v| !v.is_empty()), BUILT_ROOT)
    }

    /// 有可用的仓库环境就按开发模式运行，否则按安装版运行。AP_ROOT 供测试使用。
    fn detect(resource_dir: Option<PathBuf>, var: impl Fn(&str) -> Option<String>, built: Option<&str>) -> Self {
        let base = format!("http://127.0.0.1:{}", var("AP_PORT").unwrap_or("7430".into()));
        let ap_home = var("AP_HOME").map(PathBuf::from);
        let checkout = |p: &PathBuf| p.join("server/.venv/bin/ap").exists();
        let root = var("AP_ROOT")
            .map(PathBuf::from)
            .or_else(|| built.map(PathBuf::from).filter(checkout))
            .or_else(|| ap_home.clone().filter(checkout));
        if let Some(root) = root {
            let root = root.canonicalize().unwrap_or(root);
            let ap = root.join("server/.venv/bin/ap");
            return Config { home: ap_home.unwrap_or(root), ap, base, bundle: None };
        }
        let user = PathBuf::from(var("HOME").unwrap_or_default());
        let home = ap_home.unwrap_or_else(|| user.join("Library/Application Support/Gatehelm"));
        let runtime = resource_dir.unwrap_or_default().join("runtime");
        Config { ap: home.join(".venv/bin/ap"), home, base, bundle: Some(Bundle { runtime, user }) }
    }

    fn get<T: serde::de::DeserializeOwned>(&self, path: &str) -> Option<T> {
        let agent: ureq::Agent = ureq::Agent::config_builder().timeout_global(Some(Duration::from_secs(5))).proxy(None).build().into();
        agent.get(format!("{}{path}", self.base)).call().ok()?.body_mut().read_json().ok()
    }

    fn inbox(&self) -> Option<Vec<Item>> {
        self.get::<List>("/api/inbox").map(|l| l.items)
    }

    /// 安装版服务需要的环境变量。App 启动服务和命令行包装脚本共用。
    /// 工具链运行时会往自己目录里写依赖，所以放在用户目录；字节码缓存同理，避免改动 App 包。
    fn env(&self, b: &Bundle) -> [(&'static str, PathBuf); 4] {
        [
            ("AP_HOME", self.home.clone()),
            ("AP_WEB", b.runtime.join("web")),
            ("AP_TOOLKITS", self.home.join("toolkits")),
            ("PYTHONPYCACHEPREFIX", self.home.join("pycache")),
        ]
    }

    fn command(&self) -> Command {
        let mut c = Command::new(&self.ap);
        if let Some(b) = &self.bundle {
            // 从访达打开时 PATH 只有系统目录，补上常见的安装位置
            let path = std::env::var_os("PATH").unwrap_or_default();
            let front = [b.user.join(".local/bin"), "/opt/homebrew/bin".into(), "/usr/local/bin".into()];
            let all = front.into_iter().chain(std::env::split_paths(&path)).chain([self.home.join("bin")]);
            c.envs(self.env(b)).env("TMPDIR", "/tmp").env("PATH", std::env::join_paths(all).unwrap_or(path));
        }
        c
    }

    /// 由 `ap up` 启动，已在运行时不会重复启动。
    fn start(&self) -> Result<(), String> {
        let out = self
            .command()
            .arg("up")
            .env("AP_FROM_APP", "1")
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("找不到启动命令：{e}"))?;
        if out.status.success() { Ok(()) } else { Err(String::from_utf8_lossy(&out.stdout).into_owned()) }
    }

    /// 用户用 `ap down` 主动停止后，不自动拉起。
    fn stopped(&self) -> bool {
        self.home.join("data/stopped").exists()
    }

    /// 安装版首次启动、版本变化或 App 被挪动后，重建运行环境并安装命令行。开发模式什么也不做。
    fn bootstrap_if_needed(&self, progress: &dyn Fn(&str, &str)) -> Result<(), String> {
        let Some(b) = &self.bundle else { return Ok(()) };
        let at = b.runtime.to_string_lossy();
        // 从磁盘映像里直接运行时路径是临时的，装进去的环境下次就失效
        if at.contains("/AppTranslocation/") || at.starts_with("/Volumes/Gatehelm") {
            return Err("请先把 Gatehelm 拖进“应用程序”，再从那里打开".into());
        }
        let version = fs::read_to_string(b.runtime.join("VERSION")).map_err(|_| format!("安装包不含运行时：{at}"))?;
        let stamp = format!("{}\n{at}\n", version.trim());
        fs::create_dir_all(&self.home).map_err(|e| format!("无法创建 {}：{e}", self.home.display()))?;
        // 安装脚本的 --bootstrap 和 App 可能同时运行
        let lock = fs::File::create(self.home.join("bootstrap.lock")).map_err(|e| e.to_string())?;
        lock.lock().map_err(|e| e.to_string())?;

        let done = self.home.join(".venv/.gatehelm-version");
        let ready = self.ap.exists() && fs::read_to_string(&done).is_ok_and(|s| s == stamp);
        let bin = b.user.join(".local/bin");
        if ready && ["ap", "gatehelm"].iter().all(|name| current_cli(&bin.join(name))) {
            return Ok(());
        }
        if !ready {
            self.build_env(b, progress)?;
        }
        progress("正在准备运行环境", "③ 安装命令行 ap 与 gatehelm…");
        self.install_cli(b).map_err(|e| format!("安装命令行失败：{e}"))?;
        fs::write(&done, stamp).map_err(|e| format!("无法写入版本标记：{e}"))
    }

    fn build_env(&self, b: &Bundle, progress: &dyn Fn(&str, &str)) -> Result<(), String> {
        let title = "正在准备运行环境（首次需要联网，约几分钟）";
        progress(title, "① 查找 uv…");
        let uv = match self.find_uv(b) {
            Some(uv) => uv,
            None => {
                progress(title, "① 没有找到 uv，正在用官方安装器安装独立副本…");
                let script = r#"set -e; f=$(mktemp); trap 'rm -f "$f"' EXIT; curl -LsSf "$1" -o "$f"; sh "$f""#;
                run(Command::new("/bin/sh").args(["-c", script, "sh", UV_INSTALLER]).env("UV_UNMANAGED_INSTALL", self.home.join("bin")))?;
                self.find_uv(b).ok_or("uv 安装后仍然找不到")?
            }
        };
        // 升级时先停掉还在运行的旧版服务
        if self.ap.exists() {
            let _ = self.command().arg("down").stdin(Stdio::null()).output();
        }
        let venv = self.home.join(".venv");
        let python = venv.join("bin/python");
        let server = b.runtime.join("server");
        let pinned = self.home.join("requirements.txt");
        let uv = || {
            let mut c = Command::new(&uv);
            c.current_dir(&self.home);
            c
        };
        progress(title, "② 创建隔离虚拟环境…");
        if venv.exists() {
            fs::remove_dir_all(&venv).map_err(|e| format!("无法删除旧环境：{e}"))?;
        }
        run(uv().args(["venv", "--quiet", "--python", "3.12"]).arg(&venv))?;
        progress(title, "② 按锁定版本安装依赖…");
        run(uv().args(["export", "--quiet", "--frozen", "--no-dev", "--no-emit-project", "--project"]).arg(&server).arg("--output-file").arg(&pinned))?;
        run(uv().args(["pip", "install", "--quiet", "--python"]).arg(&python).arg("-r").arg(&pinned))?;
        // 可编辑安装：服务按代码所在位置查找看板静态文件
        run(uv().args(["pip", "install", "--quiet", "--no-deps", "--python"]).arg(&python).arg("-e").arg(&server))?;
        copy_tree(&b.runtime.join("toolkits"), &self.home.join("toolkits")).map_err(|e| format!("复制工具链失败：{e}"))
    }

    fn find_uv(&self, b: &Bundle) -> Option<PathBuf> {
        let known: [PathBuf; 4] =
            [b.user.join(".local/bin/uv"), "/opt/homebrew/bin/uv".into(), "/usr/local/bin/uv".into(), self.home.join("bin/uv")];
        let path: OsString = std::env::var_os("PATH").unwrap_or_default();
        known.into_iter().chain(std::env::split_paths(&path).map(|d| d.join("uv"))).find(|p| p.is_file())
    }

    fn install_cli(&self, b: &Bundle) -> std::io::Result<()> {
        let mut script = format!("#!/bin/sh\n{MARKER}\n");
        // 调用方已经设置的环境变量优先，便于另开实例和隔离测试
        for (key, value) in self.env(b) {
            script += &format!("[ -n \"${{{key}:-}}\" ] || export {key}={}\n", quote(&value));
        }
        script += &format!("export PATH=\"$PATH:\"{}\nexec {} \"$@\"\n", quote(&self.home.join("bin")), quote(&self.ap));
        let bin = b.user.join(".local/bin");
        fs::create_dir_all(&bin)?;
        write_cli(&bin.join("ap"), &script)?;
        write_cli(&bin.join("gatehelm"), &script)
    }
}

fn quote(path: &Path) -> String {
    format!("'{}'", path.to_string_lossy().replace('\'', r"'\''"))
}

/// 命令行已经存在且不是旧标记的脚本，不需要重写
fn current_cli(path: &Path) -> bool {
    path.exists() && !fs::read_to_string(path).is_ok_and(|s| s.contains(OLD_MARKER))
}

/// 先写临时文件再改名：原文件是软链接时替换链接本身，不会改到它指向的文件。
fn write_cli(path: &Path, script: &str) -> std::io::Result<()> {
    if path.symlink_metadata().is_ok() && !fs::read_to_string(path).is_ok_and(|s| s.contains(MARKER) || s.contains(OLD_MARKER)) {
        let at = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or_default();
        let mut kept = path.as_os_str().to_owned();
        kept.push(format!(".before-gatehelm-{at}"));
        fs::rename(path, kept)?;
    }
    let tmp = path.with_extension("gatehelm-tmp");
    fs::write(&tmp, script)?;
    fs::set_permissions(&tmp, fs::Permissions::from_mode(0o755))?;
    fs::rename(tmp, path)
}

/// 覆盖同名文件，保留目标里多出来的内容（工具链已装好的依赖）。
fn copy_tree(from: &Path, to: &Path) -> std::io::Result<()> {
    fs::create_dir_all(to)?;
    for entry in fs::read_dir(from)? {
        let entry = entry?;
        let dest = to.join(entry.file_name());
        if entry.file_type()?.is_dir() {
            copy_tree(&entry.path(), &dest)?;
        } else {
            fs::copy(entry.path(), dest)?;
        }
    }
    Ok(())
}

fn run(cmd: &mut Command) -> Result<(), String> {
    let name = cmd.get_program().to_string_lossy().into_owned();
    let out = cmd.stdin(Stdio::null()).output().map_err(|e| format!("无法执行 {name}：{e}"))?;
    if out.status.success() {
        return Ok(());
    }
    let err = String::from_utf8_lossy(&out.stderr);
    let lines: Vec<&str> = err.lines().collect();
    Err(format!("{name} 执行失败：\n{}", lines[lines.len().saturating_sub(8)..].join("\n")))
}

/// 可执行文件在 Contents/MacOS，资源在旁边的 Contents/Resources。
/// 不用 Tauri 的 resource_dir：启动路径里只要有软链接它就报错，安装版会找不到运行时。
fn resources(exe: &Path) -> Option<PathBuf> {
    let exe = exe.canonicalize().ok()?;
    Some(exe.parent()?.parent()?.join("Resources"))
}

/// 供安装脚本使用：不打开窗口，只初始化运行环境。
fn bootstrap_cli() -> i32 {
    let cfg = Config::load(std::env::current_exe().ok().and_then(|p| resources(&p)));
    if cfg.bundle.is_none() {
        println!("开发模式，直接使用仓库环境，无需初始化");
        return 0;
    }
    match cfg.bootstrap_if_needed(&|_, step| println!("  {step}")) {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("初始化失败：{e}");
            1
        }
    }
}

fn show(app: &AppHandle, path: Option<&str>) {
    let Some(w) = app.get_webview_window("main") else { return };
    if let Some(url) = path.and_then(|p| board_url(&app.state::<Config>().base, p).parse().ok()) {
        let _ = w.navigate(url);
    }
    let _ = w.unminimize();
    let _ = w.show();
    let _ = w.set_focus();
}

fn message(app: &AppHandle, text: &str, detail: &str) {
    if let Some(w) = app.get_webview_window("main") {
        let js = |id: &str, s: &str| format!("{{const e=document.getElementById('{id}');if(e)e.textContent={};}}", serde_json::json!(s));
        let _ = w.eval(js("text", text) + &js("detail", detail));
    }
}

fn menu(app: &AppHandle, items: &[Item]) -> tauri::Result<Menu<tauri::Wry>> {
    let m = Menu::new(app)?;
    m.append(&MenuItem::with_id(app, "open", "打开看板", true, None::<&str>)?)?;
    m.append(&PredefinedMenuItem::separator(app)?)?;
    if items.is_empty() {
        m.append(&MenuItem::with_id(app, "none", "没有等你处理的事", false, None::<&str>)?)?;
    }
    for (i, x) in items.iter().take(8).enumerate() {
        let text: String = x.text.chars().take(40).collect();
        m.append(&MenuItem::with_id(app, format!("todo-{i}"), format!("{}：{text}", x.title), true, None::<&str>)?)?;
    }
    if items.len() > 8 {
        m.append(&MenuItem::with_id(app, "open", format!("还有 {} 项…", items.len() - 8), true, None::<&str>)?)?;
    }
    m.append(&PredefinedMenuItem::separator(app)?)?;
    let on = app.autolaunch().is_enabled().unwrap_or(false);
    m.append(&CheckMenuItem::with_id(app, "autostart", "开机时启动", true, on, None::<&str>)?)?;
    m.append(&MenuItem::with_id(app, "website", "访问官网", true, None::<&str>)?)?;
    m.append(&MenuItem::with_id(app, "quit", "退出（后台服务继续运行）", true, None::<&str>)?)?;
    Ok(m)
}

fn refresh_tray(app: &AppHandle, items: Vec<Item>) {
    if let Some(tray) = app.tray_by_id("main") {
        let _ = tray.set_title(if items.is_empty() { None } else { Some(items.len().to_string()) });
        if let Ok(m) = menu(app, &items) {
            let _ = tray.set_menu(Some(m));
        }
    }
    *app.state::<Todo>().0.lock().unwrap() = items;
}

fn on_menu(app: &AppHandle, id: &str) {
    match id {
        "open" => show(app, None),
        "quit" => app.exit(0),
        "website" => {
            if let Err(e) = app.opener().open_url(WEBSITE, None::<&str>) {
                eprintln!("打开官网失败：{e}");
            }
        }
        "autostart" => {
            let auto = app.autolaunch();
            let done = if auto.is_enabled().unwrap_or(false) { auto.disable() } else { auto.enable() };
            if let Err(e) = done {
                eprintln!("设置开机启动失败：{e}");
            }
            let items = app.state::<Todo>().0.lock().unwrap().clone();
            refresh_tray(app, items);
        }
        _ => {
            let path = id.strip_prefix("todo-").and_then(|i| i.parse::<usize>().ok()).and_then(|i| app.state::<Todo>().0.lock().unwrap().get(i).map(|x| x.path.clone()));
            if let Some(p) = path {
                show(app, Some(&p));
            }
        }
    }
}

/// 后台线程：等服务就绪后打开看板，之后每 5 秒读一次待办。
fn watch(app: AppHandle) {
    let cfg = app.state::<Config>();
    while let Err(e) = cfg.bootstrap_if_needed(&|text, detail| message(&app, text, detail)) {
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
    let (mut seen, mut last, mut missed) = (Seen::default(), None, 0);
    loop {
        match cfg.inbox() {
            Some(items) => {
                missed = 0;
                for x in seen.update(&items) {
                    if let Err(e) = app.notification().builder().title(&x.title).body(&x.text).show() {
                        eprintln!("通知发送失败：{e}");
                    }
                }
                if last.as_ref() != Some(&items) {
                    last = Some(items.clone());
                    let h = app.clone();
                    let _ = app.run_on_main_thread(move || refresh_tray(&h, items));
                }
            }
            None => {
                missed += 1;
                // 连续约 15 秒没有响应才拉起，避免和正常重启冲突
                if missed >= 3 && !cfg.stopped() {
                    missed = 0;
                    if let Err(e) = cfg.start() {
                        eprintln!("拉起服务失败：{e}");
                    }
                }
            }
        }
        thread::sleep(Duration::from_secs(5));
    }
}

fn main() {
    if std::env::args().any(|a| a == "--bootstrap") {
        std::process::exit(bootstrap_cli());
    }
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app, None)))
        .plugin(tauri_plugin_autostart::Builder::new().args(["--hidden"]).build())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .manage(Todo(Mutex::new(vec![])))
        .on_menu_event(|app, e| on_menu(app, e.id().as_ref()))
        .on_window_event(|w, e| {
            // 关窗口只是隐藏，继续在菜单栏提醒
            if let WindowEvent::CloseRequested { api, .. } = e {
                api.prevent_close();
                let _ = w.hide();
            }
        })
        .setup(|app| {
            app.manage(Config::load(std::env::current_exe().ok().and_then(|p| resources(&p))));
            let base = app.state::<Config>().base.clone();
            let (inside, handle, outer) = (format!("{base}/"), app.handle().clone(), app.handle().clone());
            WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title("Gatehelm")
                .inner_size(1360.0, 880.0)
                .min_inner_size(390.0, 560.0)
                .visible(!std::env::args().any(|a| a == "--hidden"))
                .on_navigation(move |url| {
                    let ok = url.as_str().starts_with(&inside) || url.scheme() == "tauri";
                    if !ok {
                        let _ = handle.opener().open_url(url.as_str(), None::<&str>);
                    }
                    ok
                })
                // 原文件、外部链接都在系统浏览器里打开
                .on_new_window(move |url, _| {
                    if matches!(url.scheme(), "http" | "https") {
                        let _ = outer.opener().open_url(url.as_str(), None::<&str>);
                    }
                    NewWindowResponse::Deny
                })
                .build()?;
            TrayIconBuilder::with_id("main")
                .icon_templated(Image::from_bytes(include_bytes!("../icons/tray.png"))?)
                .tooltip("Gatehelm")
                .menu(&menu(app.handle(), &[])?)
                .show_menu_on_left_click(true)
                .build(app)?;
            let handle = app.handle().clone();
            thread::spawn(move || watch(handle));
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("App 启动失败");
    app.run(|app, event| {
        // 点击 Dock 图标或通知时重新显示窗口
        if let RunEvent::Reopen { .. } = event {
            show(app, None);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("gatehelm-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir.canonicalize().unwrap()
    }

    fn file(path: &Path, text: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }

    fn detect(vars: &[(&str, &Path)], built: Option<&Path>) -> Config {
        let var = |k: &str| vars.iter().find(|v| v.0 == k).map(|v| v.1.to_string_lossy().into_owned());
        Config::detect(Some("/R".into()), var, built.and_then(Path::to_str))
    }

    #[test]
    fn checkout_runs_in_dev_mode() {
        let repo = temp("dev");
        file(&repo.join("server/.venv/bin/ap"), "");
        let data = Path::new("/data");
        for cfg in [detect(&[], Some(&repo)), detect(&[("AP_ROOT", &repo)], None), detect(&[("AP_HOME", &repo)], None)] {
            assert!(cfg.bundle.is_none());
            assert_eq!((cfg.ap, cfg.home), (repo.join("server/.venv/bin/ap"), repo.clone()));
        }
        // AP_HOME 只换数据目录，代码仍用仓库里的
        let cfg = detect(&[("AP_HOME", data)], Some(&repo));
        assert_eq!((cfg.ap, cfg.home), (repo.join("server/.venv/bin/ap"), data.into()));
    }

    #[test]
    fn without_checkout_runs_installed() {
        let user = Path::new("/Users/someone");
        for built in [None, Some(Path::new("/nonexistent/repo"))] {
            let cfg = detect(&[("HOME", user)], built);
            let home = user.join("Library/Application Support/Gatehelm");
            assert_eq!((cfg.ap, cfg.home, cfg.base.as_str()), (home.join(".venv/bin/ap"), home.clone(), "http://127.0.0.1:7430"));
            assert_eq!(cfg.bundle.unwrap().runtime, Path::new("/R/runtime"));
        }
        assert_eq!(detect(&[("HOME", user), ("AP_HOME", Path::new("/data"))], None).home, Path::new("/data"));
    }

    fn installed(dir: &Path) -> Config {
        let user = dir.join("user's home");
        let home = user.join("Library/Application Support/Gatehelm");
        let runtime = dir.join("Gatehelm.app/Contents/Resources/runtime");
        Config { ap: home.join(".venv/bin/ap"), home, base: "http://127.0.0.1:1".into(), bundle: Some(Bundle { runtime, user }) }
    }

    /// 用假的 uv 走完整个初始化流程，不联网
    #[test]
    fn bootstrap_installs_once_and_again_on_new_version() {
        let dir = temp("boot");
        let cfg = installed(&dir);
        let b = cfg.bundle.as_ref().unwrap();
        file(&b.runtime.join("VERSION"), "1.0.0\n");
        file(&b.runtime.join("toolkits/web/package.json"), "{}");
        let log = dir.join("uv.log");
        let fake = format!(
            "#!/bin/sh\necho \"$1\" >> {}\n[ \"$1\" = venv ] || exit 0\nfor v; do :; done\nmkdir -p \"$v/bin\"\nprintf '#!/bin/sh\\necho \"$AP_HOME|$AP_WEB|$*\"\\n' > \"$v/bin/ap\"\nchmod +x \"$v/bin/ap\"\n",
            quote(&log)
        );
        file(&b.user.join(".local/bin/uv"), &fake);
        let calls = || fs::read_to_string(&log).unwrap().lines().count();

        cfg.bootstrap_if_needed(&|_, _| {}).unwrap();
        assert_eq!(calls(), 4);
        assert!(cfg.home.join("toolkits/web/package.json").exists());
        let shim = |name: &str, vars: &[(&str, &str)]| {
            let mut c = Command::new(b.user.join(".local/bin").join(name));
            for (key, _) in cfg.env(b) {
                c.env_remove(key);
            }
            let out = c.envs(vars.iter().copied()).arg("next").output().unwrap();
            String::from_utf8(out.stdout).unwrap()
        };
        for name in ["ap", "gatehelm"] {
            let own = format!("{}|{}|next\n", cfg.home.display(), b.runtime.join("web").display());
            assert_eq!(shim(name, &[]), own);
            assert_eq!(shim(name, &[("AP_HOME", "/other"), ("AP_WEB", "/site")]), "/other|/site|next\n");
            // 服务端按前 200 字节认标记
            let text = fs::read_to_string(b.user.join(".local/bin").join(name)).unwrap();
            assert!(text.starts_with(&format!("#!/bin/sh\n{MARKER}\n")));
        }
        cfg.bootstrap_if_needed(&|_, _| {}).unwrap();
        assert_eq!(calls(), 4);
        // 命令行被删掉时只补命令行，不重建环境
        fs::remove_file(b.user.join(".local/bin/ap")).unwrap();
        cfg.bootstrap_if_needed(&|_, _| {}).unwrap();
        assert!(b.user.join(".local/bin/ap").exists() && calls() == 4);
        // 旧标记的脚本换成新的，不当成用户文件备份
        let gatehelm = b.user.join(".local/bin/gatehelm");
        file(&gatehelm, &format!("#!/bin/sh\n{OLD_MARKER}\n"));
        cfg.bootstrap_if_needed(&|_, _| {}).unwrap();
        assert!(fs::read_to_string(&gatehelm).unwrap().contains(MARKER) && calls() == 4);
        assert!(!fs::read_dir(gatehelm.parent().unwrap()).unwrap().any(|e| e.unwrap().file_name().to_string_lossy().contains("before-")));
        file(&b.runtime.join("VERSION"), "1.0.1\n");
        cfg.bootstrap_if_needed(&|_, _| {}).unwrap();
        assert_eq!(calls(), 8);
    }

    #[test]
    fn bootstrap_refuses_unusable_locations() {
        let dir = temp("refuse");
        let mut cfg = installed(&dir);
        assert!(cfg.bootstrap_if_needed(&|_, _| {}).unwrap_err().contains("不含运行时"));
        for at in ["/private/var/folders/x/AppTranslocation/y/runtime", "/Volumes/Gatehelm/Gatehelm.app/runtime"] {
            cfg.bundle.as_mut().unwrap().runtime = at.into();
            assert!(cfg.bootstrap_if_needed(&|_, _| {}).unwrap_err().contains("应用程序"));
        }
        assert!(!cfg.home.exists());
    }

    #[test]
    fn resources_found_through_a_symlinked_path() {
        let dir = temp("link");
        file(&dir.join("real/Gatehelm.app/Contents/MacOS/gatehelm"), "");
        std::os::unix::fs::symlink(dir.join("real"), dir.join("alias")).unwrap();
        let found = resources(&dir.join("alias/Gatehelm.app/Contents/MacOS/gatehelm"));
        assert_eq!(found, Some(dir.join("real/Gatehelm.app/Contents/Resources")));
    }

    #[test]
    fn existing_cli_is_kept_and_link_target_untouched() {
        let dir = temp("keep");
        let (own, link) = (dir.join("dev-ap"), dir.join("ap"));
        file(&own, "mine");
        std::os::unix::fs::symlink(&own, &link).unwrap();
        write_cli(&link, &format!("{MARKER}\n")).unwrap();
        write_cli(&link, &format!("{MARKER}\nsecond\n")).unwrap();
        assert_eq!(fs::read_to_string(&own).unwrap(), "mine");
        assert!(fs::read_to_string(&link).unwrap().contains("second"));
        let kept = fs::read_dir(&dir).unwrap().filter(|e| e.as_ref().unwrap().file_name().to_string_lossy().starts_with("ap.before-gatehelm-"));
        assert_eq!(kept.count(), 1);
    }
}
