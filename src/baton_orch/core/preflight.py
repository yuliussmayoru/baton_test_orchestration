"""Adapter preflight checks including native zipfile zip_env_match for APKs."""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from baton_orch.core.env_projector import interpolate_template, parse_dotenv_content
from baton_orch.core.process_runner import run_process_in_group
from baton_orch.core.schemas import (
    AdapterManifest,
    AssertNotMatchesPreflightCheck,
    CommandPreflightCheck,
    FileExistsPreflightCheck,
    HttpPreflightCheck,
    PreflightCheck,
    ZipEnvMatchPreflightCheck,
)
from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import PreflightResult


def read_text_entry_from_zip(zip_path: str | Path, target_entry: str) -> Optional[str]:
    """Read a single UTF-8 text entry from a ZIP/APK archive using Python stdlib zipfile."""
    with zipfile.ZipFile(str(zip_path), "r") as zf:
        if target_entry not in zf.namelist():
            return None
        return zf.read(target_entry).decode("utf-8", errors="replace")


def run_adapter_preflights(
    *,
    adapter: AdapterManifest,
    master_env: Mapping[str, str],
    projected_env: Mapping[str, str],
    redactor: SecretRedactor,
) -> List[PreflightResult]:
    results: List[PreflightResult] = []
    lookup: Dict[str, str] = {**master_env, **projected_env}
    for check in adapter.preflight or []:
        results.append(_run_single_preflight(adapter, check, lookup, projected_env, redactor))
    return results


def _run_single_preflight(
    adapter: AdapterManifest,
    check: PreflightCheck,
    lookup: Mapping[str, str],
    projected_env: Mapping[str, str],
    redactor: SecretRedactor,
) -> PreflightResult:
    start = time.monotonic()
    missing: List[str] = []

    try:
        if isinstance(check, FileExistsPreflightCheck):
            raw_path = interpolate_template(check.path, lookup, missing)
            if missing:
                return _fail(adapter.name, check.name, f"Missing template vars: {', '.join(missing)}", start)
            target = Path(raw_path) if Path(raw_path).is_absolute() else (Path(adapter.cwd) / raw_path).resolve()
            ok = target.exists()
            return PreflightResult(
                adapter=adapter.name,
                name=check.name,
                ok=ok,
                message=f"Found {target}" if ok else f"Missing required file/dir: {target}",
                duration_ms=int((time.monotonic() - start) * 1000),
            )

        if isinstance(check, AssertNotMatchesPreflightCheck):
            val = interpolate_template(check.value, lookup, missing)
            if missing:
                return _fail(adapter.name, check.name, f"Missing template vars: {', '.join(missing)}", start)
            regex = _compile_safe_regex(check.pattern)
            matched = bool(regex.search(val))
            msg = (
                check.reason
                or f'Value "{redactor.redact_string(val)}" matched forbidden pattern /{check.pattern}/'
                if matched
                else "Passed safety assertion"
            )
            return PreflightResult(
                adapter=adapter.name,
                name=check.name,
                ok=not matched,
                message=msg,
                duration_ms=int((time.monotonic() - start) * 1000),
            )

        if isinstance(check, HttpPreflightCheck):
            url = interpolate_template(check.url, lookup, missing)
            if missing:
                return _fail(adapter.name, check.name, f"Missing template vars: {', '.join(missing)}", start)
            req = urllib.request.Request(url, method=check.method)
            try:
                with urllib.request.urlopen(req, timeout=max(0.5, check.timeout_ms / 1000.0)) as resp:
                    status = int(resp.status)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
            ok = status == check.expect_status
            return PreflightResult(
                adapter=adapter.name,
                name=check.name,
                ok=ok,
                message=(
                    f"HTTP {status} OK ({url})"
                    if ok
                    else f"HTTP {status} != expected {check.expect_status} ({url})"
                ),
                duration_ms=int((time.monotonic() - start) * 1000),
            )

        if isinstance(check, CommandPreflightCheck):
            cmd = [interpolate_template(part, lookup, missing) for part in check.command]
            if missing:
                return _fail(adapter.name, check.name, f"Missing template vars: {', '.join(missing)}", start)
            cwd = interpolate_template(check.cwd, lookup, missing) if check.cwd else adapter.cwd
            proc = run_process_in_group(
                command=cmd,
                cwd=cwd,
                env=projected_env,
                timeout_ms=check.timeout_ms,
                redactor=redactor,
            )
            ok = proc.exit_code == 0 and not proc.timed_out
            return PreflightResult(
                adapter=adapter.name,
                name=check.name,
                ok=ok,
                message=(
                    f"Command succeeded ({cmd[0]})"
                    if ok
                    else f"Command failed (exit={proc.exit_code}, timeout={proc.timed_out}): {proc.stderr.strip() or proc.stdout.strip()}"
                ),
                duration_ms=int((time.monotonic() - start) * 1000),
            )

        if isinstance(check, ZipEnvMatchPreflightCheck):
            raw_zip = interpolate_template(check.zip_path, lookup, missing)
            expected = interpolate_template(check.expected, lookup, missing)
            if missing:
                return _fail(adapter.name, check.name, f"Missing template vars: {', '.join(missing)}", start)
            zip_path = Path(raw_zip) if Path(raw_zip).is_absolute() else (Path(adapter.cwd) / raw_zip).resolve()
            if not zip_path.exists():
                return _fail(adapter.name, check.name, f"Archive not found: {zip_path}", start)
            text = read_text_entry_from_zip(zip_path, check.entry_path)
            if text is None:
                return _fail(adapter.name, check.name, f'Entry "{check.entry_path}" not found in {zip_path}', start)
            parsed = parse_dotenv_content(text)
            actual = parsed.get(check.key, "").rstrip("/")
            norm_expected = expected.rstrip("/")
            ok = actual == norm_expected
            return PreflightResult(
                adapter=adapter.name,
                name=check.name,
                ok=ok,
                message=(
                    f'Archive {check.entry_path} {check.key} matches "{norm_expected}"'
                    if ok
                    else f'Archive mismatch! {check.entry_path} has {check.key}="{actual}", expected "{norm_expected}"'
                ),
                duration_ms=int((time.monotonic() - start) * 1000),
            )

        return _fail(adapter.name, getattr(check, "name", "unknown"), "Unsupported preflight type", start)
    except Exception as exc:  # noqa: BLE001
        return _fail(adapter.name, check.name, redactor.redact_string(str(exc)), start)


def _compile_safe_regex(pattern: str) -> re.Pattern[str]:
    if pattern.startswith("(?i)"):
        return re.compile(pattern[4:], re.IGNORECASE)
    return re.compile(pattern)


def _fail(adapter: str, name: str, message: str, start: float) -> PreflightResult:
    return PreflightResult(
        adapter=adapter,
        name=name,
        ok=False,
        message=message,
        duration_ms=int((time.monotonic() - start) * 1000),
    )
