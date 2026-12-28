"""Easy Framework Adapter Presets for Playwright, Appium, Katalon Studio & Custom."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Literal, Mapping, Optional, Sequence, Union

from baton_orch.core.schemas import (
    AdapterCommandConfig,
    AdapterDiscovery,
    AdapterInvokeConfig,
    AdapterManifest,
    AssertNotMatchesPreflightCheck,
    CommandPreflightCheck,
    EnvProjectionRef,
    EnvProjectionStatic,
    EnvProjectionValue,
    FileExistsPreflightCheck,
    HttpPreflightCheck,
    PreflightCheck,
    ZipEnvMatchPreflightCheck,
)


@dataclass(frozen=True)
class Env:
    """Reference a namespaced key from the master profile `.env`."""

    ref: str
    secret: bool = False
    required: bool = True
    default: Optional[str] = None

    def to_projection(self) -> EnvProjectionValue:
        if not self.secret and self.required and self.default is None:
            return f"${{{self.ref}}}"
        return EnvProjectionRef(
            ref=self.ref,
            secret=self.secret,
            required=self.required,
            default=self.default,
        )


@dataclass(frozen=True)
class StaticEnv:
    """Static literal value projected into a child adapter environment."""

    value: str
    secret: bool = False

    def to_projection(self) -> EnvProjectionValue:
        if not self.secret:
            return self.value
        return EnvProjectionStatic(value=self.value, secret=True)


EnvInput = Union[str, Env, StaticEnv, EnvProjectionRef, EnvProjectionStatic]


def _normalize_env_projection(
    env: Optional[Mapping[str, EnvInput]],
    *,
    defaults: Optional[Mapping[str, EnvInput]] = None,
) -> Dict[str, EnvProjectionValue]:
    out: Dict[str, EnvProjectionValue] = {}
    for src in (defaults, env):
        if not src:
            continue
        for key, val in src.items():
            if isinstance(val, (Env, StaticEnv)):
                out[key] = val.to_projection()
            else:
                out[key] = val
    return out


def _build_prod_guards(
    block_prod_env: Optional[Sequence[str]],
    *,
    pattern: str = r"(?i)(prod|production|live_db)",
    prefix: str = "block-prod",
) -> List[PreflightCheck]:
    checks: List[PreflightCheck] = []
    for key in block_prod_env or ():
        checks.append(
            AssertNotMatchesPreflightCheck(
                name=f"{prefix}-{key.lower()}",
                type="assert_not_matches",
                value=f"${{{key}}}",
                pattern=pattern,
                reason=f"Refusing to run against production value in {key}!",
            )
        )
    return checks


def _build_http_check(
    name: str,
    url: str,
    expect_status: int = 200,
    timeout_ms: int = 5000,
    method: Literal["GET", "HEAD", "POST"] = "GET",
) -> HttpPreflightCheck:
    return HttpPreflightCheck(
        name=name,
        type="http",
        url=url,
        method=method,
        expect_status=expect_status,
        timeout_ms=timeout_ms,
    )


def _format_ref_or_str(val: Union[str, Env]) -> str:
    if isinstance(val, Env):
        if val.default is not None:
            return f"${{{val.ref}:-{val.default}}}"
        return f"${{{val.ref}}}"
    return val


@dataclass
class AdapterDef:
    """Wrapper holding a compiled AdapterManifest plus readable metadata."""

    manifest: AdapterManifest
    name: str = field(init=False)

    def __post_init__(self) -> None:
        self.name = self.manifest.name

    def to_manifest(self) -> AdapterManifest:
        return self.manifest


def PlaywrightAdapter(
    *,
    name: str,
    cwd: str,
    env: Optional[Mapping[str, EnvInput]] = None,
    bdd: bool = True,
    strict_env: bool = True,
    passthrough_env: Optional[Sequence[str]] = None,
    reporters: Optional[Sequence[str]] = None,
    report_filename: Optional[str] = None,
    workers: int = 1,
    skip_global_seed: bool = False,
    block_prod_env: Optional[Sequence[str]] = None,
    block_prod_pattern: str = r"(?i)(prod|production|live_db)",
    preflight: Optional[Sequence[PreflightCheck]] = None,
    prepare_command: Optional[Sequence[str]] = None,
    prepare_timeout_ms: int = 60000,
    scan_dirs: Optional[Sequence[str]] = None,
    tag_pattern: str = r"@orch-[A-Za-z0-9_:-]+",
    invoke_command: Optional[Sequence[str]] = None,
    env_extra: Optional[Mapping[str, str]] = None,
    compensate_command: Optional[Sequence[str]] = None,
) -> AdapterDef:
    """First-class Playwright (`@playwright/test` / `playwright-bdd`) adapter preset."""
    default_env: Dict[str, EnvInput] = {"ORCH_DEFER_CLEANUP": "1"}
    if skip_global_seed:
        default_env["ORCH_SKIP_GLOBAL_SEED"] = "1"

    checks: List[PreflightCheck] = _build_prod_guards(block_prod_env, pattern=block_prod_pattern)
    checks.extend(preflight or ())

    prep_cmd = list(prepare_command) if prepare_command else (["npx", "bddgen"] if bdd else None)
    rep_list = list(reporters) if reporters else ["json", "list"]
    cmd = (
        list(invoke_command)
        if invoke_command
        else [
            "npx",
            "playwright",
            "test",
            f"--workers={workers}",
            f"--reporter={','.join(rep_list)}",
        ]
    )
    out_json = report_filename or f"{name}-playwright.json"
    extra = {"PLAYWRIGHT_JSON_OUTPUT_NAME": f"${{ORCH_ARTIFACT_DIR}}/{out_json}"}
    if env_extra:
        extra.update(env_extra)

    discovery = (
        AdapterDiscovery(scan_dirs=list(scan_dirs), tag_pattern=tag_pattern)
        if scan_dirs is not None
        else None
    )
    manifest = AdapterManifest(
        name=name,
        framework="playwright",
        cwd=cwd,
        strict_env=strict_env,
        passthrough_env=list(passthrough_env or ()),
        discovery=discovery,
        prepare=AdapterCommandConfig(command=prep_cmd, timeout_ms=prepare_timeout_ms) if prep_cmd else None,
        preflight=checks,
        env_projection=_normalize_env_projection(env, defaults=default_env),
        invoke=AdapterInvokeConfig(command=cmd, env_extra=extra),
        compensate=AdapterCommandConfig(command=list(compensate_command)) if compensate_command else None,
    )
    return AdapterDef(manifest=manifest)


def AppiumAdapter(
    *,
    name: str,
    cwd: str,
    runner: Literal["behave", "pytest", "custom"] = "behave",
    env: Optional[Mapping[str, EnvInput]] = None,
    strict_env: bool = True,
    passthrough_env: Optional[Sequence[str]] = None,
    apk: Optional[Union[str, Env]] = None,
    appium_url: Optional[Union[str, Env]] = None,
    expected_apk_base_url: Optional[Union[str, Env]] = None,
    apk_env_entry: str = "assets/flutter_assets/.env",
    apk_env_key: str = "BASE_URL",
    block_prod_env: Optional[Sequence[str]] = None,
    block_prod_pattern: str = r"(?i)(prod|production|live)",
    block_prod_urls: Optional[Mapping[str, str]] = None,
    health_check_url: Optional[Union[str, Env]] = None,
    health_check_status: int = 200,
    preflight: Optional[Sequence[PreflightCheck]] = None,
    python_bin: str = ".venv/bin",
    invoke_command: Optional[Sequence[str]] = None,
    env_extra: Optional[Mapping[str, str]] = None,
    scan_dirs: Optional[Sequence[str]] = None,
    tag_pattern: str = r"@orch-[A-Za-z0-9_:-]+",
    prepare_command: Optional[Sequence[str]] = None,
    compensate_command: Optional[Sequence[str]] = None,
) -> AdapterDef:
    """First-class Appium (Python Behave / pytest) adapter preset."""
    default_env: Dict[str, EnvInput] = {"ORCH_DEFER_CLEANUP": "1"}
    checks: List[PreflightCheck] = _build_prod_guards(block_prod_env, pattern=block_prod_pattern)

    for key, pat in (block_prod_urls or {}).items():
        checks.append(
            AssertNotMatchesPreflightCheck(
                name=f"block-prod-url-{key.lower()}",
                type="assert_not_matches",
                value=f"${{{key}}}",
                pattern=pat,
                reason=f"Refusing to point {name} at production host in {key}!",
            )
        )

    if apk is not None:
        apk_str = _format_ref_or_str(apk)
        checks.append(FileExistsPreflightCheck(name="check-apk-exists", type="file_exists", path=apk_str))
        if expected_apk_base_url is not None:
            checks.append(
                ZipEnvMatchPreflightCheck(
                    name="verify-apk-baked-base-url",
                    type="zip_env_match",
                    zip_path=apk_str,
                    entry_path=apk_env_entry,
                    key=apk_env_key,
                    expected=_format_ref_or_str(expected_apk_base_url),
                )
            )

    if appium_url is not None:
        checks.append(
            _build_http_check(
                "check-appium-server",
                f"{_format_ref_or_str(appium_url)}/status",
                expect_status=200,
                timeout_ms=4000,
            )
        )

    if health_check_url is not None:
        checks.append(
            _build_http_check(
                "check-api-health",
                _format_ref_or_str(health_check_url),
                expect_status=health_check_status,
                timeout_ms=5000,
            )
        )

    checks.extend(preflight or ())

    extra: Dict[str, str] = {}
    if invoke_command is not None:
        cmd = list(invoke_command)
    elif runner == "behave":
        cmd = [f"{python_bin}/behave", "--no-color", "--junit"]
        extra["BEHAVE_JUNIT_DIRECTORY"] = "${ORCH_ARTIFACT_DIR}/junit"
    elif runner == "pytest":
        cmd = [f"{python_bin}/pytest", "-v", "--junitxml=${ORCH_ARTIFACT_DIR}/junit.xml"]
    else:
        raise ValueError("AppiumAdapter(runner='custom') requires explicit invoke_command")

    if env_extra:
        extra.update(env_extra)

    discovery = (
        AdapterDiscovery(scan_dirs=list(scan_dirs), tag_pattern=tag_pattern)
        if scan_dirs is not None
        else None
    )
    manifest = AdapterManifest(
        name=name,
        framework="appium",
        cwd=cwd,
        strict_env=strict_env,
        passthrough_env=list(passthrough_env or ()),
        discovery=discovery,
        prepare=AdapterCommandConfig(command=list(prepare_command)) if prepare_command else None,
        preflight=checks,
        env_projection=_normalize_env_projection(env, defaults=default_env),
        invoke=AdapterInvokeConfig(command=cmd, env_extra=extra),
        compensate=AdapterCommandConfig(command=list(compensate_command)) if compensate_command else None,
    )
    return AdapterDef(manifest=manifest)


def KatalonAdapter(
    *,
    name: str,
    cwd: str,
    project_path: str,
    katalonc_bin: str = "katalonc",
    execution_profile: str = "default",
    browser_type: str = "Chrome (headless)",
    env: Optional[Mapping[str, EnvInput]] = None,
    strict_env: bool = True,
    passthrough_env: Optional[Sequence[str]] = None,
    block_prod_env: Optional[Sequence[str]] = None,
    preflight: Optional[Sequence[PreflightCheck]] = None,
    invoke_command: Optional[Sequence[str]] = None,
    env_extra: Optional[Mapping[str, str]] = None,
) -> AdapterDef:
    """Katalon Studio adapter preset — contract-first template (unverified on KRE)."""
    checks: List[PreflightCheck] = _build_prod_guards(block_prod_env)
    checks.extend(preflight or ())
    cmd = (
        list(invoke_command)
        if invoke_command
        else [
            katalonc_bin,
            "-noSplash",
            "-runMode=console",
            f"-projectPath={project_path}",
            f"-executionProfile={execution_profile}",
            f"-browserType={browser_type}",
            "-reportFolder=${ORCH_ARTIFACT_DIR}",
        ]
    )
    manifest = AdapterManifest(
        name=name,
        framework="katalon",
        cwd=cwd,
        strict_env=strict_env,
        passthrough_env=list(passthrough_env or ()),
        preflight=checks,
        env_projection=_normalize_env_projection(env, defaults={"ORCH_DEFER_CLEANUP": "1"}),
        invoke=AdapterInvokeConfig(command=cmd, env_extra=dict(env_extra or {})),
    )
    return AdapterDef(manifest=manifest)


def CustomAdapter(
    *,
    name: str,
    cwd: str,
    invoke_command: Sequence[str],
    env: Optional[Mapping[str, EnvInput]] = None,
    strict_env: bool = True,
    passthrough_env: Optional[Sequence[str]] = None,
    preflight: Optional[Sequence[PreflightCheck]] = None,
    prepare_command: Optional[Sequence[str]] = None,
    env_extra: Optional[Mapping[str, str]] = None,
    compensate_command: Optional[Sequence[str]] = None,
) -> AdapterDef:
    """Generic adapter preset for custom shell/CLI test runners."""
    manifest = AdapterManifest(
        name=name,
        framework="custom",
        cwd=cwd,
        strict_env=strict_env,
        passthrough_env=list(passthrough_env or ()),
        prepare=AdapterCommandConfig(command=list(prepare_command)) if prepare_command else None,
        preflight=list(preflight or ()),
        env_projection=_normalize_env_projection(env, defaults={"ORCH_DEFER_CLEANUP": "1"}),
        invoke=AdapterInvokeConfig(command=list(invoke_command), env_extra=dict(env_extra or {})),
        compensate=AdapterCommandConfig(command=list(compensate_command)) if compensate_command else None,
    )
    return AdapterDef(manifest=manifest)


__all__ = [
    "AdapterDef",
    "AppiumAdapter",
    "CommandPreflightCheck",
    "CustomAdapter",
    "Env",
    "FileExistsPreflightCheck",
    "HttpPreflightCheck",
    "KatalonAdapter",
    "PlaywrightAdapter",
    "StaticEnv",
]
