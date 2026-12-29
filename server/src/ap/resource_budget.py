"""资源策略和步骤分类。独立保存，损坏时不修改或重置原有 Run 上限。"""
import re
import sys
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .config import DATA, Refused, install_mode

_PATH = DATA / "resource-budget.json"
PROJECT = "gatehelm"
Slots = Annotated[int, Field(ge=1, le=8, strict=True)]
AGE_MS = 120_000


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    project: Literal["gatehelm"] = PROJECT
    mode: Literal["shadow", "enforce", "off"] = "shadow"
    heavy: Slots = 1
    light: Slots = 2

    @model_validator(mode="after")
    def explicit_scope(self):
        # 旧策略没有范围，读取文件和接收请求时均不得把它解释为强制授权。
        if self.mode == "enforce" and "project" not in self.model_fields_set:
            raise ValueError("强制模式须在 budget 中明确指定 project 为 gatehelm")
        return self


def participates(project: str) -> bool:
    """按不可变项目 ID 隔离，不以显示名、任务前缀或工作目录猜测。"""
    return project == PROJECT


def supported() -> bool:
    return sys.platform == "darwin" and install_mode() == "installed"


def budget() -> Budget:
    if not supported():
        return Budget(mode="off")
    try:
        return Budget.model_validate_json(_PATH.read_bytes(), strict=True)
    except (ValidationError, OSError):
        # 缺失、损坏和不可读都只观察闸舵，不构成强制授权。
        return Budget()


def configure(value: Budget) -> None:
    if not supported():
        raise Refused("仅 macOS 安装版支持步骤资源调度")
    value = budget().model_copy(update=value.model_dump(exclude_unset=True))
    tmp = _PATH.with_suffix(".tmp")
    tmp.write_text(value.model_dump_json() + "\n")
    tmp.replace(_PATH)


def category(spec: dict, phase: str | None) -> str:
    """只有明确轻量的命令走轻通道。项目步骤的名称、组名或自填标记不能降低关键操作的等级。"""
    action = spec.get("do")
    if phase in ("部署", "退回") or spec.get("role") in ("touch", "undo") or spec.get("db"):
        return "deploy"
    if action in ("checkout", "collect"):
        return "light"
    if action in ("precheck", "build", "toolkit"):
        return "build"
    if action != "run":
        return "deploy"
    use = spec.get("use")
    if use == "hygiene":
        return "light"
    cmd = spec.get("cmd") or []
    text = " ".join(cmd).lower()
    hint = f"{text} {spec.get('name', '')} {spec.get('group') or ''} {spec.get('path', '')}".lower()
    if re.search(r"\b(kubectl|helm|deploy|rollback|migrate)\b|部署|退回|迁移", hint):
        return "deploy"
    if re.search(r"\b(docker|podman|testcontainers)\b", text):
        return "docker"
    if re.search(r"(?<![a-z])(db|sql|postgres(?:ql)?|mysql|redis|sqlite|mongo(?:db)?)(?![a-z])|数据库", hint):
        return "database"
    if "docker" in hint or "testcontainers" in hint:
        return "docker"
    if use == "playwright" or re.search(r"playwright|cypress|puppeteer|chromium|browser|\be2e\b|浏览器", hint):
        return "browser"
    if re.search(r"\b(build|install|compile|bundle|xcodebuild|make|cmake|cargo)\b|构建|编译", hint):
        return "build"
    if cmd and cmd[0].rsplit("/", 1)[-1] in ("ruff", "eslint", "prettier", "echo", "true"):
        return "light"
    if re.fullmatch(r"(?:uv run (?:--frozen )?ruff|(?:pnpm|npm|yarn) (?:run )?lint)(?: [a-z0-9_./=-]+)*", text):
        return "light"
    return "heavy"  # pytest、脚本和不透明命令可能启动多进程


def docker_required(spec: dict) -> bool:
    return spec.get("do") in ("precheck", "build") or bool(
        re.search(r"\bdocker\b", " ".join(spec.get("cmd") or []), re.I))
