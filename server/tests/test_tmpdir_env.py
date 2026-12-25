"""失效 TMPDIR 不得传给守护进程和子进程：safe_env、ap up 与各子进程入口的正反例。"""
import contextlib
import os
import sys
import types
from pathlib import Path

import pytest
import typer

from ap import cli, deploy, pipeline, pod_logs

CHECK = "import os, pathlib; assert pathlib.Path(os.environ['TMPDIR']).is_dir(), os.environ['TMPDIR']"


def usable(d: str) -> bool:
    return Path(d).is_dir() and os.access(d, os.R_OK | os.W_OK | os.X_OK)


@pytest.fixture
def deleted(tmp_path, monkeypatch) -> str:
    d = tmp_path / "gone"
    d.mkdir()
    d.rmdir()
    monkeypatch.setenv("TMPDIR", str(d))
    return str(d)


@pytest.mark.parametrize("kind", ["deleted", "file", "dangling", "empty", "unset", "relative"])
def test_safe_env_replaces_unusable_tmpdir(tmp_path, monkeypatch, kind):
    (tmp_path / "file").write_text("x")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    (tmp_path / "relative").mkdir()
    monkeypatch.chdir(tmp_path)
    bad = {"deleted": str(tmp_path / "gone"), "file": str(tmp_path / "file"), "dangling": str(tmp_path / "dangling"),
           "empty": "", "unset": None, "relative": "relative"}[kind]
    environ = {"PATH": "/usr/bin"} | ({} if bad is None else {"TMPDIR": bad})

    env = pipeline.safe_env(environ)

    assert env["TMPDIR"] != bad and usable(env["TMPDIR"])
    assert env["PATH"] == "/usr/bin"


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受目录权限限制")
def test_safe_env_replaces_tmpdir_without_permission(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    env = pipeline.safe_env({"TMPDIR": str(locked)})
    assert env["TMPDIR"] != str(locked) and usable(env["TMPDIR"])


def test_safe_env_keeps_valid_tmpdir_and_drops_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    env = pipeline.safe_env()
    assert env["TMPDIR"] == str(tmp_path)
    assert set(env) <= set(pipeline.PASS_ENV)


@pytest.mark.parametrize("from_app", [False, True])
def test_up_does_not_hand_callers_tmpdir_to_daemon(tmp_path, monkeypatch, from_app):
    ephemeral = tmp_path / "ephemeral"
    ephemeral.mkdir()  # 启动当下仍存在，也不能继承
    for key in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(key, str(ephemeral))
    if from_app:
        monkeypatch.setenv("AP_FROM_APP", "1")
        (tmp_path / "path").write_text("/saved/bin")
    else:
        monkeypatch.delenv("AP_FROM_APP", raising=False)
    seen = {}
    alive = iter([False, True])
    monkeypatch.setattr(cli, "DATA", tmp_path)
    monkeypatch.setattr(cli, "alive", lambda: next(alive))

    def popen(args, **kwargs):
        seen.update(args=args, env=kwargs["env"])
        return types.SimpleNamespace(pid=12345, poll=lambda: None)

    monkeypatch.setattr(cli.subprocess, "Popen", popen)
    with pytest.raises(typer.Exit):
        cli.up()

    env = seen["env"]
    assert seen["args"][-1] == "serve"
    assert env["TMPDIR"] != str(ephemeral) and usable(env["TMPDIR"])
    assert "TEMP" not in env and "TMP" not in env
    if from_app:
        assert env["PATH"] == "/saved/bin"
    else:
        assert (tmp_path / "path").read_text() == os.environ["PATH"]


def test_execute_runs_child_after_tmpdir_is_deleted(tmp_path, monkeypatch, deleted):
    (tmp_path / "out").mkdir()
    step = types.SimpleNamespace(process=None)

    @contextlib.contextmanager
    def tx():
        yield types.SimpleNamespace(get=lambda *a: step)

    monkeypatch.setattr(pipeline, "tx", tx)
    monkeypatch.setattr(pipeline, "run_dir", lambda n: tmp_path)

    code = pipeline.execute(1, 0, [sys.executable, "-c", CHECK], tmp_path, {}, 30)

    log = (tmp_path / "out" / "step-0.log").read_text()
    assert code == 0, log
    assert "Error" not in log


def test_deploy_query_and_pod_logs_use_safe_tmpdir(deleted):
    deploy.query(sys.executable, "-c", CHECK)
    code, output = pod_logs._run_readonly([sys.executable, "-c", CHECK])
    assert code == 0, output
