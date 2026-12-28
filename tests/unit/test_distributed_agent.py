"""Unit tests for distributed BatonOrch auth (HMAC/Bearer), anti-RCE agent, and HTTP artifact upload."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from baton_orch.agent import (
    AgentAppConfig,
    AgentAuthConfig,
    AgentConfig,
    BatonAgentServer,
    load_agent_config,
)
from baton_orch.core import (
    ContractValidator,
    OrchestratorHubServer,
    RequestAuthenticator,
    RunLedger,
    SecretRedactor,
    sign_hmac_headers,
)
from baton_orch.sdk import OrchClient

ROOT = Path(__file__).resolve().parents[2]


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def test_hmac_signing_verification_skew_and_replay_protection():
    auth = RequestAuthenticator(
        mode="hmac",
        keys={"ctrl-1": "super-hmac-secret-999"},
        max_clock_skew_sec=30,
        nonce_ttl_sec=60,
    )
    body = b'{"app":"playwright_a"}'
    headers = sign_hmac_headers(
        method="POST",
        path="/agent/v1/jobs",
        body=body,
        key_id="ctrl-1",
        secret="super-hmac-secret-999",
    )

    # 1. Valid signature passes
    ok, msg = auth.verify(method="POST", path="/agent/v1/jobs", headers=headers, body=body)
    assert ok is True, msg

    # 2. Exact replay with same nonce MUST be rejected
    ok_replay, msg_replay = auth.verify(method="POST", path="/agent/v1/jobs", headers=headers, body=body)
    assert ok_replay is False
    assert "Replay" in msg_replay

    # 3. Wrong secret rejected
    bad_headers = sign_hmac_headers(
        method="POST",
        path="/agent/v1/jobs",
        body=body,
        key_id="ctrl-1",
        secret="wrong-secret",
    )
    ok_bad, _ = auth.verify(method="POST", path="/agent/v1/jobs", headers=bad_headers, body=body)
    assert ok_bad is False

    # 4. Tampered body rejected
    fresh = sign_hmac_headers(
        method="POST",
        path="/agent/v1/jobs",
        body=body,
        key_id="ctrl-1",
        secret="super-hmac-secret-999",
    )
    ok_tamper, _ = auth.verify(method="POST", path="/agent/v1/jobs", headers=fresh, body=b'{"app":"evil"}')
    assert ok_tamper is False

    # 5. Stale timestamp (> skew) rejected
    stale = sign_hmac_headers(
        method="POST",
        path="/agent/v1/jobs",
        body=body,
        key_id="ctrl-1",
        secret="super-hmac-secret-999",
        timestamp=str(int(time.time()) - 120),
    )
    ok_stale, msg_stale = auth.verify(method="POST", path="/agent/v1/jobs", headers=stale, body=body)
    assert ok_stale is False
    assert "skew" in msg_stale.lower()

    # 6. Bearer mode check
    bearer_auth = RequestAuthenticator(mode="bearer", tokens=["tok-abc-123"])
    assert bearer_auth.verify(method="GET", path="/agent/v1/health", headers={"Authorization": "Bearer tok-abc-123"}, body=b"")[0]
    assert not bearer_auth.verify(method="GET", path="/agent/v1/health", headers={"Authorization": "Bearer nope"}, body=b"")[0]


def test_agent_anti_rce_allowlist_and_unregistered_app_rejected():
    app_dir = _tmp_dir("agent-rce-")
    cfg = AgentConfig(
        agent_name="sec-test-agent",
        bind="127.0.0.1:0",
        auth=AgentAuthConfig(mode="hmac", keys={"ctrl": "agent-secret-123"}),
        apps={
            "app_a": AgentAppConfig(
                cwd=str(app_dir),
                framework="custom",
                invoke_command=[sys.executable, "-c", "print('ok')"],
            )
        },
    )
    agent = BatonAgentServer(cfg)
    url = agent.start()
    try:
        def _signed_post(path: str, payload: dict) -> tuple[int, dict]:
            raw = json.dumps(payload).encode("utf-8")
            hdrs = sign_hmac_headers(
                method="POST", path=path, body=raw, key_id="ctrl", secret="agent-secret-123"
            )
            hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(f"{url}{path}", data=raw, method="POST", headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return int(resp.status), json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return int(err.code), json.loads(err.read().decode("utf-8"))

        # Unsigned request -> 401
        req_unauth = urllib.request.Request(f"{url}/agent/v1/health", method="GET")
        try:
            urllib.request.urlopen(req_unauth, timeout=5)
            raise AssertionError("Expected 401")
        except urllib.error.HTTPError as err:
            assert err.code == 401

        # Unregistered app -> 403
        st_unreg, body_unreg = _signed_post("/agent/v1/jobs", {"app": "unknown_app", "action": "invoke"})
        assert st_unreg == 403
        assert "not registered" in body_unreg["error"]

        # Arbitrary shell command in compensate -> 403 (anti-RCE allowlist!)
        st_shell, body_shell = _signed_post(
            "/agent/v1/jobs",
            {"app": "app_a", "action": "compensate", "command": ["sh", "-c", "echo pwned"]},
        )
        assert st_shell == 403
        assert "not in allowed" in body_shell["error"]

        # Arbitrary shell command in preflight -> 403
        st_pf, _ = _signed_post(
            "/agent/v1/preflight",
            {
                "app": "app_a",
                "checks": [{"name": "evil", "type": "command", "command": ["bash", "-c", "id"]}],
            },
        )
        assert st_pf == 403
    finally:
        agent.stop()


def test_hub_streaming_artifact_upload_sanitization_and_size_limit(monkeypatch):
    root = _tmp_dir("hub-upload-")
    redactor = SecretRedactor()
    ledger = RunLedger(root / "ledger", "run_up", redactor)
    hub = OrchestratorHubServer(
        run_id="run_up",
        artifacts_root_dir=root / "art",
        validator=ContractValidator(),
        ledger=ledger,
        redactor=redactor,
        auth_token="tok-upload-99",
        max_upload_bytes=1024,
    )
    url = hub.start()
    try:
        # 1. Missing token -> 401
        req401 = urllib.request.Request(
            f"{url}/runs/run_up/artifacts/upload",
            data=b"abc",
            method="POST",
            headers={"Content-Length": "3", "X-Orch-Filename": "a.txt"},
        )
        try:
            urllib.request.urlopen(req401, timeout=5)
            raise AssertionError("Expected 401")
        except urllib.error.HTTPError as err:
            assert err.code == 401

        # 2. Oversized upload -> 413
        req413 = urllib.request.Request(
            f"{url}/runs/run_up/artifacts/upload",
            data=b"x" * 2048,
            method="POST",
            headers={
                "Authorization": "Bearer tok-upload-99",
                "Content-Length": "2048",
                "X-Orch-Filename": "big.bin",
            },
        )
        try:
            urllib.request.urlopen(req413, timeout=5)
            raise AssertionError("Expected 413")
        except urllib.error.HTTPError as err:
            assert err.code == 413

        # 3. Path traversal filename sanitized safely inside artifacts_root_dir
        req_trav = urllib.request.Request(
            f"{url}/runs/run_up/artifacts/upload",
            data=b"hello-remote",
            method="POST",
            headers={
                "Authorization": "Bearer tok-upload-99",
                "Content-Length": "12",
                "X-Orch-Filename": "../../../../etc/passwd.txt",
                "X-Orch-Kind": "log",
                "X-Orch-Stage-Id": "s1",
                "X-Orch-Participant": "srv_a",
            },
        )
        with urllib.request.urlopen(req_trav, timeout=5) as resp:
            assert resp.status == 201
            art = json.loads(resp.read().decode("utf-8"))["artifact"]
            stored = Path(art["stored_path"]).resolve()
            assert stored.exists()
            assert stored.read_bytes() == b"hello-remote"
            # Must stay strictly inside artifacts_root_dir
            stored.relative_to((root / "art").resolve())

        # 4. Python SDK auto-uploads when ORCH_REMOTE_MODE=1
        local_file = root / "remote_clip.txt"
        local_file.write_bytes(b"video-bytes-stub")
        monkeypatch.setenv("ORCH_REMOTE_MODE", "1")
        client = OrchClient(
            hub_url=url,
            run_id="run_up",
            stage_id="s2",
            participant="srv_b",
            hub_token="tok-upload-99",
        )
        uploaded = client.attach(str(local_file), kind="log", label="From Server B")
        assert uploaded["original_path"].startswith("remote://srv_b/")
        assert Path(uploaded["stored_path"]).read_bytes() == b"video-bytes-stub"
    finally:
        hub.stop()


def test_cli_agent_init_scaffolds_loadable_config(monkeypatch):
    out = _tmp_dir("cli-agent-init-")
    repo = _tmp_dir("pw-agent-repo-")
    (repo / "playwright.config.ts").write_text("export default {};", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "baton_orch.cli",
            "agent",
            "init",
            str(repo),
            "--dir",
            str(out),
            "--name",
            "server-a",
            "--app",
            "playwright_a",
            "--port",
            "9501",
            "--auth",
            "hmac",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    cfg_file = out / "baton-agent.yaml"
    assert cfg_file.exists()
    loaded = load_agent_config(cfg_file, env_vars={"BATON_AGENT_SECRET": "test-secret-xyz"})
    assert loaded.agent_name == "server-a"
    assert loaded.auth.mode == "hmac"
    assert loaded.auth.keys["orch-ctrl"] == "test-secret-xyz"
    assert "playwright_a" in loaded.apps
    assert loaded.apps["playwright_a"].framework == "playwright"
