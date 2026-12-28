"""Direct 2-File Orchestration API: `Config`, `flow()`, `step()`, `verify`, `record()`."""

from __future__ import annotations

import re
import shlex
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Type,
    Union,
    get_args,
    get_origin,
)

from baton_orch.core.env_projector import load_master_profile
from baton_orch.core.schemas import (
    AdapterManifest,
    BeginningConditionSpec,
    ConcurrentStep,
    HubNetworkConfig,
    ParticipantSpec,
    ReadinessGate,
    ResourceSpec,
    ScenarioManifest,
    ScenarioStep,
    SequentialStep,
    WorkspaceManifest,
)
from baton_orch.dsl.adapters import AdapterDef, Env
from baton_orch.dsl.autodetect import AppConnection
from baton_orch.dsl.contracts import Contract, event_name_from_class
from baton_orch.dsl.scenario import (
    BeginningConditionMode,
    CompiledPythonScenario,
    Recording,
    VerifierContext,
)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


def parse_duration_ms(value: Optional[Union[int, float, str]], default_ms: Optional[int] = None) -> Optional[int]:
    """Parse human-friendly durations ('7m', '90s', '500ms', '1h') or integer milliseconds."""
    if value is None:
        return default_ms
    if isinstance(value, (int, float)):
        return int(value)
    m = _DURATION_RE.match(value)
    if not m:
        raise ValueError(f'Invalid duration "{value}" (expected e.g. "90s", "7m", "500ms", or integer ms)')
    amount = float(m.group(1))
    unit = (m.group(2) or "ms").lower()
    mult = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}[unit]
    return int(amount * mult)


def _slug(raw: str, max_len: int = 36) -> str:
    cleaned = _SLUG_RE.sub("_", raw).strip("_").lower()
    return cleaned[:max_len] or "step"


def _type_to_schema(spec: Any) -> Dict[str, Any]:
    """Compile a Python type hint or constant literal into a JSON Schema Draft 2020-12 fragment."""
    if spec is str:
        return {"type": "string", "minLength": 1}
    if spec is int:
        return {"type": "integer"}
    if spec is float:
        return {"type": "number"}
    if spec is bool:
        return {"type": "boolean"}
    if spec is dict:
        return {"type": "object"}
    if spec is list:
        return {"type": "array"}
    if spec is Any or spec is object:
        return {}

    origin = get_origin(spec)
    args = get_args(spec)

    if origin is list:
        item_schema = _type_to_schema(args[0]) if args else {}
        return {"type": "array", "minItems": 1, "items": item_schema}
    if origin is dict:
        return {"type": "object"}
    if origin is Literal:
        vals = list(args)
        return {"const": vals[0]} if len(vals) == 1 else {"enum": vals}
    if origin in (Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1 and len(args) == 2:
            inner = _type_to_schema(non_none[0])
            if "type" in inner:
                t = inner["type"]
                inner["type"] = [t, "null"] if isinstance(t, str) else [*t, "null"]
                return inner
            return {"anyOf": [inner, {"type": "null"}]}
        return {"anyOf": [_type_to_schema(a) for a in args]}

    # Nested dict schema
    if isinstance(spec, dict):
        return compile_shorthand_schema(spec, strict=False, is_root=False)

    # Literal constant values (e.g., "UPDATED", True, False, 200)
    if isinstance(spec, (bool, int, float, str)):
        return {"const": spec}

    raise TypeError(f"Unsupported inline schema specification: {spec!r}")


def compile_shorthand_schema(
    spec: Union[Type[Contract], Mapping[str, Any]],
    *,
    strict: bool = False,
    is_root: bool = True,
) -> Dict[str, Any]:
    """Compile either a `Contract` class or a concise Python dict into JSON Schema Draft 2020-12."""
    if isinstance(spec, type) and issubclass(spec, Contract):
        return spec.to_json_schema()

    properties: Dict[str, Any] = {}
    required: List[str] = []
    for key, field_spec in spec.items():
        origin = get_origin(field_spec)
        args = get_args(field_spec)
        is_optional = origin in (Union, types.UnionType) and type(None) in args
        properties[key] = _type_to_schema(field_spec)
        if not is_optional:
            required.append(key)

    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": not strict,
    }
    if is_root:
        schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return schema


@dataclass(frozen=True)
class VerifyRule:
    """Verification rule passed to `verify_before=...` on `test.run(...)`."""

    mode: BeginningConditionMode = "pre_stage"
    command: Optional[List[str]] = None
    tag: Optional[str] = None
    fn: Optional[Callable[[Any, VerifierContext], Any]] = None
    timeout_ms: int = 30000
    strict: bool = True
    description: Optional[str] = None


class _VerifyBuilder:
    @staticmethod
    def command(
        cmd: Union[str, Sequence[str]],
        *,
        timeout: Union[int, str] = "30s",
        mode: BeginningConditionMode = "pre_stage",
        strict: bool = True,
        description: Optional[str] = None,
    ) -> VerifyRule:
        argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        return VerifyRule(
            mode=mode,
            command=argv,
            timeout_ms=parse_duration_ms(timeout, 30000) or 30000,
            strict=strict,
            description=description,
        )

    @staticmethod
    def tag(
        target_tag: str,
        *,
        timeout: Union[int, str] = "30s",
        mode: BeginningConditionMode = "pre_stage",
        strict: bool = True,
        description: Optional[str] = None,
    ) -> VerifyRule:
        return VerifyRule(
            mode=mode,
            tag=target_tag,
            timeout_ms=parse_duration_ms(timeout, 30000) or 30000,
            strict=strict,
            description=description,
        )

    @staticmethod
    def fn(
        callable_fn: Callable[[Any, VerifierContext], Any],
        *,
        timeout: Union[int, str] = "30s",
        mode: BeginningConditionMode = "pre_stage",
        strict: bool = True,
        description: Optional[str] = None,
    ) -> VerifyRule:
        return VerifyRule(
            mode=mode,
            fn=callable_fn,
            timeout_ms=parse_duration_ms(timeout, 30000) or 30000,
            strict=strict,
            description=description,
        )

    @staticmethod
    def in_session(*, strict: bool = True, description: Optional[str] = None) -> VerifyRule:
        return VerifyRule(mode="in_session", strict=strict, description=description)


verify = _VerifyBuilder()


def record(
    *,
    enabled: bool = True,
    headed: bool = True,
    resolution: str = "1920x1080",
    fps: int = 30,
    transition_card_ms: int = 1500,
    show_overlay: bool = True,
) -> Recording:
    """Shorthand for `Recording(...)` video capture configuration."""
    return Recording(
        enabled=enabled,
        headed=headed,
        resolution=resolution,
        fps=fps,
        transition_card_ms=transition_card_ms,
        show_overlay=show_overlay,
    )


@dataclass(frozen=True)
class StepHandle:
    """Data-flow handle returned by `test.run(...)` to wire downstream steps via `after=...`."""

    stage_id: str
    app: str
    events: Tuple[str, ...]

    @property
    def event(self) -> str:
        if not self.events:
            raise ValueError(f'Step "{self.stage_id}" does not declare any outputs')
        return self.events[0]


StepDep = Union[StepHandle, str, Type[Contract]]


def _normalize_deps(items: Optional[Union[StepDep, Sequence[StepDep]]]) -> List[str]:
    if items is None:
        return []
    seq = list(items) if isinstance(items, (list, tuple)) else [items]
    out: List[str] = []
    for item in seq:
        if isinstance(item, StepHandle):
            for ev in item.events:
                if ev not in out:
                    out.append(ev)
        elif isinstance(item, type) and issubclass(item, Contract):
            ev = event_name_from_class(item)
            if ev not in out:
                out.append(ev)
        elif isinstance(item, str) and item.strip():
            if item not in out:
                out.append(item)
    return out


def _normalize_outputs(
    outputs: Optional[Union[str, Type[Contract], Sequence[Union[str, Type[Contract]]]]],
    schema: Optional[Union[Type[Contract], Mapping[str, Any]]],
    strict_schema: bool,
    inline_schemas: Dict[str, Dict[str, Any]],
) -> List[str]:
    if outputs is None:
        return []
    seq = list(outputs) if isinstance(outputs, (list, tuple)) else [outputs]
    names: List[str] = []
    for item in seq:
        if isinstance(item, type) and issubclass(item, Contract):
            ev = event_name_from_class(item)
            inline_schemas[ev] = item.to_json_schema()
            names.append(ev)
        elif isinstance(item, str) and item.strip():
            names.append(item)
    if schema is not None and names:
        if len(names) == 1:
            inline_schemas[names[0]] = compile_shorthand_schema(schema, strict=strict_schema)
        elif isinstance(schema, Mapping):
            # Support per-event mapping {event_name: {...}} when multiple outputs declared
            for ev_name in names:
                if ev_name in schema:
                    inline_schemas[ev_name] = compile_shorthand_schema(
                        schema[ev_name], strict=strict_schema
                    )
    return names


@dataclass
class StepSpec:
    app: str
    target: Optional[str] = None
    id: Optional[str] = None
    project: Optional[str] = None
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    after: Optional[Union[StepDep, Sequence[StepDep]]] = None
    consumes: Optional[Union[StepDep, Sequence[StepDep]]] = None
    outputs: Optional[Union[str, Type[Contract], Sequence[Union[str, Type[Contract]]]]] = None
    schema: Optional[Union[Type[Contract], Mapping[str, Any]]] = None
    strict_schema: bool = False
    verify_before: Optional[VerifyRule] = None
    verify_in_session: bool = False
    timeout: Optional[Union[int, str]] = None
    retries: int = 0
    readiness_after_emit: Dict[str, ReadinessGate] = field(default_factory=dict)


def step(
    app: str,
    target: Optional[str] = None,
    *,
    id: Optional[str] = None,
    project: Optional[str] = None,
    args: Optional[Sequence[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    after: Optional[Union[StepDep, Sequence[StepDep]]] = None,
    consumes: Optional[Union[StepDep, Sequence[StepDep]]] = None,
    outputs: Optional[Union[str, Type[Contract], Sequence[Union[str, Type[Contract]]]]] = None,
    schema: Optional[Union[Type[Contract], Mapping[str, Any]]] = None,
    strict_schema: bool = False,
    verify_before: Optional[VerifyRule] = None,
    verify_in_session: bool = False,
    timeout: Optional[Union[int, str]] = None,
    retries: int = 0,
    readiness_after_emit: Optional[Mapping[str, ReadinessGate]] = None,
) -> StepSpec:
    """Create a participant step for `test.parallel(...)`."""
    return StepSpec(
        app=app,
        target=target,
        id=id,
        project=project,
        args=list(args or ()),
        env=dict(env or {}),
        after=after,
        consumes=consumes,
        outputs=outputs,
        schema=schema,
        strict_schema=strict_schema,
        verify_before=verify_before,
        verify_in_session=verify_in_session,
        timeout=timeout,
        retries=retries,
        readiness_after_emit=dict(readiness_after_emit or {}),
    )


def hub(
    *,
    bind: str = "0.0.0.0:9400",
    advertise_url: Optional[Union[str, Env]] = None,
    tls_cert: Optional[Union[str, Env]] = None,
    tls_key: Optional[Union[str, Env]] = None,
    tls_ca: Optional[Union[str, Env]] = None,
    max_upload_mb: int = 500,
) -> HubNetworkConfig:
    """Configure Hub network binding & public advertise URL for distributed multi-server runs."""
    cleaned = bind.strip()
    if ":" in cleaned:
        h, p_str = cleaned.rsplit(":", 1)
        bind_host = h or "0.0.0.0"
        bind_port = int(p_str)
    else:
        bind_host = cleaned or "0.0.0.0"
        bind_port = 0

    def _s(v: Optional[Union[str, Env]]) -> Optional[str]:
        if v is None:
            return None
        return f"${{{v.ref}}}" if isinstance(v, Env) else v

    return HubNetworkConfig(
        bind_host=bind_host,
        bind_port=bind_port,
        advertise_url=_s(advertise_url),
        tls_cert=_s(tls_cert),
        tls_key=_s(tls_key),
        tls_ca=_s(tls_ca),
        max_upload_bytes=max(1, int(max_upload_mb)) * 1024 * 1024,
    )


class Config:
    """Single-file BatonOrch workspace configuration (`baton.config.py`)."""

    def __init__(
        self,
        *,
        name: str,
        apps: Mapping[str, Union[AppConnection, AdapterDef]],
        profile: Union[str, Sequence[str]] = ("./profiles/dev.env", "./profiles/dev.env.example"),
        locks: Optional[Mapping[str, int]] = None,
        hub: Optional[HubNetworkConfig] = None,
        reports_dir: str = "./reports",
        ledger_dir: str = "./.orch/ledger",
        locks_dir: str = "./.orch/locks",
        tests_dir: str = "./tests",
        version: str = "1",
        source_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.name = name
        self.version = version
        self.apps: Dict[str, Union[AppConnection, AdapterDef]] = dict(apps)
        self.profiles: List[str] = [profile] if isinstance(profile, str) else list(profile)
        self.locks = dict(locks or {})
        self.hub = hub
        self.reports_dir = reports_dir
        self.ledger_dir = ledger_dir
        self.locks_dir = locks_dir
        self.tests_dir = tests_dir
        self.source_path: Optional[Path] = Path(source_path).resolve() if source_path else None

    def resolve_profile_path(self, base_dir: Path, profile_override: Optional[str] = None) -> Path:
        if profile_override:
            p = Path(profile_override)
            if p.is_absolute():
                return p
            cwd_cand = p.resolve()
            if cwd_cand.exists():
                return cwd_cand
            return (base_dir / p).resolve()
        for cand in self.profiles:
            p = Path(cand)
            resolved = p if p.is_absolute() else (base_dir / p).resolve()
            if resolved.exists():
                return resolved
        first = Path(self.profiles[0])
        return first if first.is_absolute() else (base_dir / first).resolve()

    def build_loaded_workspace(self, profile_override: Optional[str] = None):
        from baton_orch.core.engine import LoadedWorkspace

        ws_path = self.source_path or Path.cwd() / "baton.config.py"
        ws_dir = ws_path.parent
        profile_path = self.resolve_profile_path(ws_dir, profile_override)
        master_env = load_master_profile(profile_path)

        adapters: Dict[str, AdapterManifest] = {}
        for app_name, conn in self.apps.items():
            if isinstance(conn, AppConnection):
                adapters[app_name] = conn.compile(app_name, base_dir=ws_dir, master_env=master_env)
            else:
                m = conn.to_manifest()
                cwd_p = Path(m.cwd)
                resolved_cwd = cwd_p if cwd_p.is_absolute() else (ws_dir / cwd_p).resolve()
                adapters[app_name] = m.model_copy(update={"cwd": str(resolved_cwd)})

        manifest = WorkspaceManifest(
            version=self.version,
            workspace=self.name,
            default_profile=str(profile_path),
            reports_dir=self.reports_dir,
            ledger_dir=self.ledger_dir,
            locks_dir=self.locks_dir,
            hub=self.hub,
            resources={k: ResourceSpec(concurrency=v) for k, v in self.locks.items()},
            adapters={k: f"<config:{k}>" for k in adapters},
        )
        return LoadedWorkspace(
            workspace_path=ws_path,
            workspace_dir=ws_dir,
            workspace=manifest,
            profile_path=profile_path,
            master_env=master_env,
            adapters=adapters,
            reports_dir=(ws_dir / self.reports_dir).resolve(),
            ledger_dir=(ws_dir / self.ledger_dir).resolve(),
            locks_dir=(ws_dir / self.locks_dir).resolve(),
        )


def find_config_upward(start_path: Union[str, Path]) -> Optional[Path]:
    """Walk upward from `start_path` looking for `baton.config.py`, `workspace.py`, or `orchestrator.yaml`."""
    p = Path(start_path).resolve()
    cur = p if p.is_dir() else p.parent
    for directory in (cur, *cur.parents):
        for candidate in ("baton.config.py", "workspace.py", "orchestrator.yaml"):
            fp = directory / candidate
            if fp.exists():
                return fp
    return None


def _build_args_for_step(
    framework: str,
    target: Optional[str],
    project: Optional[str],
    extra_args: Sequence[str],
) -> List[str]:
    out: List[str] = []
    if project and framework == "playwright":
        out.append(f"--project={project}")
    out.extend(extra_args)
    if target:
        if framework == "playwright" and "--grep" not in out:
            out.extend(["--grep", target])
        elif framework == "appium" and not any(a.startswith("--tags=") or a == "--tags" for a in out):
            out.append(f"--tags={target}")
        elif framework == "katalon" and not any(a.startswith("-testSuitePath=") for a in out):
            out.append(f"-testSuitePath={target}")
    return out


class Flow:
    """Ultra-direct orchestration test case builder returned by `flow(...)`."""

    def __init__(
        self,
        name: str,
        *,
        description: Optional[str] = None,
        lock: Optional[str] = None,
        locks: Optional[Sequence[str]] = None,
        timeout: Union[int, str] = "10m",
        video: Optional[Recording] = None,
        config: Optional[Config] = None,
        version: str = "1",
    ) -> None:
        self.name = name
        self.version = version
        self.description = description
        lock_list: List[str] = []
        if lock:
            lock_list.append(lock)
        for lk in locks or ():
            if lk not in lock_list:
                lock_list.append(lk)
        self.locks = lock_list
        self.timeout_ms = parse_duration_ms(timeout, 600_000) or 600_000
        self.video = video
        self.config = config
        self._entries: List[Tuple[Literal["seq", "par"], Any]] = []
        self._step_counter = 0

    def run(
        self,
        app: str,
        target: Optional[str] = None,
        *,
        id: Optional[str] = None,
        project: Optional[str] = None,
        args: Optional[Sequence[str]] = None,
        env: Optional[Mapping[str, str]] = None,
        after: Optional[Union[StepDep, Sequence[StepDep]]] = None,
        consumes: Optional[Union[StepDep, Sequence[StepDep]]] = None,
        outputs: Optional[Union[str, Type[Contract], Sequence[Union[str, Type[Contract]]]]] = None,
        schema: Optional[Union[Type[Contract], Mapping[str, Any]]] = None,
        strict_schema: bool = False,
        verify_before: Optional[VerifyRule] = None,
        verify_in_session: bool = False,
        timeout: Optional[Union[int, str]] = None,
        retries: int = 0,
        readiness_after_emit: Optional[Mapping[str, ReadinessGate]] = None,
    ) -> StepHandle:
        self._step_counter += 1
        stage_id = id or f"step_{self._step_counter:02d}_{_slug(app)}_{_slug(target or 'run', 28)}"
        sp = StepSpec(
            app=app,
            target=target,
            id=stage_id,
            project=project,
            args=list(args or ()),
            env=dict(env or {}),
            after=after,
            consumes=consumes,
            outputs=outputs,
            schema=schema,
            strict_schema=strict_schema,
            verify_before=verify_before,
            verify_in_session=verify_in_session,
            timeout=timeout,
            retries=retries,
            readiness_after_emit=dict(readiness_after_emit or {}),
        )
        self._entries.append(("seq", sp))
        ev_names = _normalize_outputs(outputs, None, strict_schema, {})
        return StepHandle(stage_id=stage_id, app=app, events=tuple(ev_names))

    def parallel(
        self,
        *participants: StepSpec,
        id: Optional[str] = None,
        timeout: Optional[Union[int, str]] = "5m",
    ) -> Tuple[StepHandle, ...]:
        if len(participants) < 2:
            raise ValueError("test.parallel(...) requires at least 2 participants")
        self._step_counter += 1
        stage_id = id or f"parallel_{self._step_counter:02d}"
        resolved_parts: List[StepSpec] = []
        handles: List[StepHandle] = []
        for idx, p in enumerate(participants, start=1):
            pid = p.id or f"{_slug(p.app)}_{idx}"
            p_copy = StepSpec(
                app=p.app,
                target=p.target,
                id=pid,
                project=p.project,
                args=list(p.args),
                env=dict(p.env),
                after=p.after,
                consumes=p.consumes,
                outputs=p.outputs,
                schema=p.schema,
                strict_schema=p.strict_schema,
                verify_before=p.verify_before,
                verify_in_session=p.verify_in_session,
                timeout=p.timeout,
                retries=p.retries,
                readiness_after_emit=dict(p.readiness_after_emit),
            )
            resolved_parts.append(p_copy)
            ev_names = _normalize_outputs(p.outputs, None, p.strict_schema, {})
            handles.append(StepHandle(stage_id=pid, app=p.app, events=tuple(ev_names)))
        self._entries.append(("par", (stage_id, parse_duration_ms(timeout, 300_000), resolved_parts)))
        return tuple(handles)

    def compile(
        self,
        *,
        source_path: Optional[Path] = None,
        adapter_frameworks: Optional[Mapping[str, str]] = None,
    ) -> CompiledPythonScenario:
        fw_map = dict(adapter_frameworks or {})
        inline_schemas: Dict[str, Dict[str, Any]] = {}
        inline_verifiers: Dict[str, Callable[[Any, VerifierContext], Any]] = {}
        steps: List[ScenarioStep] = []

        for kind, data in self._entries:
            if kind == "seq":
                sp: StepSpec = data
                assert sp.id is not None
                fw = fw_map.get(sp.app, "custom")
                after_events = _normalize_deps(sp.after)
                extra_consumes = _normalize_deps(sp.consumes)
                all_consumes = list(dict.fromkeys([*after_events, *extra_consumes]))
                produces = _normalize_outputs(sp.outputs, sp.schema, sp.strict_schema, inline_schemas)

                bc_spec: Optional[BeginningConditionSpec] = None
                if sp.verify_before is not None or sp.verify_in_session:
                    bc_events = after_events or all_consumes
                    if not bc_events:
                        raise ValueError(
                            f'Step "{sp.id}" sets verify_before/verify_in_session without `after=` or `consumes=`'
                        )
                    rule = sp.verify_before or verify.in_session()
                    mode: BeginningConditionMode = (
                        "both"
                        if (sp.verify_before is not None and sp.verify_in_session)
                        else rule.mode
                    )
                    bc_spec = BeginningConditionSpec(
                        from_events=bc_events,
                        mode=mode,
                        verify_command=list(rule.command) if rule.command else None,
                        verify_tag=rule.tag,
                        timeout_ms=rule.timeout_ms,
                        strict=rule.strict,
                        description=rule.description,
                    )
                    if rule.fn is not None:
                        inline_verifiers[sp.id] = rule.fn

                steps.append(
                    SequentialStep(
                        id=sp.id,
                        mode="sequential",
                        adapter=sp.app,
                        args=_build_args_for_step(fw, sp.target, sp.project, sp.args),
                        target_tag=sp.target if fw in ("playwright", "appium") else None,
                        target_suite=sp.target if fw == "katalon" else None,
                        env=dict(sp.env),
                        produces=produces,
                        consumes=all_consumes,
                        beginning_condition=bc_spec,
                        timeout_ms=parse_duration_ms(sp.timeout),
                        retries=sp.retries,
                        readiness_after_emit=dict(sp.readiness_after_emit),
                    )
                )
            else:
                stage_id, par_timeout_ms, parts = data
                p_specs: List[ParticipantSpec] = []
                for p in parts:
                    assert p.id is not None
                    fw = fw_map.get(p.app, "custom")
                    after_events = _normalize_deps(p.after)
                    extra_consumes = _normalize_deps(p.consumes)
                    all_consumes = list(dict.fromkeys([*after_events, *extra_consumes]))
                    produces = _normalize_outputs(p.outputs, p.schema, p.strict_schema, inline_schemas)
                    p_specs.append(
                        ParticipantSpec(
                            id=p.id,
                            adapter=p.app,
                            args=_build_args_for_step(fw, p.target, p.project, p.args),
                            target_tag=p.target if fw in ("playwright", "appium") else None,
                            target_suite=p.target if fw == "katalon" else None,
                            env=dict(p.env),
                            produces=produces,
                            consumes=all_consumes,
                            timeout_ms=parse_duration_ms(p.timeout),
                            readiness_after_emit=dict(p.readiness_after_emit),
                        )
                    )
                steps.append(
                    ConcurrentStep(
                        id=stage_id,
                        mode="concurrent",
                        timeout_ms=par_timeout_ms,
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
            recording=self.video.to_config() if self.video else None,
            steps=steps,
        )
        return CompiledPythonScenario(
            scenario=manifest,
            workspace=None,
            inline_schemas=inline_schemas,
            inline_verifiers=inline_verifiers,
            source_path=source_path,
        )


def flow(
    name: str,
    *,
    description: Optional[str] = None,
    lock: Optional[str] = None,
    locks: Optional[Sequence[str]] = None,
    timeout: Union[int, str] = "10m",
    video: Optional[Recording] = None,
    config: Optional[Config] = None,
) -> Flow:
    """Create a direct BatonOrch orchestration test flow."""
    return Flow(
        name=name,
        description=description,
        lock=lock,
        locks=locks,
        timeout=timeout,
        video=video,
        config=config,
    )
