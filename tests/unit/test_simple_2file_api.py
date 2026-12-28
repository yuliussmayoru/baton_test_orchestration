"""Unit tests for the simplified 2-file BatonOrch API (connect, env.prefix, flow, verify, init)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Literal, Optional

from baton_orch import env, flow, record, step, verify
from baton_orch.core import ContractValidator
from baton_orch.dsl import (
    compile_shorthand_schema,
    detect_framework,
    expand_env_map,
    find_config_upward,
    parse_duration_ms,
)

ROOT = Path(__file__).resolve().parents[2]


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def test_detect_framework_playwright_appium_and_katalon():
    # 1. Playwright BDD with batonqaReporter.ts
    pw_dir = _tmp_dir("det-pw-")
    (pw_dir / "playwright.config.ts").write_text("export default {};", encoding="utf-8")
    (pw_dir / "package.json").write_text(
        '{"devDependencies": {"@playwright/test": "^1.50.0", "playwright-bdd": "^8.0.0"}}',
        encoding="utf-8",
    )
    (pw_dir / "core" / "orch").mkdir(parents=True)
    (pw_dir / "core" / "orch" / "batonqaReporter.ts").write_text("export default class {}", encoding="utf-8")
    det_pw = detect_framework(pw_dir)
    assert det_pw.framework == "playwright"
    assert det_pw.bdd is True
    assert det_pw.baton_orch_reporter == "./core/orch/batonqaReporter.ts"

    # 2. Appium Behave
    ap_dir = _tmp_dir("det-ap-")
    (ap_dir / "behave.ini").write_text("[behave]\n", encoding="utf-8")
    (ap_dir / ".venv" / "bin").mkdir(parents=True)
    (ap_dir / ".venv" / "bin" / "behave").write_text("#!/bin/sh\n", encoding="utf-8")
    det_ap = detect_framework(ap_dir)
    assert det_ap.framework == "appium"
    assert det_ap.runner == "behave"
    assert det_ap.bdd is True

    # 3. Katalon Studio
    kt_dir = _tmp_dir("det-kt-")
    (kt_dir / "Demo.prj").write_text("<Project/>", encoding="utf-8")
    (kt_dir / "Test Suites").mkdir()
    det_kt = detect_framework(kt_dir)
    assert det_kt.framework == "katalon"
    assert det_kt.katalon_project is not None and det_kt.katalon_project.endswith("Demo.prj")


def test_env_prefix_expands_keys_and_auto_flags_secrets():
    master = {
        "ERP_DB_HOST": "127.0.0.1",
        "ERP_DB_PORT": "3306",
        "ERP_DB_NAME": "demo_erp_dev",
        "ERP_DB_USER": "qa",
        "ERP_DB_PASS": "SuperSecret123",
        "ERP_DB_API_TOKEN": "tok_xyz",
        "OTHER_KEY": "ignored",
    }
    expanded = expand_env_map(
        {
            "BASE_URL": env("OTHER_KEY"),
            "DB_*": env.prefix("ERP_DB_"),
        },
        master,
    )
    assert set(expanded.keys()) == {"BASE_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASS", "DB_API_TOKEN"}
    assert expanded["DB_HOST"].secret is False  # type: ignore[union-attr]
    assert expanded["DB_PASS"].secret is True  # type: ignore[union-attr]
    assert expanded["DB_API_TOKEN"].secret is True  # type: ignore[union-attr]


def test_parse_duration_ms_and_shorthand_schema_draft_2020_12():
    assert parse_duration_ms("500ms") == 500
    assert parse_duration_ms("90s") == 90_000
    assert parse_duration_ms("7m") == 420_000
    assert parse_duration_ms("1h") == 3_600_000
    assert parse_duration_ms(1234) == 1234

    schema = compile_shorthand_schema(
        {
            "sj_number": str,
            "customer_id": int,
            "serials": list[str],
            "status": Literal["UPDATED", "CREATED"],
            "ok": True,
            "note": Optional[str],
        },
        strict=False,
    )
    validator = ContractValidator()
    validator.register_inline_schema("ev", schema)
    # Valid with extra metadata field (practical default)
    assert validator.validate(
        "ev",
        {"sj_number": "SJ-1", "customer_id": 3, "serials": ["SN-1"], "status": "UPDATED", "ok": True, "extra": 99},
    ).valid
    # Invalid constant or missing required field
    assert not validator.validate(
        "ev",
        {"sj_number": "SJ-1", "customer_id": 3, "serials": ["SN-1"], "status": "BAD", "ok": True},
    ).valid
    assert not validator.validate(
        "ev",
        {"sj_number": "SJ-1", "customer_id": 3, "serials": ["SN-1"], "status": "UPDATED", "ok": False},
    ).valid

    strict_schema = compile_shorthand_schema({"id": str}, strict=True)
    validator.register_inline_schema("strict_ev", strict_schema)
    assert not validator.validate("strict_ev", {"id": "1", "extra": 2}).valid


def test_flow_wiring_and_find_config_upward():
    ws_dir = _tmp_dir("flow-up-")
    (ws_dir / "baton.config.py").write_text("# cfg\n", encoding="utf-8")
    nested = ws_dir / "tests" / "sub"
    nested.mkdir(parents=True)
    tfile = nested / "test_one.py"
    tfile.write_text("# test\n", encoding="utf-8")
    assert find_config_upward(tfile) == (ws_dir / "baton.config.py").resolve()

    t = flow("direct-demo", lock="driver_1", timeout="12m", video=record(headed=True))
    sj = t.run("web_admin", "@orch-s1", project="ui-chromium", outputs="sj_ready", schema={"sj_number": str}, timeout="2m")
    ret = t.run(
        "mobile_driver",
        "@orch-s2",
        after=sj,
        verify_before=verify.command(".venv/bin/python -m core.orch.verify_sj_beginning_condition"),
        outputs="retur_done",
        timeout="5m",
    )
    t.parallel(
        step("store_pos", "@orch-p1", project="api", after=ret, outputs="ro_done"),
        step("web_admin", "@orch-p2", project="api", consumes="ro_done"),
        timeout="3m",
    )

    compiled = t.compile(adapter_frameworks={"web_admin": "playwright", "mobile_driver": "appium", "store_pos": "playwright"})
    assert compiled.scenario.timeout_ms == 720_000
    assert compiled.scenario.locks == ["driver_1"]
    assert "sj_ready" in compiled.inline_schemas
    s1, s2, s3 = compiled.scenario.steps
    assert s1.mode == "sequential" and "--project=ui-chromium" in s1.args and "--grep" in s1.args
    assert s2.mode == "sequential" and "--tags=@orch-s2" in s2.args
    assert s2.consumes == ["sj_ready"]
    assert s2.beginning_condition is not None and s2.beginning_condition.mode == "pre_stage"
    assert s3.mode == "concurrent" and len(s3.participants) == 2


def test_cli_init_scaffolds_2file_workspace():
    out = _tmp_dir("cli-init-")
    pw_repo = _tmp_dir("init-pw-")
    (pw_repo / "playwright.config.ts").write_text("export default {};", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "init", str(pw_repo), "--dir", str(out), "--name", "demo-ws"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cfg = (out / "baton.config.py").read_text(encoding="utf-8")
    assert cfg.find("auto-detected: playwright") >= 0
    assert (out / "profiles" / "dev.env.example").exists()
    assert (out / "tests" / "test_example.py").exists()


def test_cli_version_and_sdk_init():
    ver = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "--version"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver.returncode == 0
    assert ver.stdout.strip().startswith("baton-orch ")

    sdk_out = _tmp_dir("cli-sdk-")
    ts = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "sdk", "init", "typescript", "--out", str(sdk_out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ts.returncode == 0, ts.stderr
    assert (sdk_out / "index.ts").exists()

    gr = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", "sdk", "init", "groovy", "--out", str(sdk_out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gr.returncode == 0, gr.stderr
    assert (sdk_out / "OrchClient.groovy").exists()
