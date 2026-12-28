"""BatonOrch Core exports."""

from baton_orch.core.contract_validator import ContractValidationResult, ContractValidator
from baton_orch.core.discovery import (
    DiscoveredTestCase,
    StepTargetRef,
    discover_adapter_test_cases,
    extract_step_target_ref,
)
from baton_orch.core.engine import LoadedWorkspace, OrchestratorEngine, RunOptions, RunOutcome, load_workspace
from baton_orch.core.env_projector import (
    ProjectedEnvResult,
    interpolate_template,
    load_master_profile,
    parse_dotenv_content,
    project_adapter_env,
)
from baton_orch.core.hub_server import OrchestratorHubServer, ReadinessGateEntry
from baton_orch.core.ledger import RunLedger, RunLedgerState
from baton_orch.core.preflight import read_text_entry_from_zip, run_adapter_preflights
from baton_orch.core.process_runner import RunProcessResult, kill_process_tree, run_process_in_group
from baton_orch.core.reporter import update_workspace_index_html, write_run_reports
from baton_orch.core.resource_lock import LockHandle, ResourceLockManager
from baton_orch.core.saga import SagaExecutionSummary, execute_saga_compensations
from baton_orch.core.schemas import (
    AdapterManifest,
    ScenarioManifest,
    WorkspaceManifest,
    load_yaml_file,
)
from baton_orch.core.secret_redactor import REDACTED, SECRET_KEY_PATTERN, SecretRedactor
from baton_orch.core.ui_server import UiServerHandle, start_report_ui_server
from baton_orch.core.validator import StaticValidationReport, ValidationIssue, validate_scenario_static
from baton_orch.core.video_composer import (
    VideoComposeResult,
    compose_unified_video,
    is_ffmpeg_available,
    map_timestamps_to_video_offsets,
    parse_resolution,
    probe_video_dimensions,
    probe_video_duration,
)

__all__ = [
    "AdapterManifest",
    "ContractValidationResult",
    "ContractValidator",
    "DiscoveredTestCase",
    "LoadedWorkspace",
    "LockHandle",
    "OrchestratorEngine",
    "OrchestratorHubServer",
    "ProjectedEnvResult",
    "REDACTED",
    "ReadinessGateEntry",
    "ResourceLockManager",
    "RunLedger",
    "RunLedgerState",
    "RunOptions",
    "RunOutcome",
    "RunProcessResult",
    "SECRET_KEY_PATTERN",
    "SagaExecutionSummary",
    "ScenarioManifest",
    "SecretRedactor",
    "StaticValidationReport",
    "StepTargetRef",
    "UiServerHandle",
    "ValidationIssue",
    "VideoComposeResult",
    "WorkspaceManifest",
    "compose_unified_video",
    "discover_adapter_test_cases",
    "execute_saga_compensations",
    "extract_step_target_ref",
    "interpolate_template",
    "is_ffmpeg_available",
    "kill_process_tree",
    "load_master_profile",
    "load_workspace",
    "load_yaml_file",
    "map_timestamps_to_video_offsets",
    "parse_dotenv_content",
    "parse_resolution",
    "probe_video_dimensions",
    "probe_video_duration",
    "project_adapter_env",
    "read_text_entry_from_zip",
    "run_adapter_preflights",
    "run_process_in_group",
    "start_report_ui_server",
    "update_workspace_index_html",
    "validate_scenario_static",
    "write_run_reports",
]
