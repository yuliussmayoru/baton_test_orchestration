"""Pluggable ExecutionTransport: LocalTransport (same host) & RemoteAgentTransport (multi-server)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from baton_orch.core.auth import build_auth_headers, build_client_ssl_context
from baton_orch.core.discovery import DiscoveredTestCase, discover_adapter_test_cases
from baton_orch.core.env_projector import interpolate_template
from baton_orch.core.preflight import run_adapter_preflights
from baton_orch.core.process_runner import RunProcessResult, run_process_in_group
from baton_orch.core.schemas import AdapterManifest
from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import PreflightResult


class LocalTransport:
    """Default execution transport running commands directly on the local host."""

    is_remote = False

    def __init__(self, adapter: AdapterManifest) -> None:
        self.adapter = adapter

    def health_check(self) -> Tuple[bool, str]:
        if not Path(self.adapter.cwd).exists():
            return False, f"Adapter cwd not found: {self.adapter.cwd}"
        return True, "local ok"

    def discover(self) -> List[DiscoveredTestCase]:
        return discover_adapter_test_cases(self.adapter)

    def run_preflights(
        self,
        *,
        master_env: Mapping[str, str],
        projected_env: Mapping[str, str],
        redactor: SecretRedactor,
    ) -> List[PreflightResult]:
        return run_adapter_preflights(
            adapter=self.adapter,
            master_env=master_env,
            projected_env=projected_env,
            redactor=redactor,
        )

    def run_job(
        self,
        *,
        action: str,
        command: Optional[List[str]] = None,
        args: Optional[List[str]] = None,
        cwd: Optional[str | Path] = None,
        env: Mapping[str, str],
        timeout_ms: int,
        abort_event: Optional[threading.Event] = None,
        stdout_log_path: Optional[str | Path] = None,
        stderr_log_path: Optional[str | Path] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> RunProcessResult:
        del action
        final_cmd = list(command) if command else [*self.adapter.invoke.command, *(args or [])]
        return run_process_in_group(
            command=final_cmd,
            cwd=cwd or self.adapter.cwd,
            env=env,
            timeout_ms=timeout_ms,
            abort_event=abort_event,
            stdout_log_path=stdout_log_path,
            stderr_log_path=stderr_log_path,
            redactor=redactor,
        )


class RemoteAgentTransport:
    """Authenticated HTTP/HTTPS transport delegating execution to a remote `orch agent` server."""

    is_remote = True

    def __init__(
        self,
        adapter: AdapterManifest,
        *,
        master_env: Mapping[str, str],
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        if adapter.remote is None:
            raise ValueError(f'Adapter "{adapter.name}" has no remote config')
        self.adapter = adapter
        self.remote = adapter.remote
        self.redactor = redactor or SecretRedactor()

        missing: List[str] = []
        self.base_url = interpolate_template(self.remote.url, master_env, missing).rstrip("/")
        self.app_id = self.remote.app or adapter.name
        self.auth_mode = self.remote.auth.mode
        self.key_id = (
            interpolate_template(self.remote.auth.key_id, master_env, missing)
            if self.remote.auth.key_id
            else None
        )
        self.secret = (
            interpolate_template(self.remote.auth.secret, master_env, missing)
            if self.remote.auth.secret
            else None
        )
        self.token = (
            interpolate_template(self.remote.auth.token, master_env, missing)
            if self.remote.auth.token
            else None
        )
        if missing:
            raise ValueError(
                f'Remote adapter "{adapter.name}" missing env var(s): {", ".join(sorted(set(missing)))}'
            )
        if self.secret:
            self.redactor.add_secret(self.secret)
        if self.token:
            self.redactor.add_secret(self.token)

        self.ssl_context = build_client_ssl_context(
            ca_cert=self.remote.tls_ca,
            client_cert=self.remote.tls_client_cert,
            client_key=self.remote.tls_client_key,
            verify_tls=self.remote.verify_tls,
        )

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        *,
        timeout_sec: float = 30.0,
    ) -> Tuple[int, Dict[str, Any]]:
        raw_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
        parsed_path = urllib.parse.urlsplit(path).path
        headers = build_auth_headers(
            method=method,
            path=parsed_path,
            body=raw_bytes,
            mode=self.auth_mode,
            key_id=self.key_id,
            secret=self.secret,
            token=self.token,
        )
        if body is not None:
            headers["Content-Type"] = "application/json"

        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            data=raw_bytes if body is not None else None,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec, context=self.ssl_context) as resp:
                raw_resp = resp.read().decode("utf-8")
                return int(resp.status), json.loads(raw_resp) if raw_resp else {}
        except urllib.error.HTTPError as err:
            raw_err = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
            except Exception:  # noqa: BLE001
                parsed = {"ok": False, "error": raw_err}
            return int(err.code), parsed
        except urllib.error.URLError as err:
            raise RuntimeError(f'Remote agent "{self.adapter.name}" ({self.base_url}) unreachable: {err.reason}') from None

    def health_check(self) -> Tuple[bool, str]:
        try:
            status, body = self._request("GET", "/agent/v1/health", timeout_sec=10.0)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        if status != 200 or not body.get("ok"):
            return False, f"Agent health HTTP {status}: {body.get('error', body)}"
        apps = body.get("apps") or {}
        if self.app_id not in apps:
            return False, (
                f'App "{self.app_id}" not registered on remote agent "{body.get("agent_name")}" '
                f"(available: {sorted(apps.keys())})"
            )
        return True, f'Remote agent "{body.get("agent_name")}" healthy (app={self.app_id})'

    def discover(self) -> List[DiscoveredTestCase]:
        status, body = self._request("POST", "/agent/v1/discover", {"app": self.app_id}, timeout_sec=30.0)
        if status != 200 or not body.get("ok"):
            raise RuntimeError(f"Remote discover failed (HTTP {status}): {body.get('error', body)}")
        cases: List[DiscoveredTestCase] = []
        for item in body.get("cases") or []:
            cases.append(
                DiscoveredTestCase(
                    adapter=self.adapter.name,
                    framework=str(item.get("framework") or self.adapter.framework),  # type: ignore[arg-type]
                    kind=str(item.get("kind") or "tag"),  # type: ignore[arg-type]
                    ref=str(item.get("ref") or ""),
                    file_path=str(item.get("file_path") or ""),
                    title=item.get("title"),
                    produces=list(item.get("produces") or []),
                    consumes=list(item.get("consumes") or []),
                )
            )
        return cases

    def run_preflights(
        self,
        *,
        master_env: Mapping[str, str],
        projected_env: Mapping[str, str],
        redactor: SecretRedactor,
    ) -> List[PreflightResult]:
        t0 = time.monotonic()
        ok_h, msg_h = self.health_check()
        results: List[PreflightResult] = [
            PreflightResult(
                adapter=self.adapter.name,
                name="remote-agent-health",
                ok=ok_h,
                message=msg_h,
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        ]
        if not ok_h or not self.adapter.preflight:
            return results

        checks_payload = [c.model_dump(mode="json") for c in self.adapter.preflight]
        status, body = self._request(
            "POST",
            "/agent/v1/preflight",
            {
                "app": self.app_id,
                "adapter_name": self.adapter.name,
                "checks": checks_payload,
                "master_env": dict(master_env),
                "projected_env": dict(projected_env),
                "secret_values": list(redactor._secrets),
            },
            timeout_sec=60.0,
        )
        if status != 200 or not body.get("ok"):
            results.append(
                PreflightResult(
                    adapter=self.adapter.name,
                    name="remote-preflight",
                    ok=False,
                    message=f"Remote preflight HTTP {status}: {body.get('error', body)}",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
            )
            return results

        for item in body.get("results") or []:
            results.append(
                PreflightResult(
                    adapter=str(item.get("adapter") or self.adapter.name),
                    name=str(item.get("name") or "preflight"),
                    ok=bool(item.get("ok")),
                    message=str(item.get("message") or ""),
                    duration_ms=int(item.get("duration_ms") or 0),
                )
            )
        return results

    def run_job(
        self,
        *,
        action: str,
        command: Optional[List[str]] = None,
        args: Optional[List[str]] = None,
        cwd: Optional[str | Path] = None,
        env: Mapping[str, str],
        timeout_ms: int,
        abort_event: Optional[threading.Event] = None,
        stdout_log_path: Optional[str | Path] = None,
        stderr_log_path: Optional[str | Path] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> RunProcessResult:
        started = time.monotonic()
        active_redactor = redactor or self.redactor

        payload: Dict[str, Any] = {
            "app": self.app_id,
            "action": action,
            "env": dict(env),
            "timeout_ms": timeout_ms,
            "secret_values": list(active_redactor._secrets),
        }
        if args is not None:
            payload["args"] = list(args)
        if command is not None:
            payload["command"] = list(command)
        if cwd is not None and action == "compensate":
            payload["cwd"] = str(cwd)

        status, body = self._request("POST", "/agent/v1/jobs", payload, timeout_sec=30.0)
        if status not in (200, 202) or not body.get("ok"):
            err_msg = f"Failed to trigger remote job on {self.base_url} (HTTP {status}): {body.get('error', body)}"
            return RunProcessResult(
                exit_code=1,
                signal_name=None,
                timed_out=False,
                aborted=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                stdout="",
                stderr=active_redactor.redact_string(err_msg),
            )

        job_id = str(body["job_id"])
        stdout_fh = None
        stderr_fh = None
        if stdout_log_path is not None:
            p = Path(stdout_log_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            stdout_fh = p.open("w", encoding="utf-8")
        if stderr_log_path is not None:
            p = Path(stderr_log_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            stderr_fh = p.open("w", encoding="utf-8")

        out_tail = ""
        err_tail = ""
        out_off = 0
        err_off = 0
        cancel_sent = False
        poll_deadline = started + (timeout_ms / 1000.0) + 15.0

        try:
            while True:
                if abort_event is not None and abort_event.is_set() and not cancel_sent:
                    cancel_sent = True
                    try:
                        self._request("POST", f"/agent/v1/jobs/{job_id}/cancel", {}, timeout_sec=10.0)
                    except Exception:  # noqa: BLE001
                        pass

                p_status, p_body = self._request(
                    "GET",
                    f"/agent/v1/jobs/{job_id}?stdout_offset={out_off}&stderr_offset={err_off}",
                    timeout_sec=15.0,
                )
                if p_status != 200 or not p_body.get("ok"):
                    err_msg = f"Remote job poll failed (HTTP {p_status}): {p_body.get('error', p_body)}"
                    err_tail += active_redactor.redact_string(err_msg) + "\n"
                    return RunProcessResult(
                        exit_code=1,
                        signal_name=None,
                        timed_out=False,
                        aborted=cancel_sent,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        stdout=out_tail[-524288:],
                        stderr=err_tail[-524288:],
                    )

                out_chunk = active_redactor.redact_string(str(p_body.get("stdout_chunk") or ""))
                err_chunk = active_redactor.redact_string(str(p_body.get("stderr_chunk") or ""))
                if out_chunk:
                    out_tail = (out_tail + out_chunk)[-524288:]
                    if stdout_fh is not None:
                        stdout_fh.write(out_chunk)
                        stdout_fh.flush()
                if err_chunk:
                    err_tail = (err_tail + err_chunk)[-524288:]
                    if stderr_fh is not None:
                        stderr_fh.write(err_chunk)
                        stderr_fh.flush()
                out_off = int(p_body.get("stdout_next", out_off))
                err_off = int(p_body.get("stderr_next", err_off))

                if p_body.get("status") != "running":
                    return RunProcessResult(
                        exit_code=p_body.get("exit_code"),
                        signal_name=p_body.get("signal_name"),
                        timed_out=bool(p_body.get("timed_out")),
                        aborted=bool(p_body.get("aborted")) or cancel_sent,
                        duration_ms=int(p_body.get("duration_ms") or (time.monotonic() - started) * 1000),
                        stdout=out_tail,
                        stderr=err_tail,
                    )

                if time.monotonic() >= poll_deadline:
                    if not cancel_sent:
                        cancel_sent = True
                        try:
                            self._request("POST", f"/agent/v1/jobs/{job_id}/cancel", {}, timeout_sec=10.0)
                        except Exception:  # noqa: BLE001
                            pass
                    return RunProcessResult(
                        exit_code=None,
                        signal_name=None,
                        timed_out=True,
                        aborted=False,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        stdout=out_tail,
                        stderr=err_tail + "\nRemote agent job poll exceeded deadline",
                    )

                time.sleep(0.15)
        finally:
            if stdout_fh is not None:
                stdout_fh.close()
            if stderr_fh is not None:
                stderr_fh.close()


def create_adapter_transport(
    adapter: AdapterManifest,
    *,
    master_env: Mapping[str, str],
    redactor: Optional[SecretRedactor] = None,
) -> LocalTransport | RemoteAgentTransport:
    if adapter.remote is not None:
        return RemoteAgentTransport(adapter, master_env=master_env, redactor=redactor)
    return LocalTransport(adapter)
