"""JSON Schema Draft 2020-12 contract validator with deterministic field diffs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from jsonschema import Draft202012Validator, FormatChecker


@dataclass
class ContractValidationResult:
    valid: bool
    errors: List[Dict[str, Any]] = field(default_factory=list)


class ContractValidator:
    def __init__(self) -> None:
        self._format_checker = FormatChecker()
        self._compiled: Dict[str, Draft202012Validator] = {}
        self._schema_paths: Dict[str, str] = {}

    def register_schema_file(self, event_name: str, schema_file_path: str | Path) -> None:
        abs_path = Path(schema_file_path).resolve()
        if not abs_path.exists():
            raise FileNotFoundError(
                f'Contract schema file not found for event "{event_name}": {abs_path}'
            )
        raw = abs_path.read_text(encoding="utf-8")
        try:
            schema_json = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f'Invalid JSON in contract schema "{abs_path}": {exc}') from None
        Draft202012Validator.check_schema(schema_json)
        self._compiled[event_name] = Draft202012Validator(
            schema_json, format_checker=self._format_checker
        )
        self._schema_paths[event_name] = str(abs_path)

    def register_inline_schema(self, event_name: str, schema_json: Dict[str, Any]) -> None:
        Draft202012Validator.check_schema(schema_json)
        self._compiled[event_name] = Draft202012Validator(
            schema_json, format_checker=self._format_checker
        )
        self._schema_paths[event_name] = "<inline>"

    def has_schema(self, event_name: str) -> bool:
        return event_name in self._compiled

    def validate(self, event_name: str, payload: Any) -> ContractValidationResult:
        validator = self._compiled.get(event_name)
        if validator is None:
            return ContractValidationResult(valid=True, errors=[])
        raw_errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.absolute_path))
        if not raw_errors:
            return ContractValidationResult(valid=True, errors=[])
        errors: List[Dict[str, Any]] = []
        for err in raw_errors:
            pointer = "/" + "/".join(str(p) for p in err.absolute_path) if err.absolute_path else "/"
            errors.append(
                {
                    "path": pointer,
                    "keyword": str(err.validator),
                    "message": err.message,
                    "params": {"validator_value": _safe_param(err.validator_value)},
                }
            )
        return ContractValidationResult(valid=False, errors=errors)

    def format_errors(self, event_name: str, res: ContractValidationResult) -> str:
        if res.valid:
            return ""
        schema_ref = self._schema_paths.get(event_name, "inline")
        lines = [f"  - {e['path']} ({e['keyword']}): {e['message']}" for e in res.errors]
        return f'Contract violation for event "{event_name}" ({schema_ref}):\n' + "\n".join(lines)


def _safe_param(v: Any) -> Any:
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, dict)):
        return v
    return str(v)
