"""Beginning Condition Guard SDK — deterministic downstream precondition gate."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence


class BeginningConditionError(AssertionError):
    """Raised when a stage's Beginning Condition verification fails."""

    fault_class = "BEGINNING_CONDITION_FAIL"

    def __init__(self, source_event: str, failed_checks: List[Dict[str, Any]]) -> None:
        self.source_event = source_event
        self.failed_checks = failed_checks
        lines = [
            f"  - {c['field']} ({c['operator']}): expected={c.get('expected')!r}, actual={c.get('actual')!r}"
            + (f" [{c['message']}]" if c.get("message") else "")
            for c in failed_checks
        ]
        super().__init__(
            f"[BEGINNING_CONDITION_FAIL] Beginning condition for \"{source_event}\" failed "
            f"({len(failed_checks)} mismatch(es)):\n" + "\n".join(lines)
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_item_key(item: Any) -> str:
    if isinstance(item, (str, int, float, bool)) or item is None:
        return str(item)
    return repr(item)


class BeginningConditionGuard:
    """Collects deterministic checks comparing upstream JSON contract vs downstream reality."""

    def __init__(
        self,
        *,
        source_event: str,
        payload: Dict[str, Any],
        mode: str = "pre_stage",
        reporter: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.source_event = source_event
        self.payload = payload
        self.mode = mode
        self._reporter = reporter
        self._checks: List[Dict[str, Any]] = []
        self._start_mono = time.monotonic()

    @property
    def checks(self) -> List[Dict[str, Any]]:
        return list(self._checks)

    @property
    def all_passed(self) -> bool:
        return all(bool(c["passed"]) for c in self._checks)

    def _add(
        self,
        field: str,
        operator: str,
        expected: Any,
        actual: Any,
        passed: bool,
        message: Optional[str] = None,
    ) -> "BeginningConditionGuard":
        entry: Dict[str, Any] = {
            "field": field,
            "operator": operator,
            "expected": expected,
            "actual": actual,
            "passed": bool(passed),
        }
        if message:
            entry["message"] = message
        self._checks.append(entry)
        return self

    def equals(
        self, field: str, expected: Any, actual: Any, message: Optional[str] = None
    ) -> "BeginningConditionGuard":
        return self._add(field, "equals", expected, actual, actual == expected, message)

    def not_empty(
        self, field: str, actual: Any, message: Optional[str] = None
    ) -> "BeginningConditionGuard":
        if actual is None:
            ok = False
        elif isinstance(actual, (str, list, tuple, dict, set)):
            ok = len(actual) > 0
        else:
            ok = True
        return self._add(field, "not_empty", "<non-empty>", actual, ok, message)

    def count_equals(
        self,
        field: str,
        expected_count: int,
        actual_collection: Sequence[Any] | Iterable[Any],
        message: Optional[str] = None,
    ) -> "BeginningConditionGuard":
        items = list(actual_collection)
        actual_count = len(items)
        return self._add(
            field, "count_equals", expected_count, actual_count, actual_count == expected_count, message
        )

    def contains(
        self,
        field: str,
        expected_item: Any,
        actual_collection: Iterable[Any],
        message: Optional[str] = None,
    ) -> "BeginningConditionGuard":
        items = list(actual_collection)
        ok = expected_item in items
        return self._add(field, "contains", expected_item, items, ok, message)

    def set_equals(
        self,
        field: str,
        expected_items: Iterable[Any],
        actual_items: Iterable[Any],
        message: Optional[str] = None,
    ) -> "BeginningConditionGuard":
        exp_list = list(expected_items)
        act_list = list(actual_items)
        exp_set = {_normalize_item_key(x) for x in exp_list}
        act_set = {_normalize_item_key(x) for x in act_list}
        missing = sorted(exp_set - act_set)
        extra = sorted(act_set - exp_set)
        ok = not missing and not extra
        detail = message
        if not ok and not detail:
            parts = []
            if missing:
                parts.append(f"missing={missing}")
            if extra:
                parts.append(f"extra={extra}")
            detail = ", ".join(parts)
        return self._add(field, "set_equals", sorted(exp_set), sorted(act_set), ok, detail)

    def subset_of(
        self,
        field: str,
        expected_items: Iterable[Any],
        actual_items: Iterable[Any],
        message: Optional[str] = None,
    ) -> "BeginningConditionGuard":
        exp_set = {_normalize_item_key(x) for x in expected_items}
        act_set = {_normalize_item_key(x) for x in actual_items}
        missing = sorted(exp_set - act_set)
        ok = not missing
        detail = message or (f"missing={missing}" if missing else None)
        return self._add(field, "subset_of", sorted(exp_set), sorted(act_set), ok, detail)

    def check(
        self,
        field: str,
        ok: bool,
        *,
        expected: Any = True,
        actual: Any = None,
        operator: str = "custom",
        message: Optional[str] = None,
    ) -> "BeginningConditionGuard":
        return self._add(
            field, operator, expected, bool(ok) if actual is None else actual, bool(ok), message
        )

    def build_report(self) -> Dict[str, Any]:
        failed = [c for c in self._checks if not c["passed"]]
        duration_ms = max(0, int((time.monotonic() - self._start_mono) * 1000))
        report: Dict[str, Any] = {
            "source_event": self.source_event,
            "mode": self.mode,
            "passed": len(failed) == 0,
            "checks": self._checks,
            "duration_ms": duration_ms,
            "timestamp": _now_iso(),
        }
        if failed:
            report["error"] = "; ".join(
                f"{c['field']} ({c['operator']}): expected={c.get('expected')!r} actual={c.get('actual')!r}"
                for c in failed
            )
        return report

    def verify_or_raise(self) -> Dict[str, Any]:
        report = self.build_report()
        if self._reporter is not None:
            self._reporter(report)
        failed = [c for c in self._checks if not c["passed"]]
        if failed:
            raise BeginningConditionError(self.source_event, failed)
        return report
