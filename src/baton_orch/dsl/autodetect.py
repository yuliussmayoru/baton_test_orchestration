"""Deterministic child-framework auto-detection, `connect()`, and `env` / `env.prefix()`."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Literal, Mapping, Optional, Sequence, Tuple, Union

from baton_orch.core.schemas import (
    AdapterCommandConfig,
    AdapterInvokeConfig,
    AdapterManifest,
    AssertNotMatchesPreflightCheck,
    EnvProjectionRef,
    EnvProjectionStatic,
    EnvProjectionValue,
    FileExistsPreflightCheck,
    HttpPreflightCheck,
    PreflightCheck,
    RemoteAdapterSpec,
    RemoteAuthSpec,
    ZipEnvMatchPreflightCheck,
)
from baton_orch.dsl.adapters import (
    AppiumAdapter,
    CustomAdapter,
    Env,
    EnvInput,
    KatalonAdapter,
    PlaywrightAdapter,
    StaticEnv,
)


def _to_projection(val: EnvInput) -> EnvProjectionValue:
    if isinstance(val, Env):
        return EnvProjectionRef(
            ref=val.ref,
            secret=val.secret,
            required=val.required,
            default=val.default,
        )
    if isinstance(val, StaticEnv):
        return EnvProjectionStatic(value=val.value, secret=val.secret)
    return str(val)

DEFAULT_SECRET_SUFFIXES: Tuple[str, ...] = (
    "PASS",
    "PASSWORD",
    "SECRET",
    "TOKEN",
    "KEY",
    "PRIVATE",
    "CREDENTIAL",
)


@dataclass(frozen=True)
class EnvPrefix:
    """Expand all master `.env` keys starting with `source_prefix` into target env keys."""

    source_prefix: str
    secret_suffixes: Tuple[str, ...] = DEFAULT_SECRET_SUFFIXES
    required: bool = True


class _EnvHelper:
    """Ergonomic factory: `env("KEY")`, `env("PASS", secret=True)`, `env.prefix("ERP_DB_")`."""

    def __call__(
        self,
        ref: str,
        *,
        secret: bool = False,
        required: bool = True,
        default: Optional[str] = None,
    ) -> Env:
        return Env(ref=ref, secret=secret, required=required, default=default)

    @staticmethod
    def prefix(
        source_prefix: str,
        *,
        secret_suffixes: Sequence[str] = DEFAULT_SECRET_SUFFIXES,
        required: bool = True,
    ) -> EnvPrefix:
        return EnvPrefix(
            source_prefix=source_prefix,
            secret_suffixes=tuple(s.upper() for s in secret_suffixes),
            required=required,
        )

    @staticmethod
    def static(value: str, *, secret: bool = False) -> StaticEnv:
        return StaticEnv(value=value, secret=secret)


env = _EnvHelper()


def _str_or_env_template(val: Optional[Union[str, Env]]) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, Env):
        return f"${{{val.ref}}}"
    return val


class _AuthHelper:
    """Ergonomic factory for remote `orch agent` authentication in `baton.config.py`."""

    @staticmethod
    def hmac(*, key_id: Union[str, Env], secret: Union[str, Env]) -> RemoteAuthSpec:
        return RemoteAuthSpec(
            mode="hmac",
            key_id=_str_or_env_template(key_id),
            secret=_str_or_env_template(secret),
        )

    @staticmethod
    def bearer(token: Union[str, Env]) -> RemoteAuthSpec:
        return RemoteAuthSpec(
            mode="bearer",
            token=_str_or_env_template(token),
        )

    @staticmethod
    def none() -> RemoteAuthSpec:
        return RemoteAuthSpec(mode="none")


auth = _AuthHelper()

ConnectEnvValue = Union[EnvInput, EnvPrefix]


@dataclass(frozen=True)
class DetectedFramework:
    framework: Literal["playwright", "appium", "katalon", "custom"]
    bdd: bool = False
    runner: Literal["behave", "pytest", "custom"] = "behave"
    python_bin: str = ".venv/bin"
    baton_orch_reporter: Optional[str] = None
    katalon_project: Optional[str] = None


def detect_framework(cwd: str | Path) -> DetectedFramework:
    """Deterministically inspect a child test repository on disk (Zero AI)."""
    root = Path(cwd)
    if not root.exists():
        return DetectedFramework(framework="custom")

    # 1. Playwright detection
    pw_configs = (
        "playwright.config.ts",
        "playwright.config.js",
        "playwright.config.mjs",
        "playwright.config.cjs",
    )
    pkg_json_path = root / "package.json"
    pkg_text = pkg_json_path.read_text(encoding="utf-8", errors="ignore") if pkg_json_path.exists() else ""
    pkg_deps: Dict[str, str] = {}
    if pkg_text:
        try:
            parsed = json.loads(pkg_text)
            if isinstance(parsed, dict):
                for section in ("dependencies", "devDependencies"):
                    if isinstance(parsed.get(section), dict):
                        pkg_deps.update(parsed[section])
        except json.JSONDecodeError:
            pass

    has_pw_config = any((root / cfg).exists() for cfg in pw_configs)
    has_pw_dep = "@playwright/test" in pkg_deps or "playwright" in pkg_deps
    if has_pw_config or has_pw_dep:
        has_bdd = (
            "playwright-bdd" in pkg_deps
            or (root / ".features-gen").exists()
            or any(root.glob("flows/*.feature"))
            or any(root.glob("features/*.feature"))
        )
        reporter: Optional[str] = None
        for cand in (
            "./core/orch/orchReporter.ts",
            "./core/orch/orchReporter.js",
            "./core/orch/batonqaReporter.ts",
            "./core/orch/batonqaReporter.js",
            "./orchReporter.ts",
            "./batonqaReporter.ts",
        ):
            if (root / cand).exists():
                reporter = cand
                break
        return DetectedFramework(
            framework="playwright",
            bdd=has_bdd,
            baton_orch_reporter=reporter,
        )

    # 2. Katalon Studio detection
    prj_files = sorted(root.glob("*.prj"))
    if prj_files and ((root / "Test Suites").exists() or (root / "Test Cases").exists()):
        return DetectedFramework(
            framework="katalon",
            katalon_project=str(prj_files[0].resolve()),
        )

    # 3. Appium / Python BDD / pytest detection (POSIX .venv/bin & Windows .venv/Scripts)
    has_behave = (
        (root / "behave.ini").exists()
        or (root / ".venv" / "bin" / "behave").exists()
        or (root / ".venv" / "Scripts" / "behave.exe").exists()
        or ((root / "features").exists() and (root / "features" / "environment.py").exists())
    )
    has_pytest = (
        (root / ".venv" / "bin" / "pytest").exists()
        or (root / ".venv" / "Scripts" / "pytest.exe").exists()
        or (root / "pytest.ini").exists()
        or (root / "conftest.py").exists()
    )
    if (root / ".venv" / "Scripts").exists():
        py_bin = ".venv/Scripts"
    elif (root / ".venv" / "bin").exists():
        py_bin = ".venv/bin"
    elif (root / "venv" / "Scripts").exists():
        py_bin = "venv/Scripts"
    elif (root / "venv" / "bin").exists():
        py_bin = "venv/bin"
    else:
        py_bin = ".venv/bin"

    if has_behave:
        return DetectedFramework(
            framework="appium",
            bdd=True,
            runner="behave",
            python_bin=py_bin or ".venv/bin",
        )

    py_text = ""
    for f in ("requirements.txt", "pyproject.toml"):
        fp = root / f
        if fp.exists():
            py_text += fp.read_text(encoding="utf-8", errors="ignore").lower()
    if has_pytest and ("appium" in py_text or "selenium" in py_text or "behave" in py_text):
        return DetectedFramework(
            framework="appium",
            bdd=False,
            runner="pytest",
            python_bin=py_bin or ".venv/bin",
        )

    return DetectedFramework(framework="custom")


def _is_secret_suffix(suffix: str, secret_suffixes: Tuple[str, ...]) -> bool:
    upper = suffix.upper()
    parts = [p for p in re.split(r"[^A-Z0-9]+", upper) if p]
    return any(p in secret_suffixes or upper.endswith(s) for p in parts for s in secret_suffixes)


def expand_env_map(
    raw_env: Mapping[str, ConnectEnvValue],
    master_env: Mapping[str, str],
) -> Dict[str, EnvInput]:
    """Expand `env.prefix(...)` entries deterministically against `master_env`."""
    expanded: Dict[str, EnvInput] = {}
    for key, val in raw_env.items():
        if isinstance(val, EnvPrefix):
            target_prefix = key[:-1] if key.endswith("*") else key
            src_prefix = val.source_prefix
            matched = [k for k in sorted(master_env.keys()) if k.startswith(src_prefix)]
            for mk in matched:
                suffix = mk[len(src_prefix) :]
                if not suffix:
                    continue
                target_key = f"{target_prefix}{suffix}"
                is_sec = _is_secret_suffix(suffix, val.secret_suffixes)
                expanded[target_key] = Env(ref=mk, secret=is_sec, required=val.required)
        else:
            expanded[key] = val
    return expanded


@dataclass
class AppConnection:
    """Simplified child-app connection built via `connect(path, ...)` or `connect(remote=..., ...)`."""

    path: Optional[str] = None
    remote: Optional[Union[str, Env]] = None
    app: Optional[str] = None
    auth: Optional[RemoteAuthSpec] = None
    tls_ca: Optional[str] = None
    tls_client_cert: Optional[str] = None
    tls_client_key: Optional[str] = None
    verify_tls: bool = True
    framework: Optional[Literal["playwright", "appium", "katalon", "custom"]] = None
    env: Dict[str, ConnectEnvValue] = field(default_factory=dict)
    strict_env: bool = True
    passthrough: List[str] = field(default_factory=list)
    block_prod: List[str] = field(default_factory=list)
    block_urls: Dict[str, str] = field(default_factory=dict)
    require_files: List[str] = field(default_factory=list)
    health_url: Optional[Union[str, Env]] = None
    health_status: int = 200
    preflight: List[PreflightCheck] = field(default_factory=list)
    # Playwright overrides
    bdd: Optional[bool] = None
    reporters: Optional[List[str]] = None
    workers: int = 1
    skip_global_seed: bool = False
    # Appium overrides
    runner: Optional[Literal["behave", "pytest", "custom"]] = None
    apk: Optional[Union[str, Env]] = None
    apk_base_url: Optional[Union[str, Env]] = None
    appium_url: Optional[Union[str, Env]] = None
    # Katalon overrides
    project_path: Optional[str] = None
    execution_profile: str = "default"
    # Custom / escape hatch
    command: Optional[List[str]] = None
    prepare: Optional[List[str]] = None
    env_extra: Dict[str, str] = field(default_factory=dict)

    def _compile_remote(
        self,
        name: str,
        *,
        master_env: Mapping[str, str],
    ) -> AdapterManifest:
        assert self.remote is not None
        remote_url = _str_or_env_template(self.remote) or ""
        fw = self.framework or "custom"
        expanded_env = expand_env_map(self.env, master_env)
        projection = {k: _to_projection(v) for k, v in expanded_env.items()}
        projection.setdefault("ORCH_DEFER_CLEANUP", "1")
        if self.skip_global_seed:
            projection.setdefault("ORCH_SKIP_GLOBAL_SEED", "1")

        checks: List[PreflightCheck] = list(self.preflight)
        for key in self.block_prod:
            checks.append(
                AssertNotMatchesPreflightCheck(
                    name=f"block-prod-{key.lower()}",
                    type="assert_not_matches",
                    value=f"${{{key}}}",
                    pattern="(?i)(prod|production|live)",
                    reason=f"Safety guard: {key} cannot point to production",
                )
            )
        for key, pattern in self.block_urls.items():
            checks.append(
                AssertNotMatchesPreflightCheck(
                    name=f"block-url-{key.lower()}",
                    type="assert_not_matches",
                    value=f"${{{key}}}",
                    pattern=pattern,
                    reason=f"Safety guard: {key} matched forbidden pattern",
                )
            )
        for idx, file_path in enumerate(self.require_files, start=1):
            checks.append(FileExistsPreflightCheck(name=f"check-file-{idx}", type="file_exists", path=file_path))
        if self.apk is not None:
            apk_ref = _str_or_env_template(self.apk) or ""
            checks.append(FileExistsPreflightCheck(name="check-apk-exists", type="file_exists", path=apk_ref))
            if self.apk_base_url is not None:
                checks.append(
                    ZipEnvMatchPreflightCheck(
                        name="check-apk-baked-env",
                        type="zip_env_match",
                        zip_path=apk_ref,
                        entry_path="assets/flutter_assets/.env",
                        key="BASE_URL",
                        expected=_str_or_env_template(self.apk_base_url) or "",
                    )
                )
        if self.appium_url is not None:
            checks.append(
                HttpPreflightCheck(
                    name="check-appium-health",
                    type="http",
                    url=_str_or_env_template(self.appium_url) or "",
                    expect_status=200,
                    timeout_ms=5000,
                )
            )
        elif self.health_url is not None:
            checks.append(
                HttpPreflightCheck(
                    name=f"check-{name}-health",
                    type="http",
                    url=_str_or_env_template(self.health_url) or "",
                    expect_status=self.health_status,
                    timeout_ms=5000,
                )
            )

        prep_cfg = AdapterCommandConfig(command=list(self.prepare)) if self.prepare else None
        if prep_cfg is None and fw == "playwright" and self.bdd:
            prep_cfg = AdapterCommandConfig(command=["npx", "bddgen"])

        return AdapterManifest(
            name=name,
            framework=fw,
            cwd=f"remote://{self.app or name}",
            strict_env=self.strict_env,
            passthrough_env=list(self.passthrough),
            prepare=prep_cfg,
            preflight=checks,
            env_projection=projection,
            invoke=AdapterInvokeConfig(
                command=list(self.command) if self.command else [f"<remote:{self.app or name}>"],
                env_extra=dict(self.env_extra),
            ),
            remote=RemoteAdapterSpec(
                url=remote_url,
                app=self.app or name,
                auth=self.auth or RemoteAuthSpec(mode="none"),
                tls_ca=self.tls_ca,
                tls_client_cert=self.tls_client_cert,
                tls_client_key=self.tls_client_key,
                verify_tls=self.verify_tls,
            ),
        )

    def compile(
        self,
        name: str,
        *,
        base_dir: Path,
        master_env: Mapping[str, str],
    ) -> AdapterManifest:
        if self.remote is not None:
            return self._compile_remote(name, master_env=master_env)
        if not self.path:
            raise ValueError(f'connect() for app "{name}" requires either a local path or remote=URL')
        raw_path = Path(self.path)
        resolved_cwd = raw_path if raw_path.is_absolute() else (base_dir / raw_path).resolve()
        detected = detect_framework(resolved_cwd)
        fw = self.framework or detected.framework

        expanded_env = expand_env_map(self.env, master_env)
        extra_checks: List[PreflightCheck] = list(self.preflight)
        for idx, file_path in enumerate(self.require_files, start=1):
            extra_checks.append(
                FileExistsPreflightCheck(
                    name=f"check-file-{idx}",
                    type="file_exists",
                    path=file_path,
                )
            )
        if self.health_url is not None and fw != "appium":
            url_str = f"${{{self.health_url.ref}}}" if isinstance(self.health_url, Env) else self.health_url
            extra_checks.append(
                HttpPreflightCheck(
                    name=f"check-{name}-health",
                    type="http",
                    url=url_str,
                    expect_status=self.health_status,
                    timeout_ms=5000,
                )
            )

        if fw == "playwright":
            use_bdd = self.bdd if self.bdd is not None else detected.bdd
            reps = list(self.reporters) if self.reporters is not None else ["json", "list"]
            if self.reporters is None and detected.baton_orch_reporter:
                reps.append(detected.baton_orch_reporter)
            return PlaywrightAdapter(
                name=name,
                cwd=str(resolved_cwd),
                env=expanded_env,
                bdd=use_bdd,
                strict_env=self.strict_env,
                passthrough_env=self.passthrough,
                reporters=reps,
                workers=self.workers,
                skip_global_seed=self.skip_global_seed,
                block_prod_env=self.block_prod,
                preflight=extra_checks,
                prepare_command=self.prepare,
                invoke_command=self.command,
                env_extra=self.env_extra,
            ).to_manifest()

        if fw == "appium":
            use_runner = self.runner or detected.runner
            return AppiumAdapter(
                name=name,
                cwd=str(resolved_cwd),
                runner=use_runner,
                python_bin=detected.python_bin,
                env=expanded_env,
                strict_env=self.strict_env,
                passthrough_env=self.passthrough,
                apk=self.apk,
                expected_apk_base_url=self.apk_base_url,
                appium_url=self.appium_url,
                block_prod_env=self.block_prod,
                block_prod_urls=self.block_urls,
                health_check_url=self.health_url,
                health_check_status=self.health_status,
                preflight=extra_checks,
                prepare_command=self.prepare,
                invoke_command=self.command,
                env_extra=self.env_extra,
            ).to_manifest()

        if fw == "katalon":
            prj = self.project_path or detected.katalon_project or str(resolved_cwd / f"{name}.prj")
            return KatalonAdapter(
                name=name,
                cwd=str(resolved_cwd),
                project_path=prj,
                execution_profile=self.execution_profile,
                env=expanded_env,
                strict_env=self.strict_env,
                passthrough_env=self.passthrough,
                block_prod_env=self.block_prod,
                preflight=extra_checks,
                invoke_command=self.command,
                env_extra=self.env_extra,
            ).to_manifest()

        if not self.command:
            raise ValueError(
                f'connect("{self.path}") for app "{name}" could not auto-detect Playwright/Appium/Katalon; '
                "pass explicit framework=... or command=[...]"
            )
        return CustomAdapter(
            name=name,
            cwd=str(resolved_cwd),
            invoke_command=self.command,
            env=expanded_env,
            strict_env=self.strict_env,
            passthrough_env=self.passthrough,
            preflight=extra_checks,
            prepare_command=self.prepare,
            env_extra=self.env_extra,
        ).to_manifest()


def connect(
    path: Optional[str] = None,
    *,
    remote: Optional[Union[str, Env]] = None,
    app: Optional[str] = None,
    auth: Optional[RemoteAuthSpec] = None,
    tls_ca: Optional[str] = None,
    tls_client_cert: Optional[str] = None,
    tls_client_key: Optional[str] = None,
    verify_tls: bool = True,
    framework: Optional[Literal["playwright", "appium", "katalon", "custom"]] = None,
    env: Optional[Mapping[str, ConnectEnvValue]] = None,
    strict_env: bool = True,
    passthrough: Optional[Sequence[str]] = None,
    block_prod: Optional[Sequence[str]] = None,
    block_urls: Optional[Mapping[str, str]] = None,
    require_files: Optional[Sequence[str]] = None,
    health_url: Optional[Union[str, Env]] = None,
    health_status: int = 200,
    preflight: Optional[Sequence[PreflightCheck]] = None,
    bdd: Optional[bool] = None,
    reporters: Optional[Sequence[str]] = None,
    workers: int = 1,
    skip_global_seed: bool = False,
    runner: Optional[Literal["behave", "pytest", "custom"]] = None,
    apk: Optional[Union[str, Env]] = None,
    apk_base_url: Optional[Union[str, Env]] = None,
    appium_url: Optional[Union[str, Env]] = None,
    project_path: Optional[str] = None,
    execution_profile: str = "default",
    command: Optional[Sequence[str]] = None,
    prepare: Optional[Sequence[str]] = None,
    env_extra: Optional[Mapping[str, str]] = None,
) -> AppConnection:
    """Connect a local child test repo or a remote `orch agent` server."""
    if not path and not remote:
        raise ValueError("connect() requires either a local repo `path` or `remote=` agent URL")
    return AppConnection(
        path=path,
        remote=remote,
        app=app,
        auth=auth,
        tls_ca=tls_ca,
        tls_client_cert=tls_client_cert,
        tls_client_key=tls_client_key,
        verify_tls=verify_tls,
        framework=framework,
        env=dict(env or {}),
        strict_env=strict_env,
        passthrough=list(passthrough or ()),
        block_prod=list(block_prod or ()),
        block_urls=dict(block_urls or {}),
        require_files=list(require_files or ()),
        health_url=health_url,
        health_status=health_status,
        preflight=list(preflight or ()),
        bdd=bdd,
        reporters=list(reporters) if reporters is not None else None,
        workers=workers,
        skip_global_seed=skip_global_seed,
        runner=runner,
        apk=apk,
        apk_base_url=apk_base_url,
        appium_url=appium_url,
        project_path=project_path,
        execution_profile=execution_profile,
        command=list(command) if command is not None else None,
        prepare=list(prepare) if prepare is not None else None,
        env_extra=dict(env_extra or {}),
    )
