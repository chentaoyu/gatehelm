"""数据安全：清单第 28 至 31、54、63、70 条。增减用例的规则见 docs/TESTING.md。"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from conftest import add, deliver, ended, setup, tool

from ap import clients, config, db

REPO = Path(__file__).resolve().parents[2]


def rows(path):
    """每张表的字段和全部内容。"""
    with closing(sqlite3.connect(path)) as c:
        c.row_factory = sqlite3.Row
        names = [x[0] for x in c.execute("select name from sqlite_master where type='table' and name not like 'sqlite%'")]
        return {n: [dict(x) for x in c.execute(f'select * from "{n}"')] for n in names}


def test_upgrade_keeps_every_row_and_failed_writes_roll_back(tmp_path, monkeypatch):
    path = tmp_path / "platform.sqlite"
    command.upgrade(db._alembic(f"sqlite:///{path}"), "0001")
    with closing(sqlite3.connect(path)) as c, c:
        c.executescript("""
insert into project(id, name, prefix, path, branch, config, paused) values ('p1', '项目一', 'P1', '/tmp/p1', 'main', null, 0);
insert into task(id, project, title, goal, non_goals, status, risk, scope, criteria, findings, depends_on, updated_at) values ('P1-1', 'p1', '存量任务', 'g', 'n', 'ready', 'low', '["a.py"]', '[]', '[]', '[]', 100);
insert into dispatch(n, task, kind, tool, model, family, state, action, started_at, last_beat) values (1, 'P1-1', '实现', 'codex', 'm', 'gpt', 'finished', 'ok', 10, 20);
insert into run(n, project, task, `commit`, tests_hash, config_hash, trial, trigger, status, started_at, failures) values (1, 'p1', 'P1-1', 'abc1234', 'th', 'ch', 0, 'u', '通过', 10, '[]');
insert into step(run, i, name, spec, state, attempts) values (1, 0, 's', '{}', 'pass', 1);
insert into artifact(n, run, step, name, type, suffix, bytes, sha) values (1, 1, 0, 'log', '日志', '.log', 5, 'deadbeef');
insert into decision(n, project, task, question, why, options, recommended, created_at) values (1, 'p1', 'P1-1', 'q?', 'w', '["a","b"]', 'a', 1);
insert into event(seq, time, project, task, category, source, actor, text) values (1, 1, 'p1', 'P1-1', '管理', 'observed', '平台', 'init');
""")
    old = rows(path)
    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setattr(db, "_engine", None)
    engine = db.open_db()
    try:
        backup, = (tmp_path / "backups").iterdir()
        assert rows(backup) == old  # 升级前的完整备份
        new = rows(path)
        assert "grants" in new  # 授权单已停用，过去的记录仍要留着
        for name in old.keys() - {"alembic_version"}:
            assert len(new[name]) == len(old[name]) and all(b.items() >= a.items() for a, b in zip(old[name], new[name], strict=True)), name
        engine.dispose()
        engine = db.open_db()
        assert len(list((tmp_path / "backups").iterdir())) == 1  # 已是最新时不再升级和备份

        with pytest.raises(RuntimeError), db.tx() as s:
            s.add(db.Project(id="p2", name="x", prefix="P2", path="/tmp/p2", branch="main"))
            s.flush()
            db.log(s, "p2", "写到一半")
            s.flush()
            raise RuntimeError("中断")
        assert rows(path) == new
    finally:
        engine.dispose()


SECRETS = """
db=postgresql://news:TopSecretPwd99@127.0.0.1:55444/news|TopSecretPwd99
redis://:redis-only-pw@cache:6379/0|redis-only-pw
Authorization: Basic dXNlcjpwYXNzd29yZA==|dXNlcjpwYXNzd29yZA
Authorization: Bearer abcdef123456/ghi+jkl==|abcdef123456
{"password": "Hunter2 with space", "user": "bob"}|Hunter2 with space
password: Yaml-Secret-1|Yaml-Secret-1
DB_PASSWORD=abc-secret-2|abc-secret-2
{"clientSecret": "cs-camel-000"}|cs-camel-000
GET /cb?access_token=qs-token-123&page=2|qs-token-123
AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG|wJalrXUtnFEMI
x-api-key: xk-000111222|xk-000111222
Set-Cookie: session=sess-abc123; Path=/|sess-abc123
key sk-1234567890abcdefghij used|sk-1234567890
key ghp_1234567890abcdef1234567890abcd used|ghp_1234567890
key AKIAABCDEFGHIJKLMNOP used|AKIAABCDEFGHIJKLMNOP
jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig-part|sig-part
-----BEGIN PRIVATE KEY-----MIIEowIBAAKCAQEA-----END PRIVATE KEY-----|MIIEowIBAAKCAQEA
"""
PLAIN = ["GET /api/v1/tokens/123 HTTP/1.1 200 12ms", '{"token_count": 1532000, "secretName": "tls-cert"}', "fetch http://host:8080/notify?email=ops@example.com", "password authentication failed for user bob"]
KUBECTL = """#!/bin/sh
'''exec' '{py}' "$0" "$@"
' '''
import json, sys
a = sys.argv[5:]
if a[0] == "logs":
    print(open("{home}/noise").read())
elif a[1] == "pods":
    print(json.dumps({{"items": [{{"metadata": {{"name": "api-1"}}, "spec": {{"containers": [{{"name": "app"}}]}}, "status": {{"phase": "Running"}}}}]}}))
else:
    print(json.dumps({{"items": []}} if "/" not in a[1] else {{"spec": {{"selector": {{"matchLabels": {{"app": "api"}}}}, "template": {{"spec": {{"containers": [{{"name": "app", "image": "x:1"}}]}}}}}}}}))
"""


def test_secrets_are_masked_everywhere(p, repo):
    lines = [x.rpartition("|") for x in SECRETS.strip().splitlines()]
    hidden = [x[2] for x in lines] + ["should-not-leak"]
    noise = p.home / "noise"
    noise.write_text("\n".join([x[0] for x in lines] + PLAIN))
    tool(p, "kubectl", KUBECTL.format(py=sys.executable, home=p.home))
    setup(p, repo, verify=[{"name": "单测", "use": "pytest", "path": "unit"}], services={"api": {"image": "x"}}, environments={
        "k8s": {"use": "kubernetes", "context": "fake", "namespace": "n", "workloads": {"api": ["deployment/api:app"]}, "health": {"cmd": ["true"]}}})
    p.tests("demo-app", "unit/test_x.py", f"""import os, pathlib, time
def test_leak():
    text = pathlib.Path({str(noise)!r}).read_text()
    print(text, os.environ, flush=True)
    while not os.path.exists({str(p.home / "go")!r}): time.sleep(0.05)
    assert False, text[:500]
""")
    p.config("demo-app", verify=[{"name": "直接输出", "cmd": ["sh", "-c", f"cat {noise}; env; while [ ! -e {p.home}/go ]; do sleep 0.05; done"]}, {"name": "单测", "use": "pytest", "path": "unit"}])
    p.do("trust", project="demo-app", reason="可以")

    def safe(text, where):
        assert not (left := [x for x in hidden if x in text]), (where, left, text[max(0, text.index(left[0]) - 60):][:90])
        return text
    t = add(p, None, "calc.py")
    deliver(p, t, {"calc.py": "1\n"})
    p.do("review", task=t, verdict="pass", exempt="单行改动")
    run = p.do("test", task=t)["run"]
    live = p.until(lambda: PLAIN[-1] in (x := p.http.get(f"/api/runs/{run}/log").json()["text"]) and x, 20)
    (p.home / "go").touch()
    assert all(x in safe(live, "运行中的日志") for x in PLAIN) and "[已遮盖]" in live  # 普通内容不误伤
    got = ended(p, run)
    assert got["status"] == "失败" and "test_leak" in safe(json.dumps(got, ensure_ascii=False), "回执")
    texts = [p.http.get(f"/api/artifacts/A-{n}").text for n, in p.sql("select n from artifact where suffix='.log'")]
    assert sum(PLAIN[0] in safe(x, "保存的日志") for x in texts) >= 2
    safe(json.dumps(p.state(), ensure_ascii=False), "看板数据")

    logs = p.http.get("/api/services/demo-app/k8s/api/logs").json()
    assert logs["pod"] == "api-1" and all(x in safe(logs["text"], "Pod 日志") for x in PLAIN)
    for path in ("api/logs?pod=db-1", "api/logs?pod=--all", "api/logs?container=other", "db/logs", "db/pods"):
        assert p.http.get(f"/api/services/demo-app/k8s/{path}").status_code == 409, path  # 只能读登记过的服务


def test_client_rules_change_only_what_the_user_picked(p):
    home = p.home / "user"
    home.mkdir()
    p.env["HOME"] = str(home)
    p.kill()
    p.ap("up")
    claude, codex = home / ".claude/CLAUDE.md", home / ".codex/AGENTS.md"
    pick = lambda *ids, enable=True: p.post("clients_provision", client_ids=list(ids), enable=enable)  # noqa: E731
    begin, end = clients.BEGIN_MARK.encode(), clients.END_MARK.encode()
    for ids in ([], ["claude", "nope"], ["claude", "orca"]):
        assert pick(*ids).status_code == 409 and not claude.exists()

    claude.parent.mkdir()
    for original in ("# 我的规则\n\n- 一\n".encode(), b"a\r\nb\r\n", b"no newline", b"\xff\xfe raw \x00\n", b""):
        claude.write_bytes(original)
        claude.chmod(0o600)
        assert pick("claude").status_code == 200
        text = claude.read_bytes()
        assert text.startswith(original) and text.count(begin) == text.count(end) == 1 and not codex.exists()  # 没勾选的不动
        assert claude.with_name("CLAUDE.md.gatehelm.bak").read_bytes() == original  # 改之前留一份原文
        assert not pick("claude").json()["results"][0]["changed"] and claude.read_bytes() == text
        assert pick("claude", enable=False).status_code == 200
        assert claude.read_bytes() == original and claude.stat().st_mode & 0o777 == 0o600

    claude.write_bytes(b"before\n\n" + begin + b"\nold\n" + end + b"\nafter\n")
    pick("claude")
    assert claude.read_text() == f"before\n\n{clients.RULES}\nafter\n"  # 只换受管的那一段
    for broken in (begin + b"\nmine\n", b"mine\n" + end, end + b"\n" + begin + b"\n", f"{clients.RULES}\nmine\n{clients.RULES}\n".encode()):
        claude.write_bytes(broken)
        for enable in (True, False):
            assert pick("codex", "claude", enable=enable).status_code == 409
            assert claude.read_bytes() == broken and not codex.exists()  # 有一个不能写，就都不写
    claude.write_bytes(b"mine\n")
    claude.parent.chmod(0o500)
    try:
        assert pick("claude").status_code == 409 and claude.read_bytes() == b"mine\n"
    finally:
        claude.parent.chmod(0o700)


# 只用通用规则，不写任何真实的名字、域名或地址：本机用户目录、三个内网网段，以及不在公开名单里的网址。
# 网址以外的私有词没有通用写法，本机可用环境变量 GATEHELM_PRIVATE_PATTERN（正则）补充，流水线里不生效
LEAK = re.compile(r"/Users/(?!(?:you|someone|user|name|example|Shared)(?![\w.-]))[\w.-]+"
                  r"|(?<![\d.])(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.]*\d)")
PUBLIC = ("github.com", "github.io", "pypi.org", "pythonhosted.org", "astral.sh", "tauri.app", "w3.org", "onorca.dev", "windsurf.com", "cursor.com", "antigravity.google",
          "example.com", "example")  # 新增公开网址时在这里登记
URL = re.compile(r"https?://(?:[^/\s@\"']*@)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][a-z0-9-]+)", re.IGNORECASE)


def test_repository_has_no_private_data():
    more = os.environ.get("GATEHELM_PRIVATE_PATTERN")
    unknown = lambda x: [h for h in URL.findall(x) if not any(h.lower() == d or h.lower().endswith("." + d) for d in PUBLIC)]  # noqa: E731
    bad = lambda x: LEAK.search(x) or unknown(x) or more and re.search(more, x, re.IGNORECASE)  # noqa: E731
    for x in ("/Users/" + "alice/code", "http://192.168." + "7.8:80", "10." + "23.4.5", "172." + "20.0.3", "https://" + "git.corp-internal.cn/x", "http://a:b@" + "ops.corp.net"):
        assert bad(x), x
    assert not bad("/Users/you/project 127.0.0.1 https://api.github.com/x http://host:80 172.40.1.1 1.10.2.3.4")
    names = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, text=True, check=True).stdout.split("\0")
    files = [x for x in names if x and (REPO / x).is_file()]
    assert len(files) > 50
    # 只报位置，不带原文，避免把私有内容写进日志
    assert not [f"{x}:{n}" for x in files for n, line in enumerate((REPO / x).read_text(errors="replace").splitlines(), 1) if bad(line)]
    assert {x.split("/")[1] for x in files if x.startswith("projects/")} == {"example-k8s", "market-daily"}  # 新增公开项目时在这里登记
    config.parse_config((REPO / "projects/example-k8s/project.yaml").read_text())


def test_same_config_is_read_once_and_never_shared(monkeypatch):
    import yaml
    text = (REPO / "projects/example-k8s/project.yaml").read_text() + "\n# 只给这条用例用\n"
    want, loads, load = yaml.safe_load(text), [], yaml.load
    monkeypatch.setattr(yaml, "load", lambda stream, Loader: loads.append(stream) or load(stream, Loader))
    first = config.parse_config(text)
    first["verify"][0]["name"] = "改坏"
    first["environments"].clear()
    assert config.parse_config(text) == config.parse_config(text) == want  # 上一个调用方改了自己那份，别人不受影响
    assert len(loads) == 1  # 看板每次刷新会反复读同一份配置，只解析一次

    assert config.parse_config(text.replace(f"name: {want['name']}", "name: 新名字"))["name"] == "新名字"  # 内容一变就按新的
    for _ in range(2):
        with pytest.raises(config.Refused, match="没有验证步骤"):
            config.parse_config("tests: platform\nverify: []\n")


def test_version_sync_covers_exactly_the_released_files(tmp_path):
    names = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True).stdout.split("\0")
    for x in filter(None, names):
        if (REPO / x).is_file():
            (tmp_path / x).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / x, tmp_path / x)
    script = tmp_path / "scripts/release.sh"
    snap = lambda: {x: x.read_bytes() for x in tmp_path.rglob("*") if x.is_file()}  # noqa: E731
    sync = lambda v: subprocess.run(["bash", script, v, "--sync-version"], capture_output=True, text=True)  # noqa: E731
    before = snap()
    got = sync("v98.7.6")
    assert got.returncode == 0, got.stderr
    changed = {str(x.relative_to(tmp_path)) for x, body in snap().items() if body != before[x]}
    listed = re.search(r"^for f in (server/pyproject.toml .*); do$", script.read_text(), re.M)[1].split()
    assert changed == set(listed)  # 改了版本号的文件，正好就是发布时提交的文件

    readme = tmp_path / "README.md"
    readme.write_text(readme.read_text().replace("版本：`v98.7.6`", "版本：无"))
    before = snap()
    got = sync("v98.7.7")
    assert got.returncode != 0 and "README.md" in got.stderr and snap() == before  # 缺一处就整体不改


def test_source_runs_apart_from_the_installed_app(tmp_path):
    repo, user = Path(__file__).resolve().parents[2], tmp_path / "user"
    source, installed = tmp_path / "source", tmp_path / "Gatehelm.app/runtime"
    for root in (source, installed):
        shutil.copytree(repo / "server/src", root / "server/src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(repo / "server/pyproject.toml", root / "server")
    (source / "web/src").mkdir(parents=True)
    (installed / "VERSION").write_text("1.0.0\n")
    mine = user / ".local/bin/ap"
    mine.parent.mkdir(parents=True)
    mine.write_text("#!/bin/sh\n# gatehelm-shim\n安装版的命令\n")

    def python(root, *a, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("AP_")}
        return subprocess.run([sys.executable, "-P", *a], capture_output=True, text=True, cwd=tmp_path,
                              env=clean | {"HOME": str(user), "PYTHONPATH": str(root / "server/src"), "PYTHONDONTWRITEBYTECODE": "1"} | env)

    def where(root, **env):
        r = python(root, "-c", "from ap.config import DATA, PORT, PROJECTS; print(DATA, PROJECTS, PORT, sep='\\n')", **env)
        assert r.returncode == 0, r.stderr
        data, projects, port = r.stdout.splitlines()
        return Path(data), Path(projects), int(port)

    home = user / "Library/Application Support/Gatehelm"
    if sys.platform == "darwin":
        assert where(installed) == (home / "data", home / "projects", 7430)
    data, projects, port = where(source)
    assert port != 7430 and source in data.parents and data != source / "data" and projects != source / "projects"  # 不碰切换前留在仓库里的数据
    # 明确指定时照办。只给目录就沿用原来的端口，切换前的全局命令只写了目录
    assert where(source, AP_HOME=str(source)) == (source / "data", source / "projects", 7430)
    assert where(source, AP_PORT="20001") == (data, projects, 20001)

    # 调试数据不会让仓库变脏
    shutil.copy(repo / ".gitignore", source)
    for d in (data, projects):
        d.mkdir(parents=True)
        (d / "x").touch()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    status = subprocess.run(["git", "-C", str(source), "status", "--porcelain", "-uall"], capture_output=True, text=True, check=True).stdout
    assert str(data.relative_to(source)).split("/")[0] not in status

    r = python(source, "-m", "ap", "install-cli")
    assert r.returncode == 2 and "源码" in r.stdout and "安装版的命令" in mine.read_text() and [x.name for x in mine.parent.iterdir()] == ["ap"]
