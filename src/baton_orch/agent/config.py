"""Pydantic config schema & loader for `baton-agent.yaml` on remote runner servers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Literal, Mapping, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from baton_orch.core.env_projector import interpolate_template
from baton_orch.core.schemas import AdapterDiscovery, SupportedFramework


class AgentAuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["hmac", "bearer", "none"] = "hmac"
    keys: Dict[str, str] = Field(default_factory=dict)
    tokens: List[str] = Field(default_factory=list)
    max_clock_skew_sec: int = Field(default=60, ge=5, le=600)


class AgentTlsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    certfile: str = Field(min_length=1)
    keyfile: str = Field(min_length=1)
    ca_cert: Optional[str] = None
    require_client_cert: bool = False


class AgentAppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cwd: str = Field(min_length=1)
    framework: Optional[SupportedFramework] = None
    strict_env: bool = True
    passthrough_env: List[str] = Field(default_factory=list)
    invoke_command: Optional[List[str]] = None
    prepare_command: Optional[List[str]] = None
    prepare_timeout_ms: int = Field(default=60000, gt=0)
    allowed_verify_prefixes: List[str] = Field(default_factory=list)
    allowed_compensation_prefixes: List[str] = Field(default_factory=list)
    discovery: Optional[AdapterDiscovery] = None


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = "1"
    agent_name: str = Field(default="baton-agent", min_length=1)
    bind: str = Field(default="127.0.0.1:9501", min_length=3)
    auth: AgentAuthConfig = Field(default_factory=AgentAuthConfig)
    tls: Optional[AgentTlsConfig] = None
    max_concurrent_jobs: int = Field(default=4, ge=1, le=64)
    apps: Dict[str, AgentAppConfig] = Field(min_length=1)


def parse_bind_address(raw: str) -> tuple[str, int]:
    cleaned = raw.strip()
    if ":" not in cleaned:
        raise ValueError(f'Invalid bind address "{raw}" (expected host:port, e.g. 0.0.0.0:9501)')
    host, port_str = cleaned.rsplit(":", 1)
    port = int(port_str)
    if port < 0 or port > 65535:
        raise ValueError(f"Invalid port in bind address: {port}")
    return host or "127.0.0.1", port


def load_agent_config(
    config_path: str | Path,
    env_vars: Optional[Mapping[str, str]] = None,
) -> AgentConfig:
    """Load, interpolate `${ENV}` secrets, and resolve relative paths in `baton-agent.yaml`."""
    abs_path = Path(config_path).resolve()
    if not abs_path.exists():
        raise FileNotFoundError(f"Agent config not found: {abs_path}")
    raw = yaml.safe_load(abs_path.read_text(encoding="utf-8"))
    try:
        cfg = AgentConfig.model_validate(raw)
    except ValidationError as exc:
        lines = [
            f"  - {'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise ValueError(f"Invalid agent config {abs_path}:\n" + "\n".join(lines)) from None

    vars_map = env_vars if env_vars is not None else os.environ
    missing: List[str] = []

    resolved_keys = {
        k: interpolate_template(v, vars_map, missing) for k, v in cfg.auth.keys.items()
    }
    resolved_tokens = [interpolate_template(t, vars_map, missing) for t in cfg.auth.tokens]
    if missing:
        raise ValueError(
            f"Missing environment variable(s) referenced in {abs_path}: {', '.join(sorted(set(missing)))}"
        )

    base_dir = abs_path.parent
    resolved_apps: Dict[str, AgentAppConfig] = {}
    for app_id, app in cfg.apps.items():
        cwd_p = Path(app.cwd)
        abs_cwd = cwd_p if cwd_p.is_absolute() else (base_dir / cwd_p).resolve()
        resolved_apps[app_id] = app.model_copy(update={"cwd": str(abs_cwd)})

    resolved_tls = cfg.tls
    if cfg.tls is not None:
        def _res(p: Optional[str]) -> Optional[str]:
            if not p:
                return None
            pp = Path(p)
            return str(pp if pp.is_absolute() else (base_dir / pp).resolve())

        resolved_tls = cfg.tls.model_copy(
            update={
                "certfile": _res(cfg.tls.certfile) or cfg.tls.certfile,
                "keyfile": _res(cfg.tls.keyfile) or cfg.tls.keyfile,
                "ca_cert": _res(cfg.tls.ca_cert),
            }
        )

    return cfg.model_copy(
        update={
            "auth": cfg.auth.model_copy(update={"keys": resolved_keys, "tokens": resolved_tokens}),
            "tls": resolved_tls,
            "apps": resolved_apps,
        }
    )
