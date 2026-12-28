"""Core domain types for BatonOrch (Layer 1 — strictly domain-agnostic)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Literal, Optional

FaultClass = Literal[
    "NONE",
    "VALIDATION_FAIL",
    "PREFLIGHT_FAIL",
    "LOCK_BUSY",
    "SCHEMA_VIOLATION",
    "BEGINNING_CONDITION_FAIL",
    "PRODUCER_CRASHED",
    "BARRIER_TIMEOUT",
    "READINESS_TIMEOUT",
    "TEST_ASSERTION_FAIL",
    "STAGE_TIMEOUT",
    "CLEANUP_FAIL",
    "INTERNAL_ERROR",
]

DbOperation = Literal["SELECT", "INSERT", "UPDATE", "DELETE", "DDL", "OTHER"]

TimelineType = Literal[
    "RUN_START",
    "PREFLIGHT",
    "LOCK_ACQUIRE",
    "STAGE_START",
    "PARTICIPANT_START",
    "EVENT_EMIT",
    "EVENT_SCHEMA_ERROR",
    "EVENT_WAIT_START",
    "EVENT_WAIT_RESOLVED",
    "EVENT_WAIT_ABORTED",
    "READINESS_CHECK",
    "BEGINNING_CONDITION_CHECK",
    "TRACE_RECORD",
    "BDD_STEP",
    "ARTIFACT_ATTACH",
    "VIDEO_COMPOSED",
    "COMPENSATION_REGISTER",
    "COMPENSATION_EXEC",
    "PARTICIPANT_END",
    "STAGE_END",
    "LOCK_RELEASE",
    "RUN_END",
]

LedgerKind = Literal[
    "run_meta",
    "timeline",
    "event",
    "trace",
    "bdd_step",
    "beginning_condition",
    "artifact",
    "compensation_register",
    "compensation_result",
    "stage_result",
]


def to_clean_dict(obj: Any) -> Any:
    """Recursively convert dataclasses to JSON-ready dicts, dropping None optional keys."""
    if hasattr(obj, "__dataclass_fields__"):
        out: Dict[str, Any] = {}
        for k, v in asdict(obj).items():
            if v is None:
                continue
            out[k] = to_clean_dict(v)
        return out
    if isinstance(obj, list):
        return [to_clean_dict(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_clean_dict(v) for k, v in obj.items()}
    return obj


@dataclass
class EventEnvelope:
    run_id: str
    event: str
    schema_version: str
    producer: str
    stage_id: str
    timestamp: str
    payload: Any
    step_id: Optional[str] = None
    video_offset_sec: Optional[float] = None


@dataclass
class TraceRecord:
    id: str
    run_id: str
    stage_id: str
    participant: str
    timestamp: str
    kind: Literal["http", "db", "step", "note"]
    label: str
    method: Optional[str] = None
    url: Optional[str] = None
    status_code: Optional[int] = None
    duration_ms: Optional[int] = None
    request: Any = None
    response: Any = None
    db_name: Optional[str] = None
    db_table: Optional[str] = None
    db_operation: Optional[DbOperation] = None
    sql: Optional[str] = None
    row_count: Optional[int] = None
    affected_rows: Optional[int] = None
    video_offset_sec: Optional[float] = None


@dataclass
class BddStepRecord:
    id: str
    run_id: str
    stage_id: str
    participant: str
    feature_name: str
    scenario_name: str
    keyword: str
    text: str
    status: Literal["passed", "failed", "skipped", "running"]
    started_at: str
    ended_at: Optional[str] = None
    duration_ms: Optional[int] = None
    video_start_sec: Optional[float] = None
    video_end_sec: Optional[float] = None
    error: Optional[str] = None


@dataclass
class BeginningConditionCheck:
    field: str
    operator: str
    expected: Any
    actual: Any
    passed: bool
    message: Optional[str] = None


@dataclass
class BeginningConditionReport:
    id: str
    run_id: str
    stage_id: str
    participant: str
    source_event: str
    mode: Literal["pre_stage", "in_session", "both"]
    passed: bool
    duration_ms: int
    timestamp: str
    checks: List[BeginningConditionCheck] = field(default_factory=list)
    error: Optional[str] = None


@dataclass
class VideoChapter:
    index: int
    stage_id: str
    participant: str
    adapter: str
    mode: Literal["sequential", "concurrent"]
    label: str
    start_sec: float
    end_sec: float
    duration_sec: float
    transition_sec: float
    framework: Optional[str] = None
    source_started_at: Optional[str] = None
    source_ended_at: Optional[str] = None


@dataclass
class VideoComposition:
    output_path: str
    file_name: str
    width: int
    height: int
    fps: int
    duration_sec: float
    size_bytes: int
    chapters: List[VideoChapter] = field(default_factory=list)


@dataclass
class ArtifactRecord:
    id: str
    run_id: str
    stage_id: str
    participant: str
    kind: str
    label: str
    original_path: str
    stored_path: str
    size_bytes: int
    timestamp: str
    step_id: Optional[str] = None


@dataclass
class CompensationRecord:
    id: str
    run_id: str
    stage_id: str
    participant: str
    resource_type: str
    resource_ref: str
    command: List[str]
    timestamp: str
    status: Literal["registered", "executed", "failed"] = "registered"
    adapter: Optional[str] = None
    cwd: Optional[str] = None
    env: Optional[Dict[str, str]] = None
    executed_at: Optional[str] = None
    error: Optional[str] = None


@dataclass
class TimelineEntry:
    timestamp: str
    type: TimelineType
    message: str
    stage_id: Optional[str] = None
    participant: Optional[str] = None
    fault_class: Optional[FaultClass] = None
    data: Any = None


@dataclass
class ParticipantResult:
    id: str
    stage_id: str
    adapter: str
    status: Literal["passed", "failed", "timed_out", "aborted"]
    exit_code: Optional[int]
    signal: Optional[str]
    duration_ms: int
    fault_class: FaultClass
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    error: Optional[str] = None
    stdout_log_path: Optional[str] = None
    stderr_log_path: Optional[str] = None


@dataclass
class StageResult:
    id: str
    mode: Literal["sequential", "concurrent"]
    status: Literal["passed", "failed", "skipped"]
    duration_ms: int
    fault_class: FaultClass
    participants: List[ParticipantResult] = field(default_factory=list)
    started_at: Optional[str] = None
    ended_at: Optional[str] = None


@dataclass
class PreflightResult:
    adapter: str
    name: str
    ok: bool
    message: str
    duration_ms: int


@dataclass
class RunReport:
    run_id: str
    scenario_name: str
    scenario_path: str
    workspace_path: str
    profile_path: str
    status: Literal["passed", "failed"]
    fault_class: FaultClass
    started_at: str
    ended_at: str
    duration_ms: int
    preflight: List[PreflightResult] = field(default_factory=list)
    stages: List[StageResult] = field(default_factory=list)
    events: List[EventEnvelope] = field(default_factory=list)
    traces: List[TraceRecord] = field(default_factory=list)
    bdd_steps: List[BddStepRecord] = field(default_factory=list)
    beginning_conditions: List[BeginningConditionReport] = field(default_factory=list)
    artifacts: List[ArtifactRecord] = field(default_factory=list)
    compensations: List[CompensationRecord] = field(default_factory=list)
    timeline: List[TimelineEntry] = field(default_factory=list)
    resumed_from_run_id: Optional[str] = None
    resumed_from_stage: Optional[str] = None
    fault_summary: Optional[str] = None
    video_composition: Optional[VideoComposition] = None


@dataclass
class LedgerRecord:
    seq: int
    timestamp: str
    kind: LedgerKind
    data: Any
