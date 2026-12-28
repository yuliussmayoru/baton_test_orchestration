"""Polyglot E2E tests for Python BatonOrch OrchestratorEngine (all 7 scenarios)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

from baton_orch.core import OrchestratorEngine, RunOptions, load_workspace

ROOT = Path(__file__).resolve().parents[2]
MOCK_WS = ROOT / "examples" / "mock-polyglot" / "orchestrator.yaml"
MOCK_SCENARIOS = ROOT / "examples" / "mock-polyglot" / "scenarios"
TWO_FILE_DEMO_TESTS = ROOT / "examples" / "two-file-demo" / "tests"


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def test_e2e_01_sequential_pipeline_redaction_and_lifo_saga(monkeypatch):
    cleanup_log = _tmp_dir("orch-e2e1-") / "cleanup.log"
    monkeypatch.setenv("MOCK_CLEANUP_LOG", str(cleanup_log))
    engine = OrchestratorEngine(load_workspace(MOCK_WS))
    outcome = engine.run(MOCK_SCENARIOS / "01-sequential-pipeline.yaml")
    assert outcome.report["status"] == "passed", outcome.report.get("fault_summary")
    assert outcome.report["fault_class"] == "NONE"
    assert len(outcome.report["events"]) == 3
    assert outcome.html_report_path.exists()

    # Verify LIFO order: store_pos -> mobile_driver -> web_admin
    lines = [ln.strip() for ln in cleanup_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3
    assert lines[0].startswith("store_pos:")
    assert lines[1].startswith("mobile_driver:")
    assert lines[2].startswith("web_admin:")

    # Verify secrets scrubbed from report JSON & HTML
    json_text = outcome.json_report_path.read_text(encoding="utf-8")
    assert "SHOULD_BE_REDACTED_JWT_XYZ987" not in json_text
    assert "***REDACTED***" in json_text


def test_e2e_02_concurrent_bidirectional_barrier(monkeypatch):
    cleanup_log = _tmp_dir("orch-e2e2-") / "cleanup.log"
    monkeypatch.setenv("MOCK_CLEANUP_LOG", str(cleanup_log))
    engine = OrchestratorEngine(load_workspace(MOCK_WS))
    outcome = engine.run(MOCK_SCENARIOS / "02-bidirectional-barrier.yaml")
    assert outcome.report["status"] == "passed", outcome.report.get("fault_summary")
    names = {e["event"] for e in outcome.report["events"]}
    assert {"sj_ready", "cancel_requested", "cancel_approved", "driver_pod_synced", "ro_confirmed"} <= names


def test_e2e_03_schema_violation_fails_fast():
    engine = OrchestratorEngine(load_workspace(MOCK_WS))
    outcome = engine.run(MOCK_SCENARIOS / "03-schema-violation.yaml")
    assert outcome.report["status"] == "failed"
    assert outcome.report["fault_class"] == "SCHEMA_VIOLATION"


def test_e2e_04_producer_crash_early_abort():
    engine = OrchestratorEngine(load_workspace(MOCK_WS))
    t0 = time.monotonic()
    outcome = engine.run(MOCK_SCENARIOS / "04-producer-crash-early-abort.yaml")
    elapsed = time.monotonic() - t0
    assert outcome.report["status"] == "failed"
    assert elapsed < 12.0, f"Expected early abort < 12.0s (barrier is 25s), took {elapsed:.2f}s"


def test_e2e_05_stage_scoped_pre_resume_rollback_and_resume(monkeypatch):
    d = _tmp_dir("orch-e2e5-")
    cleanup_log = d / "cleanup.log"
    fail_marker = d / "fail.flag"
    fail_marker.write_text("fail")
    monkeypatch.setenv("MOCK_CLEANUP_LOG", str(cleanup_log))
    monkeypatch.setenv("MOCK_FAIL_MARKER", str(fail_marker))

    engine = OrchestratorEngine(load_workspace(MOCK_WS))
    first = engine.run(MOCK_SCENARIOS / "05-stage-resume.yaml", RunOptions(keep_data=True))
    assert first.report["status"] == "failed"
    assert first.report["stages"][0]["status"] == "passed"
    assert first.report["stages"][1]["status"] == "passed"
    assert first.report["stages"][2]["status"] == "failed"

    # Remove fail marker and resume from stage 3
    fail_marker.unlink()
    resumed = engine.run(
        MOCK_SCENARIOS / "05-stage-resume.yaml",
        RunOptions(resume_from_run_id=first.report["run_id"], resume_from_stage_id="stage_3_reconcile_flaky"),
    )
    assert resumed.report["status"] == "passed", resumed.report.get("fault_summary")
    assert resumed.report["stages"][0]["status"] == "skipped"
    assert resumed.report["stages"][1]["status"] == "skipped"
    assert resumed.report["stages"][2]["status"] == "passed"
    # Pre-resume rollback + final LIFO cleanup both recorded
    lines = [ln.strip() for ln in cleanup_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(ln.startswith("store_pos:") for ln in lines)
    assert any(ln.startswith("web_admin:") for ln in lines)


def test_e2e_06_post_stage_missing_emit_guard():
    import json as _json

    d = _tmp_dir("orch-e2e6-")
    ad_dir = d / "adapters"
    ad_dir.mkdir()
    (ad_dir / "silent.yaml").write_text(
        f"name: silent\ncwd: {_json.dumps(str(d))}\ninvoke:\n  command: [{_json.dumps(sys.executable)}, '-c', 'print(\"done\")']\n",
        encoding="utf-8",
    )
    (d / "dev.env").write_text("DUMMY=1\n", encoding="utf-8")
    ws_file = d / "orchestrator.yaml"
    ws_file.write_text(
        "version: '1'\nworkspace: silent-test\ndefault_profile: ./dev.env\nadapters:\n  silent: ./adapters/silent.yaml\n",
        encoding="utf-8",
    )
    sc_file = d / "scenario.yaml"
    sc_file.write_text(
        "name: missing-emit\nsteps:\n  - id: s1\n    mode: sequential\n    adapter: silent\n    produces: ['expected_event']\n",
        encoding="utf-8",
    )
    engine = OrchestratorEngine(load_workspace(ws_file))
    outcome = engine.run(sc_file, RunOptions(skip_preflight=True, skip_prepare=True))
    assert outcome.report["status"] == "failed"
    assert outcome.report["fault_class"] == "SCHEMA_VIOLATION"
    assert "without emitting" in (outcome.report.get("fault_summary") or "")


def test_two_file_demo_example_validate_and_run():
    val = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "validate", str(TWO_FILE_DEMO_TESTS)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert val.returncode == 0, f"{val.stdout}\n{val.stderr}"
    run = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "run", str(TWO_FILE_DEMO_TESTS / "test_order_to_pos.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, f"{run.stdout}\n{run.stderr}"
    assert "PASSED" in run.stdout


def test_e2e_10_two_file_zero_flag_config_and_direct_flow():
    ws_dir = _tmp_dir("orch-2file-")
    (ws_dir / "profiles").mkdir()
    (ws_dir / "tests").mkdir()
    (ws_dir / "profiles" / "dev.env").write_text(
        "APP_DB_HOST=127.0.0.1\nAPP_DB_PASS=TopSecretDbPw\n", encoding="utf-8"
    )
    (ws_dir / "step1.py").write_text(
        "import os\n"
        "from baton_orch.sdk import OrchClient\n"
        "assert os.environ['DB_HOST'] == '127.0.0.1'\n"
        "assert os.environ['DB_PASS'] == 'TopSecretDbPw'\n"
        "OrchClient.from_env().emit('sj_ready', {'sj_number': 'SJ-2F-1', 'serials': ['SN-A', 'SN-B'], 'extra': 1})\n",
        encoding="utf-8",
    )
    (ws_dir / "step2.py").write_text(
        "from baton_orch.sdk import OrchClient\n"
        "sj = OrchClient.from_env().get('sj_ready')\n"
        "assert sj['sj_number'] == 'SJ-2F-1'\n",
        encoding="utf-8",
    )
    (ws_dir / "baton.config.py").write_text(
        f"from baton_orch import Config, connect, env\n"
        f"config = Config(\n"
        f"    name='two-file-e2e',\n"
        f"    profile=['./profiles/dev.env', './profiles/dev.env.example'],\n"
        f"    reports_dir='./reports',\n"
        f"    ledger_dir='./.orch/ledger',\n"
        f"    locks_dir='./.orch/locks',\n"
        f"    apps={{\n"
        f"        'a': connect({str(ws_dir)!r}, framework='custom', command=[{sys.executable!r}, 'step1.py'], env={{'DB_*': env.prefix('APP_DB_')}}),\n"
        f"        'b': connect({str(ws_dir)!r}, framework='custom', command=[{sys.executable!r}, 'step2.py'], env={{'DB_*': env.prefix('APP_DB_')}}),\n"
        f"    }},\n"
        f")\n",
        encoding="utf-8",
    )
    test_file = ws_dir / "tests" / "test_handoff.py"
    test_file.write_text(
        "from baton_orch import flow, verify\n"
        "test = flow('two-file-handoff')\n"
        "sj = test.run('a', outputs='sj_ready', schema={'sj_number': str, 'serials': list[str]})\n"
        "def _check(guard, ctx):\n"
        "    exp = ctx.events['sj_ready']\n"
        "    guard.equals('sj_number', exp['sj_number'], 'SJ-2F-1')\n"
        "    guard.set_equals('serials', exp['serials'], ['SN-B', 'SN-A'])\n"
        "test.run('b', after=sj, verify_before=verify.fn(_check))\n",
        encoding="utf-8",
    )
    # Run with ZERO --workspace and ZERO --profile flags!
    proc = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "run", str(test_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "PASSED" in proc.stdout


def test_e2e_07_python_dsl_beginning_condition_pass():
    d = _tmp_dir("orch-e2e7-")
    marker = d / "stage2_ran.txt"
    (d / "dev.env").write_text("DUMMY=1\n", encoding="utf-8")
    (d / "producer.py").write_text(
        "import json\n"
        "from baton_orch.sdk import OrchClient\n"
        "OrchClient.from_env().emit('sj_handoff', {'sj_number': 'SJ-42', 'serials': ['SN-1', 'SN-2']})\n",
        encoding="utf-8",
    )
    (d / "consumer.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    sc_file = d / "scenario_pass.py"
    sc_file.write_text(
        f"from baton_orch.dsl import BeginningCondition, Contract, CustomAdapter, Scenario, Workspace\n"
        f"class SjHandoff(Contract):\n"
        f"    sj_number: str\n"
        f"    serials: list[str]\n"
        f"prod = CustomAdapter(name='prod', cwd={str(d)!r}, invoke_command=[{sys.executable!r}, 'producer.py'])\n"
        f"cons = CustomAdapter(name='cons', cwd={str(d)!r}, invoke_command=[{sys.executable!r}, 'consumer.py'])\n"
        f"ws = Workspace(name='bc-pass', default_profile='./dev.env', adapters=[prod, cons])\n"
        f"scenario = Scenario(name='bc-pass-flow', workspace=ws)\n"
        f"def _verify(guard, ctx):\n"
        f"    exp = ctx.events['sj_handoff']\n"
        f"    guard.equals('sj_number', exp['sj_number'], 'SJ-42')\n"
        f"    guard.set_equals('serials', exp['serials'], ['SN-2', 'SN-1'])\n"
        f"@scenario.stage(id='s1', adapter=prod, produces=[SjHandoff])\n"
        f"def s1(): pass\n"
        f"@scenario.stage(id='s2', adapter=cons, beginning_condition=BeginningCondition(from_contract=SjHandoff, mode='pre_stage', verifier=_verify))\n"
        f"def s2(): pass\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "run", str(sc_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert marker.exists()


def test_e2e_08_beginning_condition_fail_fast_skips_main_and_runs_saga():
    d = _tmp_dir("orch-e2e8-")
    marker = d / "stage2_should_not_run.txt"
    cleanup_log = d / "cleanup.log"
    (d / "dev.env").write_text("DUMMY=1\n", encoding="utf-8")
    (d / "cleanup.py").write_text(
        f"from pathlib import Path\nPath({str(cleanup_log)!r}).write_text('cleaned')\n",
        encoding="utf-8",
    )
    (d / "producer.py").write_text(
        f"import sys\n"
        f"from baton_orch.sdk import OrchClient\n"
        f"c = OrchClient.from_env()\n"
        f"c.register_compensation('order', 'SJ-BAD', [sys.executable, 'cleanup.py'], cwd={str(d)!r})\n"
        f"c.emit('sj_handoff', {{'sj_number': 'SJ-BAD', 'serials': ['SN-1', 'SN-2']}})\n",
        encoding="utf-8",
    )
    (d / "consumer.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('MUST_NOT_RUN')\n",
        encoding="utf-8",
    )
    sc_file = d / "scenario_fail.py"
    sc_file.write_text(
        f"from baton_orch.dsl import BeginningCondition, Contract, CustomAdapter, Scenario, Workspace\n"
        f"class SjHandoff(Contract):\n"
        f"    sj_number: str\n"
        f"    serials: list[str]\n"
        f"prod = CustomAdapter(name='prod', cwd={str(d)!r}, invoke_command=[{sys.executable!r}, 'producer.py'])\n"
        f"cons = CustomAdapter(name='cons', cwd={str(d)!r}, invoke_command=[{sys.executable!r}, 'consumer.py'])\n"
        f"ws = Workspace(name='bc-fail', default_profile='./dev.env', adapters=[prod, cons])\n"
        f"scenario = Scenario(name='bc-fail-flow', workspace=ws)\n"
        f"def _verify(guard, ctx):\n"
        f"    exp = ctx.events['sj_handoff']\n"
        f"    guard.equals('sj_number', exp['sj_number'], 'SJ-OTHER')\n"
        f"    guard.set_equals('serials', exp['serials'], ['SN-1'])\n"
        f"@scenario.stage(id='s1', adapter=prod, produces=[SjHandoff])\n"
        f"def s1(): pass\n"
        f"@scenario.stage(id='s2', adapter=cons, beginning_condition=BeginningCondition(from_contract=SjHandoff, mode='pre_stage', verifier=_verify))\n"
        f"def s2(): pass\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "run", str(sc_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "BEGINNING_CONDITION_FAIL" in (proc.stdout + proc.stderr)
    assert not marker.exists(), "Main Stage 2 MUST be skipped when BeginningCondition fails!"
    assert cleanup_log.read_text(encoding="utf-8") == "cleaned", "LIFO Saga must still run on BC failure!"


def test_e2e_09_in_session_beginning_condition_strict_guard():
    d = _tmp_dir("orch-e2e9-")
    (d / "dev.env").write_text("DUMMY=1\n", encoding="utf-8")
    (d / "producer.py").write_text(
        "from baton_orch.sdk import OrchClient\n"
        "OrchClient.from_env().emit('sj_handoff', {'sj_number': 'SJ-9'})\n",
        encoding="utf-8",
    )
    (d / "consumer_silent.py").write_text("print('forgot to verify')\n", encoding="utf-8")
    sc_file = d / "scenario_strict.py"
    sc_file.write_text(
        f"from baton_orch.dsl import BeginningCondition, Contract, CustomAdapter, Scenario, Workspace\n"
        f"class SjHandoff(Contract):\n"
        f"    sj_number: str\n"
        f"prod = CustomAdapter(name='prod', cwd={str(d)!r}, invoke_command=[{sys.executable!r}, 'producer.py'])\n"
        f"cons = CustomAdapter(name='cons', cwd={str(d)!r}, invoke_command=[{sys.executable!r}, 'consumer_silent.py'])\n"
        f"ws = Workspace(name='bc-strict', default_profile='./dev.env', adapters=[prod, cons])\n"
        f"scenario = Scenario(name='bc-strict-flow', workspace=ws)\n"
        f"@scenario.stage(id='s1', adapter=prod, produces=[SjHandoff])\n"
        f"def s1(): pass\n"
        f"@scenario.stage(id='s2', adapter=cons, beginning_condition=BeginningCondition(from_contract=SjHandoff, mode='in_session', strict=True))\n"
        f"def s2(): pass\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "run", str(sc_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "BEGINNING_CONDITION_FAIL" in (proc.stdout + proc.stderr)
    assert "without reporting required in-session" in (proc.stdout + proc.stderr)
