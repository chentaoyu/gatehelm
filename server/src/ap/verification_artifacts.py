"""JUnit 结果及验证产物的归档。"""
from pathlib import Path
from xml.etree import ElementTree

from sqlalchemy import select

from .config import digest
from .core import blob, get
from .db import Artifact, Run, Step, log, now, tx
from .redact import redact

DAY = 86_400_000
KEEP = {"日志": 30, "图片": 30, "视频": 14, "报告": None}
MEDIA = {".png": "图片", ".jpg": "图片", ".jpeg": "图片", ".webm": "视频", ".mp4": "视频"}
MAX_FILES, MAX_BYTES = 60, 200_000_000


def junit(path: Path) -> tuple[dict, list[dict]]:
    counts, failures = {"total": 0, "passed": 0, "failed": 0, "skipped": 0}, []
    for case in ElementTree.parse(path).iter("testcase"):
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        kind = "failed" if bad is not None else "skipped" if case.find("skipped") is not None else "passed"
        counts["total"] += 1
        counts[kind] += 1
        if case.find("error") is not None:
            counts["errors"] = counts.get("errors", 0) + 1
        if bad is not None:
            failures.append({"name": redact(case.get("name", ""))[:200], "message": redact(bad.get("message") or bad.text or "")[:600]})
    return counts, failures


def save(s, n: int, i: int, name: str, kind: str, data: bytes, suffix: str) -> None:
    sha = digest(data)
    path = blob(sha)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    days = KEEP[kind]
    s.add(Artifact(run=n, step=i, name=name[:120], type=kind, suffix=suffix, bytes=len(data), sha=sha, expires_at=now() + days * DAY if days else None))


def collect(n: int, out: Path, steps: list[Step]) -> None:
    total, count = 0, 0
    with tx() as s:
        for a in s.scalars(select(Artifact).where(Artifact.run == n)):
            s.delete(a)
        s.flush()
        for x in steps:
            for a in x.spec.get("scope_attempts", [])[:-1]:
                attempt = a["attempt"]
                for stem, suffix, kind in (("step", "log", "日志"), ("junit", "xml", "报告")):
                    path = out / f"{stem}-{x.i}-attempt-{attempt}.{suffix}"
                    if path.is_file():
                        save(s, n, x.i, f"{x.name} 第 {attempt} 次{kind}", kind,
                             redact(path.read_text(errors="replace")).encode(), path.suffix)
            for path, kind, name in ((out / f"step-{x.i}.log", "日志", f"{x.name}日志"), (out / f"junit-{x.i}.xml", "报告", f"{x.name}报告")):
                if path.exists():
                    save(s, n, x.i, name, kind, redact(path.read_text(errors="replace")).encode(), path.suffix)
            folder = out / f"browser-{x.i}"
            media = sorted(p for p in folder.rglob("*") if p.suffix in MEDIA and p.is_file() and not p.is_symlink()) if folder.is_dir() else []
            for p in media:
                size = p.stat().st_size
                if count >= MAX_FILES or total + size > MAX_BYTES:
                    log(s, get(s, Run, n, "运行").project, f"RUN-{n} 的截图和录像超过上限，只保存前 {count} 份", category="系统")
                    break
                count, total = count + 1, total + size
                kind = MEDIA[p.suffix]
                save(s, n, x.i, f"{'截图' if kind == '图片' else '录像'} {p.parent.name}", kind, p.read_bytes(), p.suffix)



def clean_expired() -> int:
    """删除到期的文件。相同内容仍被其他运行引用时保留。"""
    gone = 0
    with tx() as s:
        old = list(s.scalars(select(Artifact).where(Artifact.expires_at < now())))
        for a in old:
            s.delete(a)
        s.flush()
        for sha in {a.sha for a in old}:
            if not s.scalar(select(Artifact.n).where(Artifact.sha == sha).limit(1)):
                blob(sha).unlink(missing_ok=True)
                gone += 1
    return gone
