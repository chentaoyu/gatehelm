"""内置仓库卫生棘轮（use: hygiene）：行数防膨胀、相对 Markdown 断链检查与 diff 空白检查。"""
import argparse
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote
from xml.etree.ElementTree import Element, ElementTree, SubElement

PY_SUFFIXES = {".py"}
UI_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
MD_LINK = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
URL_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]+:")


def _git(src: Path, *args: str) -> tuple[int, str]:
    p = subprocess.run(["git", "-C", str(src), *args], check=False, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout


def _zsplit(out: str) -> list[str]:
    return [x for x in out.split("\0") if x]


def _diff_status(src: Path, base: str) -> tuple[list[str], dict[str, str], set[str]]:
    """返回 (本次新增或修改的文件, 改名后路径 -> 基线路径, 基线有而现在没有的路径)。"""
    code, out = _git(src, "diff", "--name-status", "-M", "-z", f"{base}..HEAD")
    changed: list[str] = []
    renamed: dict[str, str] = {}
    removed: set[str] = set()
    fields = iter(out.split("\0") if code == 0 else [])
    for status in fields:
        if not status:
            continue
        path = next(fields)
        if status.startswith(("R", "C")):
            old, path = path, next(fields)
            if status.startswith("R"):
                renamed[path] = old
                removed.add(old)
        if status.startswith("D"):
            removed.add(path)
        elif not status.startswith("T"):
            changed.append(path)
    return changed, renamed, removed


def _tracked_files(src: Path) -> list[str]:
    code, out = _git(src, "ls-files", "-z")
    if code == 0:
        return _zsplit(out)
    return [str(p.relative_to(src)) for p in sorted(src.rglob("*")) if p.is_file() and ".git" not in p.parts]


def _base_tree(src: Path, base: str) -> set[str]:
    """基线提交里的全部文件和目录。"""
    _, out = _git(src, "ls-tree", "-r", "-t", "-z", "--name-only", base)
    return {".", *_zsplit(out)}


def _base_lines(src: Path, base: str | None, rel: str) -> int | None:
    if not base:
        return None
    code, out = _git(src, "show", f"{base}:{rel}")
    return len(out.splitlines()) if code == 0 else None


def _links(text: str, doc: str) -> list[tuple[int, str, str, bool]]:
    """文档里指向仓库文件的链接：(行号, 原文, 相对仓库根的目标路径, 是否以 / 开头)。"""
    found: list[tuple[int, str, str, bool]] = []
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in MD_LINK.finditer(line):
            inner = m.group(1).strip()
            if inner.startswith("<") and ">" in inner:
                raw = inner[1:inner.index(">")].strip()  # <带空格的路径>
            else:
                raw = next(iter(inner.split()), "")  # 去掉链接标题；空目标得到空串
            if not raw or raw.startswith(("#", "//")) or URL_SCHEME.match(raw):
                continue
            target = unquote(raw.split("#", 1)[0].split("?", 1)[0])
            if not target or "\0" in target:
                continue
            rooted = target.startswith("/")
            path = target.lstrip("/") if rooted else posixpath.join(posixpath.dirname(doc), target)
            found.append((lineno, raw, posixpath.normpath(path or "."), rooted))
    return found


def _check_markdown_links(src: Path, rel: str, old_rel: str | None, base: str | None,
                          tree: set[str], removed: set[str]) -> list[str]:
    """本次改过的文档：报告现在断、且在基线里不是本来就断的链接。old_rel 是改名前的路径。"""
    path = src / rel
    if not path.is_file():
        return []

    def gone(target: str) -> bool:
        return target in removed or any(x.startswith(f"{target}/") for x in removed)

    old_raw: set[str] = set()
    old_targets: set[str] = set()
    if base:
        old_rel = old_rel or rel
        code, old_text = _git(src, "show", f"{base}:{old_rel}")
        if code == 0:
            for _, raw, target, rooted in _links(old_text, old_rel):
                # 仓库内路径只看基线提交树；仓库外路径不随提交变化，看文件系统
                outside = target == ".." or target.startswith("../")
                if not rooted and not ((src / target).exists() if outside else target in tree):
                    old_raw.add(raw)
                    old_targets.add(target)
    errors = []
    for lineno, raw, target, rooted in _links(path.read_text(errors="replace"), rel):
        if (src / target).exists() or raw in old_raw or target in old_targets:
            continue
        # / 开头的链接可能是站内路由，只有确认指向本次删掉或改名的仓库文件才算断链
        if rooted and not gone(target):
            continue
        errors.append(f"{rel}:{lineno} 断链 -> {raw}")
    return errors


def _check_removed_targets(src: Path, docs: list[str], removed: set[str]) -> list[str]:
    """没改过的文档：报告因本次删除或改名而新断的链接。"""
    gone = set(removed)
    for x in removed:
        while x := posixpath.dirname(x):
            gone.add(x)
    errors = []
    for rel in docs:
        path = src / rel
        if path.is_file():
            errors.extend(f"{rel}:{lineno} 断链 -> {raw}"
                          for lineno, raw, target, _ in _links(path.read_text(errors="replace"), rel)
                          if target in gone and not (src / target).exists())
    return errors


def run_hygiene(src: Path, base: str | None = None, *, max_py_lines: int = 800, max_ui_lines: int = 600,
                check_links: bool = True, check_diff: bool = True) -> list[tuple[str, str | None]]:
    """返回 [(case_name, failure_message_or_None), ...]。"""
    cases: list[tuple[str, str | None]] = []
    if base and _git(src, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")[0] != 0:
        print(f"WARN 基线 {base} 不在仓库中，按无基线全量检查", file=sys.stderr)
        base = None
    renamed: dict[str, str] = {}
    removed: set[str] = set()
    if base:
        files, renamed, removed = _diff_status(src, base)
    else:
        files = _tracked_files(src)

    # 1. git diff --check（尾随空白/冲突标记）
    if check_diff:
        if base:
            code, out = _git(src, "diff", "--check", f"{base}..HEAD")
        else:
            code, out = _git(src, "diff", "--check")
        cases.append(("hygiene.git_diff_check", None if code == 0 else (out.strip()[:400] or "存在冲突标记或非法空白")))

    # 2. 代码文件行数棘轮（新增超限或旧大文件继续膨胀才失败）
    bloat_errors = []
    for rel in files:
        p = src / rel
        if not p.is_file():
            continue
        suf = p.suffix.lower()
        limit = max_py_lines if suf in PY_SUFFIXES else (max_ui_lines if suf in UI_SUFFIXES else None)
        if not limit:
            continue
        lines = len(p.read_text(errors="replace").splitlines())
        if lines > limit:
            old = _base_lines(src, base, renamed.get(rel, rel))
            if old is None or lines > old:
                bloat_errors.append(f"{rel}: {lines} 行 > 上限 {limit}（基线 {old if old is not None else '新增'}）")
    cases.append(("hygiene.line_ratchet", None if not bloat_errors else "；".join(bloat_errors[:5])))

    # 3. Markdown 相对路径断链棘轮（有基线时仅拦本次新增断链）
    if check_links:
        link_errors = []
        tree = _base_tree(src, base) if base else set()
        for rel in files:
            if rel.lower().endswith(".md"):
                link_errors.extend(_check_markdown_links(src, rel, renamed.get(rel), base, tree, removed))
        if removed:
            others = [x for x in _tracked_files(src) if x.lower().endswith(".md") and x not in set(files)]
            link_errors.extend(_check_removed_targets(src, others, removed))
        cases.append(("hygiene.markdown_links", None if not link_errors else "；".join(link_errors[:5])))

    return cases


def write_junit(cases: list[tuple[str, str | None]], path: Path) -> None:
    suite = Element("testsuite", name="hygiene", tests=str(len(cases)),
                    failures=str(sum(1 for _, err in cases if err)))
    for name, err in cases:
        tc = SubElement(suite, "testcase", name=name)
        if err:
            fail = SubElement(tc, "failure", message=err)
            fail.text = err
    path.parent.mkdir(parents=True, exist_ok=True)
    ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="agent-platform built-in hygiene ratchet")
    ap.add_argument("--src", required=True)
    ap.add_argument("--base", default="")
    ap.add_argument("--junit", required=True)
    ap.add_argument("--max-py-lines", type=int, default=800)
    ap.add_argument("--max-ui-lines", type=int, default=600)
    ap.add_argument("--no-links", action="store_true")
    ap.add_argument("--no-diff", action="store_true")
    args = ap.parse_args(argv)

    cases = run_hygiene(
        Path(args.src),
        args.base or None,
        max_py_lines=args.max_py_lines,
        max_ui_lines=args.max_ui_lines,
        check_links=not args.no_links,
        check_diff=not args.no_diff,
    )
    write_junit(cases, Path(args.junit))
    failed = 0
    for name, err in cases:
        if err:
            failed += 1
            print(f"FAIL {name}: {err}")
        else:
            print(f"PASS {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
