"""「观察 40 秒没有重启」：读取示例配置 projects/example-k8s，用桩 kubectl/sleep 跑脚本。"""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from ap import config

YAML = Path(__file__).resolve().parents[2] / "projects" / "example-k8s" / "project.yaml"
STEP = "观察 40 秒没有重启"


def smoke_cmd() -> list[str]:
    cfg = yaml.safe_load(YAML.read_text())
    return next(s["cmd"] for s in cfg["environments"]["prod"]["smoke"] if s["name"] == STEP)


def pod(name, restarts=0, ready=True, terminating=False, owner="ReplicaSet"):
    meta = {"name": name, "ownerReferences": [{"kind": owner}]}
    if terminating:
        meta["deletionTimestamp"] = "2026-12-25T00:00:00Z"
    return {"metadata": meta, "status": {"containerStatuses": [{"name": "app", "ready": ready, "restartCount": restarts}]}}


def run(tmp_path, before, after):
    """第一次 kubectl 返回 before，第二次返回 after；sleep 立即返回。"""
    for i, items in enumerate((before, after), 1):
        (tmp_path / f"{i}.json").write_text(json.dumps({"items": items}))
    stubs = {"kubectl": 'n=$(($(cat "$STUB/n" 2>/dev/null || echo 0) + 1)); echo $n > "$STUB/n"; cat "$STUB/$n.json"', "sleep": "exit 0"}
    for name, body in stubs.items():
        f = tmp_path / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
    env = os.environ | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "STUB": str(tmp_path)}
    r = subprocess.run(smoke_cmd(), capture_output=True, text=True, env=env, timeout=30)
    assert (tmp_path / "n").read_text().strip() == "2", r.stderr
    return r


def test_project_yaml_parses():
    assert config.parse_config(YAML.read_text())["id"] == "example-k8s"
    assert "/usr/bin/python3" in smoke_cmd()[-1]


A, B, OLD = pod("api-new"), pod("display-web"), pod("api-old", terminating=True)


@pytest.mark.parametrize("before,after", [
    ([A, B, OLD], [A, B]),
    ([A, B], [B, A]),
], ids=["old_pod_finishes_terminating", "order_reversed"])
def test_passes(tmp_path, before, after):
    r = run(tmp_path, before, after)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "api-old" not in r.stdout


@pytest.mark.parametrize("before,after", [
    ([A, B], [pod("api-new", restarts=1), B]),
    ([A, B], [pod("api-new", terminating=True), B]),
    ([A, B], [pod("api-newer"), B]),
    ([pod("api-new", ready=False), B], [pod("api-new", ready=False), B]),
    ([], []),
    ([OLD], [OLD]),
], ids=["restart_count_grows", "active_pod_starts_terminating", "active_pod_replaced", "not_ready", "no_pods", "only_terminating"])
def test_fails(tmp_path, before, after):
    r = run(tmp_path, before, after)
    assert r.returncode != 0, r.stdout + r.stderr
