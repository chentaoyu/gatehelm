"""新增用例准入。只读 Git 对象或平台测试目录，不导入项目、不启动测试框架。"""
import ast
import json
import re
import subprocess
from collections import Counter, defaultdict, deque
from io import BytesIO
from itertools import product
from math import prod
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import select

from . import git
from .config import DATA, PROJECTS, Refused, digest
from .db import Dispatch, Project, Task, content_digest

FIELDS = {"case", "rule", "impact", "gap", "merge", "mutation"}
LIMIT = 10000


def hint(actor, task):
    if actor.kind == "worker":
        return "移除上列新增用例，把建议写进交付说明，由主会话设计和写入新用例。"
    return f"主会话补齐清单后运行 ap submit {task} --cases-file 清单.json --summary … --no-tokens 原因"


def manifest(cases) -> list[dict]:
    if isinstance(cases, str):
        try:
            cases = json.loads(cases)
        except ValueError as e:
            raise Refused("用例清单必须是 JSON 数组") from e
    if not isinstance(cases, list) or not cases or len(json.dumps(cases, ensure_ascii=False)) > 32000:
        raise Refused("需要非空用例清单（最多 32000 字）", next="用 --cases-file 指定清单，格式见 docs/TESTING.md")
    for i, row in enumerate(cases, 1):
        if (not isinstance(row, dict) or row.keys() != FIELDS or not all(isinstance(v, str) and v.strip() for v in row.values())
                or not re.fullmatch(r".+::.+", row["case"])):
            raise Refused(f"用例清单第 {i} 条须写 case（文件::用例名）以及 rule、impact、gap、merge、mutation 五项说明")
    return cases


def _bindings(statements):
    bindings = {}
    for n in statements:
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            for target in n.targets if isinstance(n, ast.Assign) else [n.target]:
                if isinstance(target, ast.Name):
                    bindings[target.id] = n.value
    return bindings


def _rows(node, bindings):
    if isinstance(node, ast.Name):
        node = bindings.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and not any(isinstance(x, ast.Starred) for x in node.elts):
        return [ast.unparse(x) for x in node.elts]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "range":
        args = [ast.literal_eval(x) for x in node.args]
        if 1 <= len(args) <= 3 and all(isinstance(x, int) for x in args) and len(r := range(*args)) <= LIMIT:
            return list(map(str, r))
    raise ValueError


def _combine(groups):
    if prod(map(len, groups)) > LIMIT:
        raise ValueError
    return [" × ".join(row) for row in product(*groups)] if groups else []


def _python(source, warn):
    tree = ast.parse(source)
    constants = _bindings(tree.body)
    # 找声明时跳过函数体。只有出现 subTest 才需要回溯测试内部的循环。
    declarations = [(f, tree) for f in tree.body]
    blocks = []
    for f, parent in declarations:
        if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if isinstance(f, (ast.Assign, ast.AnnAssign)) and any(k == "pytestmark" or k.startswith("test_") for k in _bindings([f])):
                warn(f.lineno)
            declarations.extend((n, f) for n in ast.iter_child_nodes(f) if isinstance(n, (ast.stmt, ast.ExceptHandler, ast.match_case)))
            continue
        for dec in f.decorator_list:
            if isinstance(dec, ast.Call) and any(k.arg == "params" for k in dec.keywords):
                warn(dec.lineno)
        if f.name == "pytest_generate_tests":
            warn(f.lineno)
        if not f.name.startswith("test"):
            continue
        if not isinstance(parent, (ast.Module, ast.ClassDef)):
            warn(f.lineno)
            continue
        name = f"{parent.name}::{f.name}" if isinstance(parent, ast.ClassDef) else f.name
        groups, subs = [], []
        scope = constants | _bindings(parent.body) if isinstance(parent, ast.ClassDef) else constants
        local = scope | _bindings(f.body)
        for dec in [*getattr(parent, "decorator_list", []), *f.decorator_list]:
            kind = ast.unparse(dec.func).split(".")[-1] if isinstance(dec, ast.Call) else ""
            if kind in ("parametrize", "expand"):
                index = int(kind == "parametrize")
                try:
                    arg = dec.args[index] if len(dec.args) > index else next(k.value for k in dec.keywords if k.arg == "argvalues")
                    groups.append(_rows(arg, scope))
                except (ValueError, TypeError, StopIteration, OverflowError):
                    warn(dec.lineno)
            elif "param" in ast.unparse(dec):
                warn(dec.lineno)
        parents = {x: n for n in ast.walk(f) for x in ast.iter_child_nodes(n)} if "subTest" in source else {}
        for call in parents:
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "subTest"):
                continue
            loops, n = [], parents[call]
            try:
                while n is not f:
                    if isinstance(n, ast.For):
                        loops.append(_rows(n.iter, local))
                    if isinstance(n, (ast.While, ast.AsyncFor, ast.comprehension)):
                        raise ValueError
                    n = parents[n]
                label = ast.unparse(call).partition("(")[2][:-1]
                if loops:
                    subs.extend(f"{label} @ {row}" for row in _combine(loops[::-1]))
                else:
                    subs.append(label)
            except (ValueError, TypeError, OverflowError):
                warn(call.lineno)
        try:
            params = _combine(groups)
        except ValueError:
            params = []
            warn(f.lineno)
        blocks.append(dict(name=name, params=params, subs=subs))
    return blocks


# Rust 的单引号也表示生命周期，只把单个字符的字面量当作字符串。
_COMMON = r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|\w+|[^\s]'
_RUST_TOKEN = re.compile(r"""r(#+)"[\s\S]*?"\1|'(?:\\.|[^'\\\n])'|""" + _COMMON)
_JS_REGEX = r"(?:(?<=[=(,!:?])|(?<=return))[ \t]*/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\[\n])+/[a-z]*"
_JS_TOKEN = re.compile(_JS_REGEX + r"""|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|""" + _COMMON)
_PAIRS = {"(": ")", "[": "]", "{": "}"}


def _end(tokens, i):
    stack = []
    for j in range(i, len(tokens)):
        x = tokens[j]
        if x in _PAIRS:
            stack.append(_PAIRS[x])
        elif x in _PAIRS.values():
            if not stack or stack.pop() != x:
                raise ValueError
            if not stack:
                return j
    raise ValueError


def _array(tokens):
    if not tokens or tokens[0] != "[" or _end(tokens, 0) != len(tokens) - 1:
        raise ValueError
    rows, i, start = [], 1, 1
    while i < len(tokens):
        x = tokens[i]
        if x in (",", "]"):
            if i > start:
                row = tokens[start:i]
                if row[:3] == ["."] * 3:
                    raise ValueError
                rows.append("".join(row))
            start = i + 1
        if x in _PAIRS:
            i = _end(tokens, i)
        i += 1
    return rows


def _frontend(tokens, line, warn):
    bindings, blocks = {}, []
    names = {"it", "test", "fit", "xit", "xtest", "describe"}
    for i, word in enumerate(tokens):
        if word in ("for", "while", "forEach", "map") and tokens[i+1:i+2] == ["("] and not (word == "for" and i and tokens[i-1] == "."):
            warn(line(i))
        if word in ("let", "const", "var") and tokens[i+2:i+3] == ["="]:
            if tokens[i+3:i+6] == ["test", ".", "extend"]:
                names.add(tokens[i+1])
            if tokens[i+3:i+4] == ["["]:
                try:
                    bindings[tokens[i+1]] = tokens[i+3:_end(tokens, i+3)+1]
                except ValueError:
                    warn(line(i))
        if word not in names or (i and tokens[i-1] == "."):
            continue
        j, params, suite = i + 1, [], word == "describe"
        try:
            while tokens[j] == ".":
                kind = tokens[j + 1]
                j += 2
                if kind == "describe":
                    suite = True
                elif kind in ("beforeAll", "afterAll", "beforeEach", "afterEach", "use", "step", "setTimeout"):
                    break
                elif kind in ("each", "for"):
                    if tokens[j] == "<":
                        j = tokens.index(">", j) + 1
                    if tokens[j].startswith("`"):
                        table = tokens[j][1:-1].strip().splitlines()
                        params = [row.strip() for row in table[1:] if row.strip()]
                        j += 1
                    elif tokens[j] == "(":
                        end = _end(tokens, j)
                        arg = tokens[j+1:end]
                        if len(arg) == 1:
                            arg = bindings.get(arg[0], arg)
                        params = _array(arg)
                        j = end + 1
                    else:
                        raise ValueError
                elif kind not in ("only", "skip", "todo", "concurrent", "fails", "serial", "fixme", "slow"):
                    raise ValueError
            else:
                if tokens[j] != "(":
                    if tokens[j] == "<":
                        warn(line(i))
                    continue
                title = tokens[j + 1]
                if title[0] not in "'\"`" or "${" in title or tokens[j + 2] not in (",", ")"):
                    raise ValueError
                if not suite or params:
                    blocks.append(dict(name=title[1:-1], params=params, subs=[]))
        except (IndexError, ValueError):
            warn(line(i))
    return blocks


def _rust(tokens, line, warn):
    blocks, macros, end = [], set(), 0
    for i, word in enumerate(tokens):
        if word == "macro_rules" and tokens[i+1:i+2] == ["!"]:
            warn(line(i))
            macros.update(tokens[i+2:i+3])
        if word in macros and tokens[i+1:i+2] == ["!"]:
            warn(line(i))
        if i < end or word != "#" or tokens[i+1:i+2] != ["["]:
            continue
        j, test, params = i, False, []
        try:
            while tokens[j] == "#" and tokens[j+1] == "[":
                end = _end(tokens, j + 1) + 1
                attr = tokens[j+2:end-1]
                j = end
                kind = attr[attr.index("(") - 1] if "(" in attr else attr[-1]
                test |= kind in ("test", "rstest", "test_case")
                if "(" in attr and (kind in ("case", "test_case") or attr[0] == "case"):
                    params.append("".join(attr[attr.index("(")+1:-1]))
                elif kind in ("values", "test_matrix") or kind == "rstest" and "(" in attr:
                    warn(line(i))
            if not test:
                continue
            while tokens[j] in ("async", "pub", "unsafe", "const"):
                j += 1
                if tokens[j] == "(":
                    j = _end(tokens, j) + 1
            if tokens[j] != "fn" or not tokens[j+1].isidentifier():
                raise ValueError
            blocks.append(dict(name=tokens[j+1], params=params, subs=[]))
        except (ValueError, IndexError):
            warn(line(i))
    return blocks


def _parse(path, data):
    warnings = set()

    def warn(line=1):
        warnings.add(f"{path}:{line} 需要人工核对（动态生成、辅助代码或无法识别的写法）")

    blocks = []
    try:
        text = data.decode("utf-8-sig")
        suffix = Path(path).suffix.lower()
        if suffix == ".py":
            blocks = _python(text, warn)
        elif suffix in (".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".rs"):
            lexer = _RUST_TOKEN if suffix == ".rs" else _JS_TOKEN
            matches = [m for m in lexer.finditer(text) if not m[0].startswith(("//", "/*"))]
            parser = _rust if suffix == ".rs" else _frontend
            blocks = parser([m[0] for m in matches], lambda i: 1 + text.count("\n", 0, matches[i].start()), warn)
        if not blocks and not warnings:
            warn()
    except (ValueError, SyntaxError, RecursionError, OverflowError) as exc:
        warn(getattr(exc, "lineno", None) or 1)
    return {"hash": digest(data), "blocks": blocks, "warnings": sorted(warnings)}


def _platform(project):
    root = PROJECTS / project / "tests"
    return {str(p.relative_to(root)): _parse(str(p.relative_to(root)), p.read_bytes()) for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store"}


def snapshot(project, cfg):
    """托管测试没有 Git 提交。派工时保存可比较的清单，返修仍用首次派工的基线。"""
    if cfg["tests"] != "platform":
        return None
    body = json.dumps(_platform(project), sort_keys=True).encode()
    key = digest(body)
    folder = DATA / "test-baselines"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / key).write_bytes(body)
    return key


def _trees(wt, cfg, base, commit):
    # Git 自己解释项目配置的 glob。禁用重命名折叠，移动时才能拿到两端。
    globs = set(cfg.get("test_files") or []) | {"**/tests/**", "**/test/**", "**/*_test.go", "**/test_*.py", "**/*_test.py", "**/*.test.*",
                                            "**/*.spec.*", "**/*.e2e.*", "**/__tests__/**", "**/*.rs"}
    diff = git.git(wt, "diff", "--no-renames", "--raw", "--no-abbrev", "-z", base, commit, "--",
                   *(f":(glob){p}" for p in sorted(globs))).rstrip("\0").split("\0")
    before, after, blobs = {}, {}, []
    for meta, path in zip(diff[::2], diff[1::2], strict=False):
        for tree, oid in zip((before, after), meta.split()[2:4], strict=True):
            if oid.strip("0"):
                blobs.append((tree, path, oid))
    if blobs:
        ids = "".join(f"{oid}\n" for _, _, oid in blobs).encode()
        batch = subprocess.run(["git", "-C", str(wt), "cat-file", "--batch"], input=ids, capture_output=True, timeout=30)
        if batch.returncode:
            raise Refused("无法读取测试文件，请检查 Git 对象后重新交付")
        stream = BytesIO(batch.stdout)
        for tree, path, oid in blobs:
            header = stream.readline().split()
            if len(header) != 3 or header[:2] != [oid.encode(), b"blob"]:
                raise Refused(f"无法读取测试文件 {path}")
            tree[path] = _parse(path, stream.read(int(header[2])))
            stream.read(1)
    return before, after


def _compare(before, after):
    old, new, warnings = [], [], []
    for tree, blocks in ((before, old), (after, new)):
        for path, file in tree.items():
            if before.get(path, {}).get("hash") == after.get(path, {}).get("hash"):
                continue
            warnings.extend(file["warnings"])
            blocks.extend(dict(b, case=f"{path}::{b['name']}") for b in file["blocks"])

    # 重名用例优先原位配对，其余按名称跨文件配对。只看数据组数增量，值用于提示和清单定位。
    growth = defaultdict(list)
    for key in ("case", "name"):
        pool = defaultdict(deque)
        for b in old:
            pool[b[key]].append(b)
        unmatched = []
        for b in new:
            if not pool[b[key]]:
                unmatched.append(b)
                continue
            prev = pool[b[key]].popleft()
            for field, kind in (("params", "param"), ("subs", "subTest")):
                if (extra := len(b[field]) - len(prev[field])) > 0:
                    rows = Counter(b[field]) - Counter(prev[field])
                    growth[field].extend(f"{b['case']}::{kind}[{row}]" for row in list(rows.elements())[:extra])
        old, new = [b for group in pool.values() for b in group], unmatched
    additions, targets = [], [b["case"] for b in new]
    for field, rows in growth.items():
        # 合并到保留的同名用例时，原用例消失的数据组也计入基线。
        if old and not new and len(rows) <= sum(len(b[field]) for b in old):
            targets.extend(rows)
        else:
            additions.extend(rows)
    if old and targets:
        removed = "、".join(b["case"] for b in old)
        warnings.append(f"疑似改名或合并，需要人工核对。原用例：{removed}，新用例：{'、'.join(targets)}")
    if len(new) > len(old):
        for b in new:
            if not b["params"]:
                additions.append(b["case"])
            additions.extend(f"{b['case']}::param[{row}]" for row in b["params"])
            additions.extend(f"{b['case']}::subTest[{row}]" for row in b["subs"])
    return additions, list(dict.fromkeys(warnings))


class Scan(NamedTuple):
    task: Task
    config: dict
    commit: str
    tests: str | None
    additions: list[str]
    warnings: list[str]
    shared: list[str]


def inspect_delivery(t, cfg, commit, tests) -> Scan:
    """锁外解析固定提交和派工清单，锁内复核版本、清单并写交付。"""
    from .db import read

    old, new = _trees(git.worktree(t.id), cfg, t.base, commit)
    additions, warnings = _compare(old, new)
    shared = []
    if cfg["tests"] == "platform":
        with read() as s:
            key = s.scalar(select(Dispatch.tests_hash).where(Dispatch.task == t.id, Dispatch.kind != "审查").order_by(Dispatch.n))
        path = DATA / "test-baselines" / (key or "missing")
        if key and path.is_file() and digest(body := path.read_bytes()) == key:
            shared, notes = _compare(json.loads(body), _platform(t.project))
            warnings += notes
        else:
            warnings.append(f"projects/{t.project}/tests/ 缺少派工基线，需要人工核对")
    return Scan(t, cfg, commit, tests, additions, warnings, shared)


def admit(s, t, actor, scan, cases):
    from .core import trusted_config
    from .lease import check_writer

    prev, cfg, commit, tests, additions, warnings, shared = scan
    if actor.kind != "worker":
        check_writer(s, actor, t.project)
    if (prev.base != t.base or content_digest(prev) != content_digest(t) or trusted_config(s.get(Project, t.project)) != cfg
            or git.git(git.worktree(t.id), "rev-parse", "HEAD") != commit
            or (cfg["tests"] == "platform" and git.tests_hash(t.project, cfg, commit) != tests)):
        raise Refused("交付检查期间基线、范围、配置或提交有变，请重新交付")
    if shared:
        others = select(Task.delivery["testCases"]).where(Task.project == t.project, Task.id != t.id)
        registered = Counter(row["case"] for rows in s.scalars(others) if rows for row in rows)
        additions = [*additions, *(Counter(shared) - registered).elements()]
    result = {"testWarnings": warnings} if warnings else {}
    if cases is not None and actor.kind != "agent":
        raise Refused("只有主会话能附上用例清单", additions, "去掉 --cases-file。" + (hint(actor, t.id) if additions else ""))
    rows = manifest(cases) if cases is not None else (t.delivery or {}).get("testCases", [])
    outside = Counter(additions) - Counter(c["case"] for c in rows)
    if outside:
        raise Refused("新增用例不在交付清单内", list(outside.elements()), hint(actor, t.id))
    if rows:
        result["testCases"] = rows
    return result


def builder_families(ds: list[Dispatch]) -> set[str]:
    return {d.family for d in ds if d.kind != "审查" and d.outcome != "未启动"}


def check_family(t, ds, family):
    if (t.risk == "high" or (t.delivery or {}).get("testCases")) and family in builder_families(ds):
        raise Refused("高风险任务或附清单的交付须由不同模型家族审查", [f"实现者使用 {family}"])
