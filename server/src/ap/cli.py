"""给 Agent 用的命令行。默认输出 JSON，汇报等命令也提供正文。被拒绝时退出码为 2，并说明缺什么和下一步。"""
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import quote

import typer

from . import limits, proofs, updater
from .cli_text import out, text_from, text_or_file
from .config import APP_NAME, APP_VERSION, DATA, REPO_URL, URL, WEBSITE_URL, Refused


class Cli(typer.Typer):
    """入口。意外错误只输出一行，完整堆栈写入日志文件，不进入 Agent 的上下文。"""

    def __call__(self, *args, **kwargs):
        try:
            return super().__call__(*args, **kwargs)
        except Refused as e:
            print(json.dumps({"error": e.message, "missing": e.missing, "next": e.next}, ensure_ascii=False))
            sys.exit(2)
        except Exception as e:
            DATA.mkdir(parents=True, exist_ok=True)
            with (DATA / "cli-errors.log").open("a") as f:
                f.write(f"--- {time.strftime('%F %T')} {type(e).__name__}\n{traceback.format_exc()}\n")
            print(json.dumps({"error": f"命令行内部错误：{type(e).__name__}", "log": str(DATA / "cli-errors.log")}, ensure_ascii=False))
            sys.exit(1)


app = Cli(no_args_is_help=True, add_completion=False, pretty_exceptions_enable=False, rich_markup_mode=None,
          help="Gatehelm（闸舵）：AI 项目管理平台。不知道做什么时先运行 ap next。")
app.command()(updater.update)
WORKER = "AP_TOKEN_FILE" in os.environ
TOKEN = Path(os.environ["AP_TOKEN_FILE"]) if WORKER else DATA / "token"
Many = Optional[list[str]]
Text = Optional[str]


def _session_id() -> str:
    return os.environ.get("AP_SESSION_ID") or os.environ.get("ORCA_TERMINAL_HANDLE") or f"tty-{os.getppid()}"


def _connection_refused(error: BaseException) -> bool:
    # httpx 包装了 httpcore 和 socket 的异常。只在建连被拒时重试。
    while error:
        if isinstance(error, ConnectionRefusedError):
            return True
        error = error.__cause__ or error.__context__
    return False


def _headers() -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN.read_text()}", "X-AP-Actor": quote(os.environ.get("AP_ACTOR", "主会话"))}
    if WORKER:
        headers["X-AP-Worker"] = "1"
    else:
        headers["X-AP-Session"] = quote(_session_id())
        from .usage import client_session
        if client := client_session():
            headers["X-AP-Client-Session"] = quote(client, safe="")
    return headers


def request(method: str, path: str, *, fail=out, **kwargs) -> dict:
    import httpx
    try:
        headers = _headers()
        for attempt in range(2):
            started = time.time_ns()
            try:
                r = httpx.request(method, f"{URL}{path}", timeout=310, trust_env=False, headers=headers, **kwargs)
            except httpx.ConnectError as e:
                if attempt or not _connection_refused(e) or not updater.wait_for_retry(DATA, started):
                    raise
                continue
            frozen = r.status_code == 409 and "json" in r.headers.get("content-type", "") and r.json().get("error") == updater.FROZEN_ERROR
            if attempt or not frozen or not updater.wait_for_retry(DATA, started):
                break
    except (httpx.ConnectError, FileNotFoundError):
        fail({"error": "平台服务没有运行", "next": "ap up"}, 3)
    if r.status_code >= 400:
        fail(r.json() if "json" in r.headers.get("content-type", "") else {"error": f"服务出错 {r.status_code}", "next": f"看 {DATA / 'server.log'}"},
             2 if r.status_code < 500 else 1)
    return r.json()


def call(name: str, /, *, fail=out, **args) -> dict:
    return request("POST", f"/api/do/{name}", fail=fail, json={k: v for k, v in args.items() if v is not None})


def alive() -> bool:
    import httpx
    try:
        return httpx.get(f"{URL}/api/health", timeout=2, trust_env=False).json().get("home") == str(DATA.parent)
    except (httpx.HTTPError, ValueError):
        return False


@app.command()
def up():
    """启动后台服务。已在运行时不重复启动。"""
    if (DATA / "update-active").exists():
        updater.guard_start(DATA)
    if alive():
        out({"ok": True, "url": URL, "existing": True})
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "stopped").unlink(missing_ok=True)
    env, saved = dict(os.environ), DATA / "path"
    # 桌面 App 从系统启动，没有终端里的 PATH，沿用上次在终端启动时保存的
    if "AP_FROM_APP" not in env:
        saved.write_text(env.get("PATH", ""))
    elif saved.exists():
        env["PATH"] = saved.read_text()
    # 服务长期运行，不能继承调用方沙箱的一次性临时目录（命令退出后即被清理）
    from .pipeline import safe_tmpdir
    for key in ("TMPDIR", "TEMP", "TMP"):
        env.pop(key, None)
    env["TMPDIR"] = safe_tmpdir(None)
    with (DATA / "server.log").open("ab") as f:
        p = subprocess.Popen([sys.executable, "-P", "-m", "ap", "serve"], stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True, env=env)
    for _ in range(60):
        if alive():
            (DATA / "server.pid").write_text(str(p.pid))
            out({"ok": True, "url": URL, "pid": p.pid})
        if p.poll() is not None:
            break
        time.sleep(0.25)
    out({"error": "启动失败", "next": f"看 {DATA / 'server.log'}"}, 1)


@app.command()
def down():
    """停止后台服务，桌面 App 也不会再自动拉起。正在运行的流水线会在下次启动后继续。"""
    import httpx
    if not alive():
        out({"ok": True, "existing": True})
    (DATA / "stopped").touch()
    pid = httpx.get(f"{URL}/api/health", timeout=2, trust_env=False).json()["pid"]
    os.kill(pid, signal.SIGTERM)
    for _ in range(60):
        if not alive():
            out({"ok": True})
        time.sleep(0.25)
    out({"error": "服务没有停下", "pid": pid}, 1)


@app.command()
def serve():
    """在前台运行后台服务。"""
    from .api import serve as run
    run()


@app.command("version")
def version_cmd():
    """当前版本、数据目录和官网。服务没有运行也能用。"""
    out({"name": APP_NAME, "version": APP_VERSION, "home": str(DATA.parent), "website": WEBSITE_URL, "repo": REPO_URL})


@app.command("clients")
def clients_cmd(enable: Many = None, disable: Many = None):
    """默认只读。--enable 或 --disable 可重复指定客户端，修改前备份原文件。"""
    from .clients import client_options
    out(client_options(enable, disable, call))


@app.command("install-cli")
def install_cli_cmd(bin_dir: Annotated[Text, typer.Option("--bin-dir", help="安装版默认 ~/.local/bin，源码调试须指定独立目录")] = None):
    """安装命令 ap 和 gatehelm。"""
    from .clients import install_local
    out(install_local(WORKER, bin_dir))


@app.command("next")
def next_(project: Text = None):
    """现在该做什么，最多 5 项。"""
    out(call("next_steps", project=project))


Mode = Annotated[Text, typer.Option("--mode", help="交付形态：merge_only、local_service、docker_compose、kubernetes、package_release、custom_command")]


@app.command("import")
def import_(path: str, id: Text = None, name: Text = None, prefix: Text = None, mode: Mode = None,
            env_url: Annotated[Text, typer.Option("--env-url", help="部署环境地址，同时用作健康检查")] = None,
            service_cmd: Annotated[Text, typer.Option("--service-cmd", help="本地服务的启动或重启命令")] = None,
            release_cmd: Annotated[Text, typer.Option("--release-cmd", help="发包或自定义部署命令")] = None):
    """导入本地项目。只读原目录，平台另建副本。"""
    out(call("project_add", path=os.path.abspath(os.path.expanduser(path)), id=id, name=name, prefix=prefix,
             delivery_mode=mode, env_url=env_url, service_cmd=service_cmd, release_cmd=release_cmd))


project_app = typer.Typer(no_args_is_help=True, rich_markup_mode=None, help="接入项目：导入、探测技术栈、校验和起草配置。")
app.add_typer(project_app, name="project")
project_app.command("add")(import_)


@project_app.command("probe")
def project_probe_cmd(path: str, mode: Mode = None):
    """只读预览：技术栈、推荐的交付形态和配置草案。不导入。"""
    body = {"path": os.path.abspath(os.path.expanduser(path)), **({"deliveryMode": mode} if mode else {})}
    out(request("POST", "/api/projects/probe", json=body))


@project_app.command("validate")
def project_validate_cmd(project: str):
    """静态校验 project.yaml 和它引用的文件，不运行任何命令。"""
    out(call("project_validate", project=project))


@project_app.command("save")
def project_save(project: str, file: str):
    """保存配置，文件名 - 表示标准输入。变更后须重新确认信任。"""
    out(call("project_config_save", project=project, yaml_text=text_from("file", file)))


@project_app.command("scaffold")
def project_scaffold_cmd(project: str,
                         agent: Annotated[Text, typer.Option(help="直接调用本机 claude、codex、opencode 或 gemini 起草")] = None,
                         mode: Mode = None,
                         notes: Annotated[str, typer.Option(help="给起草者的补充说明")] = ""):
    """不带 --agent 时输出提示词供复制；带上时起草并落盘，仍须确认信任。"""
    if agent:
        out(call("project_scaffold_run", project=project, agent=agent, delivery_mode=mode, notes=notes))
    params = {k: v for k, v in (("mode", mode), ("notes", notes)) if v}
    out(request("GET", f"/api/projects/{quote(project, safe='')}/scaffold", params=params))


@app.command()
def trust(project: str, reason: Annotated[str, typer.Option("--reason", help="确认信任的原因")]):
    """确认信任项目及其测试配置。"""
    out(call("trust", project=project, reason=reason))


@app.command()
def add(project: str, title: str, goal: Text = None, goal_file: Annotated[Text, typer.Option(help="从 UTF-8 文件读取目标，- 表示标准输入")] = None, non_goals: str = "", scope: Many = None, accept: Many = None,
        risk: str = "medium", depends_on: Many = None,
        topic: Annotated[Text, typer.Option(help="所属需求主题（Topic）编号，如 XY-T1")] = None,
        standalone: Annotated[bool, typer.Option("--standalone", help="仅限紧急单点小修，不归属任何 Topic")] = False):
    """新建任务。常规任务须绑定 --topic；--scope 和 --accept 可写多次。"""
    out(call("task_add", project=project, title=title, goal=text_or_file("goal", goal, goal_file), non_goals=non_goals, scope=scope or [], accept=accept or [], risk=risk, depends_on=depends_on or [], topic=topic, standalone=standalone))


@app.command()
def edit(task: str, goal: Text = None, goal_file: Annotated[Text, typer.Option(help="从 UTF-8 文件读取目标，- 表示标准输入")] = None, non_goals: Text = None, scope: Many = None, accept: Many = None, risk: Text = None,
         topic: Text = None, title: Text = None, depends_on: Many = None, seen: Text = None, preview: bool = False, reason: str = ""):
    """修改任务。--depends-on 可重复，传空串清空。--preview 预览改动，派工前调低风险须写 --reason。"""
    out(call("task_edit", task=task, goal=text_or_file("goal", goal, goal_file), non_goals=non_goals, scope=scope, accept=accept, risk=risk, topic=topic,
             title=title, depends_on=[] if depends_on == [""] else depends_on or None, seen=seen, preview=preview, reason=reason))


@app.command()
def tasks(project: Text = None, topic: Text = None, status: Text = None, risk: Text = None, keyword: Text = None,
          all_: Annotated[bool, typer.Option("--all")] = False, page: Annotated[int, typer.Option(min=1)] = 1):
    """按最近更新列出任务。--all 包含已取消、已归档，--page 从 1 开始。"""
    state = request("GET", "/api/state", params={"project": project, "topic": topic})
    from .task_admin import task_page
    out(task_page(state, project, topic, status, risk, keyword, all_, page), keep_empty=True)


@app.command()
def restore(target: str, seen: Text = None):
    """恢复已取消的任务或已归档的需求主题。"""
    out(call("restore", target=target, seen=seen))


@app.command()
def amend(task: str, reason: Annotated[str, typer.Option(help=f"修订原因或依据，最多 {limits.REASON} 字")],
          goal: Text = None, goal_file: Annotated[Text, typer.Option(help="从 UTF-8 文件读取目标，- 表示标准输入")] = None, non_goals: Text = None, scope: Many = None, accept: Many = None,
          note: Annotated[Text, typer.Option(help=f"对 Worker 提问的裁决或补充说明，最多 {limits.RULING} 字，全文写进之后的任务书")] = None,
          note_file: Annotated[Text, typer.Option(help=f"从 UTF-8 文件读取裁决，- 表示标准输入，最多 {limits.RULING} 字")] = None):
    """在执行中/待审查/待验收阶段修订口径、安全扩权或落库裁决，保留审计日志并写进之后派出的任务书。"""
    out(call("task_amend", task=task, reason=reason, goal=text_or_file("goal", goal, goal_file), non_goals=non_goals, scope=scope, accept=accept,
             note=text_or_file("note", note, note_file)))


@app.command()
def show(task: str):
    """任务摘要。"""
    out(call("show", task=task))


@app.command()
def dispatch(task: str, agent: Annotated[Text, typer.Option(help="codex、claude 或 antigravity")] = None, model: Text = None, effort: Text = None,
             auto: Annotated[bool, typer.Option("--auto", help="按当前额度池策略与异构规则自动选池和模型")] = False,
             role: Annotated[str, typer.Option(help="角色偏好：general/backend/frontend/jobs/algo/qa")] = "general",
             review: Annotated[bool, typer.Option("--review", help="派独立审查者")] = False,
             manual: Annotated[bool, typer.Option("--manual", help="只建立工作目录，由当前会话自己做")] = False,
             reason: Annotated[Text, typer.Option(help="指定执行器或覆盖自动模型的理由")] = None,
             skip_quota: Annotated[Text, typer.Option(help="不检查额度，须填写原因")] = None):
    """检查条件、建立工作目录，并通过 Orca 启动 Worker。"""
    if skip_quota is not None and (not skip_quota.strip() or auto or manual):
        out({"error": "--skip-quota 仅用于指定 --agent 启动 Worker，须填写原因"}, 2)
    if auto and agent:
        out({"error": "--auto 与 --agent 不能同时使用"}, 2)
    if not auto and not agent:
        out({"error": "请指定 --agent，或加 --auto 自动选池"}, 2)
    if review and manual:
        out({"error": "审查须由独立的 Worker 完成，不能用 --manual"}, 2)
    from . import workers
    workers.dispatch_cli(task, agent, model, effort, auto, "qa" if review else role, review, manual, skip_quota, reason)


pool_app = typer.Typer(no_args_is_help=True, rich_markup_mode=None, help="管理模型额度池暂停、下限与窗口策略。")
app.add_typer(pool_app, name="pool")


def _try_pools() -> list[dict] | None:
    from . import workers
    try:
        return workers.pools()
    except Exception:
        return None


@pool_app.command("list")
def pool_list_cmd():
    """查看全部额度池策略与实时余量。"""
    out(call("pool_list", quota_pools=_try_pools()))


@pool_app.command("pause")
def pool_pause_cmd(pool: str, reason: Annotated[str, typer.Option(help="暂停原因")] = ""):
    """暂停指定额度池，立即生效。"""
    out(call("pool_pause", pool=pool, reason=reason))


@pool_app.command("resume")
def pool_resume_cmd(pool: str):
    """恢复指定额度池。"""
    out(call("pool_resume", pool=pool))


@pool_app.command("config")
def pool_config_cmd(pool: str, min_remaining: Annotated[Optional[float], typer.Option("--min-remaining", help="剩余下限百分比（0-90）")] = None,
                    window_policy: Annotated[Text, typer.Option("--window-policy", help="all 或 weekly_only")] = None):
    """配置单池剩余下限与时间窗口策略。"""
    out(call("pool_config", pool=pool, min_remaining_pct=min_remaining, window_policy=window_policy))


models_app = typer.Typer(no_args_is_help=True, rich_markup_mode=None, help="查看、自动/手动刷新、钉选和禁用模型库。")
app.add_typer(models_app, name="models")


@models_app.command("list")
def models_list_cmd(pool: Annotated[Text, typer.Option(help="按额度池过滤")] = None, all_: Annotated[bool, typer.Option("--all", help="包含已下线的历史模型")] = False):
    """查看当前模型库及各额度池生效的主副模型。"""
    out(call("model_list", pool=pool, include_all=all_))


@models_app.command("refresh")
def models_refresh_cmd():
    """立即从本机 Orca 刷新全部可用模型并更新模型库。"""
    from .models import fetch_orca_models

    entries, err = fetch_orca_models()
    if err and not entries:
        out({"error": f"刷新模型库失败：{err}"}, 2)
    out(call("model_refresh", entries=entries))


@models_app.command("pin")
def models_pin_cmd(pool: str,
                   lead: Annotated[Text, typer.Option(help="钉选该池主力（lead）模型 ID")] = None,
                   lead_effort: Annotated[Text, typer.Option("--lead-effort", help="主力推理档位")] = None,
                   sub: Annotated[Text, typer.Option(help="钉选该池副力（sub）模型 ID")] = None,
                   sub_effort: Annotated[Text, typer.Option("--sub-effort", help="副力推理档位")] = None,
                   clear: Annotated[bool, typer.Option("--clear", help="清除钉选，恢复按模型库自动选最新旗舰")] = False):
    """手动钉选或清除额度池的主副默认模型。"""
    out(call("model_pin", pool=pool, lead_model=lead, lead_effort=lead_effort, sub_model=sub, sub_effort=sub_effort, clear=clear))


@models_app.command("disable")
def models_disable_cmd(model: str, agent: Annotated[Text, typer.Option(help="仅禁用指定 agent 下该模型")] = None):
    """禁用指定模型（派工与路由均会避开）。"""
    out(call("model_toggle", model=model, disabled=True, agent=agent))


@models_app.command("enable")
def models_enable_cmd(model: str, agent: Annotated[Text, typer.Option(help="仅启用指定 agent 下该模型")] = None):
    """重新启用指定模型。"""
    out(call("model_toggle", model=model, disabled=False, agent=agent))


@app.command("route")
def route_cmd(task: str,
              review: Annotated[bool, typer.Option("--review", help="为独立审查试算候选")] = False,
              role: Annotated[str, typer.Option(help="角色偏好：general/backend/frontend/jobs/algo/qa")] = "general"):
    """只读试算最佳额度池与模型。"""
    from . import workers
    out(call("route", task=task, review=review, role="qa" if review else role, **workers.live_quota()))


@app.command("claim")
def claim_cmd(project: str,
              ttl: Annotated[int, typer.Option(help="租约有效期（秒）")] = 1800,
              takeover: Annotated[bool, typer.Option("--takeover", help="显式接管其他会话持有的主控租约")] = False):
    """申请、续期或接管项目单写主控租约。"""
    out(call("claim_lease", project=project, ttl=ttl, takeover=takeover))


@app.command("unclaim")
def unclaim_cmd(project: str):
    """主动释放项目主控租约。"""
    out(call("release_lease", project=project))


@app.command("doctor")
def doctor_cmd(project: Annotated[Text, typer.Argument()] = None):
    """主会话只读自检：服务、信任、租约、失联 Worker 与额度池。"""
    out(call("doctor", project=project, quota_pools=_try_pools()))


@app.command("context")
def context_cmd(project: str):
    """单项目最小恢复上下文摘要。"""
    out(call("project_context", project=project))


@app.command("checkpoint")
def checkpoint_cmd(project: str,
                   doing: Annotated[str, typer.Option(help="主会话当前正在推进什么")],
                   goal: Annotated[str, typer.Option(help="当前批次或阶段目标")] = "",
                   topic: Annotated[Text, typer.Option(help="关联的需求主题编号")] = None,
                   agree: Annotated[Many, typer.Option("--agree", help="已与用户达成的关键约束/共识，可写多次")] = None,
                   next_action: Annotated[str, typer.Option("--next", help="留给下一棒会话/模型的精确下一步")] = "",
                   notes: Annotated[str, typer.Option(help="风险提示或备注")] = ""):
    """持久化主会话检查点，确保换任何 Agent/模型/新会话都能零失真接管。"""
    out(call("checkpoint_save", project=project, doing=doing, goal=goal, topic=topic, agreements=agree or [], next_action=next_action, notes=notes))


topic_app = typer.Typer(no_args_is_help=True, rich_markup_mode=None, help="管理需求主题（Topic / 里程碑）：设计文档、实施计划、进度与上线版本。")
app.add_typer(topic_app, name="topic")


@topic_app.command("add")
def topic_add_cmd(project: str, name: str,
                  goal: Annotated[str, typer.Option(help="需求背景与核心目标")],
                  non_goals: Annotated[str, typer.Option(help="明确不做什么")] = "",
                  slug: Annotated[str, typer.Option(help="可读短标识")] = "",
                  design: Annotated[str, typer.Option(help="设计文档 Markdown 正文")] = "",
                  design_file: Annotated[Text, typer.Option("--design-file", help="从本地 Markdown 文件读取设计文档正文")] = None,
                  spec_path: Annotated[Text, typer.Option("--spec-path", help="关联仓库内相对文档路径")] = None,
                  plan: Annotated[Many, typer.Option(help="实施计划步骤（可写多次，支持 '步骤：说明'）")] = None,
                  problem: Annotated[Text, typer.Option(help="用户原问题，写明位置、操作和现象，最多 500 字")] = None,
                  exit_: Annotated[Many, typer.Option("--exit", help="达成条件（可写多次）")] = None,
                  planned: Annotated[int, typer.Option(help="原计划任务数")] = 0,
                  target_days: Annotated[int, typer.Option("--target-days", help="距离目标完成的天数（0 表示不设截止日）")] = 0,
                  auto_deploy: Annotated[bool, typer.Option("--auto-deploy/--no-auto-deploy", help="验收完成后是否自动触发集成验证与分级部署")] = True,
                  target_env: Annotated[Text, typer.Option("--target-env", help="自动部署目标环境（默认首个生产环境）")] = None):
    """立项一个新的需求主题（Topic）。"""
    doc = Path(design_file).expanduser().read_text() if design_file else design
    out(call("topic_add", project=project, name=name, goal=goal, non_goals=non_goals, slug=slug, design_doc=doc,
             spec_path=spec_path, plan=plan or [], exit_criteria=exit_ or [], planned_tasks=planned, target_days=target_days,
             auto_deploy=auto_deploy, target_env=target_env, problem=problem))


@topic_app.command("list")
def topic_list_cmd(project: Annotated[Text, typer.Argument()] = None,
                   all_: Annotated[bool, typer.Option("--all", help="包含已归档主题")] = False):
    """列出项目的全部需求主题、任务完成进度与生产上线状态。"""
    out(call("topic_list", project=project, include_archived=all_))


@topic_app.command("show")
def topic_show_cmd(topic: str):
    """查看单个需求主题的完整设计文档、计划、关联任务与上线版本。"""
    out(call("topic_show", topic=topic))


@topic_app.command("time", help="汇总主题墙钟时间、各环节用时和流动效率。")
def topic_time_cmd(topic: str):
    out(request("GET", f"/api/topics/{quote(topic, safe='')}/timing?summary=true"), keep_empty=True)


@topic_app.command("edit")
def topic_edit_cmd(topic: str, name: Text = None, goal: Text = None, non_goals: Text = None, slug: Text = None,
                   design: Text = None, design_file: Annotated[Text, typer.Option("--design-file")] = None,
                   spec_path: Annotated[Text, typer.Option("--spec-path")] = None,
                   problem: Annotated[Text, typer.Option(help="登记或修改原问题，最多 500 字，修改后须重新复验")] = None,
                   plan: Many = None, exit_: Annotated[Many, typer.Option("--exit")] = None,
                   planned: Optional[int] = None, target_days: Annotated[Optional[int], typer.Option("--target-days")] = None,
                   status: Text = None, reason: Text = None, seen: Text = None,
                   auto_deploy: Annotated[Optional[bool], typer.Option("--auto-deploy/--no-auto-deploy")] = None,
                   target_env: Annotated[Text, typer.Option("--target-env")] = None):
    """更新需求主题的设计文档、实施计划、达成条件或状态。"""
    doc = Path(design_file).expanduser().read_text() if design_file else design
    out(call("topic_edit", topic=topic, name=name, goal=goal, non_goals=non_goals, slug=slug, design_doc=doc,
             spec_path=spec_path, plan=plan, exit_criteria=exit_, planned_tasks=planned, target_days=target_days, status=status, reason=reason, seen=seen,
             auto_deploy=auto_deploy, target_env=target_env, problem=problem))


@topic_app.command("integrate")
def topic_integrate_cmd(topic: str, reason: str = "", skip_verify: Annotated[bool, typer.Option("--skip-verify", help="仅在特殊情况下跳过集成交叉验证")] = False):
    """合并 Topic 下全部已关闭任务分支并运行交叉门禁，绿灯后进入待合入主线闸门。"""
    out(call("topic_integrate", topic=topic, skip_verify=skip_verify, reason=reason))


@topic_app.command("merge")
def topic_merge_cmd(topic: str,
                    no_deploy: Annotated[bool, typer.Option("--no-deploy", help="仅合入原仓库主线，暂不触发自动部署")] = False,
                    env: Annotated[Text, typer.Option(help="指定部署环境（默认自动选生产环境）")] = None):
    """将已通过交叉验证的集成提交 fast-forward 合入原仓库主线，并按风险分级自动触发部署。"""
    out(call("topic_merge", topic=topic, auto_deploy=not no_deploy, env=env))


@topic_app.command("plan")
def topic_plan_cmd(topic: str, step: int, undone: Annotated[bool, typer.Option("--undone", help="取消勾选")] = False):
    """勾选或取消勾选需求主题计划的第 N 步。"""
    out(call("topic_plan_check", topic=topic, step=step, done=not undone))


@topic_app.command("exit")
def topic_exit_cmd(topic: str, item: int, unmet: Annotated[bool, typer.Option("--unmet", help="取消达成标记")] = False):
    """标记需求主题的第 N 条达成条件已满足或未满足。"""
    out(call("topic_exit_check", topic=topic, item=item, met=not unmet))


@topic_app.command("recheck")
def topic_recheck_cmd(topic: str, passed: Annotated[int, typer.Option(help="按原操作首次通过的次数")],
                      total: Annotated[int, typer.Option(help="复验总次数，至少 3 次")],
                      note: Annotated[str, typer.Option(help="原操作和逐次结果，最多 500 字")],
                      seen: Annotated[Text, typer.Option(help="主题详情摘要，防止并发覆盖")] = None):
    """上线后登记原问题复验结果，全部通过才算解决。"""
    out(call("topic_recheck", topic=topic, passed=passed, total=total, note=note, seen=seen))


@app.command("resume")
def resume_cmd(project: str,
               claim: Annotated[bool, typer.Option("--claim", help="空闲时顺便申领主控租约")] = False,
               takeover: Annotated[bool, typer.Option("--takeover", help="显式接管其他会话持有的主控租约")] = False,
               ttl: Annotated[int, typer.Option(help="租约有效期（秒）")] = 1800):
    """新会话/换模型一键接班：返回自检、租约、最新检查点、活跃任务/Worker、近期决策与下一步。"""
    out(call("resume", project=project, claim=claim, takeover=takeover, ttl=ttl, quota_pools=_try_pools()))


@app.command("report")
def report_cmd(project: str, since: Text = None, as_json: bool = typer.Option(False, "--json")):
    """汇报项目进展。--since CP-编号、ISO 时间或 Unix 时间只回看，不登记位置。"""
    result = call("report", project=project, since=since, full=as_json)
    if as_json:
        out(result, keep_empty=True)
    print(result["text"])


@app.command("scorecard")
def scorecard_cmd(project: Annotated[Text, typer.Option(help="按项目过滤")] = None,
                  since_days: Annotated[Optional[int], typer.Option("--since-days", help="仅统计最近 N 天")] = None,
                  markdown: Annotated[bool, typer.Option("--markdown", help="输出 Markdown 表格")] = False):
    """质量-效率-成本计分板与北极星指标。"""
    data = call("scorecard", project=project, since_days=since_days)
    if markdown:
        from .scorecard import to_markdown

        print(to_markdown(data), end="")
        raise typer.Exit(0)
    out(data)


@app.command()
def worker(dispatch: str, ended: Annotated[Text, typer.Option(help="已确认停止但没有交付，写明原因")] = None):
    """现场核实 Worker 是否还在、停在哪里、用了多少。"""
    out(call("worker_ended", dispatch=dispatch, reason=ended) if ended else call("worker_info", dispatch=dispatch))


@app.command()
def usage(task: Annotated[Text, typer.Argument()] = None):
    """用量汇总和各额度池余量。"""
    out(call("usage_summary", task=task))


@app.command()
def note(task: str, text: str):
    """Worker 报告进展。"""
    out(call("progress", task=task, text=text))


@app.command()
def submit(task: str, summary: Annotated[Text, typer.Option(help=f"改了什么，最多 {limits.SUMMARY} 字。与 --summary-file 必须给一个")] = None,
           summary_file: Annotated[Text, typer.Option(help=f"从 UTF-8 文件读取交付说明，- 表示标准输入，最多 {limits.SUMMARY} 字")] = None,
           tokens: Optional[int] = None, no_tokens: Text = None, cases_file: Text = None,
           proof: Annotated[Many, typer.Option(help="验收附件，写作 序号=文件，可重复")] = None):
    """提交号和范围由平台检查。仅主会话可用 --cases-file 附上新增用例清单（UTF-8 JSON，- 表示标准输入）。"""
    summary = text_or_file("summary", summary, summary_file)
    if summary is None:
        out({"error": "请用 --summary 或 --summary-file 写明改了什么"}, 2)
    cases = text_from("--cases-file", cases_file) if cases_file is not None else None
    out(call("submit", task=task, summary=summary, tokens=tokens, no_tokens=no_tokens, cases=cases,
             proofs=[proofs.absolute(value) for value in proof] if proof else None))


@app.command("handoff")
def handoff_cmd(task: str, cases_file: Annotated[Text, typer.Option("--cases-file", help="新增用例清单 JSON 文件，- 表示标准输入")] = None,
                summary: Annotated[Text, typer.Option(help=f"交接说明，最多 {limits.SUMMARY} 字")] = None,
                summary_file: Annotated[Text, typer.Option(help=f"从 UTF-8 文件读取交接说明，- 表示标准输入，最多 {limits.SUMMARY} 字")] = None,
                seen: Annotated[Text, typer.Option(help="任务摘要，防止并发覆盖或版本漂移")] = None,
                requirements: Annotated[Text, typer.Option("--requirements", help="当前要求内容摘要（可选）")] = None,
                tokens: Optional[int] = None, no_tokens: Text = None):
    """主会话先写新增用例并交接给实现：保留清单、校验当前要求版本且不计返修，同版本重复执行幂等。"""
    cases = text_from("--cases-file", cases_file) if cases_file is not None else None
    out(call("handoff_cases", task=task, cases=cases, summary=text_or_file("summary", summary, summary_file),
             seen=seen, requirements_digest=requirements, tokens=tokens, no_tokens=no_tokens))


@app.command()
def review(task: str, verdict: Annotated[str, typer.Option(help="pass 或 changes")], tool: str = "", family: str = "", model: str = "未提供",
           note: Annotated[Text, typer.Option(help=f"审查说明，最多 {limits.REVIEW_NOTE} 字")] = None,
           note_file: Annotated[Text, typer.Option(help=f"从 UTF-8 文件读取审查说明，- 表示标准输入，最多 {limits.REVIEW_NOTE} 字")] = None,
           finding: Annotated[Many, typer.Option(help=f"需要返修的问题，可写多次，每条最多 {limits.FINDING} 字")] = None,
           finding_file: Annotated[Many, typer.Option(help=f"从 UTF-8 文件读取一条问题，可写多次，- 表示标准输入，每条最多 {limits.FINDING} 字")] = None,
           resolved: Optional[list[int]] = None, exempt: Text = None, tokens: Optional[int] = None, no_tokens: Text = None):
    """登记审查结果。通过后测试代码被锁定。"""
    if finding and finding_file:
        out({"error": "--finding 和 --finding-file 只能给一个"}, 2)
    findings = finding or [text_from("--finding-file", x) for x in finding_file or []]
    out(call("review", task=task, verdict=verdict, tool=tool, family=family, model=model, note=text_or_file("note", note, note_file), finding=findings, resolved=resolved or [],
             exempt=exempt, tokens=tokens, no_tokens=no_tokens))


queue_app = typer.Typer(invoke_without_command=True, rich_markup_mode=None, help="查看验证队列、项目内位次和并发上限。正式与集成优先于试跑。")
app.add_typer(queue_app, name="queue")


@queue_app.callback()
def queue(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        out(call("queue_status"), keep_empty=True)


@queue_app.command("config")
def queue_config_cmd(total: Annotated[int | None, typer.Option(help="全平台验证并发上限，1 到 8，默认 4")] = None,
                     project: Annotated[Text, typer.Option(help="项目 ID，与 --limit 同用")] = None,
                     limit: Annotated[int | None, typer.Option(help="该项目并发上限，1 到 8，默认 2")] = None):
    """设置本机验证并发上限，立即生效。仅主会话可改，不中断执行中的运行。"""
    out(call("queue_config", total=total, project=project, limit=limit), keep_empty=True)


def wait_for(run: str, seconds: float, *, release=False, fail=out) -> dict:
    from . import wait

    last = None

    def on_queue(r: dict) -> None:
        nonlocal last
        if r.get("queue") and r["queue"] != last:
            last = r["queue"]
            print(run, r["step"], file=sys.stderr, flush=True)

    return wait.wait_target(
        "release" if release else "run",
        run,
        seconds,
        url=URL,
        data_dir=DATA,
        headers_fn=_headers,
        fail=fail,
        on_queue=None if release else on_queue,
    )


def wait_integration(integration: str, seconds: float, *, fail=out) -> dict:
    from . import wait

    return wait.wait_target(
        "integration",
        integration,
        seconds,
        url=URL,
        data_dir=DATA,
        headers_fn=_headers,
        fail=fail,
    )


@app.command()
def test(task: str, trial: Annotated[bool, typer.Option("--trial", help="试跑，结果不能用来关闭任务")] = False,
         rerun: Annotated[bool, typer.Option("--rerun", help="已通过也重新运行")] = False,
         profile: Annotated[Text, typer.Option(help="验证档位（default 全量或项目定义的轻档位，只升不降）")] = None,
         wait: Annotated[bool, typer.Option("--wait")] = False, seconds: int = 900):
    """运行验证流水线。--wait 等待时提示排队位次，标准输出只返回一份回执。"""
    r = call("test", task=task, trial=trial, rerun=rerun, profile=profile)
    if not wait:
        out(r)
    done = wait_for(r["run"], seconds)
    out({**done, **{k: r[k] for k in ("reused", "profile") if k in r}}, 0 if done["status"] == "通过" else 1)


@app.command()
def run(run: str, wait: Annotated[bool, typer.Option("--wait")] = False, seconds: int = 900):
    """查看一次运行的回执，排队中显示项目内位次。"""
    out(wait_for(run, seconds) if wait else call("run_status", run=run))


@app.command("scope")
def scope_cmd(reference: str, preview: bool = False, step: int | None = None, attempt: int | None = None):
    """读取任务、集成或发布准备的验证范围，或只读预演。"""
    out(call("run_status", reference=reference, preview=preview, step=step, attempt=attempt), keep_empty=True)


@app.command("cancel-run")
def cancel_run_cmd(run: str, reason: Annotated[str, typer.Option(help="取消原因")] = ""):
    """取消运行中或排队的验证流水线并释放槽位。"""
    out(call("run_cancel", run=run, reason=reason))


@app.command()
def release(project: str, env: str, commit: Text = None, service: Annotated[Many, typer.Option(help="只部署这些服务，可写多次")] = None,
            topic: Annotated[Text, typer.Option(help="显式关联的需求主题编号，记在部署记录上")] = None,
            version: Annotated[Text, typer.Option(help="指定版本号 vX.Y.Z，不写则自动分配")] = None,
            bump: Annotated[Text, typer.Option(help="自动分配时升哪一位：major、minor、patch")] = None,
            note: str = "",
            go: Annotated[bool, typer.Option("--deploy", help="准备好后自动核对部署条件")] = False,
            handled: Annotated[str, typer.Option(help="写明如何处理 block_paths 命中的改动")] = ""):
    """准备部署：测试、构建、检查，并分配版本号（首次 v1.0.0，新主题升 minor，其余升 patch）。"""
    out(call("release", project=project, env=env, commit=commit, service=service or [], topic=topic, note=note, handled=handled, auto=go, version=version, bump=bump))


@app.command()
def services(project: str):
    """列出每个环境的服务：现网版本、状态、落后多少提交。"""
    out(call("services", project=project))


@app.command()
def deploy(release: str, wait: bool = False, seconds: int = 1800, migration_rollback: Text = None, backup_discussed: bool = False):
    """核对证据后部署。迁移用 --migration-rollback yes/no/destructive，破坏性迁移先询问备份。"""
    r = call("deploy", release=release, migration_rollback=migration_rollback, backup_discussed=backup_discussed)
    r = wait_for(release, seconds, release=True) if wait else r
    out(r, int(wait and r["status"] != "已上线"))


@app.command()
def rel(release: str, wait: bool = False, seconds: int = 1800):
    """查看一次部署。--wait 等到需要核对或结束。"""
    r = wait_for(release, seconds, release=True) if wait else call("release_status", release=release)
    out(r, int(wait and "失败" in r["status"]))


@app.command()
def cancel(target: str, reason: Text = None, seen: Text = None):
    """取消任务须写 --reason。取消待部署的发布用 ap cancel REL-编号。"""
    if target.upper().startswith("REL-") and reason is None and seen is None:
        out(call("release_cancel", release=target))
    out(call("task_cancel", task=target, reason=reason or "", seen=seen))


@app.command()
def rollback(release: str, reason: Annotated[str, typer.Option()]):
    """退回到这次部署之前的版本。"""
    out(call("rollback", release=release, reason=reason))


@app.command()
def excerpt(artifact: str, grep: str = "", tail: bool = False):
    """按关键字读日志的一小段，最多 2 KB。"""
    out(call("excerpt", artifact=artifact, grep=grep, tail=tail))


@app.command()
def accept(task: str, item: int, run: Text = None, note: Text = None):
    """用 --run 证明一条验收标准，无法自动验证时用 --note 写明确认依据。"""
    out(call("accept", task=task, item=item, run=run, note=note))


@app.command()
def finish(task: str, risk_left: Annotated[Text, typer.Option(help="剩余风险，没有也要写明")] = None,
           note: Annotated[Many, typer.Option(help="测试不能证明的标准逐条写 序号=依据，可重复")] = None,
           no_deploy: Annotated[bool, typer.Option("--no-deploy", help="合入后不触发自动部署")] = False,
           seconds: Annotated[int, typer.Option(help="正式测试和集成共用的等待秒数")] = 900):
    """审查通过后正式测试、逐条验收、关闭、集成并合入。中断后用原命令继续。"""
    if WORKER:
        out({"error": "只有主会话可以使用 ap finish"}, 2)
    from .finish import finish_task
    result = finish_task(task, risk_left, note or [], no_deploy, seconds)
    out(result, int("error" in result))


@app.command()
def close(task: str, risk_left: Annotated[Text, typer.Option(help="剩余风险，没有也要写明")] = None):
    """关闭任务。缺证据时会被拒绝。"""
    out(call("close", task=task, risk_left=risk_left))

@app.command("return")
def return_(task: str, reason: Annotated[str, typer.Option()]):
    """退回返修。"""
    out(call("send_back", task=task, reason=reason))

@app.command()
def pause(project: str):
    """暂停项目的新派工、合入和部署。再次执行恢复。"""
    out(call("pause", project=project))

@app.command()
def archive(task: str):
    """归档并清理工作目录。"""
    out(call("archive", task=task))

@app.command()
def cleanup(project: str, task: Many = None, confirm: bool = False):
    """只读预览回收。执行须指定 --task（可重复）并加 --confirm，验证数据保留至合入满 24 小时。"""
    out(call("cleanup", project=project, tasks=task, confirm=confirm))

@app.command()
def ask(task: str, question: str, option: Annotated[list[str], typer.Option()], why: str = "", recommend: str = ""):
    """把问题交给主会话决定。"""
    out(call("ask", task=task, question=question, option=option, why=why, recommend=recommend))

@app.command()
def answer(question: str, answer: str, reason: Annotated[str, typer.Option(help="主会话作出决定的理由")]):
    """答复 Worker 的提问，记录决定和理由。"""
    out(call("answer", question=question, answer=answer, reason=reason))


@app.command()
def log(task: Text = None, project: Text = None, limit: int = 10):
    """最近的事件，最多 30 条。"""
    out(call("history", task=task, project=project, limit=limit))


def main():
    app()
