//! 桌面外壳：拉起后台服务、显示看板、菜单栏待办数、系统通知。业务规则都在后台服务里。
//! 两种运行方式：本机开发直接用仓库里的代码；安装版自带代码，首次启动在用户目录里初始化环境。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod inbox;
mod update;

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

    /// 源码构建缺少虚拟环境时仍按开发模式运行，不能回落到安装版。AP_ROOT 供测试使用。
    fn detect(resource_dir: Option<PathBuf>, var: impl Fn(&str) -> Option<String>, built: Option<&str>) -> Self {
        let ap_home = var("AP_HOME").map(PathBuf::from);
        let root = var("AP_ROOT").map(PathBuf::from).or_else(|| built.map(PathBuf::from));
        // 旧命令只指定 AP_HOME，仍须连 7430。与 ap.config 一致。
        let default_port = if root.is_some() && ap_home.is_none() { "7431" } else { "7430" };
        let base = format!("http://127.0.0.1:{}", var("AP_PORT").unwrap_or_else(|| default_port.into()));
        if let Some(root) = root {
            let root = root.canonicalize().unwrap_or(root);
            let ap = root.join("server/.venv/bin/ap");
            return Config { home: ap_home.unwrap_or_else(|| root.join(".debug")), ap, base, bundle: None };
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

    // 更新器在数据目录保留独立入口，不依赖可能已被替换的 App 或 .venv。
    // 入口以文件锁区分活跃更新与断电/被杀，后者先恢复旧版再放行。
    fn wait_update(&self) -> Result<(), String> {
        let runner = self.home.join("data/update-active");
        if self.bundle.is_none() || !runner.exists() {
            return Ok(());
        }
        let out = Command::new(&runner).arg("guard").stdin(Stdio::null()).output().map_err(|e| e.to_string())?;
        if out.status.success() { Ok(()) } else { Err(String::from_utf8_lossy(&out.stdout).into_owned()) }
    }

    /// 由 `ap up` 启动，已在运行时不会重复启动。
    fn start(&self) -> Result<(), String> {
        self.wait_update()?;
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
            None if std::env::var_os("GATEHELM_UPDATE_PHASE").is_some() => {
                return Err("更新需要已安装的 uv，未下载或执行安装脚本".into());
            }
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
        script += r#"if [ -x "$AP_HOME/data/update-active" ]; then
  case "$1" in update|up|serve) exec "$AP_HOME/data/update-active" "$@" ;; esac
  "$AP_HOME/data/update-active" wait || [ ! -e "$AP_HOME/data/update-active" ] || exit 2
fi
"#;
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
        m.append(&MenuItem::with_id(app, "none", "没有需要关注的事", false, None::<&str>)?)?;
    }
    for (i, x) in items.iter().take(8).enumerate() {
        let text: String = x.text.chars().take(40).collect();
        m.append(&MenuItem::with_id(app, format!("todo-{i}"), format!("{}：{text}", x.title), true, None::<&str>)?)?;
    }
    if items.len() > 8 {
        m.append(&MenuItem::with_id(app, "open", format!("还有 {} 项…", items.len() - 8), true, None::<&str>)?)?;
    }
    m.append(&PredefinedMenuItem::separator(app)?)?;
    if app.state::<Config>().bundle.is_some() {
        let on = app.autolaunch().is_enabled().unwrap_or(false);
        m.append(&CheckMenuItem::with_id(app, "autostart", "开机时启动", true, on, None::<&str>)?)?;
    }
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
        "autostart" if app.state::<Config>().bundle.is_some() => {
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
    if cfg.bundle.is_some() {
        let handle = app.clone();
        thread::spawn(move || update::schedule(handle));
    }
    let mut updates = update::Watch::new(&cfg);
    let (mut seen, mut last, mut missed) = (Seen::default(), None, 0);
    let mut updating = false;
    loop {
        if updates.paused(&app, &cfg) {
            updating = true;
            thread::sleep(Duration::from_secs(2));
            continue;
        }
        match cfg.inbox() {
            Some(items) => {
                if updating {
                    updating = false;
                    if let Some(w) = app.get_webview_window("main") {
                        let _ = w.reload();
                    }
                }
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
    let hidden = std::env::args().any(|a| a == "--hidden");
    let focus = !hidden && !std::env::args().any(|a| a == "--background");
    let restarting = std::env::args().any(|a| a == "--update-restart");
    let single_instance = || tauri_plugin_single_instance::init(|app, _, _| show(app, None));
    let mut builder = tauri::Builder::default().activate_ignoring_other_apps(focus);
    if !restarting {
        builder = builder.plugin(single_instance());
    }
    let app = builder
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
        .setup(move |app| {
            app.manage(Config::load(std::env::current_exe().ok().and_then(|p| resources(&p))));
            let base = app.state::<Config>().base.clone();
            let (inside, handle, outer) = (format!("{base}/"), app.handle().clone(), app.handle().clone());
            WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title(&app.package_info().name)
                .inner_size(1360.0, 880.0)
                .min_inner_size(768.0, 560.0)
                .visible(!hidden)
                .focused(focus)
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
                .tooltip(&app.package_info().name)
                .menu(&menu(app.handle(), &[])?)
                .show_menu_on_left_click(true)
                .build(app)?;
            if restarting {
                update::take_over()?;
                app.handle().plugin(single_instance())?;
            }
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

    /// 清单第 51 条。用假的 uv 走完整个初始化流程，不联网
    #[test]
    fn installs_once_per_version_and_keeps_existing_commands() {
        let dir = std::env::temp_dir().join(format!("gatehelm-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let file = |path: &Path, text: &str| {
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, text).unwrap();
            fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
        };
        let user = dir.join("user's home"); // 路径里的引号和空格不能破坏命令脚本
        let (home, bin) = (user.join("Library/Application Support/Gatehelm"), user.join(".local/bin"));
        let vars = |k: &str| (k == "HOME").then(|| user.to_string_lossy().into_owned());
        let cfg = Config::detect(Some(dir.join("Gatehelm.app/Contents/Resources")), vars, None);
        assert_eq!(cfg.home, home);
        let runtime = &cfg.bundle.as_ref().unwrap().runtime;
        file(&runtime.join("VERSION"), "1.0.0\n");
        file(&runtime.join("toolkits/web/package.json"), "{}");
        let log = dir.join("uv.log");
        // 和真的 uv 一样：建环境时只有目录，装上服务包才有 ap 命令
        let fake = r#"#!/bin/sh
echo "$*" >> LOG
for a; do [ "$last" = --python ] && python=$a; last=$a; done
case "$*" in
venv*) mkdir -p "$last/bin" ;;
*" -e "*) printf '#!/bin/sh\necho "$AP_HOME|$*"\n' > "${python%/*}/ap"; chmod +x "${python%/*}/ap" ;;
esac
"#;
        file(&bin.join("uv"), &fake.replace("LOG", &quote(&log)));
        // 建环境、导出锁定版本、装依赖、装服务包，各执行了几次
        let installs = || ["venv ", "export ", " -r ", " -e "].map(|step| fs::read_to_string(&log).unwrap().lines().filter(|l| l.contains(step)).count());
        let start = || cfg.bootstrap_if_needed(&|_, _| {}).unwrap();
        // 用户原来就有的命令：一个是指向别处的软链接，一个是普通文件
        let own = dir.join("my-ap");
        file(&own, "mine");
        std::os::unix::fs::symlink(&own, bin.join("ap")).unwrap();
        file(&bin.join("gatehelm"), "also mine");
        let kept = |name: &str| -> Vec<String> {
            let before = format!("{name}.before-gatehelm-");
            let all = fs::read_dir(&bin).unwrap().map(|e| e.unwrap());
            all.filter(|e| e.file_name().to_string_lossy().starts_with(&before)).map(|e| fs::read_to_string(e.path()).unwrap()).collect()
        };

        // App 和安装脚本同时首次启动，只装一次
        std::thread::scope(|s| {
            s.spawn(start);
            s.spawn(start);
        });
        assert_eq!(installs(), [1; 4]);
        start();
        assert_eq!(installs(), [1; 4], "再次启动不重装");
        file(&runtime.join("VERSION"), "1.0.1\n");
        start();
        start();
        assert_eq!(installs(), [2; 4], "升级后重装一次");

        assert!(home.join("toolkits/web/package.json").exists());
        for name in ["ap", "gatehelm"] {
            let out = Command::new(bin.join(name)).arg("next").env_remove("AP_HOME").output().unwrap();
            assert_eq!(String::from_utf8(out.stdout).unwrap(), format!("{}|next\n", home.display()));
        }
        assert_eq!(fs::read_to_string(&own).unwrap(), "mine", "软链接指向的文件不动");
        assert_eq!((kept("ap"), kept("gatehelm")), (vec!["mine".to_string()], vec!["also mine".to_string()]), "原有命令各留一份");
        fs::remove_dir_all(&dir).unwrap();
    }
}
