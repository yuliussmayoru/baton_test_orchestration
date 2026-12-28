"""Pydantic v2 manifest schemas for workspace, adapter, and scenario YAML files."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Dict, List, Literal, Optional, Type, TypeVar, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

TModel = TypeVar("TModel", bound=BaseModel)


class EnvProjectionRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str = Field(min_length=1)
    secret: bool = False
    required: bool = True
    default: Optional[str] = None


class EnvProjectionStatic(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str
    secret: bool = False


EnvProjectionValue = Union[str, EnvProjectionRef, EnvProjectionStatic]


class HttpPreflightCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    type: Literal["http"]
    url: str = Field(min_length=1)
    method: Literal["GET", "HEAD", "POST"] = "GET"
    expect_status: int = 200
    timeout_ms: int = Field(default=5000, gt=0)


class FileExistsPreflightCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    type: Literal["file_exists"]
    path: str = Field(min_length=1)


class AssertNotMatchesPreflightCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    type: Literal["assert_not_matches"]
    value: str
    pattern: str = Field(min_length=1)
    reason: Optional[str] = None


class CommandPreflightCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    type: Literal["command"]
    command: List[str] = Field(min_length=1)
    cwd: Optional[str] = None
    timeout_ms: int = Field(default=10000, gt=0)


class ZipEnvMatchPreflightCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    type: Literal["zip_env_match"]
    zip_path: str = Field(min_length=1)
    entry_path: str = Field(min_length=1)
    key: str = Field(min_length=1)
    expected: str = Field(min_length=1)


PreflightCheck = Annotated[
    Union[
        HttpPreflightCheck,
        FileExistsPreflightCheck,
        AssertNotMatchesPreflightCheck,
        CommandPreflightCheck,
        ZipEnvMatchPreflightCheck,
    ],
    Field(discriminator="type"),
]

SupportedFramework = Literal["playwright", "appium", "katalon", "custom"]


class AdapterDiscovery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scan_dirs: Optional[List[str]] = None
    tag_pattern: str = Field(default=r"@orch-[A-Za-z0-9_:-]+", min_length=1)


class AdapterCommandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: List[str] = Field(min_length=1)
    timeout_ms: int = Field(default=60000, gt=0)


class AdapterInvokeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: List[str] = Field(min_length=1)
    env_extra: Dict[str, str] = Field(default_factory=dict)


class RemoteAuthSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["hmac", "bearer", "none"] = "hmac"
    key_id: Optional[str] = None
    secret: Optional[str] = None
    token: Optional[str] = None


class RemoteAdapterSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1)
    app: Optional[str] = None
    auth: RemoteAuthSpec = Field(default_factory=RemoteAuthSpec)
    tls_ca: Optional[str] = None
    tls_client_cert: Optional[str] = None
    tls_client_key: Optional[str] = None
    verify_tls: bool = True
    timeout_ms: int = Field(default=30000, gt=0)


class AdapterManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    framework: SupportedFramework = "custom"
    cwd: str = Field(default=".", min_length=1)
    strict_env: bool = True
    passthrough_env: List[str] = Field(default_factory=list)
    discovery: Optional[AdapterDiscovery] = None
    prepare: Optional[AdapterCommandConfig] = None
    preflight: List[PreflightCheck] = Field(default_factory=list)
    env_projection: Dict[str, EnvProjectionValue] = Field(default_factory=dict)
    invoke: AdapterInvokeConfig
    compensate: Optional[AdapterCommandConfig] = None
    remote: Optional[RemoteAdapterSpec] = None


class HttpReadinessProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1)
    expect_status: int = 200


class ReadinessGate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: Optional[List[str]] = None
    http: Optional[HttpReadinessProbe] = None
    interval_ms: int = Field(default=500, gt=0)
    timeout_ms: int = Field(default=15000, gt=0)


class BeginningConditionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_events: List[str] = Field(min_length=1)
    mode: Literal["pre_stage", "in_session", "both"] = "pre_stage"
    verify_command: Optional[List[str]] = None
    verify_tag: Optional[str] = None
    timeout_ms: int = Field(default=30000, gt=0)
    strict: bool = True
    description: Optional[str] = None


class ParticipantSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    adapter: str = Field(min_length=1)
    args: List[str] = Field(default_factory=list)
    target_tag: Optional[str] = None
    target_suite: Optional[str] = None
    env: Dict[str, str] = Field(default_factory=dict)
    produces: List[str] = Field(default_factory=list)
    consumes: List[str] = Field(default_factory=list)
    beginning_condition: Optional[BeginningConditionSpec] = None
    timeout_ms: Optional[int] = Field(default=None, gt=0)
    readiness_after_emit: Dict[str, ReadinessGate] = Field(default_factory=dict)


class SequentialStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    mode: Literal["sequential"]
    adapter: str = Field(min_length=1)
    args: List[str] = Field(default_factory=list)
    target_tag: Optional[str] = None
    target_suite: Optional[str] = None
    env: Dict[str, str] = Field(default_factory=dict)
    produces: List[str] = Field(default_factory=list)
    consumes: List[str] = Field(default_factory=list)
    beginning_condition: Optional[BeginningConditionSpec] = None
    timeout_ms: Optional[int] = Field(default=None, gt=0)
    retries: int = Field(default=0, ge=0)
    readiness_after_emit: Dict[str, ReadinessGate] = Field(default_factory=dict)


class ConcurrentStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    mode: Literal["concurrent"]
    timeout_ms: Optional[int] = Field(default=None, gt=0)
    participants: List[ParticipantSpec] = Field(min_length=2)


ScenarioStep = Annotated[
    Union[SequentialStep, ConcurrentStep],
    Field(discriminator="mode"),
]


class RecordingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    headed: bool = False
    resolution: str = "1920x1080"
    fps: int = Field(default=30, ge=10, le=60)
    transition_card_ms: int = Field(default=1500, ge=0, le=10000)
    show_overlay: bool = True

    @field_validator("resolution")
    @classmethod
    def _validate_resolution(cls, v: str) -> str:
        import re

        if not re.match(r"^\d+x\d+$", v):
            raise ValueError("resolution must match WIDTHxHEIGHT (e.g. 1920x1080)")
        return v


class ScenarioManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    version: str = "1"
    description: Optional[str] = None
    timeout_ms: int = Field(default=300000, gt=0)
    locks: List[str] = Field(default_factory=list)
    contracts: Dict[str, str] = Field(default_factory=dict)
    recording: Optional[RecordingConfig] = None
    steps: List[ScenarioStep] = Field(min_length=1)


class ResourceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    concurrency: int = Field(default=1, gt=0)


class HubNetworkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=0, ge=0, le=65535)
    advertise_url: Optional[str] = None
    tls_cert: Optional[str] = None
    tls_key: Optional[str] = None
    tls_ca: Optional[str] = None
    max_upload_bytes: int = Field(default=500 * 1024 * 1024, gt=0)


class WorkspaceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = "1"
    workspace: str = Field(min_length=1)
    default_profile: str = Field(min_length=1)
    reports_dir: str = "./reports"
    ledger_dir: str = "./.orch/ledger"
    locks_dir: str = "./.orch/locks"
    hub: Optional[HubNetworkConfig] = None
    resources: Dict[str, ResourceSpec] = Field(default_factory=dict)
    adapters: Dict[str, str]


def load_yaml_file(file_path: str | Path, model: Type[TModel]) -> TModel:
    abs_path = Path(file_path).resolve()
    if not abs_path.exists():
        raise FileNotFoundError(f"Manifest file not found: {abs_path}")
    parsed = yaml.safe_load(abs_path.read_text(encoding="utf-8"))
    try:
        return model.model_validate(parsed)
    except ValidationError as exc:
        lines = [
            f"  - {'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise ValueError(f"Invalid manifest {abs_path}:\n" + "\n".join(lines)) from None
