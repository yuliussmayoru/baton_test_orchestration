"""Master .env profile loader, template interpolator, and isolated env projector."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from baton_orch.core.schemas import AdapterManifest, EnvProjectionRef, EnvProjectionStatic
from baton_orch.core.secret_redactor import SECRET_KEY_PATTERN, SecretRedactor

SYSTEM_ESSENTIAL_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "TZ",
    "TERM",
    "DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "NODE_PATH",
    "ANDROID_HOME",
    "ANDROID_SDK_ROOT",
    "JAVA_HOME",
    "VIRTUAL_ENV",
    # Windows essentials (required for DNS/socket resolution, cmd/powershell, and user profile lookup)
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "PATHEXT",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "SYSTEMDRIVE",
    "NUMBER_OF_PROCESSORS",
)

_TEMPLATE_RE = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-(.*?))?\}")


def parse_dotenv_content(content: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cleaned = line[7:].strip() if line.startswith("export ") else line
        eq_idx = cleaned.find("=")
        if eq_idx <= 0:
            continue
        key = cleaned[:eq_idx].strip()
        val = cleaned[eq_idx + 1 :].strip()
        if len(val) >= 2 and (
            (val.startswith('"') and val.endswith('"'))
            or (val.startswith("'") and val.endswith("'"))
        ):
            val = val[1:-1]
        else:
            m = re.search(r"\s+#", val)
            if m:
                val = val[: m.start()].strip()
        result[key] = val
    return result


def load_master_profile(
    profile_path: str | Path,
    process_overrides: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    abs_path = Path(profile_path).resolve()
    if not abs_path.exists():
        raise FileNotFoundError(f"Master profile .env not found: {abs_path}")
    parsed = parse_dotenv_content(abs_path.read_text(encoding="utf-8"))
    overrides = process_overrides if process_overrides is not None else os.environ
    for key in list(parsed.keys()):
        if key in overrides:
            parsed[key] = overrides[key]
    return parsed


def interpolate_template(
    template: str,
    vars_map: Mapping[str, str],
    missing_keys: List[str],
) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        fallback = match.group(2)
        if key in vars_map:
            return vars_map[key]
        if fallback is not None:
            return fallback
        missing_keys.append(key)
        return ""

    return _TEMPLATE_RE.sub(_replace, template)


@dataclass
class ProjectedEnvResult:
    env: Dict[str, str]
    secret_keys: List[str] = field(default_factory=list)
    missing_keys: List[str] = field(default_factory=list)


def project_adapter_env(
    *,
    adapter: AdapterManifest,
    master_env: Mapping[str, str],
    runtime_context: Mapping[str, str],
    step_env: Optional[Mapping[str, str]] = None,
    host_env: Optional[Mapping[str, str]] = None,
    redactor: Optional[SecretRedactor] = None,
) -> ProjectedEnvResult:
    source_host = host_env if host_env is not None else os.environ
    lookup_vars: Dict[str, str] = {**master_env, **runtime_context}

    projected: Dict[str, str] = {}
    secret_keys: List[str] = []
    missing_keys: List[str] = []

    # 1. Minimal sanitized OS baseline (never leaks unrelated app vars like BASE_URL or DB_NAME)
    allow_host_keys = set(SYSTEM_ESSENTIAL_ENV_KEYS) | set(adapter.passthrough_env or [])
    for key in allow_host_keys:
        if key in source_host and source_host[key] is not None:
            projected[key] = source_host[key]

    # 2. Apply explicit adapter env_projection
    for target_key, spec in (adapter.env_projection or {}).items():
        if isinstance(spec, str):
            val = interpolate_template(spec, lookup_vars, missing_keys)
            projected[target_key] = val
            if SECRET_KEY_PATTERN.search(target_key):
                secret_keys.append(target_key)
                if redactor:
                    redactor.add_secret(val)
        elif isinstance(spec, EnvProjectionRef):
            raw = lookup_vars.get(spec.ref)
            if raw is None or (raw == "" and spec.default is not None):
                if spec.default is not None:
                    raw = spec.default
                elif spec.required:
                    missing_keys.append(spec.ref)
                    continue
                else:
                    continue
            projected[target_key] = raw
            if spec.secret or SECRET_KEY_PATTERN.search(target_key):
                secret_keys.append(target_key)
                if redactor:
                    redactor.add_secret(raw)
        elif isinstance(spec, EnvProjectionStatic):
            val = interpolate_template(spec.value, lookup_vars, missing_keys)
            projected[target_key] = val
            if spec.secret or SECRET_KEY_PATTERN.search(target_key):
                secret_keys.append(target_key)
                if redactor:
                    redactor.add_secret(val)

    # 3. Adapter invoke env_extra
    for k, v in (adapter.invoke.env_extra or {}).items():
        projected[k] = interpolate_template(v, {**lookup_vars, **projected}, missing_keys)

    # 4. Step-level env overrides
    for k, v in (step_env or {}).items():
        projected[k] = interpolate_template(v, {**lookup_vars, **projected}, missing_keys)

    # 5. BatonOrch Hub & container governance variables
    for k, v in runtime_context.items():
        projected[k] = v
    if adapter.strict_env:
        projected["ORCH_STRICT_ENV"] = "1"
    if "ORCH_HUB_TOKEN" in runtime_context and runtime_context["ORCH_HUB_TOKEN"]:
        secret_keys.append("ORCH_HUB_TOKEN")
        if redactor:
            redactor.add_secret(runtime_context["ORCH_HUB_TOKEN"])

    if redactor:
        redactor.add_env_map(projected, secret_keys)

    return ProjectedEnvResult(
        env=projected,
        secret_keys=sorted(set(secret_keys)),
        missing_keys=sorted(set(missing_keys)),
    )
