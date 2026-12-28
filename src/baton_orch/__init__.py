"""BatonOrch — Zero-AI Deterministic Multi-Platform E2E Test Orchestrator Framework."""

from __future__ import annotations

from typing import Any

from baton_orch.sdk.beginning_condition import BeginningConditionError, BeginningConditionGuard
from baton_orch.sdk.client import OrchClient, OrchClientError, is_orchestrated_env

_LAZY_DSL_EXPORTS = {
    "AppConnection",
    "AppiumAdapter",
    "BeginningCondition",
    "Config",
    "Contract",
    "CustomAdapter",
    "DetectedFramework",
    "Env",
    "Flow",
    "KatalonAdapter",
    "PlaywrightAdapter",
    "Recording",
    "Scenario",
    "StepHandle",
    "VerifyRule",
    "Workspace",
    "auth",
    "connect",
    "detect_framework",
    "env",
    "find_config_upward",
    "flow",
    "hub",
    "record",
    "step",
    "verify",
}


def __getattr__(name: str) -> Any:
    """Lazy-load DSL symbols so pure-stdlib SDK/CLI runner invocations need zero third-party deps."""
    if name in _LAZY_DSL_EXPORTS:
        import baton_orch.dsl as dsl

        return getattr(dsl, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BeginningConditionError",
    "BeginningConditionGuard",
    "Config",
    "Contract",
    "OrchClient",
    "OrchClientError",
    "auth",
    "connect",
    "detect_framework",
    "env",
    "find_config_upward",
    "flow",
    "hub",
    "is_orchestrated_env",
    "record",
    "step",
    "verify",
]
__version__ = "0.2.0"
