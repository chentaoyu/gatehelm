//! 安装版运行环境初始化。
//! 更新的 apply 阶段优先按锁定清单与哈希校验使用本机 uv 离线缓存；
//! 缓存不满足且未显式要求离线时，按原参数与原环境回退一次。

use super::{Bundle, Config};
use std::{
    ffi::{OsStr, OsString},
    fs,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

const UV_INSTALLER: &str = "https://astral.sh/uv/install.sh";

#[derive(Clone, Copy, PartialEq, Eq)]
enum UvPolicy {
    /// 非更新 apply 阶段（首次安装、常规启动等）：保持原有单次调用。
    Direct,
    /// 更新 apply 阶段且未显式要求离线：优先 --offline，失败后按原参数与原环境回退一次。
    OfflineFirst,
    /// 更新 apply 阶段且显式开启 UV_OFFLINE：仅执行离线，不做联网回退。
    ExplicitOffline,
}

fn is_apply_phase() -> bool {
    std::env::var_os("GATEHELM_UPDATE_PHASE").is_some_and(|v| v == "apply")
}

/// 与 uv（clap BoolishValueParser）一致的真值判定。
fn is_explicit_offline(value: Option<&OsStr>) -> bool {
    value
        .and_then(OsStr::to_str)
        .is_some_and(|v| matches!(v.to_ascii_lowercase().as_str(), "1" | "true" | "t" | "yes" | "y" | "on"))
}

fn uv_policy() -> UvPolicy {
    if !is_apply_phase() {
        return UvPolicy::Direct;
    }
    if is_explicit_offline(std::env::var_os("UV_OFFLINE").as_deref()) {
        UvPolicy::ExplicitOffline
    } else {
        UvPolicy::OfflineFirst
    }
}

pub(crate) fn build_env(cfg: &Config, b: &Bundle, progress: &dyn Fn(&str, &str)) -> Result<(), String> {
    let title = "正在准备运行环境（首次需要联网，约几分钟）";
    progress(title, "① 查找 uv…");
    let uv = match find_uv(cfg, b) {
        Some(uv) => uv,
        None if std::env::var_os("GATEHELM_UPDATE_PHASE").is_some() => {
            return Err("更新需要已安装的 uv，未下载或执行安装脚本".into());
        }
        None => {
            progress(title, "① 没有找到 uv，正在用官方安装器安装独立副本…");
            let script = r#"set -e; f=$(mktemp); trap 'rm -f "$f"' EXIT; curl -LsSf "$1" -o "$f"; sh "$f""#;
            run(Command::new("/bin/sh").args(["-c", script, "sh", UV_INSTALLER]).env("UV_UNMANAGED_INSTALL", cfg.home.join("bin")))?;
            find_uv(cfg, b).ok_or("uv 安装后仍然找不到")?
        }
    };
    // 升级时先停掉还在运行的旧版服务
    if cfg.ap.exists() {
        let _ = cfg.command().arg("down").stdin(Stdio::null()).output();
    }
    let venv = cfg.home.join(".venv");
    let python = venv.join("bin/python");
    let server = b.runtime.join("server");
    let pinned = cfg.home.join("requirements.txt");
    let policy = uv_policy();

    progress(title, "② 创建隔离虚拟环境…");
    if venv.exists() {
        fs::remove_dir_all(&venv).map_err(|e| format!("无法删除旧环境：{e}"))?;
    }
    run_uv(
        &uv,
        &cfg.home,
        policy,
        &["venv"],
        &[OsStr::new("--quiet"), OsStr::new("--python"), OsStr::new("3.12"), venv.as_os_str()],
        || {
            if venv.exists() {
                fs::remove_dir_all(&venv).map_err(|e| format!("回退前无法清理半成品环境：{e}"))?;
            }
            Ok(())
        },
        || progress(title, "② 本地 Python 环境未就绪，回退原方式创建虚拟环境…"),
    )?;
    progress(title, "② 按锁定版本安装依赖…");
    run_uv(
        &uv,
        &cfg.home,
        policy,
        &["export"],
        &[
            OsStr::new("--quiet"),
            OsStr::new("--frozen"),
            OsStr::new("--no-dev"),
            OsStr::new("--no-emit-project"),
            OsStr::new("--project"),
            server.as_os_str(),
            OsStr::new("--output-file"),
            pinned.as_os_str(),
        ],
        || Ok(()),
        || progress(title, "② 离线导出锁定清单失败，回退原方式导出…"),
    )?;
    run_uv(
        &uv,
        &cfg.home,
        policy,
        &["pip", "install"],
        &[OsStr::new("--quiet"), OsStr::new("--python"), python.as_os_str(), OsStr::new("-r"), pinned.as_os_str()],
        || Ok(()),
        || progress(title, "② 本地缓存未命中，回退原方式安装依赖…"),
    )?;
    // 可编辑安装：服务按代码所在位置查找看板静态文件
    run_uv(
        &uv,
        &cfg.home,
        policy,
        &["pip", "install"],
        &[
            OsStr::new("--quiet"),
            OsStr::new("--no-deps"),
            OsStr::new("--python"),
            python.as_os_str(),
            OsStr::new("-e"),
            server.as_os_str(),
        ],
        || Ok(()),
        || progress(title, "② 本地缓存缺少构建依赖，回退原方式安装服务包…"),
    )?;
    copy_tree(&b.runtime.join("toolkits"), &cfg.home.join("toolkits")).map_err(|e| format!("复制工具链失败：{e}"))
}

fn run_uv(
    uv: &Path,
    home: &Path,
    policy: UvPolicy,
    subcommand: &[&str],
    args: &[&OsStr],
    before_fallback: impl FnOnce() -> Result<(), String>,
    on_fallback: impl FnOnce(),
) -> Result<(), String> {
    let build = |offline: bool| {
        let mut c = Command::new(uv);
        c.current_dir(home).args(subcommand);
        if offline {
            c.arg("--offline");
        }
        c.args(args);
        c
    };
    match policy {
        UvPolicy::Direct => run(&mut build(false)),
        UvPolicy::ExplicitOffline => run(&mut build(true)),
        UvPolicy::OfflineFirst => match run(&mut build(true)) {
            Ok(()) => Ok(()),
            Err(offline_err) => {
                on_fallback();
                before_fallback().map_err(|clean_err| format!("离线缓存尝试失败：\n{offline_err}\n{clean_err}"))?;
                run(&mut build(false))
                    .map_err(|online_err| format!("离线缓存尝试失败：\n{offline_err}\n按原方式回退也失败：\n{online_err}"))
            }
        },
    }
}

fn find_uv(cfg: &Config, b: &Bundle) -> Option<PathBuf> {
    let known: [PathBuf; 4] =
        [b.user.join(".local/bin/uv"), "/opt/homebrew/bin/uv".into(), "/usr/local/bin/uv".into(), cfg.home.join("bin/uv")];
    let path: OsString = std::env::var_os("PATH").unwrap_or_default();
    known.into_iter().chain(std::env::split_paths(&path).map(|d| d.join("uv"))).find(|p| p.is_file())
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
