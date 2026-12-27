"""看板状态中的配置差异与运行摘要。"""
from .db import Artifact, Run, Step, now


def config_diff(old: str, new: str) -> str:
    """上次确认后改了哪些行。"""
    from difflib import unified_diff
    return "\n".join(x for x in unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0) if not x.startswith(("---", "+++", "@@")))[:4000]


def run_view(r: Run, steps: list[Step], arts: list[Artifact], queue: dict | None = None) -> dict:
    day = 86_400_000
    return {
        "id": f"RUN-{r.n}", "project": r.project, "kind": f"发布 · {r.phase}" if r.release else ("集成 · 验证" if r.phase == "集成" else "验证"), "task": r.task,
        "release": f"REL-{r.release}" if r.release else None, "commit": r.commit[:7], "trigger": r.trigger, "trial": r.trial,
        "status": r.status, "startedAt": r.started_at, **({"queue": queue} if queue else {}),
        "steps": [{"name": x.name, "state": x.state, **({"seconds": round(x.seconds, 1)} if x.seconds is not None else {}), **({"startedAt": x.started_at} if x.started_at else {})} for x in steps],
        **({"tests": r.tests} if r.tests else {}), "failures": r.failures[:20], "moreFailures": max(0, len(r.failures) - 20),
        "artifacts": [{"id": f"A-{a.n}", "name": a.name, "type": a.type, "step": a.step, "bytes": a.bytes, "url": f"/api/artifacts/A-{a.n}",
                       "keep": f"到 {_date(a.expires_at)}" if a.expires_at else "长期保留"} for a in arts if not a.expires_at or a.expires_at > now() - day],
    }


def _date(ms: int) -> str:
    from datetime import datetime
    return f"{datetime.fromtimestamp(ms / 1000):%-m 月 %-d 日}"
