"""Unit tests for BatonOrch Python core modules (parity with TS core-modules.test.ts)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import pytest

from baton_orch.core import (
    AdapterManifest,
    ContractValidator,
    OrchestratorHubServer,
    ReadinessGateEntry,
    ResourceLockManager,
    RunLedger,
    SecretRedactor,
    WorkspaceManifest,
    execute_saga_compensations,
    project_adapter_env,
    read_text_entry_from_zip,
    run_process_in_group,
    validate_scenario_static,
)
from baton_orch.core.schemas import ReadinessGate, ResourceSpec, ScenarioManifest


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _post_json(url: str, body: object, token: str | None = None, raw: bytes | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = raw if raw is not None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return int(err.code), json.loads(err.read().decode("utf-8"))


def test_env_projection_isolation_and_strict_env():
    master_env = {
        "WEB_ADMIN_BASE_URL": "http://localhost/admin",
        "STORE_POS_BASE_URL": "https://pos.demo.local",
        "ERP_DB_PASS": "web_admin_secret_999",
        "STORE_POS_DB_PASS": "pos_secret_888",
    }
    host_env = {
        "PATH": os.environ.get("PATH", "/usr/bin"),
        "BASE_URL": "http://ghost-collision.local",
        "DB_NAME": "wrong_ghost_db",
    }
    web_admin_ad = AdapterManifest.model_validate(
        {
            "name": "web_admin",
            "cwd": tempfile.gettempdir(),
            "strict_env": True,
            "env_projection": {
                "BASE_URL": "${WEB_ADMIN_BASE_URL}",
                "DB_PASS": {"ref": "ERP_DB_PASS", "secret": True},
            },
            "invoke": {"command": ["echo"]},
        }
    )
    boson_ad = AdapterManifest.model_validate(
        {
            "name": "store_pos",
            "cwd": tempfile.gettempdir(),
            "strict_env": True,
            "env_projection": {
                "BASE_URL": "${STORE_POS_BASE_URL}",
                "DB_PASS": {"ref": "STORE_POS_DB_PASS", "secret": True},
            },
            "invoke": {"command": ["echo"]},
        }
    )
    redactor = SecretRedactor()
    p1 = project_adapter_env(
        adapter=web_admin_ad,
        master_env=master_env,
        runtime_context={"ORCH_HUB_URL": "http://127.0.0.1:0", "ORCH_RUN_ID": "r1"},
        host_env=host_env,
        redactor=redactor,
    )
    p2 = project_adapter_env(
        adapter=boson_ad,
        master_env=master_env,
        runtime_context={"ORCH_HUB_URL": "http://127.0.0.1:0", "ORCH_RUN_ID": "r1"},
        host_env=host_env,
        redactor=redactor,
    )
    assert p1.env["BASE_URL"] == "http://localhost/admin"
    assert p2.env["BASE_URL"] == "https://pos.demo.local"
    assert "DB_NAME" not in p1.env
    assert p1.env["ORCH_STRICT_ENV"] == "1"
    assert "web_admin_secret_999" in redactor.redact_string("clean") or redactor.redact_string("err web_admin_secret_999!") == "err ***REDACTED***!"


def test_secret_redactor_masks_keys_values_and_urlencoded():
    r = SecretRedactor()
    r.add_secret("p@ss/w0rd+123")
    assert r.redact_string("url?p=p@ss/w0rd+123") == "url?p=***REDACTED***"
    enc = urllib.parse.quote("p@ss/w0rd+123", safe="")
    assert r.redact_string(f"url?p={enc}") == "url?p=***REDACTED***"
    obj = r.redact_value({"password": "abc", "nested": {"api_token": "xyz", "note": "leak p@ss/w0rd+123"}})
    assert obj["password"] == "***REDACTED***"
    assert obj["nested"]["api_token"] == "***REDACTED***"
    assert obj["nested"]["note"] == "leak ***REDACTED***"


def test_contract_validator_draft_2020_12_and_diffs():
    v = ContractValidator()
    v.register_inline_schema(
        "sj_ready",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["sj_number", "driver_email"],
            "additionalProperties": False,
            "properties": {
                "sj_number": {"type": "string", "minLength": 3},
                "driver_email": {"type": "string", "format": "email"},
            },
        },
    )
    ok = v.validate("sj_ready", {"sj_number": "SJ-001", "driver_email": "a@b.com"})
    assert ok.valid is True
    bad = v.validate("sj_ready", {"sj_number": "X", "driver_email": "not-email", "extra": 1})
    assert bad.valid is False
    assert len(bad.errors) >= 2
    formatted = v.format_errors("sj_ready", bad)
    assert "sj_ready" in formatted


def test_resource_lock_manager_concurrency_and_stale_pid_reclaim():
    locks_dir = _tmp_dir("orch-locks-")
    mgr = ResourceLockManager(locks_dir, {"emulator": ResourceSpec(concurrency=1)})
    h1 = mgr.acquire_one("emulator", "run_1")
    with pytest.raises(RuntimeError, match="Resource lock busy"):
        mgr.acquire_one("emulator", "run_2")
    mgr.release_all([h1])

    # Write stale lock referencing a dead PID
    stale_file = locks_dir / "emulator.slot0.lock"
    stale_file.write_text(
        json.dumps({"resource": "emulator", "slot": 0, "run_id": "dead", "pid": 99999999, "acquired_at": "2020-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    h2 = mgr.acquire_one("emulator", "run_3")
    assert h2.slot == 0
    mgr.release_all([h2])


def test_preflight_zip_env_match_reads_baked_env():
    d = _tmp_dir("orch-zip-")
    apk = d / "app.apk"
    with zipfile.ZipFile(apk, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("assets/flutter_assets/.env", "BASE_URL=http://10.0.2.2:8899/api/\n")
    text = read_text_entry_from_zip(apk, "assets/flutter_assets/.env")
    assert text is not None
    assert "10.0.2.2:8899" in text
    assert read_text_entry_from_zip(apk, "missing.txt") is None


def test_static_validator_missing_producer_self_deadlock_and_ping_pong():
    d = _tmp_dir("orch-val-")
    ws = WorkspaceManifest.model_validate(
        {"workspace": "t", "default_profile": "dev.env", "adapters": {"a": "a.yaml", "b": "b.yaml"}}
    )
    adapters = {
        "a": AdapterManifest.model_validate({"name": "a", "cwd": str(d), "invoke": {"command": ["echo"]}}),
        "b": AdapterManifest.model_validate({"name": "b", "cwd": str(d), "invoke": {"command": ["echo"]}}),
    }

    bad_missing = ScenarioManifest.model_validate(
        {
            "name": "missing",
            "steps": [{"id": "s1", "mode": "sequential", "adapter": "a", "consumes": ["never_emitted"]}],
        }
    )
    res1 = validate_scenario_static(
        workspace=ws, workspace_dir=d, scenario=bad_missing, scenario_dir=d, adapters=adapters, master_env={}
    )
    assert res1.valid is False
    assert any(i.code == "MISSING_PRODUCER" for i in res1.issues)

    bad_self = ScenarioManifest.model_validate(
        {
            "name": "self",
            "steps": [
                {
                    "id": "c1",
                    "mode": "concurrent",
                    "participants": [
                        {"id": "p1", "adapter": "a", "produces": ["e1"], "consumes": ["e1"]},
                        {"id": "p2", "adapter": "b"},
                    ],
                }
            ],
        }
    )
    res2 = validate_scenario_static(
        workspace=ws, workspace_dir=d, scenario=bad_self, scenario_dir=d, adapters=adapters, master_env={}
    )
    assert res2.valid is False
    assert any(i.code == "CIRCULAR_WAIT" for i in res2.issues)

    good_ping_pong = ScenarioManifest.model_validate(
        {
            "name": "pingpong",
            "steps": [
                {
                    "id": "c1",
                    "mode": "concurrent",
                    "participants": [
                        {"id": "p1", "adapter": "a", "produces": ["e1"], "consumes": ["e2"]},
                        {"id": "p2", "adapter": "b", "produces": ["e2"], "consumes": ["e1"]},
                    ],
                }
            ],
        }
    )
    res3 = validate_scenario_static(
        workspace=ws, workspace_dir=d, scenario=good_ping_pong, scenario_dir=d, adapters=adapters, master_env={}
    )
    assert res3.valid is True


def test_process_runner_kills_process_group_on_timeout():
    from baton_orch.core.resource_lock import _is_pid_alive

    d = _tmp_dir("orch-pgid-")
    pid_file = d / "child.pid"
    script = (
        f"import subprocess, sys, time, pathlib; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8'); "
        f"time.sleep(60)"
    )
    res = run_process_in_group(
        command=[sys.executable, "-c", script],
        cwd=d,
        env=dict(os.environ),
        timeout_ms=2000,
    )
    assert res.timed_out is True
    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _is_pid_alive(grandchild_pid), f"Grandchild PID {grandchild_pid} still alive after timeout"


def test_hub_readiness_gate_interpolates_event_payload():
    d = _tmp_dir("orch-ready-")
    target_file = d / "ready_ORD-77.flag"
    redactor = SecretRedactor()
    ledger = RunLedger(d / "ledger", "run_ready", redactor)
    gate = ReadinessGate(
        command=[
            sys.executable,
            "-c",
            "import os, pathlib, sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() and 'ORD-77' in os.environ.get('ORCH_EVENT_PAYLOAD','') else 1)",
            str(d / "ready_${event.order_id}.flag"),
        ],
        interval_ms=80,
        timeout_ms=2000,
    )
    hub = OrchestratorHubServer(
        run_id="run_ready",
        artifacts_root_dir=d / "art",
        validator=ContractValidator(),
        ledger=ledger,
        redactor=redactor,
        auth_token="tok-r",
        readiness_gates={"order_created": ReadinessGateEntry(gate=gate, cwd=str(d), env=dict(os.environ))},
    )
    url = hub.start()
    try:
        def _touch():
            time.sleep(0.25)
            target_file.write_text("ok")

        t = threading.Thread(target=_touch, daemon=True)
        t.start()
        status, body = _post_json(
            f"{url}/runs/run_ready/events",
            {"event": "order_created", "payload": {"order_id": "ORD-77"}, "producer": "p1", "stage_id": "s1"},
            token="tok-r",
        )
        assert status == 200
        assert body["ok"] is True
    finally:
        hub.stop()


def test_hub_hardening_auth_limits_json_artifact_root_and_duplicate_emit():
    d = _tmp_dir("orch-harden-")
    allowed_dir = d / "allowed"
    allowed_dir.mkdir()
    outside = _tmp_dir("orch-outside-") / "secret.txt"
    outside.write_text("no")

    redactor = SecretRedactor()
    ledger = RunLedger(d / "ledger", "run_h", redactor)
    hub = OrchestratorHubServer(
        run_id="run_h",
        artifacts_root_dir=d / "art",
        validator=ContractValidator(),
        ledger=ledger,
        redactor=redactor,
        auth_token="super-tok-123",
        max_body_bytes=1024,
        allowed_artifact_roots=[allowed_dir],
    )
    url = hub.start()
    try:
        s401, _ = _post_json(f"{url}/runs/run_h/events", {"event": "e1", "payload": {}})
        assert s401 == 401

        s400, _ = _post_json(f"{url}/runs/run_h/events", None, token="super-tok-123", raw=b"{bad json")
        assert s400 == 400

        s413, _ = _post_json(
            f"{url}/runs/run_h/events",
            {"event": "e1", "payload": {"blob": "x" * 2048}},
            token="super-tok-123",
        )
        assert s413 == 413

        s403, _ = _post_json(
            f"{url}/runs/run_h/artifacts",
            {"file_path": str(outside), "kind": "log"},
            token="super-tok-123",
        )
        assert s403 == 403

        s200, _ = _post_json(
            f"{url}/runs/run_h/events",
            {"event": "dup_ev", "payload": {"n": 1}, "producer": "p1", "stage_id": "s1"},
            token="super-tok-123",
        )
        assert s200 == 200

        s409, b409 = _post_json(
            f"{url}/runs/run_h/events",
            {"event": "dup_ev", "payload": {"n": 2}, "producer": "p1", "stage_id": "s1"},
            token="super-tok-123",
        )
        assert s409 == 409
        assert b409["fault_class"] == "SCHEMA_VIOLATION"

        s200_ow, _ = _post_json(
            f"{url}/runs/run_h/events",
            {"event": "dup_ev", "payload": {"n": 3}, "producer": "p1", "stage_id": "s1", "allow_overwrite": True},
            token="super-tok-123",
        )
        assert s200_ow == 200
    finally:
        hub.stop()


def test_line_buffered_redaction_masks_split_chunk_secrets():
    d = _tmp_dir("orch-redact-")
    redactor = SecretRedactor()
    redactor.add_secret("UltraSecretValue_42")
    log_path = d / "out.log"
    script = (
        "import sys, time; "
        "sys.stdout.write('prefix UltraSec'); sys.stdout.flush(); time.sleep(0.05); "
        "sys.stdout.write('retValue_42 suffix\\n'); sys.stdout.flush()"
    )
    res = run_process_in_group(
        command=[sys.executable, "-c", script],
        cwd=d,
        env=dict(os.environ),
        timeout_ms=5000,
        stdout_log_path=log_path,
        redactor=redactor,
    )
    assert res.exit_code == 0
    assert "UltraSecretValue_42" not in res.stdout
    assert "***REDACTED***" in res.stdout
    assert "UltraSecretValue_42" not in log_path.read_text(encoding="utf-8")


def test_saga_compensations_use_resolve_env_without_persisting_secrets():
    d = _tmp_dir("orch-saga-")
    out_file = d / "env_check.txt"
    redactor = SecretRedactor()
    ledger = RunLedger(d / "ledger", "run_saga", redactor)
    comps = [
        {
            "id": "c1",
            "run_id": "run_saga",
            "stage_id": "s1",
            "participant": "p1",
            "adapter": "web_admin",
            "resource_type": "row",
            "resource_ref": "R1",
            "command": [
                sys.executable,
                "-c",
                "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.environ.get('DB_PASS',''))",
                str(out_file),
            ],
            "status": "registered",
        }
    ]
    os_min_env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP")
        if k in os.environ
    }
    summary = execute_saga_compensations(
        compensations=comps,
        default_cwd=d,
        base_env={},
        resolve_env=lambda _c: {**os_min_env, "DB_PASS": "ReprojectedSecret!"},
        ledger=ledger,
        redactor=redactor,
    )
    assert summary.succeeded == 1
    assert out_file.read_text(encoding="utf-8") == "ReprojectedSecret!"
    assert "ReprojectedSecret!" not in ledger.ledger_path.read_text(encoding="utf-8")
