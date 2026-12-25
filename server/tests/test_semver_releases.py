"""SemVer 发布版本号：自动分配、占号与回收，以及版本号镜像标签到提交号的解析。"""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import GOOD, git
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ap import deploy as d
from ap import deploy_gates as dg
from ap.config import Refused
from ap.db import Base, Release, Topic
from ap.topics import resolve_release_meta

SHA = "a" * 40
OCCUPYING = ["准备中", "待批准", "部署中", "观察中", "已上线", "已取代", "退回中", "已回退", "部署失败", "退回失败"]


@pytest.fixture
def s():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for tid, project in (("XY-T1", "xy"), ("XY-T2", "xy"), ("OT-T1", "other")):
            session.add(Topic(id=tid, project=project, slug="", name=tid, goal="g", status="active"))
        session.flush()
        yield session


def add(s, version, status="已上线", topics=(), project="xy", commit=SHA, **more):
    r = Release(project=project, env="prod", commit=commit, version=version, topics=list(topics), services=[], tasks=[], images={},
                config="", status=status, note="", by="t", updated_at=0, **more)
    s.add(r)
    s.flush()
    return r


def next_version(s, topic=None, **kw):
    return resolve_release_meta(s, "xy", [], SHA, topic, **kw)[0]


# ---------- 版本号分配 ----------

def test_first_release_starts_at_v1_even_with_legacy_versions(s):
    for legacy in ("20261225-XY-T1-78fb4b3", "20261224-XY-T1+2-364301a", "5ad2249", None):
        add(s, legacy, topics=["XY-T1"])
    assert resolve_release_meta(s, "xy", [], SHA, "XY-T1") == ("v1.0.0", ["XY-T1"])
    assert next_version(s) == "v1.0.0"


@pytest.mark.parametrize("bump, want", [(None, "v1.0.0"), ("patch", "v1.0.0"), ("minor", "v1.1.0"), ("major", "v2.0.0")])
def test_first_release_with_bump(s, bump, want):
    assert next_version(s, bump=bump) == want


def test_new_topic_bumps_minor_and_followups_bump_patch(s):
    add(s, "v1.0.0", topics=["XY-T1"])
    assert next_version(s, "XY-T1") == "v1.0.1"  # 同一主题续发
    assert next_version(s) == "v1.0.1"  # 没有主题的热修
    assert next_version(s, "XY-T2") == "v1.1.0"  # 主题第一次发布
    add(s, "v1.1.0", topics=["XY-T2"])
    assert next_version(s, "XY-T1") == "v1.1.1" and next_version(s, "XY-T2") == "v1.1.1"


def test_topic_seen_only_in_legacy_or_recycled_release_counts_as_new(s):
    add(s, "v1.0.0")
    add(s, "20261225-XY-T1-78fb4b3", topics=["XY-T1"])
    add(s, "v1.1.0", "准备失败", topics=["XY-T2"])
    assert next_version(s, "XY-T1") == "v1.1.0"
    assert next_version(s, "XY-T2") == "v1.1.0"


@pytest.mark.parametrize("bump, want", [("major", "v2.0.0"), ("minor", "v1.11.0"), ("patch", "v1.10.1"), (None, "v1.10.1")])
def test_versions_compare_as_integers(s, bump, want):
    add(s, "v1.10.0")
    add(s, "v1.9.0")  # 后登记的不一定是最高版本，字典序也会把它排到前面
    assert next_version(s, bump=bump) == want


def test_minor_rolls_over_nine_to_ten(s):
    add(s, "v1.9.0")
    assert next_version(s, "XY-T1") == "v1.10.0"


def test_other_projects_do_not_share_numbers(s):
    add(s, "v7.0.0", project="other", topics=["XY-T1"])
    assert next_version(s, "XY-T1") == "v1.0.0"
    assert next_version(s, version="v7.0.0") == "v7.0.0"


@pytest.mark.parametrize("status", ["准备失败", "已取消"])
def test_failed_and_cancelled_releases_free_their_version(s, status):
    add(s, "v1.0.0", topics=["XY-T1"])
    add(s, "v1.1.0", status, topics=["XY-T2"])
    assert next_version(s, "XY-T2") == "v1.1.0"
    assert next_version(s, version="v1.1.0") == "v1.1.0"


@pytest.mark.parametrize("status", OCCUPYING)
def test_every_other_status_keeps_its_version(s, status):
    r = add(s, "v1.0.0", status)
    assert next_version(s) == "v1.0.1"
    with pytest.raises(Refused, match=f"REL-{r.n}（{status}）"):
        next_version(s, version="1.0.0")


@pytest.mark.parametrize("raw, want", [("1.2.3", "v1.2.3"), ("v1.2.3", "v1.2.3"), ("v01.002.3", "v1.2.3"), ("0.0.1", "v0.0.1")])
def test_explicit_version_is_normalized(s, raw, want):
    add(s, "v1.5.0")
    assert next_version(s, version=raw) == want  # 低于当前最高版本也允许，只要没被占用


@pytest.mark.parametrize("raw", ["", "v1.2", "abc", "v-1.0.0", "1.2.3.4", "V1.2.3", "v1.2.3\n", " v1.2.3", "v1.2.3-rc1", "v１.2.3"])
def test_bad_version_is_refused(s, raw):
    with pytest.raises(Refused, match="vX.Y.Z"):
        next_version(s, version=raw)


@pytest.mark.parametrize("bump", ["", "Major", "build"])
def test_bad_bump_is_refused(s, bump):
    with pytest.raises(Refused, match="--bump"):
        next_version(s, bump=bump)


def test_version_and_bump_are_exclusive(s):
    with pytest.raises(Refused, match="二选一"):
        next_version(s, version="v1.0.0", bump="patch")


# ---------- 镜像标签 ----------

@pytest.fixture
def history(s, repo, monkeypatch):
    """REL-14 是历史哈希标签的发布，REL-15 是版本号标签的发布，提交不同。"""
    old = git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(repo, "commit", "-qam", "new")
    new = git(repo, "rev-parse", "HEAD")

    @contextmanager
    def read():
        yield s

    monkeypatch.setattr(dg, "read", read)
    monkeypatch.setattr(dg.g, "repo", lambda project: repo)
    add(s, "20261225-XY-T1-78fb4b3", "已取代", commit=old, n=14)
    add(s, "v1.0.0", commit=new, n=15)
    return old, new


def test_commit_of_reads_both_tag_styles(history):
    old, new = history
    name = "stock-news-api-service"
    assert dg.commit_of("xy", f"{name}:v1.0.0-r15") == new
    assert dg.commit_of("xy", f"{name}:{old[:12]}-r14") == old
    assert dg.commit_of("xy", f"{name}:{old[:12]}") == old
    assert dg.commit_of("xy", f"registry:5000/a/{name}:v1.0.0-r15@sha256:{'0' * 64}") == new
    assert dg.commit_of("xy", f"{name}:v1.0.0") == new  # 没带部署号时按版本号找
    assert d.commit_of is dg.commit_of  # 清单页从 deploy 导入


@pytest.mark.parametrize("ref", ["redis:7.2.4-r15", "web:before-r15", "web:v9.9.9-r15", "web:v1.0.0-r99", "web:latest", "nginx", "web:v2.0.0",
                                 "web:v1.0.0-r99999999999999999999"])
def test_commit_of_does_not_guess(history, ref):
    """第三方镜像也常用 -rN 结尾，部署号对得上但版本对不上时不能认。"""
    assert dg.commit_of("xy", ref) is None


def test_commit_of_stays_inside_the_project(history):
    assert dg.commit_of("other", "web:v1.0.0-r15") is None
    assert dg.commit_of("other", "web:v1.0.0") is None


def test_version_lookup_skips_recycled_releases(s, history):
    old, new = history
    add(s, "v1.0.0", "已取消", commit=old, n=16)
    assert dg.commit_of("xy", "web:v1.0.0") == new
    assert dg.commit_of("xy", "web:v1.0.0-r16") == old  # 带部署号时指向确切的那次构建


def test_compare_sees_how_far_a_version_tag_is_behind(history):
    old, new = history
    cfg = {"services": {"api": {"image": "api", "paths": ["calc.py"]}}}
    e = {"use": "kubernetes", "workloads": {"api": ["deployment/api"]}}

    def diff(tag):
        now_ = {"workloads": {"deployment/api:api": f"api:{tag}"}, "settings": {"deployment/api:api": {}}}
        return d.compare("xy", cfg, e, ["api"], new, {}, now_)["api"]

    assert diff("v1.0.0-r15") == {"at": [new], "files": [], "drift": {}, "need": False}
    assert diff(f"{old[:12]}-r14") == {"at": [old], "files": ["calc.py"], "drift": {}, "need": True}


@pytest.mark.parametrize("version, tag, label", [("v1.0.0", "v1.0.0-r15", "v1.0.0"), (None, f"{SHA[:12]}-r15", SHA[:7]),
                                                 ("20261225-XY-T1+2-78fb4b3", "20261225-XY-T1-2-78fb4b3-r15", "20261225-XY-T1+2-78fb4b3")])
def test_build_tags_and_labels_the_image(s, monkeypatch, tmp_path, version, tag, label):
    add(s, version, "准备中", n=15)
    calls = []

    @contextmanager
    def tx():
        yield s

    monkeypatch.setattr(d, "tx", tx)
    monkeypatch.setattr(d.pl, "run_dir", lambda n: tmp_path)
    monkeypatch.setattr(d, "sh", lambda n, i, cmd, *a: calls.append(cmd) or 0)
    monkeypatch.setattr(d, "query", lambda *a: "sha256:1")
    r = SimpleNamespace(n=15, commit=SHA, version=version)
    assert d.do_build(1, 0, {"service": "api"}, r, {"services": {"api": {"image": "svc"}}}, {}, None) == 0
    cmd = calls[0]
    assert cmd[cmd.index("-t") + 1] == f"svc:{tag}"
    assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "--label"] == [f"ap.commit={SHA}", f"ap.version={label}"]
    assert s.get(Release, 15).images == {"api": {"ref": f"svc:{tag}", "id": "sha256:1"}}


# ---------- 真实服务与 CLI ----------

def test_release_cli_allocates_recycles_and_refuses(p, repo):
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(repo, "commit", "-qam", "green")
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    live = p.home / "live"
    p.config("demo-app", verify=[{"name": "单元测试", "use": "pytest", "path": "unit"}], environments={"prod": {
        "use": "command", "production": True, "approve": "agent", "baseline": git(repo, "rev-parse", "HEAD"),
        "health": {"cmd": ["sh", "-c", f"test -s {live}"]},
        "deploy": [{"name": "写入版本", "cmd": ["sh", "-c", f"echo $AP_VERSION > {live}"]}],
        "rollback": [{"name": "回退版本", "cmd": ["sh", "-c", f"echo old > {live}"]}]}})
    p.ap("trust", "demo-app", "--quote", "测试版本号")

    def prepare(*a):
        rel = p.ap("release", "demo-app", "prod", *a)
        assert p.ap("rel", rel["release"], "--wait")["status"] == "待批准"
        return rel

    first = prepare()
    assert first["version"] == "v1.0.0"
    p.ap("cancel", first["release"])
    again = prepare()
    assert again["version"] == "v1.0.0" and again["release"] != first["release"]  # 取消的号回收
    assert p.ap("deploy", again["release"], "--wait")["status"] == "已上线"
    assert live.read_text().strip() == "v1.0.0"

    taken = p.ap("release", "demo-app", "prod", "--version", "1.0.0", code=2)["error"]
    assert again["release"] in taken and "已上线" in taken
    assert "vX.Y.Z" in p.ap("release", "demo-app", "prod", "--version", "v1.2", code=2)["error"]
    assert "二选一" in p.ap("release", "demo-app", "prod", "--version", "v3.0.0", "--bump", "major", code=2)["error"]
    assert "--bump" in p.ap("release", "demo-app", "prod", "--bump", "huge", code=2)["error"]

    for args, want in (([], "v1.0.1"), (["--bump", "patch"], "v1.0.1"), (["--bump", "minor"], "v1.1.0"),
                       (["--bump", "major"], "v2.0.0"), (["--version", "3.4.5"], "v3.4.5")):
        rel = prepare(*args)
        assert rel["version"] == want
        assert p.ap("rel", rel["release"])["version"] == want
        p.ap("cancel", rel["release"])
