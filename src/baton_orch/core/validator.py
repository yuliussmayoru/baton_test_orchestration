"""Static scenario validator: contracts, DAG producers, deadlocks, env, discovery."""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Literal, Mapping, Optional, Set

from baton_orch.core.contract_validator import ContractValidator
from baton_orch.core.discovery import (
    DiscoveredTestCase,
    discover_adapter_test_cases,
    extract_step_target_ref,
)
from baton_orch.core.env_projector import interpolate_template, project_adapter_env
from baton_orch.core.schemas import (
    AdapterManifest,
    ScenarioManifest,
    SequentialStep,
    WorkspaceManifest,
)


@dataclass
class ValidationIssue:
    level: Literal["error", "warning"]
    code: str
    message: str


@dataclass
class StaticValidationReport:
    valid: bool
    issues: List[ValidationIssue] = field(default_factory=list)


def validate_scenario_static(
    *,
    workspace: WorkspaceManifest,
    workspace_dir: str | Path,
    scenario: ScenarioManifest,
    scenario_dir: str | Path,
    adapters: Mapping[str, AdapterManifest],
    master_env: Mapping[str, str],
    preloaded_events: Optional[Iterable[str]] = None,
    inline_schemas: Optional[Mapping[str, dict]] = None,
    strict_discovery: bool = False,
) -> StaticValidationReport:
    del workspace_dir
    issues: List[ValidationIssue] = []
    validator = ContractValidator()
    discovered_cache: Dict[str, List[DiscoveredTestCase]] = {}

    def _check_discovery(
        adapter: AdapterManifest,
        stage_id: str,
        args: List[str],
        target_tag: Optional[str],
        target_suite: Optional[str],
    ) -> None:
        target = extract_step_target_ref(
            adapter.framework or "custom",
            args,
            target_tag=target_tag,
            target_suite=target_suite,
        )
        if target is None or adapter.remote is not None or not Path(adapter.cwd).exists():
            return
        if adapter.name not in discovered_cache:
            discovered_cache[adapter.name] = discover_adapter_test_cases(adapter)
        found = any(d.kind == target.kind and d.ref == target.ref for d in discovered_cache[adapter.name])
        if not found:
            issues.append(
                ValidationIssue(
                    level="error" if strict_discovery else "warning",
                    code="TARGET_TEST_NOT_FOUND",
                    message=(
                        f'Stage "{stage_id}" targets {target.kind} "{target.ref}" in adapter '
                        f'"{adapter.name}" ({adapter.framework}), but it was not found by static discovery'
                    ),
                )
            )

    # 1. Locks
    for lock_name in scenario.locks or []:
        if lock_name not in workspace.resources:
            issues.append(
                ValidationIssue(
                    level="warning",
                    code="UNDECLARED_LOCK",
                    message=f'Lock "{lock_name}" is not declared in workspace.resources (will default to concurrency=1)',
                )
            )

    # 2. Contract schemas (file-based + inline Python DSL schemas)
    s_dir = Path(scenario_dir).resolve()
    for ev_name, rel_schema in (scenario.contracts or {}).items():
        abs_schema = (s_dir / rel_schema).resolve()
        try:
            validator.register_schema_file(ev_name, abs_schema)
        except Exception as exc:  # noqa: BLE001
            issues.append(
                ValidationIssue(
                    level="error",
                    code="INVALID_CONTRACT_SCHEMA",
                    message=str(exc),
                )
            )
    for ev_name, schema_dict in (inline_schemas or {}).items():
        try:
            validator.register_inline_schema(ev_name, dict(schema_dict))
        except Exception as exc:  # noqa: BLE001
            issues.append(
                ValidationIssue(
                    level="error",
                    code="INVALID_CONTRACT_SCHEMA",
                    message=f'Inline contract schema "{ev_name}" invalid: {exc}',
                )
            )

    # 3. Steps, adapters, env projection, DAG wiring, self-deadlock
    seen_stage_ids: Set[str] = set()
    available_events: Set[str] = set(preloaded_events or ())
    checked_adapters: Set[str] = set()

    def _check_adapter(adapter_name: str, stage_id: str, step_env: Optional[Dict[str, str]]) -> None:
        adapter = adapters.get(adapter_name)
        if adapter is None:
            issues.append(
                ValidationIssue(
                    level="error",
                    code="UNKNOWN_ADAPTER",
                    message=f'Stage "{stage_id}" references unknown adapter "{adapter_name}"',
                )
            )
            return
        if adapter.remote is not None:
            missing_remote: List[str] = []
            interpolate_template(adapter.remote.url, master_env, missing_remote)
            if adapter.remote.auth.key_id:
                interpolate_template(adapter.remote.auth.key_id, master_env, missing_remote)
            if adapter.remote.auth.secret:
                interpolate_template(adapter.remote.auth.secret, master_env, missing_remote)
            if adapter.remote.auth.token:
                interpolate_template(adapter.remote.auth.token, master_env, missing_remote)
            if missing_remote:
                issues.append(
                    ValidationIssue(
                        level="error",
                        code="MISSING_ENV_VAR",
                        message=(
                            f'Remote adapter "{adapter_name}" references missing master env key(s): '
                            f'{", ".join(sorted(set(missing_remote)))}'
                        ),
                    )
                )
        elif not Path(adapter.cwd).exists():
            issues.append(
                ValidationIssue(
                    level="error",
                    code="ADAPTER_CWD_MISSING",
                    message=f'Adapter "{adapter_name}" cwd does not exist: {adapter.cwd}',
                )
            )
        cache_key = f"{adapter_name}:{json.dumps(step_env or {}, sort_keys=True)}"
        if cache_key not in checked_adapters:
            checked_adapters.add(cache_key)
            proj = project_adapter_env(
                adapter=adapter,
                master_env=master_env,
                runtime_context={
                    "ORCH_HUB_URL": "http://127.0.0.1:0",
                    "ORCH_RUN_ID": "validate",
                    "ORCH_STAGE_ID": stage_id,
                    "ORCH_PARTICIPANT": stage_id,
                    "ORCH_ARTIFACT_DIR": str(Path(tempfile.gettempdir()) / "orch-validate"),
                },
                step_env=step_env,
            )
            if proj.missing_keys:
                issues.append(
                    ValidationIssue(
                        level="error",
                        code="MISSING_MASTER_ENV",
                        message=(
                            f'Adapter "{adapter_name}" (stage "{stage_id}") requires missing '
                            f"master profile env key(s): {', '.join(proj.missing_keys)}"
                        ),
                    )
                )

    for step in scenario.steps:
        if step.id in seen_stage_ids:
            issues.append(
                ValidationIssue(
                    level="error",
                    code="DUPLICATE_STAGE_ID",
                    message=f'Duplicate stage id "{step.id}"',
                )
            )
        seen_stage_ids.add(step.id)

        if isinstance(step, SequentialStep):
            _check_adapter(step.adapter, step.id, step.env)
            seq_adapter = adapters.get(step.adapter)
            if seq_adapter is not None:
                _check_discovery(seq_adapter, step.id, step.args, step.target_tag, step.target_suite)
            for ev in step.consumes:
                if ev not in available_events:
                    issues.append(
                        ValidationIssue(
                            level="error",
                            code="MISSING_PRODUCER",
                            message=f'Sequential stage "{step.id}" consumes event "{ev}", but no earlier stage produces it',
                        )
                    )
            if step.beginning_condition is not None:
                for ev in step.beginning_condition.from_events:
                    if ev not in available_events:
                        issues.append(
                            ValidationIssue(
                                level="error",
                                code="MISSING_PRODUCER",
                                message=f'BeginningCondition on stage "{step.id}" requires event "{ev}", but no earlier stage produces it',
                            )
                        )
            for ev in step.produces:
                if not validator.has_schema(ev):
                    issues.append(
                        ValidationIssue(
                            level="warning",
                            code="UNVALIDATED_EVENT",
                            message=f'Event "{ev}" produced by "{step.id}" has no JSON Schema in scenario.contracts',
                        )
                    )
                available_events.add(ev)
        else:
            seen_participants: Set[str] = set()
            local_producers: Dict[str, List[str]] = {}
            for p in step.participants:
                if p.id in seen_participants:
                    issues.append(
                        ValidationIssue(
                            level="error",
                            code="DUPLICATE_PARTICIPANT_ID",
                            message=f'Duplicate participant id "{p.id}" in concurrent stage "{step.id}"',
                        )
                    )
                seen_participants.add(p.id)
                _check_adapter(p.adapter, f"{step.id}.{p.id}", p.env)
                p_adapter = adapters.get(p.adapter)
                if p_adapter is not None:
                    _check_discovery(
                        p_adapter, f"{step.id}.{p.id}", p.args, p.target_tag, p.target_suite
                    )
                for ev in p.produces:
                    if not validator.has_schema(ev):
                        issues.append(
                            ValidationIssue(
                                level="warning",
                                code="UNVALIDATED_EVENT",
                                message=f'Event "{ev}" produced by "{step.id}.{p.id}" has no JSON Schema in scenario.contracts',
                            )
                        )
                    local_producers.setdefault(ev, []).append(p.id)

            for p in step.participants:
                for ev in p.consumes:
                    produced_before = ev in available_events
                    produced_locally = ev in local_producers
                    if not produced_before and not produced_locally:
                        issues.append(
                            ValidationIssue(
                                level="error",
                                code="MISSING_PRODUCER",
                                message=f'Concurrent participant "{step.id}.{p.id}" consumes "{ev}", which is never produced',
                            )
                        )
                    producers = local_producers.get(ev)
                    if not produced_before and producers == [p.id]:
                        issues.append(
                            ValidationIssue(
                                level="error",
                                code="CIRCULAR_WAIT",
                                message=f'Self-deadlock: participant "{step.id}.{p.id}" consumes "{ev}" which only it produces',
                            )
                        )

            available_events.update(local_producers.keys())

    return StaticValidationReport(
        valid=all(i.level != "error" for i in issues),
        issues=issues,
    )
