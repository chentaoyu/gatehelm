"""只读 Pod 实例列表与脱敏容器运行日志测试（K8s 解析、密钥脱敏、白名单防注入、真实 Docker 容器日志）。"""
import json
import shutil
import subprocess
import sys
import time
import uuid

import httpx
import pytest

from ap import deploy, pipeline, pod_logs
from ap.config import Refused
from ap.redact import SECRET, redact


def test_parse_k8s_pod_states_and_crash_reason():
    healthy = pod_logs.parse_k8s_pod({
        "metadata": {"name": "api-7f8b-abc", "creationTimestamp": "2026-12-25T05:00:00Z"},
        "spec": {"nodeName": "docker-desktop", "containers": [{"name": "api"}]},
        "status": {"phase": "Running", "podIP": "10.1.0.9", "containerStatuses": [{"name": "api", "ready": True, "restartCount": 0, "state": {"running": {}}}]},
    })
    assert healthy == {
        "name": "api-7f8b-abc", "kind": "k8s", "phase": "Running", "ready": "1/1",
        "restarts": 0, "reason": "", "node": "docker-desktop",
        "startedAt": "2026-12-25T05:00:00Z", "ip": "10.1.0.9", "containers": ["api"],
    }

    crashing = pod_logs.parse_k8s_pod({
        "metadata": {"name": "worker-9a1-xyz"},
        "spec": {"nodeName": "node-1", "containers": [{"name": "worker"}, {"name": "sidecar"}]},
        "status": {
            "phase": "Running",
            "containerStatuses": [
                {"name": "worker", "ready": False, "restartCount": 4, "state": {"waiting": {"reason": "CrashLoopBackOff"}}},
                {"name": "sidecar", "ready": True, "restartCount": 0, "state": {"running": {}}},
            ],
        },
    })
    assert crashing["ready"] == "1/2"
    assert crashing["restarts"] == 4
    assert crashing["reason"] == "CrashLoopBackOff"
    assert crashing["containers"] == ["worker", "sidecar"]


def test_clip_and_redact_masks_secrets_and_clips():
    raw = (
        "2026-12-25T06:00:00Z INFO db=postgresql://news:TopSecretPwd99@127.0.0.1:55444/news\n"
        "2026-12-25T06:00:01Z WARN token=ghp_1234567890abcdef1234567890abcd\n"
        "2026-12-25T06:00:02Z DEBUG api_key=sk-1234567890abcdefghij\n"
    )
    text, truncated, lines = pod_logs._clip_and_redact(raw)
    assert not truncated and lines == 3
    for secret in ("TopSecretPwd99", "ghp_1234567890abcdef1234567890abcd", "sk-1234567890abcdefghij"):
        assert secret not in text
    assert "[已遮盖]" in text


@pytest.mark.parametrize(("line", "secrets"), [
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", ["dXNlcjpwYXNzd29yZA"]),
    ("Proxy-Authorization: basic dXNlcjpwYXNz", ["dXNlcjpwYXNz"]),
    ("headers={'Authorization': 'Basic dXNlcjpwYXNz'}", ["dXNlcjpwYXNz"]),
    ("Authorization: Bearer abcdef123456/ghi+jkl==", ["abcdef123456", "ghi+jkl"]),
    ("token: Bearer abcdefabcdef123456", ["abcdefabcdef123456"]),
    ('{"password": "Hunter2 with space"}', ["Hunter2", "with space"]),
    ('{"password":"pw1","user":"bob"}', ["pw1"]),
    ('{"passwd": 9876543}', ["9876543"]),
    (r'body="{\"password\": \"Esc4ped!pw\"}"', ["Esc4ped!pw"]),
    ("password: Yaml-Secret-1", ["Yaml-Secret-1"]),
    ("password: 'quoted pw'", ["quoted pw"]),
    ('password="unterminated-pw', ["unterminated-pw"]),
    ("passwd=Passwd-Secret-2", ["Passwd-Secret-2"]),
    ("passwd: Passwd-Secret-3, user: bob", ["Passwd-Secret-3"]),
    ("DB_PASSWORD=abc", ["abc"]),
    ("secret: s3cr3tvalue", ["s3cr3tvalue"]),
    ("token: tkn-value-123", ["tkn-value-123"]),
    ("api_key: key-value-456", ["key-value-456"]),
    ("client_secret=cs-value-789", ["cs-value-789"]),
    ('"clientSecret": "cs-camel-000"', ["cs-camel-000"]),
    ("private_key: pk-value-abcdef", ["pk-value-abcdef"]),
    ("GET /cb?access_token=qs-token-123&page=2", ["qs-token-123"]),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG+bPxRfiCY", ["wJalrXUtnFEMI", "bPxRfiCY"]),
    ("AWS_SESSION_TOKEN=IQoJb3JpZ2luX2VjEXAMPLE//==", ["IQoJb3JpZ2luX2Vj"]),
    ("x-api-key: xk-000111222", ["xk-000111222"]),
    ("X-API-KEY: XK-333444555", ["XK-333444555"]),
    ("Set-Cookie: session=sess-abc123; Path=/; HttpOnly", ["sess-abc123"]),
    ("Cookie: sid=sid-111; theme=dark-222", ["sid-111", "dark-222"]),
    ('{"set-cookie": "session=sess-json-9; Path=/"}', ["sess-json-9"]),
    ("redis://:redis-only-pw@cache:6379/0", ["redis-only-pw"]),
    ("redis://:ab/cd@cache:6379", ["ab/cd"]),
    ("redis://:123/456@cache", ["123/456"]),
    ("postgres://dbuser:pa/ss@db.internal:5432/news", ["pa/ss", "dbuser"]),
    ("mysql://root:p@ss@db/x", ["p@ss", "ss@"]),
    ("postgresql://news:TopSecretPwd99@127.0.0.1:55444/news", ["TopSecretPwd99"]),
    ("password=prefix-sk-1234567890abcdefghij", ["prefix-", "sk-1234567890"]),
    ("key AKIAABCDEFGHIJKLMNOP used", ["AKIAABCDEFGHIJKLMNOP"]),
    ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig-part", ["eyJzdWIi", "sig-part"]),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----", ["MIIEowIBAAKCAQEA"]),
])
def test_redact_masks_secret_formats(line, secrets):
    out = redact(line)
    for secret in secrets:
        assert secret not in out, out
    assert "[已遮盖]" in out
    assert redact(out) == out  # 重复脱敏不变形


@pytest.mark.parametrize("line", [
    "2026-12-25T06:00:00.123456Z INFO server started on 0.0.0.0:8080",
    "GET /api/v1/tokens/123 HTTP/1.1 200 12ms",
    "POST /oauth/token: 200 OK",
    "fetch http://host:8080/notify?email=ops@example.com",
    "fetch https://registry.npmjs.org:443/@types/node",
    "fetch http://[::1]:8080/users/a@b",
    '{"url":"http://host:8080","email":"ops@example.com"}',
    "fetch https://example.com/a/b?x=1#frag then mail admin@example.com",
    '{"status": 200, "token_count": 1532000, "max_tokens": 100000, "secretName": "tls-cert"}',
    '{"password": null, "token": "", "secret": false}',
    "password authentication failed for user bob",
    "Basic authentication is disabled",
    "if token == expected: pass",
    "use std::token::Kind",
    "cookie: expired, please login again",
])
def test_redact_leaves_ordinary_logs_untouched(line):
    assert redact(line) == line


def test_redact_is_shared_and_keeps_context():
    assert pipeline.redact is redact and pipeline.SECRET is SECRET
    assert redact("Set-Cookie: session=abc; Path=/app; Max-Age=60") == "Set-Cookie: session=[已遮盖]; Path=/app; Max-Age=60"
    assert redact('{"password":123456,"n":1}') == '{"password":[已遮盖],"n":1}'
    assert redact("redis://:pw@cache:6379/0") == "redis://[已遮盖]@cache:6379/0"


def test_run_readonly_replaces_invalid_utf8():
    """GBK 或非法字节不得让日志接口抛 UnicodeDecodeError。"""
    script = "import sys; sys.stdout.buffer.write(b'head \\xd6\\xd0\\xff tail\\n')"
    code, out = pod_logs._run_readonly([sys.executable, "-c", script])
    assert code == 0 and out.startswith("head ") and out.endswith(" tail\n") and "\ufffd" in out


def _fake_env(monkeypatch, env: dict, pods: list[dict] | None = None) -> list[list[str]]:
    """假的信任配置与 kubectl/docker，记录所有查询命令，不触碰真实集群。"""
    calls: list[list[str]] = []

    def query(*cmd, **_):
        calls.append(list(cmd))
        if "pods" in cmd:
            return json.dumps({"items": pods or []})
        if "get" in cmd:
            return json.dumps({"spec": {"selector": {"matchLabels": {"app": "x"}}}})
        if cmd[1] == "ps":
            return "cid1"
        return json.dumps([{"Name": "/web-1", "State": {"Status": "running"}}])

    def run(cmd, timeout=20):
        calls.append(cmd)
        return 0, "line\n"

    monkeypatch.setattr(pod_logs, "_env_cfg", lambda *_: ({}, env))
    monkeypatch.setattr(deploy, "query", query)
    monkeypatch.setattr(pod_logs, "_run_readonly", run)
    return calls


def _pod(*containers: str) -> dict:
    return {"metadata": {"name": "api-1"}, "spec": {"containers": [{"name": c} for c in containers]},
            "status": {"phase": "Running"}}


K8S = {"use": "kubernetes", "context": "c", "namespace": "n"}


@pytest.mark.parametrize(("workload", "containers", "expected"), [
    ("deployment/api-server:app", ("istio-proxy", "app"), "app"),     # workloads 写明的容器名
    ("deployment/api-server", ("istio-proxy", "api-server"), "api-server"),  # 与 workload 同名
    ("deployment/backend", ("istio-proxy", "api"), "api"),            # 与服务同名
    ("deployment/backend", ("first", "second"), "first"),             # 都不匹配回退首个
])
def test_k8s_default_container_prefers_workload(monkeypatch, workload, containers, expected):
    _fake_env(monkeypatch, K8S | {"workloads": {"api": [workload]}}, [_pod(*containers)])
    res = pod_logs.read_pod_logs("demo", "prod", "api", previous=True)
    assert res["container"] == expected and res["previous"] is True
    explicit = pod_logs.read_pod_logs("demo", "prod", "api", container=containers[0])
    assert explicit["container"] == containers[0]


@pytest.mark.parametrize("workloads", [{"api": ["deployment/api"]}, {}])
def test_k8s_refuses_unmanaged_workload_without_querying_cluster(monkeypatch, workloads):
    calls = _fake_env(monkeypatch, K8S | {"workloads": workloads})
    for read in (pod_logs.list_service_pods, pod_logs.read_pod_logs):
        with pytest.raises(Refused, match="未纳管"):
            read("demo", "prod", "postgres")
    assert calls == []


@pytest.mark.parametrize("env", [{"use": "docker"}, K8S | {"also": {"web": "web-1"}}])
def test_docker_logs_report_previous_unsupported(monkeypatch, env):
    calls = _fake_env(monkeypatch, env)
    res = pod_logs.read_pod_logs("demo", "local", "web", previous=True)
    assert res["previous"] is False and res["previousSupported"] is False
    assert res["text"] == "line\n" and "--previous" not in calls[-1]


def test_pod_logs_rejects_untrusted_and_command_env_graceful(p, repo):
    p.ap("import", repo)
    p.config("demo-app", environments={"prod": {"name": "生产", "use": "command", "production": True,
                                                "health": {"cmd": ["true"]}, "deploy": [{"name": "d", "cmd": ["true"]}],
                                                "rollback": [{"name": "r", "cmd": ["true"]}]}})
    # 未确认信任的项目必须拒绝读取 Pod/日志
    r_untrusted = httpx.get(f"{p.url}/api/services/demo-app/prod/prod/pods", trust_env=False)
    assert r_untrusted.status_code == 409

    p.ap("trust", "demo-app", "--quote", "测试只读日志边界")
    r_cmd = httpx.get(f"{p.url}/api/services/demo-app/prod/prod/pods", trust_env=False)
    assert r_cmd.status_code == 200
    assert r_cmd.json()["pods"] == [] and r_cmd.json()["unsupported"]


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


@pytest.mark.skipif(not _docker_ok(), reason="Docker 未运行")
def test_docker_real_container_pods_logs_redaction_and_injection_guard(p, repo):
    """启动真实临时 Docker 容器，实测列出实例、读取脱敏日志并拦截越权容器名。"""
    proj = f"ap-podlog-{uuid.uuid4().hex[:8]}"
    cname = f"{proj}-web-1"
    p.ap("import", repo)
    p.config(
        "demo-app",
        services={"web": {"image": "ap-demo-web"}},
        environments={"local": {"name": "本机", "use": "docker", "project": proj, "production": False,
                                "health": {"cmd": ["true"]}}},
    )
    p.ap("trust", "demo-app", "--quote", "测试真实 Docker 容器日志")
    subprocess.run([
        "docker", "run", "-d", "--name", cname,
        "--label", f"com.docker.compose.project={proj}",
        "--label", "com.docker.compose.service=web",
        "nginx:alpine", "sh", "-c",
        "echo 'BOOT_READY_OK'; echo 'password=SuperSecretDockerPwd99' >&2; sleep 60",
    ], check=True, stdout=subprocess.DEVNULL)
    try:
        time.sleep(0.6)
        pods_res = httpx.get(f"{p.url}/api/services/demo-app/local/web/pods", trust_env=False)
        assert pods_res.status_code == 200, pods_res.text
        pods = pods_res.json()["pods"]
        assert len(pods) == 1 and pods[0]["name"] == cname and pods[0]["phase"] == "Running"

        logs_res = httpx.get(f"{p.url}/api/services/demo-app/local/web/logs", params={"pod": cname, "tail": 50}, trust_env=False)
        assert logs_res.status_code == 200, logs_res.text
        body = logs_res.json()
        assert body["pod"] == cname
        assert "BOOT_READY_OK" in body["text"]
        assert "SuperSecretDockerPwd99" not in body["text"]
        assert "[已遮盖]" in body["text"]

        # 越权注入其他容器名或参数必须被 409 白名单拦截
        bad = httpx.get(f"{p.url}/api/services/demo-app/local/web/logs", params={"pod": "--all"}, trust_env=False)
        assert bad.status_code == 409
        assert "不属于服务" in bad.json()["error"]
    finally:
        subprocess.run(["docker", "rm", "-f", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
