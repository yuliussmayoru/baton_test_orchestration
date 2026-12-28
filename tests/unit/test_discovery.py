"""Unit tests for BatonOrch pure-text test discovery (Playwright, Appium, Katalon)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from baton_orch.core import (
    AdapterManifest,
    WorkspaceManifest,
    discover_adapter_test_cases,
    extract_step_target_ref,
    validate_scenario_static,
)
from baton_orch.core.schemas import ScenarioManifest


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def test_discovery_scans_playwright_appium_and_katalon():
    root = _tmp_dir("orch-disc-")

    # Playwright (.feature + .spec.ts)
    pw_dir = root / "pw"
    (pw_dir / "flows").mkdir(parents=True)
    (pw_dir / "flows" / "dispatch.feature").write_text(
        "# language: id\nFitur: Dispatch\n  @orch @orch-j1-dispatch @orch-produces:sj_ready\n  Skenario: Kirim SJ\n    Dengan ready\n",
        encoding="utf-8",
    )
    (pw_dir / "tests").mkdir(parents=True)
    (pw_dir / "tests" / "check.spec.ts").write_text(
        "test('verify @orch @orch-j1-verify @orch-consumes:ro_confirmed', async () => {});\n",
        encoding="utf-8",
    )
    pw_adapter = AdapterManifest.model_validate({"name": "pw", "framework": "playwright", "cwd": str(pw_dir), "invoke": {"command": ["echo"]}})
    pw_found = discover_adapter_test_cases(pw_adapter)
    pw_refs = {x.ref for x in pw_found}
    assert "@orch-j1-dispatch" in pw_refs
    assert "@orch-j1-verify" in pw_refs
    dispatch = next(x for x in pw_found if x.ref == "@orch-j1-dispatch")
    assert dispatch.produces == ["sj_ready"]

    # Appium (.feature + test_*.py)
    ap_dir = root / "ap"
    (ap_dir / "features").mkdir(parents=True)
    (ap_dir / "features" / "pod.feature").write_text(
        "@orch @orch-j1-pod @orch-consumes:sj_ready @orch-produces:driver_pod_synced\nScenario: Upload POD\n  Given sj\n",
        encoding="utf-8",
    )
    ap_adapter = AdapterManifest.model_validate({"name": "ap", "framework": "appium", "cwd": str(ap_dir), "invoke": {"command": ["echo"]}})
    ap_found = discover_adapter_test_cases(ap_adapter)
    assert any(x.ref == "@orch-j1-pod" and x.consumes == ["sj_ready"] and x.produces == ["driver_pod_synced"] for x in ap_found)

    # Katalon Test Suite XML
    kt_dir = root / "kt"
    (kt_dir / "Test Suites" / "orch" / "j1").mkdir(parents=True)
    (kt_dir / "Test Suites" / "orch" / "j1" / "pod.ts").write_text(
        "<TestSuiteEntity><name>POD</name><description>@orch-consumes:sj_ready @orch-produces:driver_pod_synced</description></TestSuiteEntity>\n",
        encoding="utf-8",
    )
    kt_adapter = AdapterManifest.model_validate({"name": "kt", "framework": "katalon", "cwd": str(kt_dir), "invoke": {"command": ["echo"]}})
    kt_found = discover_adapter_test_cases(kt_adapter)
    assert any(x.kind == "suite" and x.ref == "Test Suites/orch/j1/pod" and x.consumes == ["sj_ready"] for x in kt_found)


def test_extract_step_target_ref_parses_all_three_frameworks():
    t1 = extract_step_target_ref("playwright", ["--grep", "@orch-j1-dispatch"])
    assert t1 and t1.kind == "tag" and t1.ref == "@orch-j1-dispatch"
    t2 = extract_step_target_ref("appium", ["--tags=@orch-j1-pod"])
    assert t2 and t2.kind == "tag" and t2.ref == "@orch-j1-pod"
    t3 = extract_step_target_ref("katalon", ["-testSuitePath=Test Suites/orch/j1/pod"])
    assert t3 and t3.kind == "suite" and t3.ref == "Test Suites/orch/j1/pod"


def test_validate_scenario_static_warning_vs_strict_discovery():
    d = _tmp_dir("orch-strict-")
    (d / "flows").mkdir()
    ws = WorkspaceManifest.model_validate({"workspace": "t", "default_profile": "dev.env", "adapters": {"pw": "pw.yaml"}})
    adapters = {
        "pw": AdapterManifest.model_validate({"name": "pw", "framework": "playwright", "cwd": str(d), "invoke": {"command": ["echo"]}})
    }
    scenario = ScenarioManifest.model_validate(
        {
            "name": "missing-tag",
            "steps": [{"id": "s1", "mode": "sequential", "adapter": "pw", "args": ["--grep", "@orch-does-not-exist"]}],
        }
    )
    warn_res = validate_scenario_static(
        workspace=ws, workspace_dir=d, scenario=scenario, scenario_dir=d, adapters=adapters, master_env={}, strict_discovery=False
    )
    assert warn_res.valid is True
    assert any(i.level == "warning" and i.code == "TARGET_TEST_NOT_FOUND" for i in warn_res.issues)

    err_res = validate_scenario_static(
        workspace=ws, workspace_dir=d, scenario=scenario, scenario_dir=d, adapters=adapters, master_env={}, strict_discovery=True
    )
    assert err_res.valid is False
    assert any(i.level == "error" and i.code == "TARGET_TEST_NOT_FOUND" for i in err_res.issues)
