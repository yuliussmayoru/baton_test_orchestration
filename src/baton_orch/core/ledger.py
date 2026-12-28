"""Append-only JSONL run ledger with full replay support for resume & Saga cleanup."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import LedgerKind, to_clean_dict


@dataclass
class RunLedgerState:
    run_id: str
    meta: Dict[str, Any] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)
    traces: List[Dict[str, Any]] = field(default_factory=list)
    bdd_steps: List[Dict[str, Any]] = field(default_factory=list)
    beginning_conditions: List[Dict[str, Any]] = field(default_factory=list)
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    compensations: List[Dict[str, Any]] = field(default_factory=list)
    stages: List[Dict[str, Any]] = field(default_factory=list)
    timeline: List[Dict[str, Any]] = field(default_factory=list)


class RunLedger:
    def __init__(self, ledger_dir: str | Path, run_id: str, redactor: SecretRedactor) -> None:
        self.run_id = run_id
        self._redactor = redactor
        self._seq = 0
        self._lock = threading.Lock()
        d = Path(ledger_dir)
        d.mkdir(parents=True, exist_ok=True)
        self.ledger_path = d / f"{run_id}.jsonl"

    def append(self, kind: LedgerKind, data: Any) -> None:
        safe_data = self._redactor.redact_value(to_clean_dict(data))
        with self._lock:
            self._seq += 1
            record = {
                "seq": self._seq,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "kind": kind,
                "data": safe_data,
            }
            with self.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    @staticmethod
    def load(ledger_dir: str | Path, run_id: str) -> RunLedgerState:
        ledger_path = Path(ledger_dir) / f"{run_id}.jsonl"
        if not ledger_path.exists():
            raise FileNotFoundError(f'Ledger not found for run_id "{run_id}": {ledger_path}')

        state = RunLedgerState(run_id=run_id)
        comp_map: Dict[str, Dict[str, Any]] = {}

        for raw_line in ledger_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            rec = json.loads(line)
            kind = rec.get("kind")
            data = rec.get("data")
            if kind == "run_meta" and isinstance(data, dict):
                state.meta.update(data)
            elif kind == "event":
                state.events.append(data)
            elif kind == "trace":
                state.traces.append(data)
            elif kind == "bdd_step" and isinstance(data, dict):
                sid = data.get("id")
                idx = next((i for i, s in enumerate(state.bdd_steps) if s.get("id") == sid), -1)
                if idx >= 0:
                    state.bdd_steps[idx] = data
                else:
                    state.bdd_steps.append(data)
            elif kind == "beginning_condition" and isinstance(data, dict):
                state.beginning_conditions.append(data)
            elif kind == "artifact":
                state.artifacts.append(data)
            elif kind == "compensation_register" and isinstance(data, dict):
                comp_map[str(data["id"])] = dict(data)
            elif kind == "compensation_result" and isinstance(data, dict):
                cid = str(data.get("id"))
                existing = comp_map.get(cid)
                if existing is not None:
                    existing["status"] = data.get("status", existing.get("status"))
                    existing["executed_at"] = data.get("executed_at")
                    if data.get("error"):
                        existing["error"] = data["error"]
            elif kind == "stage_result":
                state.stages.append(data)
            elif kind == "timeline":
                state.timeline.append(data)

        state.compensations = list(comp_map.values())
        return state
