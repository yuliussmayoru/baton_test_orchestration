"""Unit tests for BatonOrch Python DSL, Easy Adapter Presets & BeginningConditionGuard."""

from __future__ import annotations

import json
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from baton_orch.core import (
    ContractValidator,
    OrchestratorHubServer,
    RunLedger,
    SecretRedactor,
    write_run_reports,
)
from baton_orch.dsl import (
    AppiumAdapter,
    BeginningCondition,
    Contract,
    Env,
    KatalonAdapter,
    PlaywrightAdapter,
    Recording,
    Scenario,
    Workspace,
    event_name_from_class,
)
from baton_orch.sdk import BeginningConditionError, BeginningConditionGuard


class OrderDispatched(Contract):
    order_no: str
    customer_id: int
    serials: list[str]


def test_contract_event_name_and_draft_2020_12_schema():
    assert event_name_from_class(OrderDispatched) == "order_dispatched"
    assert OrderDispatched.event_name() == "order_dispatched"

    class CustomNamed(Contract):
        __event_name__ = "custom_ev"
        ok: bool

    assert CustomNamed.event_name() == "custom_ev"

    validator = ContractValidator()
    validator.register_inline_schema("order_dispatched", OrderDispatched.to_json_schema())
    assert validator.validate(
        "order_dispatched",
        {"order_no": "ORD-1", "customer_id": 10, "serials": ["SN-1", "SN-2"]},
    ).valid
    bad = validator.validate(
        "order_dispatched",
        {"order_no": "ORD-1", "customer_id": "bad", "extra_field": 1},
    )
    assert not bad.valid


def test_adapter_presets_compile_valid_manifests():
    base = Path(tempfile.gettempdir())
    pw = PlaywrightAdapter(
        name="web",
        cwd=str(base / "web"),
        bdd=True,
        block_prod_env=["DB_NAME"],
        env={"BASE_URL": Env("APP_URL"), "DB_PASS": Env("DB_PASS", secret=True)},
    )
    pw_m = pw.to_manifest()
    assert pw_m.framework == "playwright"
    assert pw_m.prepare is not None and pw_m.prepare.command == ["npx", "bddgen"]
    assert pw_m.invoke.command[:4] == ["npx", "playwright", "test", "--workers=1"]
    assert any(p.type == "assert_not_matches" for p in pw_m.preflight)
    assert pw_m.env_projection["ORCH_DEFER_CLEANUP"] == "1"

    ap = AppiumAdapter(
        name="mob",
        cwd=str(base / "mob"),
        runner="behave",
        apk=Env("APK_PATH"),
        expected_apk_base_url=Env("APK_URL", default="http://10.0.2.2:8899"),
        appium_url=Env("APPIUM_URL"),
        block_prod_env=["DB_NAME"],
    )
    ap_m = ap.to_manifest()
    assert ap_m.framework == "appium"
    pf_types = {p.type for p in ap_m.preflight}
    assert {"assert_not_matches", "file_exists", "zip_env_match", "http"} <= pf_types

    kt = KatalonAdapter(name="kat", cwd=str(base / "kat"), project_path=str(base / "kat" / "proj.prj"))
    kt_m = kt.to_manifest()
    assert kt_m.framework == "katalon"
    assert "-runMode=console" in kt_m.invoke.command


def test_scenario_decorator_compiles_beginning_condition_and_consumes():
    base = Path(tempfile.gettempdir())
    web = PlaywrightAdapter(name="web", cwd=str(base / "web"))
    mob = AppiumAdapter(name="mob", cwd=str(base / "mob"))
    ws = Workspace(name="demo", default_profile="./dev.env", adapters=[web, mob], locks={"dev": 1})
    sc = Scenario(name="demo-flow", workspace=ws, locks=["dev"], recording=Recording(enabled=True))

    @sc.stage(id="s1", adapter=web, target="@orch-s1", produces=[OrderDispatched])
    def s1():
        """Produce order."""

    @sc.stage(
        id="s2",
        adapter=mob,
        target="@orch-s2",
        beginning_condition=BeginningCondition(
            from_contract=OrderDispatched,
            mode="pre_stage",
            verify_command=[".venv/bin/python", "-m", "verify"],
        ),
    )
    def s2():
        """Consume & verify."""

    compiled = sc.compile()
    assert "order_dispatched" in compiled.inline_schemas
    assert len(compiled.scenario.steps) == 2
    s2_spec = compiled.scenario.steps[1]
    assert s2_spec.mode == "sequential"
    assert "order_dispatched" in s2_spec.consumes
    assert s2_spec.beginning_condition is not None
    assert s2_spec.beginning_condition.mode == "pre_stage"
    assert s2_spec.beginning_condition.from_events == ["order_dispatched"]


def test_beginning_condition_guard_matchers_and_error():
    reports: list[dict] = []
    guard = BeginningConditionGuard(
        source_event="order_dispatched",
        payload={"order_no": "ORD-1"},
        mode="pre_stage",
        reporter=reports.append,
    )
    guard.equals("order_no", "ORD-1", "ORD-1")
    guard.not_empty("token", "abc")
    guard.count_equals("items", 2, ["A", "B"])
    guard.contains("items", "A", ["A", "B"])
    guard.set_equals("serials", ["SN-2", "SN-1"], ["SN-1", "SN-2"])
    guard.subset_of("required", ["SN-1"], ["SN-1", "SN-2"])
    rep = guard.verify_or_raise()
    assert rep["passed"] is True
    assert len(reports) == 1

    bad_guard = BeginningConditionGuard(
        source_event="order_dispatched",
        payload={"order_no": "ORD-1"},
        mode="pre_stage",
        reporter=reports.append,
    )
    bad_guard.equals("driver_id", 7, 9)
    bad_guard.set_equals("serials", ["SN-1", "SN-2"], ["SN-1", "SN-9"])
    with pytest.raises(BeginningConditionError) as exc_info:
        bad_guard.verify_or_raise()
    assert exc_info.value.fault_class == "BEGINNING_CONDITION_FAIL"
    assert "driver_id" in str(exc_info.value)
    assert "missing=['SN-2']" in str(exc_info.value)
    assert reports[-1]["passed"] is False


def test_hub_beginning_conditions_endpoint_ledger_and_html_report():
    root = Path(tempfile.mkdtemp(prefix="orch-bc-"))
    redactor = SecretRedactor()
    redactor.add_secret("SecretDriverToken_42")
    ledger = RunLedger(root / "ledger", "run_bc", redactor)
    hub = OrchestratorHubServer(
        run_id="run_bc",
        artifacts_root_dir=root / "art",
        validator=ContractValidator(),
        ledger=ledger,
        redactor=redactor,
        auth_token="tok-bc",
    )
    url = hub.start()
    try:
        def _post(payload: dict, tok: str | None) -> int:
            headers = {"Content-Type": "application/json"}
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            req = urllib.request.Request(
                f"{url}/runs/run_bc/beginning-conditions",
                data=json.dumps(payload).encode(),
                method="POST",
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        assert _post({"source_event": "sj_ready", "passed": True}, None) == 401
        assert (
            _post(
                {
                    "stage_id": "s2",
                    "participant": "s2",
                    "source_event": "sj_ready",
                    "mode": "pre_stage",
                    "passed": False,
                    "checks": [
                        {
                            "field": "sj_number",
                            "operator": "equals",
                            "expected": "SJ-1",
                            "actual": "SecretDriverToken_42",
                            "passed": False,
                        }
                    ],
                },
                "tok-bc",
            )
            == 201
        )
    finally:
        hub.stop()

    loaded = RunLedger.load(root / "ledger", "run_bc")
    assert len(loaded.beginning_conditions) == 1
    saved = loaded.beginning_conditions[0]
    assert saved["passed"] is False
    assert saved["checks"][0]["actual"] == "***REDACTED***"

    paths = write_run_reports(
        root / "report",
        {
            "run_id": "run_bc",
            "scenario_name": "bc-demo",
            "scenario_path": str(root),
            "workspace_path": str(root),
            "profile_path": str(root),
            "status": "failed",
            "fault_class": "BEGINNING_CONDITION_FAIL",
            "fault_summary": "sj_number mismatch",
            "started_at": "2026-12-28T01:00:00Z",
            "ended_at": "2026-12-28T01:00:02Z",
            "duration_ms": 2000,
            "preflight": [],
            "stages": [],
            "events": [],
            "traces": [],
            "bdd_steps": [],
            "beginning_conditions": loaded.beginning_conditions,
            "artifacts": [],
            "compensations": [],
            "timeline": [],
        },
        redactor,
    )
    html = paths["html_path"].read_text(encoding="utf-8")
    assert "Beginning Condition Verification Gates" in html
    assert "BEGINNING_CONDITION_FAIL" in html
    assert "sj_number" in html
    assert "SecretDriverToken_42" not in html
