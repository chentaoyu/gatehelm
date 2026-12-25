"""数据库。只有管理服务会打开它，所有写入在同一把锁内串行执行。"""
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import JSON, Engine, ForeignKey, create_engine, event, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .config import DATA

now = lambda: int(time.time() * 1000)  # noqa: E731


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "project"
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    prefix: Mapped[str] = mapped_column(unique=True)
    path: Mapped[str] = mapped_column(unique=True)
    branch: Mapped[str]
    config: Mapped[str | None]  # 用户确认时的配置原文
    paused: Mapped[bool] = mapped_column(default=False)


class Task(Base):
    __tablename__ = "task"
    id: Mapped[str] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    title: Mapped[str]
    goal: Mapped[str]
    non_goals: Mapped[str]
    status: Mapped[str]
    risk: Mapped[str]
    scope: Mapped[list] = mapped_column(JSON)
    criteria: Mapped[list] = mapped_column(JSON)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    depends_on: Mapped[list] = mapped_column(JSON, default=list)
    base: Mapped[str | None]
    delivery: Mapped[dict | None] = mapped_column(JSON)
    test_review: Mapped[dict | None] = mapped_column(JSON)
    verified: Mapped[dict | None] = mapped_column(JSON)
    exempt: Mapped[str | None]
    risk_left: Mapped[str | None]
    blocked: Mapped[str | None]
    topic: Mapped[str | None] = mapped_column(index=True, default=None)
    standalone: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[int]


class Topic(Base):
    """需求主题 / 里程碑：承载需求摘要、设计文档、实施计划、达成条件与上线状态。"""
    __tablename__ = "topic"
    id: Mapped[str] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    slug: Mapped[str] = mapped_column(default="")
    name: Mapped[str]
    goal: Mapped[str] = mapped_column(default="")
    non_goals: Mapped[str] = mapped_column(default="")
    design_doc: Mapped[str] = mapped_column(default="")
    spec_path: Mapped[str | None] = mapped_column(default=None)
    plan: Mapped[list] = mapped_column(JSON, default=list)
    exit_criteria: Mapped[list] = mapped_column(JSON, default=list)
    planned_tasks: Mapped[int] = mapped_column(default=0)
    target_at: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(default="active")  # draft | active | done | archived
    auto_deploy: Mapped[bool] = mapped_column(default=True)
    target_env: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[int] = mapped_column(default=0)


class Integration(Base):
    """需求主题的集成合入记录（Stage 3 Merge Train）：合并分支 → 交叉验证 → 待合入主线 → 已合入/触发部署。"""
    __tablename__ = "integration"
    n: Mapped[int] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    topic: Mapped[str] = mapped_column(ForeignKey("topic.id"), index=True)
    base_commit: Mapped[str]
    commit: Mapped[str | None] = mapped_column(default=None)
    tasks: Mapped[list] = mapped_column(JSON, default=list)
    branches: Mapped[list] = mapped_column(JSON, default=list)
    run: Mapped[int | None] = mapped_column(ForeignKey("run.n"), default=None)
    status: Mapped[str]  # 合并中 | 验证中 | 待合入 | 已合入 | 合并冲突 | 验证失败 | 合入失败 | 已取消
    conflicts: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(default=None)
    release: Mapped[int | None] = mapped_column(ForeignKey("release.n"), default=None)
    merged_by: Mapped[str | None] = mapped_column(default=None)
    merged_at: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[int] = mapped_column(default=0)


class Dispatch(Base):
    __tablename__ = "dispatch"
    n: Mapped[int] = mapped_column(primary_key=True)
    task: Mapped[str] = mapped_column(ForeignKey("task.id"), index=True)
    kind: Mapped[str]
    tool: Mapped[str]
    model: Mapped[str]
    family: Mapped[str]
    state: Mapped[str]
    action: Mapped[str]
    started_at: Mapped[int]
    last_beat: Mapped[int]
    outcome: Mapped[str | None]
    tokens: Mapped[int | None]
    tokens_missing: Mapped[str | None]
    token_hash: Mapped[str | None]
    ref: Mapped[str | None]  # 执行器里的编号，如 Orca 的派工编号
    tests_hash: Mapped[str | None]  # 派出审查时的测试摘要
    usage: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))  # 平台从会话文件采集的用量明细
    problem: Mapped[str | None]  # 执行中发现的异常，需要主会话核实
    settled: Mapped[bool] = mapped_column(default=False)  # 用量不会再变化
    pool: Mapped[str | None] = mapped_column(default=None)
    effort: Mapped[str | None] = mapped_column(default=None)
    role: Mapped[str | None] = mapped_column(default=None)
    route_reason: Mapped[str | None] = mapped_column(default=None)
    finished_at: Mapped[int | None] = mapped_column(default=None)


class PoolPolicy(Base):
    """全局额度池治理策略。默认四池全开、统一下限 5%（剩余 < 5% 停派）。"""
    __tablename__ = "pool_policy"
    pool: Mapped[str] = mapped_column(primary_key=True)
    paused: Mapped[bool] = mapped_column(default=False)
    pause_reason: Mapped[str | None] = mapped_column(default=None)
    min_remaining_pct: Mapped[float] = mapped_column(default=5.0)
    window_policy: Mapped[str] = mapped_column(default="all")
    lead_model: Mapped[str | None] = mapped_column(default=None)
    lead_effort: Mapped[str | None] = mapped_column(default=None)
    sub_model: Mapped[str | None] = mapped_column(default=None)
    sub_effort: Mapped[str | None] = mapped_column(default=None)
    updated_at: Mapped[int] = mapped_column(default=0)


class ModelCatalog(Base):
    """从本机 Orca 自动同步或手动刷新的可用模型库快照。"""
    __tablename__ = "model_catalog"
    agent: Mapped[str] = mapped_column(primary_key=True)
    model_id: Mapped[str] = mapped_column(primary_key=True)
    pool: Mapped[str] = mapped_column(index=True)
    family: Mapped[str]
    label: Mapped[str] = mapped_column(default="")
    efforts: Mapped[list] = mapped_column(JSON, default=list)
    available: Mapped[bool] = mapped_column(default=True)
    disabled: Mapped[bool] = mapped_column(default=False)
    is_small: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[int] = mapped_column(default=0)


class Lease(Base):
    """按项目单写主控租约：同时仅允许一个活跃主会话写入与派工。"""
    __tablename__ = "lease"
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    session_id: Mapped[str]
    actor: Mapped[str]
    acquired_at: Mapped[int]
    expires_at: Mapped[int]
    last_seen_at: Mapped[int]
    head: Mapped[str | None] = mapped_column(default=None)


class Checkpoint(Base):
    """主会话工作流检查点：持久化批次目标、当前推进动作、用户已达成共识与交接下一棒。"""
    __tablename__ = "checkpoint"
    n: Mapped[int] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    session_id: Mapped[str] = mapped_column(default="")
    actor: Mapped[str] = mapped_column(default="主会话")
    goal: Mapped[str] = mapped_column(default="")
    doing: Mapped[str]
    agreements: Mapped[list] = mapped_column(JSON, default=list)
    next_action: Mapped[str] = mapped_column(default="")
    notes: Mapped[str] = mapped_column(default="")
    topic: Mapped[str | None] = mapped_column(index=True, default=None)
    created_at: Mapped[int] = mapped_column(default=0)


class Release(Base):
    """把一个提交部署到一个环境。准备、部署、退回各是一次流水线运行。"""
    __tablename__ = "release"
    n: Mapped[int] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    env: Mapped[str]
    commit: Mapped[str]
    version: Mapped[str | None] = mapped_column(default=None)
    topics: Mapped[list] = mapped_column(JSON, default=list)
    services: Mapped[list] = mapped_column(JSON)
    tasks: Mapped[list] = mapped_column(JSON)
    images: Mapped[dict] = mapped_column(JSON)  # 服务 → {ref, id}
    before: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))  # 部署前现网的状态，退回时使用
    config: Mapped[str]  # 准备时的配置原文。退回时仍按它执行，不受之后的改动影响
    status: Mapped[str]
    note: Mapped[str]
    by: Mapped[str]
    migrations: Mapped[list] = mapped_column(JSON, default=list)  # 包含的数据库迁移文件
    approver: Mapped[str] = mapped_column(default="user")  # 生产环境由谁批准：user 或 agent
    auto: Mapped[bool] = mapped_column(default=False)  # 启动时已经批准，准备好后直接部署
    deployed_at: Mapped[int | None]
    updated_at: Mapped[int]


class Run(Base):
    __tablename__ = "run"
    n: Mapped[int] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    task: Mapped[str | None] = mapped_column(ForeignKey("task.id"), index=True)  # 发布运行没有任务
    release: Mapped[int | None] = mapped_column(ForeignKey("release.n"), index=True)
    phase: Mapped[str | None]  # 发布运行的阶段：准备、部署、退回
    commit: Mapped[str]
    tests_hash: Mapped[str]
    config_hash: Mapped[str]
    trial: Mapped[bool]
    trigger: Mapped[str]
    status: Mapped[str]
    started_at: Mapped[int]
    finished_at: Mapped[int | None]
    tests: Mapped[dict | None] = mapped_column(JSON)
    failures: Mapped[list] = mapped_column(JSON, default=list)


class Step(Base):
    __tablename__ = "step"
    run: Mapped[int] = mapped_column(ForeignKey("run.n"), primary_key=True)
    i: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    spec: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str]
    attempts: Mapped[int] = mapped_column(default=0)
    process: Mapped[str | None]  # 进程号和启动时间
    started_at: Mapped[int | None]
    exit_code: Mapped[int | None]
    seconds: Mapped[float | None]
    tests: Mapped[dict | None] = mapped_column(JSON)


class Artifact(Base):
    __tablename__ = "artifact"
    n: Mapped[int] = mapped_column(primary_key=True)
    run: Mapped[int] = mapped_column(ForeignKey("run.n"), index=True)
    step: Mapped[int]
    name: Mapped[str]
    type: Mapped[str]
    suffix: Mapped[str]
    bytes: Mapped[int]
    sha: Mapped[str] = mapped_column(index=True)
    expires_at: Mapped[int | None]


class Decision(Base):
    __tablename__ = "decision"
    n: Mapped[int] = mapped_column(primary_key=True)
    project: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    task: Mapped[str | None]
    question: Mapped[str]
    why: Mapped[str]
    options: Mapped[list] = mapped_column(JSON)
    recommended: Mapped[str]
    answer: Mapped[str | None]
    created_at: Mapped[int]


class Event(Base):
    __tablename__ = "event"
    seq: Mapped[int] = mapped_column(primary_key=True)
    time: Mapped[int]
    project: Mapped[str] = mapped_column(index=True)
    task: Mapped[str | None] = mapped_column(index=True)
    category: Mapped[str]
    source: Mapped[str]
    actor: Mapped[str]
    text: Mapped[str]


_lock = threading.RLock()
_engine: Engine | None = None


def _alembic(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def open_db() -> Engine:
    """打开数据库并升级到最新结构。已有数据时，升级前先备份。"""
    global _engine
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / "platform.sqlite"
    url = f"sqlite:///{path}"
    existed = path.exists()
    _engine = create_engine(url, connect_args={"timeout": 10})

    @event.listens_for(_engine, "connect")
    def _pragma(conn, _):
        for p in ("journal_mode=WAL", "foreign_keys=ON", "synchronous=FULL"):
            conn.execute(f"PRAGMA {p}")

    cfg = _alembic(url)
    with _engine.connect() as c:
        current = MigrationContext.configure(c).get_current_revision()
    if current != ScriptDirectory.from_config(cfg).get_current_head():
        if existed and current:
            backup = DATA / "backups" / f"{current}-{now()}.sqlite"
            backup.parent.mkdir(exist_ok=True)
            with sqlite3.connect(path) as src, sqlite3.connect(backup) as dst:
                src.backup(dst)
        command.upgrade(cfg, "head")
    return _engine


@contextmanager
def tx():
    """写事务。状态变化和对应的事件一起提交或一起回滚。"""
    with _lock, Session(_engine) as s, s.begin():
        yield s


@contextmanager
def read():
    with Session(_engine) as s:
        yield s


def log(s: Session, project: str, text: str, *, task: str | None = None, category="管理", source="observed", actor="平台"):
    s.add(Event(time=now(), project=project, task=task, category=category, source=source, actor=actor, text=text[:2000]))


_quiet = 0


def bump() -> None:
    """有变化但没有写日志时调用，让看板刷新。"""
    global _quiet
    _quiet += 1


def version() -> str:
    return f"{last_seq()}.{_quiet}"


def last_seq() -> int:
    with read() as s:
        return s.scalar(select(func.max(Event.seq))) or 0
