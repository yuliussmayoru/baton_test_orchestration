"""Python DSL for Workspace, Scenario, BeginningCondition, and Stage authoring."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Type, Union

from baton_orch.core.schemas import (
    AdapterManifest,
    BeginningConditionSpec,
    ConcurrentStep,
    ParticipantSpec,
    ReadinessGate,
    RecordingConfig,
    ResourceSpec,
    ScenarioManifest,
    ScenarioStep,
    SequentialStep,
    WorkspaceManifest,
)
from baton_orch.dsl.adapters import AdapterDef
from baton_orch.dsl.contracts import Contract, event_name_from_class

ContractRef = Union[Type[Contract], str]
AdapterRef = Union[AdapterDef, str]
BeginningConditionMode = Literal["pre_stage", "in_session", "both"]


def _resolve_event_name(ref: ContractRef) -> str:
    if isinstance(ref, str):
        return ref
    return event_name_from_class(ref)


def _resolve_adapter_name(ref: AdapterRef) -> str:
    if isinstance(ref, str):
        return ref
    return ref.name


def _collect_contract_schema(ref: ContractRef, schemas: Dict[str, Dict[str, Any]]) -> str:
    name = _resolve_event_name(ref)
    if isinstance(ref, type) and issubclass(ref, Contract):
        schemas[name] = ref.to_json_schema()
    return name


def _build_target_args(
    adapter_framework: str,
    target: Optional[str],
    args: Optional[Sequence[str]],
) -> List[str]:
    out = list(args or ())
    if not target:
        return out
    if adapter_framework == "playwright":
        if "--grep" not in out:
            out.extend(["--grep", target])
    elif adapter_framework == "appium":
        if not any(a.startswith("--tags=") or a == "--tags" for a in out):
            out.append(f"--tags={target}")
    elif adapter_framework == "katalon":
        if not any(a.startswith("-testSuitePath=") for a in out):
            out.append(f"-testSuitePath={target}")
    return out


@dataclass
class VerifierContext:
    """Context passed to an inline Python `BeginningCondition(verifier=...)` callable."""

    run_id: str
    stage_id: str
    participant: str
    adapter: str
    env: Dict[str, str]
    events: Dict[str, Any]
    cwd: str


@dataclass
class Recording:
    """Unified 1920x1080 cross-platform video recording configuration."""

    enabled: bool = True
    headed: bool = True
    resolution: str = "1920x1080"
    fps: int = 30
    transition_card_ms: int = 1500
    show_overlay: bool = True

    def to_config(self) -> RecordingConfig:
        return RecordingConfig(
            enabled=self.enabled,
            headed=self.headed,
            resolution=self.resolution,
            fps=self.fps,
            transition_card_ms=self.transition_card_ms,
            show_overlay=self.show_overlay,
        )


@dataclass
class BeginningCondition:
    """Explicit precondition gate verified against upstream JSON output before stage execution.

    - `from_contract`: single Contract class/event name or list of them.
    - `mode`:
      - `"pre_stage"`: fast fail-fast gate executed before the stage's main command (default).
      - `"in_session"`: verified inside the child runner session via `orch.begin_condition(...)`.
      - `"both"`: runs pre-stage gate AND requires in-session confirmation.
    - `verify_command`: optional CLI command executed inside the adapter's projected env.
    - `verify_tag`: optional tag invoked via the adapter's runner for verification.
    - `verifier`: optional inline Python callable `(guard, ctx) -> None`.
    - `strict`: when True, requires reported status `passed=True` (no silent bypass).
    """

    from_contract: Union[ContractRef, Sequence[ContractRef]]
    mode: BeginningConditionMode = "pre_stage"
    verify_command: Optional[Sequence[str]] = None
    verify_tag: Optional[str] = None
    verifier: Optional[Callable[[Any, VerifierContext], Any]] = None
    timeout_ms: int = 30000
    strict: bool = True
    description: Optional[str] = None

    @property
    def contract_refs(self) -> List[ContractRef]:
        if isinstance(self.from_contract, (list, tuple)):
            return list(self.from_contract)
        return [self.from_contract]

    @property
    def source_events(self) -> List[str]:
        return [_resolve_event_name(r) for r in self.contract_refs]

    def to_spec(self) -> BeginningConditionSpec:
        return BeginningConditionSpec(
            from_events=self.source_events,
            mode=self.mode,
            verify_command=list(self.verify_command) if self.verify_command else None,
            verify_tag=self.verify_tag,
            timeout_ms=self.timeout_ms,
            strict=self.strict,
            description=self.description,
        )


@dataclass
class Participant:
    id: str
    adapter: AdapterRef
    target: Optional[str] = None
    args: Sequence[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    produces: Sequence[ContractRef] = field(default_factory=list)
    consumes: Sequence[ContractRef] = field(default_factory=list)
    beginning_condition: Optional[BeginningCondition] = None
    timeout_ms: Optional[int] = None
    readiness_after_emit: Dict[str, ReadinessGate] = field(default_factory=dict)


@dataclass
class Stage:
    id: str
    adapter: AdapterRef
    target: Optional[str] = None
    args: Sequence[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    produces: Sequence[ContractRef] = field(default_factory=list)
    consumes: Sequence[ContractRef] = field(default_factory=list)
    beginning_condition: Optional[BeginningCondition] = None
    timeout_ms: Optional[int] = None
    retries: int = 0
    readiness_after_emit: Dict[str, ReadinessGate] = field(default_factory=dict)
    description: Optional[str] = None


@dataclass
class ConcurrentStage:
    id: str
    participants: Sequence[Participant]
    timeout_ms: Optional[int] = None
    description: Optional[str] = None


class Workspace:
    """Python-native equivalent of `orchestrator.yaml` + `adapters/*.yaml`."""

    def __init__(
        self,
        *,
        name: str,
        default_profile: str,
        adapters: Sequence[AdapterDef],
        locks: Optional[Mapping[str, int]] = None,
        reports_dir: str = "./reports",
        ledger_dir: str = "./.orch/ledger",
        locks_dir: str = "./.orch/locks",
        version: str = "1",
        source_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.name = name
        self.version = version
        self.default_profile = default_profile
        self.reports_dir = reports_dir
        self.ledger_dir = ledger_dir
        self.locks_dir = locks_dir
        self.locks = dict(locks or {})
        self.adapters: Dict[str, AdapterDef] = {a.name: a for a in adapters}
        self.source_path: Optional[Path] = Path(source_path).resolve() if source_path else None

    def get_adapter(self, name: str) -> AdapterDef:
        if name not in self.adapters:
            raise KeyError(f'Adapter "{name}" is not registered in workspace "{self.name}"')
        return self.adapters[name]

    def to_manifest(self) -> WorkspaceManifest:
        return WorkspaceManifest(
            version=self.version,
            workspace=self.name,
            default_profile=self.default_profile,
            reports_dir=self.reports_dir,
            ledger_dir=self.ledger_dir,
            locks_dir=self.locks_dir,
            resources={k: ResourceSpec(concurrency=v) for k, v in self.locks.items()},
            adapters={name: f"<python:{name}>" for name in self.adapters},
        )

    def to_adapter_manifests(self) -> Dict[str, AdapterManifest]:
        return {name: ad.to_manifest() for name, ad in self.adapters.items()}


@dataclass
class CompiledPythonScenario:
    scenario: ScenarioManifest
    workspace: Optional[Workspace]
    inline_schemas: Dict[str, Dict[str, Any]]
    inline_verifiers: Dict[str, Callable[[Any, VerifierContext], Any]]
    source_path: Optional[Path] = None


class Scenario:
    """Declarative Python-native E2E scenario builder (`@scenario.stage(...)` + fluent)."""

    def __init__(
        self,
        *,
        name: str,
        workspace: Optional[Workspace] = None,
        description: Optional[str] = None,
        timeout_ms: int = 300000,
        locks: Optional[Sequence[str]] = None,
        recording: Optional[Recording] = None,
        contracts: Optional[Sequence[Type[Contract]]] = None,
        version: str = "1",
    ) -> None:
        self.name = name
        self.version = version
        self.workspace = workspace
        self.description = description
        self.timeout_ms = timeout_ms
        self.locks = list(locks or ())
        self.recording = recording
        self.extra_contracts = list(contracts or ())
        self._items: List[Union[Stage, ConcurrentStage]] = []
        self._inline_verifiers: Dict[str, Callable[[Any, VerifierContext], Any]] = {}

    def stage(
        self,
        *,
        id: str,
        adapter: AdapterRef,
        target: Optional[str] = None,
        args: Optional[Sequence[str]] = None,
        env: Optional[Mapping[str, str]] = None,
        produces: Optional[Sequence[ContractRef]] = None,
        consumes: Optional[Sequence[ContractRef]] = None,
        beginning_condition: Optional[BeginningCondition] = None,
        timeout_ms: Optional[int] = None,
        retries: int = 0,
        readiness_after_emit: Optional[Mapping[str, ReadinessGate]] = None,
        description: Optional[str] = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator registering a sequential stage with optional BeginningCondition."""

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            st = Stage(
                id=id,
                adapter=adapter,
                target=target,
                args=list(args or ()),
                env=dict(env or {}),
                produces=list(produces or ()),
                consumes=list(consumes or ()),
                beginning_condition=beginning_condition,
                timeout_ms=timeout_ms,
                retries=retries,
                readiness_after_emit=dict(readiness_after_emit or {}),
                description=description or (fn.__doc__.strip() if fn.__doc__ else None),
            )
            self.add_stage(st)
            return fn

        return _decorator

    def add_stage(self, stage: Stage) -> "Scenario":
        self._items.append(stage)
        if stage.beginning_condition and stage.beginning_condition.verifier is not None:
            self._inline_verifiers[stage.id] = stage.beginning_condition.verifier
        return self

    def add_concurrent_stage(
        self,
        *,
        id: str,
        participants: Sequence[Participant],
        timeout_ms: Optional[int] = None,
        description: Optional[str] = None,
    ) -> "Scenario":
        cs = ConcurrentStage(
            id=id,
            participants=list(participants),
            timeout_ms=timeout_ms,
            description=description,
        )
        self._items.append(cs)
        for p in participants:
            if p.beginning_condition and p.beginning_condition.verifier is not None:
                self._inline_verifiers[f"{id}.{p.id}"] = p.beginning_condition.verifier
        return self

    def _framework_for(self, adapter_ref: AdapterRef) -> str:
        if isinstance(adapter_ref, AdapterDef):
            return adapter_ref.manifest.framework
        if self.workspace and adapter_ref in self.workspace.adapters:
            return self.workspace.adapters[adapter_ref].manifest.framework
        return "custom"

    def compile(self, source_path: Optional[Path] = None) -> CompiledPythonScenario:
        inline_schemas: Dict[str, Dict[str, Any]] = {}
        for c_cls in self.extra_contracts:
            _collect_contract_schema(c_cls, inline_schemas)

        steps: List[ScenarioStep] = []
        for item in self._items:
            if isinstance(item, Stage):
                ad_name = _resolve_adapter_name(item.adapter)
                fw = self._framework_for(item.adapter)
                consumes_list: List[str] = []
                for c_ref in item.consumes:
                    ev = _collect_contract_schema(c_ref, inline_schemas)
                    if ev not in consumes_list:
                        consumes_list.append(ev)
                bc_spec: Optional[BeginningConditionSpec] = None
                if item.beginning_condition is not None:
                    for c_ref in item.beginning_condition.contract_refs:
                        ev = _collect_contract_schema(c_ref, inline_schemas)
                        if ev not in consumes_list:
                            consumes_list.append(ev)
                    bc_spec = item.beginning_condition.to_spec()

                produces_list = [_collect_contract_schema(p_ref, inline_schemas) for p_ref in item.produces]
                target_tag = item.target if fw in ("playwright", "appium") else None
                target_suite = item.target if fw == "katalon" else None
                steps.append(
                    SequentialStep(
                        id=item.id,
                        mode="sequential",
                        adapter=ad_name,
                        args=_build_target_args(fw, item.target, item.args),
                        target_tag=target_tag,
                        target_suite=target_suite,
                        env=dict(item.env),
                        produces=produces_list,
                        consumes=consumes_list,
                        beginning_condition=bc_spec,
                        timeout_ms=item.timeout_ms,
                        retries=item.retries,
                        readiness_after_emit=dict(item.readiness_after_emit),
                    )
                )
            else:
                p_specs: List[ParticipantSpec] = []
                for p in item.participants:
                    ad_name = _resolve_adapter_name(p.adapter)
                    fw = self._framework_for(p.adapter)
                    consumes_list = []
                    for c_ref in p.consumes:
                        ev = _collect_contract_schema(c_ref, inline_schemas)
                        if ev not in consumes_list:
                            consumes_list.append(ev)
                    bc_spec = None
                    if p.beginning_condition is not None:
                        for c_ref in p.beginning_condition.contract_refs:
                            ev = _collect_contract_schema(c_ref, inline_schemas)
                            if ev not in consumes_list:
                                consumes_list.append(ev)
                        bc_spec = p.beginning_condition.to_spec()
                    produces_list = [_collect_contract_schema(p_ref, inline_schemas) for p_ref in p.produces]
                    p_specs.append(
                        ParticipantSpec(
                            id=p.id,
                            adapter=ad_name,
                            args=_build_target_args(fw, p.target, p.args),
                            target_tag=p.target if fw in ("playwright", "appium") else None,
                            target_suite=p.target if fw == "katalon" else None,
                            env=dict(p.env),
                            produces=produces_list,
                            consumes=consumes_list,
                            beginning_condition=bc_spec,
                            timeout_ms=p.timeout_ms,
                            readiness_after_emit=dict(p.readiness_after_emit),
                        )
                    )
                steps.append(
                    ConcurrentStep(
                        id=item.id,
                        mode="concurrent",
                        timeout_ms=item.timeout_ms,
                        participants=p_specs,
                    )
                )

        manifest = ScenarioManifest(
            name=self.name,
            version=self.version,
            description=self.description,
            timeout_ms=self.timeout_ms,
            locks=list(self.locks),
            contracts={},
            recording=self.recording.to_config() if self.recording else None,
            steps=steps,
        )
        return CompiledPythonScenario(
            scenario=manifest,
            workspace=self.workspace,
            inline_schemas=inline_schemas,
            inline_verifiers=dict(self._inline_verifiers),
            source_path=source_path,
        )


def _import_python_module(file_path: Path) -> Any:
    abs_path = file_path.resolve()
    if not abs_path.exists():
        raise FileNotFoundError(f"Python DSL file not found: {abs_path}")
    module_name = f"_baton_orch_dsl_{abs_path.stem}_{abs(hash(str(abs_path)))}"
    spec = importlib.util.spec_from_file_location(module_name, abs_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load Python DSL module: {abs_path}")
    parent_dir = str(abs_path.parent)
    grandparent_dir = str(abs_path.parent.parent)
    added: List[str] = []
    for d in (grandparent_dir, parent_dir):
        if d not in sys.path:
            sys.path.insert(0, d)
            added.append(d)
    try:
        mod = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        for d in added:
            if d in sys.path:
                sys.path.remove(d)


def load_python_workspace(file_path: str | Path) -> Any:
    from baton_orch.dsl.flow import Config

    abs_path = Path(file_path).resolve()
    mod = _import_python_module(abs_path)
    cfg = getattr(mod, "config", None)
    if cfg is None and callable(getattr(mod, "build_config", None)):
        cfg = mod.build_config()
    if isinstance(cfg, Config):
        cfg.source_path = abs_path
        return cfg

    ws = getattr(mod, "workspace", None)
    if ws is None and callable(getattr(mod, "build_workspace", None)):
        ws = mod.build_workspace()
    if isinstance(ws, Workspace):
        ws.source_path = abs_path
        return ws

    raise ValueError(
        f'Python config file "{abs_path}" must export `config = Config(...)` (or `workspace = Workspace(...)`)'
    )


def load_python_scenario(
    file_path: str | Path,
    *,
    adapter_frameworks: Optional[Mapping[str, str]] = None,
) -> CompiledPythonScenario:
    from baton_orch.dsl.flow import Flow

    abs_path = Path(file_path).resolve()
    mod = _import_python_module(abs_path)

    for attr in ("test", "flow", "scenario"):
        obj = getattr(mod, attr, None)
        if isinstance(obj, Flow):
            return obj.compile(source_path=abs_path, adapter_frameworks=adapter_frameworks)
        if isinstance(obj, Scenario):
            return obj.compile(source_path=abs_path)

    for fn_name in ("build_test", "build_flow", "build_scenario"):
        fn = getattr(mod, fn_name, None)
        if callable(fn):
            built = fn()
            if isinstance(built, Flow):
                return built.compile(source_path=abs_path, adapter_frameworks=adapter_frameworks)
            if isinstance(built, Scenario):
                return built.compile(source_path=abs_path)

    raise ValueError(
        f'Python test file "{abs_path}" must export `test = flow(...)` (or `scenario = Scenario(...)`)'
    )
