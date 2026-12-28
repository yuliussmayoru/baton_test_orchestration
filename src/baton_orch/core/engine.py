"""Main BatonOrch OrchestratorEngine (validation, locks, preflight, Hub, stages, video, Saga)."""

from __future__ import annotations

import concurrent.futures
import os
import secrets
import signal
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from baton_orch.core.auth import build_server_ssl_context
from baton_orch.core.contract_validator import ContractValidator
from baton_orch.core.discovery import DiscoveredTestCase
from baton_orch.core.env_projector import interpolate_template, load_master_profile, project_adapter_env
from baton_orch.core.hub_server import OrchestratorHubServer, ReadinessGateEntry
from baton_orch.core.ledger import RunLedger
from baton_orch.core.process_runner import RunProcessResult, run_process_in_group
from baton_orch.core.reporter import write_run_reports
from baton_orch.core.resource_lock import LockHandle, ResourceLockManager
from baton_orch.core.saga import SagaExecutionSummary, execute_saga_compensations
from baton_orch.core.schemas import (
    AdapterManifest,
    ConcurrentStep,
    ScenarioManifest,
    SequentialStep,
    WorkspaceManifest,
    load_yaml_file,
)
from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.transport import create_adapter_transport
from baton_orch.core.types import FaultClass, to_clean_dict
from baton_orch.core.validator import StaticValidationReport, validate_scenario_static
from baton_orch.core.video_composer import compose_unified_video
from baton_orch.sdk.beginning_condition import BeginningConditionError, BeginningConditionGuard


@dataclass
class LoadedWorkspace:
    workspace_path: Path
    workspace_dir: Path
    workspace: WorkspaceManifest
    profile_path: Path
    master_env: Dict[str, str]
    adapters: Dict[str, AdapterManifest]
    reports_dir: Path
    ledger_dir: Path
    locks_dir: Path


@dataclass
class RunOptions:
    keep_data: bool = False
    skip_preflight: bool = False
    skip_prepare: bool = False
    strict_discovery: bool = True
    headed: Optional[bool] = None
    record_video: Optional[bool] = None
    resume_from_run_id: Optional[str] = None
    resume_from_stage_id: Optional[str] = None


@dataclass
class RunOutcome:
    report: Dict[str, Any]
    json_report_path: Path
    html_report_path: Path


def generate_run_id() -> str:
    now = datetime.now()
    return f"run_{now.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"


def _resolve_profile_path(ws_dir: Path, default_profile: str, profile_override: Optional[str]) -> Path:
    raw = profile_override or default_profile
    p = Path(raw)
    if p.is_absolute():
        return p
    if profile_override and p.resolve().exists():
        return p.resolve()
    return (ws_dir / raw).resolve()


def load_workspace(
    workspace_file_path: str | Path, profile_override: Optional[str] = None
) -> LoadedWorkspace:
    abs_ws = Path(workspace_file_path).resolve()
    ws_dir = abs_ws.parent
    if abs_ws.suffix == ".py":
        from baton_orch.dsl.flow import Config
        from baton_orch.dsl.scenario import load_python_workspace

        py_ws = load_python_workspace(abs_ws)
        if isinstance(py_ws, Config):
            return py_ws.build_loaded_workspace(profile_override=profile_override)
        workspace = py_ws.to_manifest()
        profile_path = _resolve_profile_path(ws_dir, workspace.default_profile, profile_override)
        master_env = load_master_profile(profile_path)
        adapters: Dict[str, AdapterManifest] = {}
        for name, loaded in py_ws.to_adapter_manifests().items():
            if loaded.remote is not None:
                adapters[name] = loaded
            else:
                cwd_path = Path(loaded.cwd)
                resolved_cwd = cwd_path if cwd_path.is_absolute() else (ws_dir / cwd_path).resolve()
                adapters[name] = loaded.model_copy(update={"cwd": str(resolved_cwd)})
    else:
        workspace = load_yaml_file(abs_ws, WorkspaceManifest)
        profile_path = _resolve_profile_path(ws_dir, workspace.default_profile, profile_override)
        master_env = load_master_profile(profile_path)

        adapters = {}
        for name, rel_adapter in workspace.adapters.items():
            abs_adapter = (ws_dir / rel_adapter).resolve()
            loaded = load_yaml_file(abs_adapter, AdapterManifest)
            if loaded.remote is not None:
                adapters[name] = loaded
            else:
                cwd_path = Path(loaded.cwd)
                resolved_cwd = cwd_path if cwd_path.is_absolute() else (abs_adapter.parent / cwd_path).resolve()
                adapters[name] = loaded.model_copy(update={"cwd": str(resolved_cwd)})

    return LoadedWorkspace(
        workspace_path=abs_ws,
        workspace_dir=ws_dir,
        workspace=workspace,
        profile_path=profile_path,
        master_env=master_env,
        adapters=adapters,
        reports_dir=(ws_dir / workspace.reports_dir).resolve(),
        ledger_dir=(ws_dir / workspace.ledger_dir).resolve(),
        locks_dir=(ws_dir / workspace.locks_dir).resolve(),
    )


def _load_scenario_source(
    scenario_path: str | Path,
    adapter_frameworks: Optional[Dict[str, str]] = None,
) -> Tuple[ScenarioManifest, Path, Dict[str, Dict[str, Any]], Dict[str, Callable[..., Any]]]:
    abs_scenario = Path(scenario_path).resolve()
    if abs_scenario.suffix == ".py":
        from baton_orch.dsl.scenario import load_python_scenario

        compiled = load_python_scenario(abs_scenario, adapter_frameworks=adapter_frameworks)
        return compiled.scenario, abs_scenario, compiled.inline_schemas, compiled.inline_verifiers
    return load_yaml_file(abs_scenario, ScenarioManifest), abs_scenario, {}, {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _collect_scenario_adapters(scenario: ScenarioManifest) -> List[str]:
    names: List[str] = []
    for step in scenario.steps:
        if isinstance(step, SequentialStep):
            if step.adapter not in names:
                names.append(step.adapter)
        else:
            for p in step.participants:
                if p.adapter not in names:
                    names.append(p.adapter)
    return names


def _classify_output_fault(output: str) -> FaultClass:
    if "BEGINNING_CONDITION_FAIL" in output:
        return "BEGINNING_CONDITION_FAIL"
    if "SCHEMA_VIOLATION" in output:
        return "SCHEMA_VIOLATION"
    if "PRODUCER_CRASHED" in output:
        return "PRODUCER_CRASHED"
    if "BARRIER_TIMEOUT" in output:
        return "BARRIER_TIMEOUT"
    if "READINESS_TIMEOUT" in output:
        return "READINESS_TIMEOUT"
    return "TEST_ASSERTION_FAIL"


def _tail_lines(text: str, max_lines: int = 6) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[-max_lines:])


class OrchestratorEngine:
    def __init__(self, ws: LoadedWorkspace) -> None:
        self.ws = ws

    def _adapter_frameworks(self) -> Dict[str, str]:
        return {name: (ad.framework or "custom") for name, ad in self.ws.adapters.items()}

    def validate_scenario(
        self,
        scenario_path: str | Path,
        *,
        preloaded_events: Optional[Iterable[str]] = None,
        strict_discovery: bool = False,
    ) -> Tuple[ScenarioManifest, Path, StaticValidationReport]:
        scenario, abs_scenario, inline_schemas, _ = _load_scenario_source(
            scenario_path, adapter_frameworks=self._adapter_frameworks()
        )
        validation = validate_scenario_static(
            workspace=self.ws.workspace,
            workspace_dir=self.ws.workspace_dir,
            scenario=scenario,
            scenario_dir=abs_scenario.parent,
            adapters=self.ws.adapters,
            master_env=self.ws.master_env,
            preloaded_events=preloaded_events,
            inline_schemas=inline_schemas,
            strict_discovery=strict_discovery,
        )
        return scenario, abs_scenario, validation

    def _get_transport(self, adapter: AdapterManifest, redactor: Optional[SecretRedactor] = None):
        return create_adapter_transport(adapter, master_env=self.ws.master_env, redactor=redactor)

    def scan_adapters(self, adapter_filter: Optional[str] = None) -> List[DiscoveredTestCase]:
        results: List[DiscoveredTestCase] = []
        for name, adapter in self.ws.adapters.items():
            if adapter_filter and name != adapter_filter:
                continue
            if adapter.remote is None and not Path(adapter.cwd).exists():
                continue
            transport = self._get_transport(adapter)
            results.extend(transport.discover())
        return results

    def doctor(self, scenario_path: Optional[str | Path] = None) -> Dict[str, Any]:
        redactor = SecretRedactor()
        redactor.add_env_map(self.ws.master_env)
        validation: Optional[StaticValidationReport] = None

        if scenario_path:
            scenario, _, validation = self.validate_scenario(scenario_path)
            target_adapters = _collect_scenario_adapters(scenario)
        else:
            target_adapters = list(self.ws.adapters.keys())

        preflights: List[Dict[str, Any]] = []
        for adapter_name in target_adapters:
            adapter = self.ws.adapters.get(adapter_name)
            if adapter is None:
                continue
            proj = project_adapter_env(
                adapter=adapter,
                master_env=self.ws.master_env,
                runtime_context={
                    "ORCH_HUB_URL": "http://127.0.0.1:0",
                    "ORCH_RUN_ID": "doctor",
                    "ORCH_STAGE_ID": "doctor",
                    "ORCH_PARTICIPANT": adapter_name,
                    "ORCH_ARTIFACT_DIR": str(self.ws.reports_dir / "_doctor"),
                },
                redactor=redactor,
            )
            if proj.missing_keys:
                preflights.append(
                    {
                        "adapter": adapter_name,
                        "name": "env_projection_complete",
                        "ok": False,
                        "message": f"Missing master env keys: {', '.join(proj.missing_keys)}",
                        "duration_ms": 0,
                    }
                )
                continue
            transport = self._get_transport(adapter, redactor)
            for res in transport.run_preflights(
                master_env=self.ws.master_env,
                projected_env=proj.env,
                redactor=redactor,
            ):
                preflights.append(to_clean_dict(res))

        ok = (validation.valid if validation is not None else True) and all(p["ok"] for p in preflights)
        return {"ok": ok, "validation": validation, "preflights": preflights}

    def cleanup_run(self, target_run_id: str) -> SagaExecutionSummary:
        redactor = SecretRedactor()
        redactor.add_env_map(self.ws.master_env)
        prev = RunLedger.load(self.ws.ledger_dir, target_run_id)
        ledger = RunLedger(self.ws.ledger_dir, target_run_id, redactor)
        cleanup_art_dir = self.ws.reports_dir / target_run_id / "artifacts"
        return execute_saga_compensations(
            compensations=prev.compensations,
            default_cwd=self.ws.workspace_dir,
            base_env=dict(os.environ),
            resolve_env=self._build_saga_env_resolver(target_run_id, cleanup_art_dir, redactor),
            execute_command=self._build_saga_executor(redactor),
            ledger=ledger,
            redactor=redactor,
        )

    def _build_saga_executor(
        self, redactor: SecretRedactor
    ) -> Callable[[Dict[str, Any], Dict[str, str], int], RunProcessResult]:
        def _exec(comp: Dict[str, Any], env: Dict[str, str], timeout_ms: int) -> RunProcessResult:
            adapter = self.ws.adapters.get(str(comp.get("adapter") or ""))
            if adapter is not None and adapter.remote is not None:
                transport = self._get_transport(adapter, redactor)
                return transport.run_job(
                    action="compensate",
                    command=list(comp["command"]),
                    cwd=comp.get("cwd"),
                    env=env,
                    timeout_ms=timeout_ms,
                    redactor=redactor,
                )
            cwd = comp.get("cwd") or (adapter.cwd if adapter is not None else str(self.ws.workspace_dir))
            return run_process_in_group(
                command=list(comp["command"]),
                cwd=cwd,
                env=env,
                timeout_ms=timeout_ms,
                redactor=redactor,
            )

        return _exec

    def _build_saga_env_resolver(
        self, run_id: str, artifacts_dir: Path, redactor: SecretRedactor
    ) -> Callable[[Dict[str, Any]], Dict[str, str]]:
        def _resolve(comp: Dict[str, Any]) -> Dict[str, str]:
            adapter = self.ws.adapters.get(str(comp.get("adapter") or ""))
            if adapter is None and comp.get("cwd"):
                comp_cwd = Path(str(comp["cwd"])).resolve()
                for cand in self.ws.adapters.values():
                    if cand.remote is None and Path(cand.cwd).resolve() == comp_cwd:
                        adapter = cand
                        break
            if adapter is None:
                return dict(os.environ)
            proj = project_adapter_env(
                adapter=adapter,
                master_env=self.ws.master_env,
                runtime_context={
                    "ORCH_HUB_URL": "http://127.0.0.1:0",
                    "ORCH_RUN_ID": run_id,
                    "ORCH_STAGE_ID": str(comp.get("stage_id") or "cleanup"),
                    "ORCH_PARTICIPANT": str(comp.get("participant") or "cleanup"),
                    "ORCH_ARTIFACT_DIR": str(artifacts_dir),
                },
                redactor=redactor,
            )
            return proj.env

        return _resolve

    def run(self, scenario_path: str | Path, opts: Optional[RunOptions] = None) -> RunOutcome:
        options = opts or RunOptions()
        started_at_iso = _now_iso()
        start_mono = time.monotonic()
        run_id = generate_run_id()
        abs_scenario = Path(scenario_path).resolve()
        scenario_dir = abs_scenario.parent
        report_dir = self.ws.reports_dir / run_id
        artifacts_dir = report_dir / "artifacts"
        logs_dir = report_dir / "logs"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)

        redactor = SecretRedactor()
        redactor.add_env_map(self.ws.master_env)
        ledger = RunLedger(self.ws.ledger_dir, run_id, redactor)
        timeline_lock = threading.Lock()
        timeline: List[Dict[str, Any]] = []

        def _push_timeline(entry: Dict[str, Any]) -> None:
            safe = redactor.redact_value(to_clean_dict(entry))
            with timeline_lock:
                timeline.append(safe)
            ledger.append("timeline", safe)

        scenario, abs_scenario, inline_schemas, inline_verifiers = _load_scenario_source(
            scenario_path, adapter_frameworks=self._adapter_frameworks()
        )
        rec_cfg = scenario.recording
        effective_headed = options.headed if options.headed is not None else (rec_cfg.headed if rec_cfg else False)
        effective_record_video = (
            options.record_video if options.record_video is not None else (rec_cfg.enabled if rec_cfg else False)
        )
        rec_res = rec_cfg.resolution if rec_cfg else "1920x1080"
        rec_fps = rec_cfg.fps if rec_cfg else 30
        rec_trans_ms = rec_cfg.transition_card_ms if rec_cfg else 1500
        rec_overlay = rec_cfg.show_overlay if rec_cfg else True

        ui_overrides: Dict[str, str] = {}
        if effective_headed:
            ui_overrides.update(
                {
                    "ORCH_SHOW_BROWSER": "true",
                    "ORCH_HEADLESS": "false",
                    "SHOW_BROWSER": "true",
                    "HEADLESS": "false",
                    "HEADLESS_EMULATOR": "false",
                }
            )
        if effective_record_video:
            ui_overrides["ORCH_RECORD_VIDEO"] = "1"
            ui_overrides["ORCH_VIDEO_RESOLUTION"] = rec_res

        ledger.append(
            "run_meta",
            {
                "run_id": run_id,
                "scenario_name": scenario.name,
                "scenario_path": str(abs_scenario),
                "workspace_path": str(self.ws.workspace_path),
                "profile_path": str(self.ws.profile_path),
                "resumed_from_run_id": options.resume_from_run_id,
                "resumed_from_stage": options.resume_from_stage_id,
            },
        )
        _push_timeline(
            {
                "timestamp": started_at_iso,
                "type": "RUN_START",
                "message": f'Starting scenario "{scenario.name}" (run_id={run_id})',
            }
        )

        # Resume handling (stage-scoped pre-resume rollback)
        start_index = 0
        preloaded_events: List[Dict[str, Any]] = []
        preloaded_traces: List[Dict[str, Any]] = []
        preloaded_bdd_steps: List[Dict[str, Any]] = []
        preloaded_bcs: List[Dict[str, Any]] = []
        preloaded_compensations: List[Dict[str, Any]] = []

        if options.resume_from_run_id and options.resume_from_stage_id:
            start_index = next(
                (i for i, s in enumerate(scenario.steps) if s.id == options.resume_from_stage_id), -1
            )
            if start_index < 0:
                raise ValueError(
                    f'Cannot resume: stage "{options.resume_from_stage_id}" not found in scenario "{scenario.name}"'
                )
            prev = RunLedger.load(self.ws.ledger_dir, options.resume_from_run_id)
            prior_stage_ids = {s.id for s in scenario.steps[:start_index]}
            rollback_stage_ids = {s.id for s in scenario.steps[start_index:]}

            prev_ledger = RunLedger(self.ws.ledger_dir, options.resume_from_run_id, redactor)
            rb = execute_saga_compensations(
                compensations=prev.compensations,
                only_stages=rollback_stage_ids,
                default_cwd=self.ws.workspace_dir,
                base_env=dict(os.environ),
                resolve_env=self._build_saga_env_resolver(run_id, artifacts_dir, redactor),
                execute_command=self._build_saga_executor(redactor),
                ledger=prev_ledger,
                redactor=redactor,
                on_timeline=lambda e: timeline.append(to_clean_dict(e)),
            )
            _push_timeline(
                {
                    "timestamp": _now_iso(),
                    "type": "COMPENSATION_EXEC",
                    "stage_id": options.resume_from_stage_id,
                    "message": f"Pre-resume stage-scoped rollback executed ({rb.succeeded}/{rb.attempted} succeeded)",
                }
            )
            preloaded_events = [e for e in prev.events if e.get("stage_id") in prior_stage_ids]
            preloaded_traces = [t for t in prev.traces if t.get("stage_id") in prior_stage_ids]
            preloaded_bdd_steps = [b for b in prev.bdd_steps if b.get("stage_id") in prior_stage_ids]
            preloaded_bcs = [bc for bc in prev.beginning_conditions if bc.get("stage_id") in prior_stage_ids]
            preloaded_compensations = [
                c for c in prev.compensations if c.get("stage_id") in prior_stage_ids and c.get("status") == "registered"
            ]

        preflights: List[Dict[str, Any]] = []
        stages: List[Dict[str, Any]] = []

        # 1. Static validation
        static_check = validate_scenario_static(
            workspace=self.ws.workspace,
            workspace_dir=self.ws.workspace_dir,
            scenario=scenario,
            scenario_dir=scenario_dir,
            adapters=self.ws.adapters,
            master_env=self.ws.master_env,
            preloaded_events=[str(e["event"]) for e in preloaded_events],
            inline_schemas=inline_schemas,
            strict_discovery=options.strict_discovery,
        )
        if not static_check.valid:
            err_text = "\n".join(f"[{i.code}] {i.message}" for i in static_check.issues if i.level == "error")
            return self._finalize_report(
                run_id=run_id,
                scenario=scenario,
                abs_scenario=abs_scenario,
                opts=options,
                started_at_iso=started_at_iso,
                start_mono=start_mono,
                report_dir=report_dir,
                preflights=preflights,
                stages=stages,
                events=preloaded_events,
                traces=preloaded_traces,
                bdd_steps=preloaded_bdd_steps,
                beginning_conditions=preloaded_bcs,
                artifacts=[],
                compensations=preloaded_compensations,
                video_composition=None,
                timeline=timeline,
                fault_class="VALIDATION_FAIL",
                fault_summary=err_text,
                redactor=redactor,
            )

        # 2. Resource Locks
        lock_manager = ResourceLockManager(self.ws.locks_dir, self.ws.workspace.resources)
        locks: List[LockHandle] = []
        try:
            if scenario.locks:
                locks = lock_manager.acquire_all(scenario.locks, run_id)
                _push_timeline(
                    {
                        "timestamp": _now_iso(),
                        "type": "LOCK_ACQUIRE",
                        "message": "Acquired locks: " + ", ".join(f"{h.resource}#{h.slot}" for h in locks),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            return self._finalize_report(
                run_id=run_id,
                scenario=scenario,
                abs_scenario=abs_scenario,
                opts=options,
                started_at_iso=started_at_iso,
                start_mono=start_mono,
                report_dir=report_dir,
                preflights=preflights,
                stages=stages,
                events=preloaded_events,
                traces=preloaded_traces,
                bdd_steps=preloaded_bdd_steps,
                beginning_conditions=preloaded_bcs,
                artifacts=[],
                compensations=preloaded_compensations,
                video_composition=None,
                timeline=timeline,
                fault_class="LOCK_BUSY",
                fault_summary=str(exc),
                redactor=redactor,
            )

        hub: Optional[OrchestratorHubServer] = None
        abort_event = threading.Event()
        interrupted_signal: List[Optional[str]] = [None]
        prev_sigint = None
        prev_sigterm = None
        can_install_signals = threading.current_thread() is threading.main_thread()

        def _on_signal(signum, _frame) -> None:
            if interrupted_signal[0] is not None:
                return
            try:
                sig_label = signal.Signals(signum).name
            except ValueError:
                sig_label = str(signum)
            interrupted_signal[0] = sig_label
            _push_timeline(
                {
                    "timestamp": _now_iso(),
                    "type": "RUN_END",
                    "fault_class": "INTERNAL_ERROR",
                    "message": f"Received {sig_label}: aborting active child process groups and running LIFO Saga cleanup",
                }
            )
            abort_event.set()
            if hub is not None:
                hub.abort_all_waiters(f"Run interrupted by {sig_label}", "INTERNAL_ERROR")

        if can_install_signals:
            prev_sigint = signal.signal(signal.SIGINT, _on_signal)
            prev_sigterm = signal.signal(signal.SIGTERM, _on_signal)

        try:
            # 3. Compile JSON Schema Draft 2020-12 contracts (file-based + inline Python DSL)
            validator = ContractValidator()
            for ev_name, rel_schema in (scenario.contracts or {}).items():
                validator.register_schema_file(ev_name, (scenario_dir / rel_schema).resolve())
            for ev_name, schema_dict in inline_schemas.items():
                validator.register_inline_schema(ev_name, dict(schema_dict))

            adapter_names = _collect_scenario_adapters(scenario)

            # 4. Adapter preflights
            if not options.skip_preflight:
                for ad_name in adapter_names:
                    adapter = self.ws.adapters[ad_name]
                    proj = project_adapter_env(
                        adapter=adapter,
                        master_env=self.ws.master_env,
                        runtime_context={
                            "ORCH_HUB_URL": "http://127.0.0.1:0",
                            "ORCH_RUN_ID": run_id,
                            "ORCH_STAGE_ID": "preflight",
                            "ORCH_PARTICIPANT": ad_name,
                            "ORCH_ARTIFACT_DIR": str(artifacts_dir),
                        },
                        redactor=redactor,
                    )
                    transport = self._get_transport(adapter, redactor)
                    for item in transport.run_preflights(
                        master_env=self.ws.master_env,
                        projected_env=proj.env,
                        redactor=redactor,
                    ):
                        item_dict = to_clean_dict(item)
                        preflights.append(item_dict)
                        _push_timeline(
                            {
                                "timestamp": _now_iso(),
                                "type": "PREFLIGHT",
                                "participant": item.adapter,
                                "fault_class": "NONE" if item.ok else "PREFLIGHT_FAIL",
                                "message": f"[{'PASS' if item.ok else 'FAIL'}] {item.name}: {item.message}",
                            }
                        )
                failed_pf = next((p for p in preflights if not p["ok"]), None)
                if failed_pf is not None:
                    return self._finalize_report(
                        run_id=run_id,
                        scenario=scenario,
                        abs_scenario=abs_scenario,
                        opts=options,
                        started_at_iso=started_at_iso,
                        start_mono=start_mono,
                        report_dir=report_dir,
                        preflights=preflights,
                        stages=stages,
                        events=preloaded_events,
                        traces=preloaded_traces,
                        bdd_steps=preloaded_bdd_steps,
                        beginning_conditions=preloaded_bcs,
                        artifacts=[],
                        compensations=preloaded_compensations,
                        video_composition=None,
                        timeline=timeline,
                        fault_class="PREFLIGHT_FAIL",
                        fault_summary=f'Preflight "{failed_pf["adapter"]}/{failed_pf["name"]}" failed: {failed_pf["message"]}',
                        redactor=redactor,
                    )

            # 5. Adapter prepare hooks (once per adapter)
            if not options.skip_prepare:
                for ad_name in adapter_names:
                    adapter = self.ws.adapters[ad_name]
                    if adapter.prepare is None:
                        continue
                    proj = project_adapter_env(
                        adapter=adapter,
                        master_env=self.ws.master_env,
                        runtime_context={
                            "ORCH_HUB_URL": "http://127.0.0.1:0",
                            "ORCH_RUN_ID": run_id,
                            "ORCH_STAGE_ID": "prepare",
                            "ORCH_PARTICIPANT": ad_name,
                            "ORCH_ARTIFACT_DIR": str(artifacts_dir),
                        },
                        redactor=redactor,
                    )
                    transport = self._get_transport(adapter, redactor)
                    prep = transport.run_job(
                        action="prepare",
                        command=None if transport.is_remote else adapter.prepare.command,
                        cwd=adapter.cwd,
                        env=proj.env,
                        timeout_ms=adapter.prepare.timeout_ms,
                        redactor=redactor,
                    )
                    if prep.exit_code != 0 or prep.timed_out:
                        return self._finalize_report(
                            run_id=run_id,
                            scenario=scenario,
                            abs_scenario=abs_scenario,
                            opts=options,
                            started_at_iso=started_at_iso,
                            start_mono=start_mono,
                            report_dir=report_dir,
                            preflights=preflights,
                            stages=stages,
                            events=preloaded_events,
                            traces=preloaded_traces,
                            bdd_steps=preloaded_bdd_steps,
                            beginning_conditions=preloaded_bcs,
                            artifacts=[],
                            compensations=preloaded_compensations,
                            video_composition=None,
                            timeline=timeline,
                            fault_class="PREFLIGHT_FAIL",
                            fault_summary=(
                                f'Adapter "{ad_name}" prepare command failed '
                                f"(exit={prep.exit_code}): {prep.stderr.strip() or prep.stdout.strip()}"
                            ),
                            redactor=redactor,
                        )

            # 6. Start Ephemeral Hub Server with per-run cryptographic Bearer token
            hub_token = secrets.token_hex(32)
            redactor.add_secret(hub_token)
            allowed_roots: List[str | Path] = [
                self.ws.workspace_dir,
                self.ws.reports_dir,
                tempfile.gettempdir(),
                *[a.cwd for a in self.ws.adapters.values() if a.remote is None],
            ]
            readiness_gates: Dict[str, ReadinessGateEntry] = {}
            schema_violations: List[str] = []
            schema_lock = threading.Lock()

            def _on_violation(ev: str, prod: str, msg: str) -> None:
                with schema_lock:
                    schema_violations.append(f"[{prod} -> {ev}] {msg}")

            hub_cfg = self.ws.workspace.hub
            hub_bind_host = "127.0.0.1"
            hub_bind_port = 0
            hub_advertise_url: Optional[str] = None
            hub_ssl_ctx = None
            hub_max_upload = 500 * 1024 * 1024
            if hub_cfg is not None:
                miss_hub: List[str] = []
                hub_bind_host = hub_cfg.bind_host
                hub_bind_port = hub_cfg.bind_port
                hub_max_upload = hub_cfg.max_upload_bytes
                if hub_cfg.advertise_url:
                    hub_advertise_url = interpolate_template(hub_cfg.advertise_url, self.ws.master_env, miss_hub)
                if hub_cfg.tls_cert and hub_cfg.tls_key:
                    cert_p = interpolate_template(hub_cfg.tls_cert, self.ws.master_env, miss_hub)
                    key_p = interpolate_template(hub_cfg.tls_key, self.ws.master_env, miss_hub)
                    ca_p = (
                        interpolate_template(hub_cfg.tls_ca, self.ws.master_env, miss_hub)
                        if hub_cfg.tls_ca
                        else None
                    )
                    if cert_p and key_p:
                        hub_ssl_ctx = build_server_ssl_context(certfile=cert_p, keyfile=key_p, ca_cert=ca_p)

            hub = OrchestratorHubServer(
                run_id=run_id,
                artifacts_root_dir=artifacts_dir,
                validator=validator,
                ledger=ledger,
                redactor=redactor,
                auth_token=hub_token,
                max_upload_bytes=hub_max_upload,
                bind_host=hub_bind_host,
                bind_port=hub_bind_port,
                advertise_url=hub_advertise_url,
                ssl_context=hub_ssl_ctx,
                allowed_artifact_roots=allowed_roots,
                readiness_gates=readiness_gates,
                on_timeline=lambda e: timeline.append(e),
                on_schema_violation=_on_violation,
            )
            hub.preload_events(preloaded_events)
            hub.preload_traces(preloaded_traces)
            hub.preload_bdd_steps(preloaded_bdd_steps)
            hub.preload_beginning_conditions(preloaded_bcs)
            hub.preload_compensations(preloaded_compensations)
            hub_url = hub.start()

            for step in scenario.steps[start_index:]:
                if isinstance(step, SequentialStep):
                    hub.register_producers(step.id, step.produces, step.adapter)
                else:
                    for p in step.participants:
                        hub.register_producers(p.id, p.produces, p.adapter)

            # 7. Execute stages
            run_deadline = start_mono + (scenario.timeout_ms / 1000.0)
            final_fault_class: FaultClass = "NONE"
            final_fault_summary: Optional[str] = None

            for skipped_step in scenario.steps[:start_index]:
                stages.append(
                    {
                        "id": skipped_step.id,
                        "mode": skipped_step.mode,
                        "status": "skipped",
                        "duration_ms": 0,
                        "fault_class": "NONE",
                        "participants": [],
                    }
                )

            for step in scenario.steps[start_index:]:
                if interrupted_signal[0]:
                    final_fault_class = "INTERNAL_ERROR"
                    final_fault_summary = f"Run interrupted by {interrupted_signal[0]}"
                    break
                remaining_ms = max(1000, int((run_deadline - time.monotonic()) * 1000))
                _push_timeline(
                    {
                        "timestamp": _now_iso(),
                        "type": "STAGE_START",
                        "stage_id": step.id,
                        "message": f'Starting {step.mode} stage "{step.id}"',
                    }
                )
                if isinstance(step, SequentialStep):
                    stage_res = self._execute_sequential_step(
                        step=step,
                        run_id=run_id,
                        hub=hub,
                        hub_url=hub_url,
                        hub_token=hub_token,
                        artifacts_dir=artifacts_dir,
                        logs_dir=logs_dir,
                        remaining_ms=remaining_ms,
                        redactor=redactor,
                        ledger=ledger,
                        readiness_gates=readiness_gates,
                        schema_violations=schema_violations,
                        schema_lock=schema_lock,
                        ui_overrides=ui_overrides,
                        abort_event=abort_event,
                        inline_verifiers=inline_verifiers,
                        on_timeline=lambda e: timeline.append(to_clean_dict(e)),
                    )
                else:
                    stage_res = self._execute_concurrent_step(
                        step=step,
                        run_id=run_id,
                        hub=hub,
                        hub_url=hub_url,
                        hub_token=hub_token,
                        artifacts_dir=artifacts_dir,
                        logs_dir=logs_dir,
                        remaining_ms=remaining_ms,
                        redactor=redactor,
                        readiness_gates=readiness_gates,
                        schema_violations=schema_violations,
                        schema_lock=schema_lock,
                        ui_overrides=ui_overrides,
                        abort_event=abort_event,
                    )

                stages.append(stage_res)
                ledger.append("stage_result", stage_res)
                _push_timeline(
                    {
                        "timestamp": _now_iso(),
                        "type": "STAGE_END",
                        "stage_id": step.id,
                        "fault_class": stage_res["fault_class"],
                        "message": f'Stage "{step.id}" finished: {stage_res["status"]} ({stage_res["duration_ms"]}ms)',
                    }
                )

                if interrupted_signal[0]:
                    final_fault_class = "INTERNAL_ERROR"
                    final_fault_summary = f"Run interrupted by {interrupted_signal[0]}"
                    break

                if stage_res["status"] != "passed":
                    final_fault_class = (
                        stage_res["fault_class"] if stage_res["fault_class"] != "NONE" else "TEST_ASSERTION_FAIL"
                    )
                    final_fault_summary = " | ".join(
                        f"{step.id}/{p['id']} [{p['fault_class']}]: {p.get('error') or 'exit=' + str(p.get('exit_code'))}"
                        for p in stage_res["participants"]
                        if p["status"] != "passed"
                    )
                    break

            # 8. Stitch Unified Cross-Platform Video
            collected_events = hub.get_events()
            collected_traces = hub.get_traces()
            collected_bdd_steps = hub.get_bdd_steps()
            collected_bcs = hub.get_beginning_conditions()
            collected_artifacts = hub.get_artifacts()
            video_composition: Optional[Dict[str, Any]] = None

            if effective_record_video or any(a.get("kind") == "video" for a in collected_artifacts):
                fw_map = {name: (ad.framework or "custom") for name, ad in self.ws.adapters.items()}
                composed = compose_unified_video(
                    report_dir=report_dir,
                    stages=stages,
                    artifacts=collected_artifacts,
                    events=collected_events,
                    traces=collected_traces,
                    bdd_steps=collected_bdd_steps,
                    adapter_frameworks=fw_map,
                    resolution=rec_res,
                    fps=rec_fps,
                    transition_card_ms=rec_trans_ms,
                    show_overlay=rec_overlay,
                    redactor=redactor,
                )
                if composed.composition is not None:
                    video_composition = composed.composition
                    _push_timeline(
                        {
                            "timestamp": _now_iso(),
                            "type": "VIDEO_COMPOSED",
                            "message": (
                                f"Stitched unified video {video_composition['file_name']} "
                                f"({video_composition['width']}x{video_composition['height']} @ "
                                f"{video_composition['fps']}fps, {video_composition['duration_sec']}s, "
                                f"{len(video_composition['chapters'])} chapter(s))"
                            ),
                        }
                    )
                elif composed.skipped_reason:
                    _push_timeline(
                        {
                            "timestamp": _now_iso(),
                            "type": "VIDEO_COMPOSED",
                            "message": f"Unified video skipped: {composed.skipped_reason}",
                        }
                    )

            # 9. Run-scoped LIFO Saga cleanup (unless --keep-data)
            final_comps = hub.get_compensations()
            if not options.keep_data:
                saga_res = execute_saga_compensations(
                    compensations=final_comps,
                    default_cwd=self.ws.workspace_dir,
                    base_env=dict(os.environ),
                    resolve_env=self._build_saga_env_resolver(run_id, artifacts_dir, redactor),
                    execute_command=self._build_saga_executor(redactor),
                    ledger=ledger,
                    redactor=redactor,
                    on_timeline=lambda e: timeline.append(to_clean_dict(e)),
                )
                if saga_res.failed > 0 and final_fault_class == "NONE":
                    final_fault_class = "CLEANUP_FAIL"
                    final_fault_summary = (
                        f"Saga compensation had {saga_res.failed} failure(s): {'; '.join(saga_res.errors)}"
                    )

            return self._finalize_report(
                run_id=run_id,
                scenario=scenario,
                abs_scenario=abs_scenario,
                opts=options,
                started_at_iso=started_at_iso,
                start_mono=start_mono,
                report_dir=report_dir,
                preflights=preflights,
                stages=stages,
                events=collected_events,
                traces=collected_traces,
                bdd_steps=collected_bdd_steps,
                beginning_conditions=collected_bcs,
                artifacts=collected_artifacts,
                compensations=final_comps,
                video_composition=video_composition,
                timeline=timeline,
                fault_class=final_fault_class,
                fault_summary=final_fault_summary,
                redactor=redactor,
            )
        finally:
            if can_install_signals:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
            if hub is not None:
                hub.stop()
            if locks:
                lock_manager.release_all(locks)
                _push_timeline(
                    {
                        "timestamp": _now_iso(),
                        "type": "LOCK_RELEASE",
                        "message": "Released locks: " + ", ".join(f"{h.resource}#{h.slot}" for h in locks),
                    }
                )

    def _run_beginning_condition_pre_stage(
        self,
        *,
        step_id: str,
        participant_id: str,
        adapter: AdapterManifest,
        bc_spec,
        proj_env: Dict[str, str],
        hub: OrchestratorHubServer,
        logs_dir: Path,
        attempt: int,
        remaining_ms: int,
        redactor: SecretRedactor,
        abort_event: threading.Event,
        inline_verifier: Optional[Callable[..., Any]],
    ) -> Tuple[bool, Optional[str]]:
        """Execute pre-stage BeginningCondition gate. Returns (ok, error_message)."""
        primary_event = bc_spec.from_events[0]
        events_map = {}
        for ev_name in bc_spec.from_events:
            env = hub.get_event(ev_name)
            if env is None:
                msg = f'Missing upstream event "{ev_name}" required by BeginningCondition on stage "{step_id}"'
                hub.record_beginning_condition(
                    {
                        "stage_id": step_id,
                        "participant": participant_id,
                        "source_event": ev_name,
                        "mode": bc_spec.mode,
                        "passed": False,
                        "checks": [
                            {
                                "field": f"event:{ev_name}",
                                "operator": "exists",
                                "expected": "<emitted>",
                                "actual": None,
                                "passed": False,
                                "message": msg,
                            }
                        ],
                        "error": msg,
                    }
                )
                return False, msg
            events_map[ev_name] = env.get("payload")

        # 1. Inline Python verifier callable
        if inline_verifier is not None:
            t0 = time.monotonic()
            guard = BeginningConditionGuard(
                source_event=primary_event,
                payload=events_map[primary_event] if isinstance(events_map[primary_event], dict) else {"value": events_map[primary_event]},
                mode=bc_spec.mode,
                reporter=lambda rep: hub.record_beginning_condition(
                    {"stage_id": step_id, "participant": participant_id, **rep}
                ),
            )
            from baton_orch.dsl.scenario import VerifierContext

            ctx = VerifierContext(
                run_id=hub.run_id,
                stage_id=step_id,
                participant=participant_id,
                adapter=adapter.name,
                env=dict(proj_env),
                events=events_map,
                cwd=adapter.cwd,
            )
            try:
                inline_verifier(guard, ctx)
                if not guard.checks:
                    guard.check("verifier_ran", True, message="Inline verifier returned cleanly")
                guard.verify_or_raise()
            except BeginningConditionError as exc:
                return False, str(exc)
            except Exception as exc:  # noqa: BLE001
                dur_ms = max(0, int((time.monotonic() - t0) * 1000))
                err_msg = f"Inline BeginningCondition verifier error: {exc}"
                hub.record_beginning_condition(
                    {
                        "stage_id": step_id,
                        "participant": participant_id,
                        "source_event": primary_event,
                        "mode": bc_spec.mode,
                        "passed": False,
                        "duration_ms": dur_ms,
                        "checks": guard.checks
                        or [
                            {
                                "field": "verifier",
                                "operator": "exception",
                                "expected": "no exception",
                                "actual": str(exc),
                                "passed": False,
                            }
                        ],
                        "error": err_msg,
                    }
                )
                return False, err_msg
            return True, None

        # 2. External command or verify_tag in child adapter env
        verify_cmd: Optional[List[str]] = None
        verify_args: Optional[List[str]] = None
        if bc_spec.verify_command:
            verify_cmd = list(bc_spec.verify_command)
        elif bc_spec.verify_tag:
            fw = adapter.framework or "custom"
            if fw == "playwright":
                verify_args = ["--grep", bc_spec.verify_tag]
            elif fw == "appium":
                verify_args = [f"--tags={bc_spec.verify_tag}"]
            elif fw == "katalon":
                verify_args = [f"-testSuitePath={bc_spec.verify_tag}"]
            else:
                verify_args = [bc_spec.verify_tag]
            verify_cmd = [*adapter.invoke.command, *verify_args]

        if verify_cmd is None:
            return True, None

        bc_before = len(hub.get_beginning_conditions())
        bc_stdout = logs_dir / f"{step_id}_attempt{attempt}_bc.stdout.log"
        bc_stderr = logs_dir / f"{step_id}_attempt{attempt}_bc.stderr.log"
        bc_env = {
            **proj_env,
            "ORCH_BEGINNING_CONDITION_EVENT": primary_event,
            "ORCH_BEGINNING_CONDITION_MODE": "pre_stage",
        }
        transport = self._get_transport(adapter, redactor)
        proc = transport.run_job(
            action="verify_bc",
            command=verify_cmd if bc_spec.verify_command else (None if transport.is_remote else verify_cmd),
            args=verify_args if (transport.is_remote and bc_spec.verify_tag) else None,
            cwd=adapter.cwd,
            env=bc_env,
            timeout_ms=min(bc_spec.timeout_ms, remaining_ms),
            abort_event=abort_event,
            stdout_log_path=bc_stdout,
            stderr_log_path=bc_stderr,
            redactor=redactor,
        )
        new_bcs = [
            b
            for b in hub.get_beginning_conditions()[bc_before:]
            if b.get("stage_id") == step_id and b.get("participant") == participant_id
        ]
        if proc.timed_out:
            err_msg = f'BeginningCondition command timed out after {proc.duration_ms}ms on stage "{step_id}"'
            if not new_bcs:
                hub.record_beginning_condition(
                    {
                        "stage_id": step_id,
                        "participant": participant_id,
                        "source_event": primary_event,
                        "mode": "pre_stage",
                        "passed": False,
                        "duration_ms": proc.duration_ms,
                        "checks": [],
                        "error": err_msg,
                    }
                )
            return False, err_msg
        if proc.exit_code != 0 or any(not b.get("passed") for b in new_bcs):
            err_msg = _tail_lines(proc.stderr or proc.stdout, 8) or f"BeginningCondition exited with code {proc.exit_code}"
            if not new_bcs:
                hub.record_beginning_condition(
                    {
                        "stage_id": step_id,
                        "participant": participant_id,
                        "source_event": primary_event,
                        "mode": "pre_stage",
                        "passed": False,
                        "duration_ms": proc.duration_ms,
                        "checks": [
                            {
                                "field": "verify_command",
                                "operator": "exit_code",
                                "expected": 0,
                                "actual": proc.exit_code,
                                "passed": False,
                                "message": err_msg,
                            }
                        ],
                        "error": err_msg,
                    }
                )
            return False, err_msg
        if not new_bcs:
            # Record implicit pass when a verify_command exits 0 without posting individual checks
            hub.record_beginning_condition(
                {
                    "stage_id": step_id,
                    "participant": participant_id,
                    "source_event": primary_event,
                    "mode": "pre_stage",
                    "passed": True,
                    "duration_ms": proc.duration_ms,
                    "checks": [
                        {
                            "field": "verify_command",
                            "operator": "exit_code",
                            "expected": 0,
                            "actual": 0,
                            "passed": True,
                        }
                    ],
                }
            )
        return True, None

    def _execute_sequential_step(
        self,
        *,
        step: SequentialStep,
        run_id: str,
        hub: OrchestratorHubServer,
        hub_url: str,
        hub_token: str,
        artifacts_dir: Path,
        logs_dir: Path,
        remaining_ms: int,
        redactor: SecretRedactor,
        ledger: RunLedger,
        readiness_gates: Dict[str, ReadinessGateEntry],
        schema_violations: List[str],
        schema_lock: threading.Lock,
        ui_overrides: Dict[str, str],
        abort_event: threading.Event,
        inline_verifiers: Dict[str, Callable[..., Any]],
        on_timeline: Callable[[Any], None],
    ) -> Dict[str, Any]:
        stage_start_mono = time.monotonic()
        stage_started_at = _now_iso()
        adapter = self.ws.adapters[step.adapter]
        max_attempts = 1 + (step.retries or 0)
        last_res: Optional[Dict[str, Any]] = None

        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                execute_saga_compensations(
                    compensations=hub.get_compensations(),
                    only_stages={step.id},
                    default_cwd=adapter.cwd,
                    base_env=dict(os.environ),
                    resolve_env=self._build_saga_env_resolver(run_id, artifacts_dir, redactor),
                    execute_command=self._build_saga_executor(redactor),
                    ledger=ledger,
                    redactor=redactor,
                    on_timeline=on_timeline,
                )

            stage_art_dir = artifacts_dir / step.id
            stage_art_dir.mkdir(parents=True, exist_ok=True)
            proj = project_adapter_env(
                adapter=adapter,
                master_env={**self.ws.master_env, **ui_overrides},
                runtime_context={
                    "ORCH_HUB_URL": hub_url,
                    "ORCH_HUB_TOKEN": hub_token,
                    "ORCH_RUN_ID": run_id,
                    "ORCH_STAGE_ID": step.id,
                    "ORCH_PARTICIPANT": step.id,
                    "ORCH_ADAPTER": adapter.name,
                    "ORCH_ARTIFACT_DIR": str(stage_art_dir),
                    **ui_overrides,
                },
                step_env=step.env,
                redactor=redactor,
            )
            for ev, gate in (step.readiness_after_emit or {}).items():
                readiness_gates[ev] = ReadinessGateEntry(gate=gate, cwd=adapter.cwd, env=proj.env)

            stdout_log = logs_dir / f"{step.id}_attempt{attempt}.stdout.log"
            stderr_log = logs_dir / f"{step.id}_attempt{attempt}.stderr.log"
            with schema_lock:
                schema_before = len(schema_violations)
            attempt_started = _now_iso()

            bc_spec = step.beginning_condition
            if bc_spec is not None:
                proj.env["ORCH_BEGINNING_CONDITION_EVENT"] = bc_spec.from_events[0]
                proj.env["ORCH_BEGINNING_CONDITION_MODE"] = bc_spec.mode

            # Pre-stage Beginning Condition Gate (fail-fast BEFORE launching heavy runner/emulator)
            if bc_spec is not None and bc_spec.mode in ("pre_stage", "both"):
                bc_ok, bc_err = self._run_beginning_condition_pre_stage(
                    step_id=step.id,
                    participant_id=step.id,
                    adapter=adapter,
                    bc_spec=bc_spec,
                    proj_env=proj.env,
                    hub=hub,
                    logs_dir=logs_dir,
                    attempt=attempt,
                    remaining_ms=remaining_ms,
                    redactor=redactor,
                    abort_event=abort_event,
                    inline_verifier=inline_verifiers.get(step.id),
                )
                if not bc_ok:
                    last_res = {
                        "id": step.id,
                        "stage_id": step.id,
                        "adapter": adapter.name,
                        "status": "failed",
                        "exit_code": 1,
                        "signal": None,
                        "duration_ms": int((time.monotonic() - stage_start_mono) * 1000),
                        "started_at": attempt_started,
                        "ended_at": _now_iso(),
                        "fault_class": "BEGINNING_CONDITION_FAIL",
                        "error": bc_err or "Beginning condition failed",
                        "stdout_log_path": str(logs_dir / f"{step.id}_attempt{attempt}_bc.stdout.log"),
                        "stderr_log_path": str(logs_dir / f"{step.id}_attempt{attempt}_bc.stderr.log"),
                    }
                    continue

            in_session_bc_before = len(hub.get_beginning_conditions())
            transport = self._get_transport(adapter, redactor)
            proc = transport.run_job(
                action="invoke",
                command=None if transport.is_remote else [*adapter.invoke.command, *step.args],
                args=list(step.args),
                cwd=adapter.cwd,
                env=proj.env,
                timeout_ms=min(step.timeout_ms or remaining_ms, remaining_ms),
                abort_event=abort_event,
                stdout_log_path=stdout_log,
                stderr_log_path=stderr_log,
                redactor=redactor,
            )
            attempt_ended = _now_iso()

            with schema_lock:
                has_schema_err = len(schema_violations) > schema_before
                last_schema_msg = schema_violations[-1] if has_schema_err else None

            in_session_bcs = [
                b
                for b in hub.get_beginning_conditions()[in_session_bc_before:]
                if b.get("stage_id") == step.id
            ]
            bc_failed_in_session = next((b for b in in_session_bcs if not b.get("passed")), None)
            bc_missing_in_session = bool(
                bc_spec is not None
                and bc_spec.mode in ("in_session", "both")
                and bc_spec.strict
                and proc.exit_code == 0
                and not proc.timed_out
                and not proc.aborted
                and not in_session_bcs
            )

            missing_produced = (
                [ev for ev in step.produces if hub.get_event(ev) is None]
                if proc.exit_code == 0 and not proc.timed_out and not proc.aborted and not has_schema_err
                else []
            )
            ok = (
                proc.exit_code == 0
                and not proc.timed_out
                and not proc.aborted
                and not has_schema_err
                and bc_failed_in_session is None
                and not bc_missing_in_session
                and not missing_produced
            )
            fault_class: FaultClass = "NONE"
            error: Optional[str] = None
            if not ok:
                if proc.aborted:
                    fault_class = "INTERNAL_ERROR"
                    error = f'Stage "{step.id}" aborted by shutdown signal'
                elif bc_failed_in_session is not None:
                    fault_class = "BEGINNING_CONDITION_FAIL"
                    error = str(bc_failed_in_session.get("error") or "Beginning condition failed in session")
                elif bc_missing_in_session:
                    fault_class = "BEGINNING_CONDITION_FAIL"
                    error = (
                        f'Stage "{step.id}" exited 0 without reporting required in-session '
                        f"BeginningCondition for {bc_spec.from_events if bc_spec else []}"
                    )
                elif has_schema_err:
                    fault_class = "SCHEMA_VIOLATION"
                    error = last_schema_msg
                elif missing_produced:
                    fault_class = "SCHEMA_VIOLATION"
                    error = f'Stage "{step.id}" exited 0 without emitting declared produces event(s): {", ".join(missing_produced)}'
                elif proc.timed_out:
                    fault_class = "STAGE_TIMEOUT"
                    error = f'Stage "{step.id}" timed out after {proc.duration_ms}ms'
                else:
                    fault_class = _classify_output_fault(proc.stdout + "\n" + proc.stderr)
                    error = _tail_lines(proc.stderr or proc.stdout, 6) or f"Exited with code {proc.exit_code}"

            last_res = {
                "id": step.id,
                "stage_id": step.id,
                "adapter": adapter.name,
                "status": "passed" if ok else ("aborted" if proc.aborted else ("timed_out" if proc.timed_out else "failed")),
                "exit_code": proc.exit_code,
                "signal": proc.signal_name,
                "duration_ms": proc.duration_ms,
                "started_at": attempt_started,
                "ended_at": attempt_ended,
                "fault_class": fault_class,
                "error": error,
                "stdout_log_path": str(stdout_log),
                "stderr_log_path": str(stderr_log),
            }
            if ok or proc.aborted:
                break

        assert last_res is not None
        if last_res["status"] != "passed":
            hub.notify_producer_failed(step.id, str(last_res.get("error") or "failed"))

        return {
            "id": step.id,
            "mode": "sequential",
            "status": "passed" if last_res["status"] == "passed" else "failed",
            "duration_ms": int((time.monotonic() - stage_start_mono) * 1000),
            "started_at": stage_started_at,
            "ended_at": _now_iso(),
            "fault_class": last_res["fault_class"],
            "participants": [last_res],
        }

    def _execute_concurrent_step(
        self,
        *,
        step: ConcurrentStep,
        run_id: str,
        hub: OrchestratorHubServer,
        hub_url: str,
        hub_token: str,
        artifacts_dir: Path,
        logs_dir: Path,
        remaining_ms: int,
        redactor: SecretRedactor,
        readiness_gates: Dict[str, ReadinessGateEntry],
        schema_violations: List[str],
        schema_lock: threading.Lock,
        ui_overrides: Dict[str, str],
        abort_event: threading.Event,
    ) -> Dict[str, Any]:
        stage_start_mono = time.monotonic()
        stage_started_at = _now_iso()
        stage_timeout_ms = min(step.timeout_ms or remaining_ms, remaining_ms)
        with schema_lock:
            schema_before = len(schema_violations)

        def _run_participant(p) -> Dict[str, Any]:
            adapter = self.ws.adapters[p.adapter]
            p_art_dir = artifacts_dir / step.id / p.id
            p_art_dir.mkdir(parents=True, exist_ok=True)
            proj = project_adapter_env(
                adapter=adapter,
                master_env={**self.ws.master_env, **ui_overrides},
                runtime_context={
                    "ORCH_HUB_URL": hub_url,
                    "ORCH_HUB_TOKEN": hub_token,
                    "ORCH_RUN_ID": run_id,
                    "ORCH_STAGE_ID": step.id,
                    "ORCH_PARTICIPANT": p.id,
                    "ORCH_ADAPTER": adapter.name,
                    "ORCH_ARTIFACT_DIR": str(p_art_dir),
                    **ui_overrides,
                },
                step_env=p.env,
                redactor=redactor,
            )
            for ev, gate in (p.readiness_after_emit or {}).items():
                readiness_gates[ev] = ReadinessGateEntry(gate=gate, cwd=adapter.cwd, env=proj.env)

            stdout_log = logs_dir / f"{step.id}_{p.id}.stdout.log"
            stderr_log = logs_dir / f"{step.id}_{p.id}.stderr.log"
            p_started = _now_iso()

            transport = self._get_transport(adapter, redactor)
            proc = transport.run_job(
                action="invoke",
                command=None if transport.is_remote else [*adapter.invoke.command, *p.args],
                args=list(p.args),
                cwd=adapter.cwd,
                env=proj.env,
                timeout_ms=min(p.timeout_ms or stage_timeout_ms, stage_timeout_ms),
                abort_event=abort_event,
                stdout_log_path=stdout_log,
                stderr_log_path=stderr_log,
                redactor=redactor,
            )
            p_ended = _now_iso()

            missing_produced = (
                [ev for ev in p.produces if hub.get_event(ev) is None]
                if proc.exit_code == 0 and not proc.timed_out and not proc.aborted
                else []
            )
            ok = proc.exit_code == 0 and not proc.timed_out and not proc.aborted and not missing_produced
            fault_class: FaultClass = "NONE"
            error: Optional[str] = None

            if not ok:
                if proc.aborted:
                    fault_class = "INTERNAL_ERROR"
                    error = f'Participant "{p.id}" aborted by shutdown signal'
                elif missing_produced:
                    fault_class = "SCHEMA_VIOLATION"
                    error = f'Participant "{p.id}" exited 0 without emitting declared produces event(s): {", ".join(missing_produced)}'
                elif proc.timed_out:
                    fault_class = "STAGE_TIMEOUT"
                    error = f'Participant "{p.id}" timed out after {proc.duration_ms}ms'
                else:
                    fault_class = _classify_output_fault(proc.stdout + "\n" + proc.stderr)
                    error = _tail_lines(proc.stderr or proc.stdout, 6) or f"Exited with code {proc.exit_code}"
                hub.notify_producer_failed(p.id, error)

            return {
                "id": p.id,
                "stage_id": step.id,
                "adapter": adapter.name,
                "status": "passed" if ok else ("aborted" if proc.aborted else ("timed_out" if proc.timed_out else "failed")),
                "exit_code": proc.exit_code,
                "signal": proc.signal_name,
                "duration_ms": proc.duration_ms,
                "started_at": p_started,
                "ended_at": p_ended,
                "fault_class": fault_class,
                "error": error,
                "stdout_log_path": str(stdout_log),
                "stderr_log_path": str(stderr_log),
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(step.participants)) as pool:
            participants = list(pool.map(_run_participant, step.participants))

        with schema_lock:
            has_schema_err = len(schema_violations) > schema_before
        failed = [p for p in participants if p["status"] != "passed"]

        stage_fault: FaultClass = "NONE"
        if has_schema_err:
            stage_fault = "SCHEMA_VIOLATION"
        elif failed:
            root = next((f for f in failed if f["fault_class"] != "PRODUCER_CRASHED"), failed[0])
            stage_fault = root["fault_class"]

        return {
            "id": step.id,
            "mode": "concurrent",
            "status": "passed" if not failed and not has_schema_err else "failed",
            "duration_ms": int((time.monotonic() - stage_start_mono) * 1000),
            "started_at": stage_started_at,
            "ended_at": _now_iso(),
            "fault_class": stage_fault,
            "participants": participants,
        }

    def _finalize_report(
        self,
        *,
        run_id: str,
        scenario: ScenarioManifest,
        abs_scenario: Path,
        opts: RunOptions,
        started_at_iso: str,
        start_mono: float,
        report_dir: Path,
        preflights: List[Dict[str, Any]],
        stages: List[Dict[str, Any]],
        events: List[Dict[str, Any]],
        traces: List[Dict[str, Any]],
        bdd_steps: List[Dict[str, Any]],
        beginning_conditions: List[Dict[str, Any]],
        artifacts: List[Dict[str, Any]],
        compensations: List[Dict[str, Any]],
        video_composition: Optional[Dict[str, Any]],
        timeline: List[Dict[str, Any]],
        fault_class: FaultClass,
        fault_summary: Optional[str],
        redactor: SecretRedactor,
    ) -> RunOutcome:
        ended_at_iso = _now_iso()
        status = "passed" if fault_class == "NONE" else "failed"
        timeline.append(
            {
                "timestamp": ended_at_iso,
                "type": "RUN_END",
                "fault_class": fault_class,
                "message": f"Run finished: {status.upper()}" + (f" — {fault_summary}" if fault_summary else ""),
            }
        )
        report: Dict[str, Any] = {
            "run_id": run_id,
            "scenario_name": scenario.name,
            "scenario_path": str(abs_scenario),
            "workspace_path": str(self.ws.workspace_path),
            "profile_path": str(self.ws.profile_path),
            "resumed_from_run_id": opts.resume_from_run_id,
            "resumed_from_stage": opts.resume_from_stage_id,
            "status": status,
            "fault_class": fault_class,
            "fault_summary": redactor.redact_string(fault_summary) if fault_summary else None,
            "started_at": started_at_iso,
            "ended_at": ended_at_iso,
            "duration_ms": int((time.monotonic() - start_mono) * 1000),
            "preflight": preflights,
            "stages": stages,
            "events": events,
            "traces": traces,
            "bdd_steps": bdd_steps,
            "beginning_conditions": beginning_conditions,
            "artifacts": artifacts,
            "compensations": compensations,
            "video_composition": video_composition,
            "timeline": timeline,
        }
        paths = write_run_reports(report_dir, report, redactor)
        return RunOutcome(
            report=report,
            json_report_path=paths["json_path"],
            html_report_path=paths["html_path"],
        )
