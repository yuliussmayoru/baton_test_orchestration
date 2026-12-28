"""LIFO Saga compensation engine with stage-scoped rollback and env re-projection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Set

from baton_orch.core.ledger import RunLedger
from baton_orch.core.process_runner import RunProcessResult, run_process_in_group
from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import TimelineEntry


@dataclass
class SagaExecutionSummary:
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    errors: List[str] = field(default_factory=list)


def execute_saga_compensations(
    *,
    compensations: List[Dict[str, Any]],
    default_cwd: str | Path,
    base_env: Mapping[str, str],
    ledger: RunLedger,
    redactor: SecretRedactor,
    only_stages: Optional[Set[str]] = None,
    resolve_env: Optional[Callable[[Dict[str, Any]], Dict[str, str]]] = None,
    execute_command: Optional[Callable[[Dict[str, Any], Dict[str, str], int], RunProcessResult]] = None,
    timeout_ms: int = 30000,
    on_timeline: Optional[Callable[[TimelineEntry], None]] = None,
) -> SagaExecutionSummary:
    summary = SagaExecutionSummary()

    # Strict LIFO order (most recently registered cleaned up first)
    targets = [
        c
        for c in reversed(compensations)
        if c.get("status") == "registered"
        and (only_stages is None or c.get("stage_id") in only_stages)
    ]

    for comp in targets:
        summary.attempted += 1
        cwd = comp.get("cwd") or str(default_cwd)
        resolved_base = resolve_env(comp) if resolve_env is not None else dict(base_env)
        env: Dict[str, str] = {
            **resolved_base,
            **(comp.get("env") or {}),
            "ORCH_COMPENSATION_ID": str(comp["id"]),
            "ORCH_COMPENSATION_RESOURCE_TYPE": str(comp["resource_type"]),
            "ORCH_COMPENSATION_RESOURCE_REF": str(comp["resource_ref"]),
            "ORCH_STAGE_ID": str(comp["stage_id"]),
        }

        try:
            if execute_command is not None:
                res = execute_command(comp, env, timeout_ms)
            else:
                res = run_process_in_group(
                    command=list(comp["command"]),
                    cwd=cwd,
                    env=env,
                    timeout_ms=timeout_ms,
                    redactor=redactor,
                )
            executed_at = datetime.now(timezone.utc).isoformat()
            if res.exit_code == 0 and not res.timed_out:
                comp["status"] = "executed"
                comp["executed_at"] = executed_at
                summary.succeeded += 1
                ledger.append(
                    "compensation_result",
                    {"id": comp["id"], "status": "executed", "executed_at": executed_at},
                )
                entry = TimelineEntry(
                    timestamp=executed_at,
                    type="COMPENSATION_EXEC",
                    stage_id=comp.get("stage_id"),
                    participant=comp.get("participant"),
                    message=f"Compensation {comp['id']} ({comp['resource_type']}:{comp['resource_ref']}) succeeded",
                )
                ledger.append("timeline", entry)
                if on_timeline:
                    on_timeline(entry)
            else:
                err_msg = f"exit={res.exit_code} timedOut={res.timed_out}: {res.stderr.strip() or res.stdout.strip()}"
                comp["status"] = "failed"
                comp["executed_at"] = executed_at
                comp["error"] = err_msg
                summary.failed += 1
                summary.errors.append(f"{comp['id']} ({comp['resource_type']}:{comp['resource_ref']}): {err_msg}")
                ledger.append(
                    "compensation_result",
                    {
                        "id": comp["id"],
                        "status": "failed",
                        "executed_at": executed_at,
                        "error": err_msg,
                    },
                )
                entry = TimelineEntry(
                    timestamp=executed_at,
                    type="COMPENSATION_EXEC",
                    stage_id=comp.get("stage_id"),
                    participant=comp.get("participant"),
                    fault_class="CLEANUP_FAIL",
                    message=f"Compensation {comp['id']} failed: {err_msg}",
                )
                ledger.append("timeline", entry)
                if on_timeline:
                    on_timeline(entry)
        except Exception as exc:  # noqa: BLE001
            executed_at = datetime.now(timezone.utc).isoformat()
            err_msg = str(exc)
            comp["status"] = "failed"
            comp["executed_at"] = executed_at
            comp["error"] = err_msg
            summary.failed += 1
            summary.errors.append(f"{comp['id']}: {err_msg}")
            ledger.append(
                "compensation_result",
                {
                    "id": comp["id"],
                    "status": "failed",
                    "executed_at": executed_at,
                    "error": err_msg,
                },
            )

    return summary
