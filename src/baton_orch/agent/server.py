"""Authenticated BatonOrch Remote Runner Agent HTTP/HTTPS Server (`orch agent start`)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from pydantic import TypeAdapter

from baton_orch import __version__
from baton_orch.agent.config import AgentAppConfig, AgentConfig, parse_bind_address
from baton_orch.core.auth import RequestAuthenticator, build_server_ssl_context
from baton_orch.core.discovery import discover_adapter_test_cases
from baton_orch.core.env_projector import SYSTEM_ESSENTIAL_ENV_KEYS
from baton_orch.core.preflight import run_adapter_preflights
from baton_orch.core.process_runner import RunProcessResult, run_process_in_group
from baton_orch.core.schemas import AdapterInvokeConfig, AdapterManifest, PreflightCheck
from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import to_clean_dict
from baton_orch.dsl.autodetect import detect_framework

DEFAULT_MAX_AGENT_BODY_BYTES = 5 * 1024 * 1024  # 5 MiB

# Safe default binary basenames allowed for verify_bc and compensate actions (never shells like sh/bash/cmd!)
DEFAULT_SAFE_EXEC_BASENAMES = frozenset(
    {
        "python",
        "python3",
        "python.exe",
        "python3.exe",
        "pytest",
        "pytest.exe",
        "behave",
        "behave.exe",
        "node",
        "node.exe",
        "npx",
        "npx.cmd",
        "npm",
        "npm.cmd",
        "playwright",
        "katalonc",
        "katalonc.exe",
    }
)

_PREFLIGHT_LIST_ADAPTER = TypeAdapter(List[PreflightCheck])


def _bin_name(cmd0: str) -> str:
    return Path(cmd0).name.lower()


def _is_path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _resolve_app_runtime(app_id: str, app: AgentAppConfig) -> Tuple[str, List[str], Optional[List[str]]]:
    """Deterministically resolve (framework, invoke_command, prepare_command) for a registered app."""
    cwd_path = Path(app.cwd)
    det = detect_framework(cwd_path)
    fw = app.framework or det.framework

    if app.invoke_command:
        inv = list(app.invoke_command)
    elif fw == "playwright":
        inv = ["npx", "playwright", "test", "--workers=1"]
    elif fw == "appium":
        if det.runner == "pytest":
            inv = [f"{det.python_bin}/pytest"]
        else:
            inv = [f"{det.python_bin}/behave", "--no-capture"]
    elif fw == "katalon":
        inv = ["katalonc", "-noSplash", "-runMode=console"]
    else:
        raise ValueError(
            f'Registered app "{app_id}" (framework=custom) must specify invoke_command in baton-agent.yaml'
        )

    prep = list(app.prepare_command) if app.prepare_command else None
    if prep is None and fw == "playwright" and det.bdd:
        prep = ["npx", "bddgen"]

    return fw, inv, prep


@dataclass
class _AgentJobState:
    job_id: str
    app_id: str
    action: str
    status: str = "running"  # running | completed | cancelled
    abort_event: threading.Event = field(default_factory=threading.Event)
    stdout_buf: str = ""
    stderr_buf: str = ""
    result: Optional[RunProcessResult] = None
    error: Optional[str] = None
    artifact_dir: Optional[Path] = None
    started_at: float = field(default_factory=time.monotonic)
    ended_at: Optional[float] = None


class BatonAgentServer:
    """Authenticated Remote Runner Agent exposing `/agent/v1/*` for distributed BatonOrch."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        max_body_bytes: int = DEFAULT_MAX_AGENT_BODY_BYTES,
    ) -> None:
        self.config = config
        self.max_body_bytes = max_body_bytes
        self.authenticator = RequestAuthenticator(
            mode=config.auth.mode,
            keys=config.auth.keys,
            tokens=config.auth.tokens,
            max_clock_skew_sec=config.auth.max_clock_skew_sec,
        )
        self._lock = threading.Lock()
        self._jobs: Dict[str, _AgentJobState] = {}
        self._job_sem = threading.Semaphore(config.max_concurrent_jobs)
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._url = ""

    @property
    def base_url(self) -> str:
        return self._url

    def start(self) -> str:
        if self._server is not None:
            return self._url
        host, port = parse_bind_address(self.config.bind)
        agent = self

        class _AgentHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                agent._dispatch("GET", self)

            def do_POST(self) -> None:  # noqa: N802
                agent._dispatch("POST", self)

        server = ThreadingHTTPServer((host, port), _AgentHandler)
        server.daemon_threads = True
        scheme = "http"
        if self.config.tls is not None:
            ssl_ctx = build_server_ssl_context(
                certfile=self.config.tls.certfile,
                keyfile=self.config.tls.keyfile,
                ca_cert=self.config.tls.ca_cert,
                require_client_cert=self.config.tls.require_client_cert,
            )
            server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
            scheme = "https"

        bound_port = server.server_address[1]
        display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        self._url = f"{scheme}://{display_host}:{bound_port}"
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            daemon=True,
            name=f"baton-agent-{self.config.agent_name}",
        )
        self._thread.start()
        return self._url

    def stop(self) -> None:
        # Cancel all active remote jobs cleanly (kills remote process groups)
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.status == "running":
                job.abort_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        for job in jobs:
            if job.artifact_dir and job.artifact_dir.exists():
                shutil.rmtree(job.artifact_dir, ignore_errors=True)

    def _send_json(self, handler: BaseHTTPRequestHandler, status: int, body: Any) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(raw)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(raw)
        except OSError:
            pass

    def _read_body(self, handler: BaseHTTPRequestHandler) -> Tuple[Optional[bytes], Optional[Tuple[int, str]]]:
        cl_raw = handler.headers.get("Content-Length")
        if cl_raw is None:
            return b"", None
        try:
            length = int(cl_raw)
        except ValueError:
            return None, (400, "Invalid Content-Length")
        if length < 0 or length > self.max_body_bytes:
            return None, (413, f"Request body exceeds {self.max_body_bytes} byte limit")
        if length == 0:
            return b"", None
        return handler.rfile.read(length), None

    def _dispatch(self, method: str, handler: BaseHTTPRequestHandler) -> None:
        parsed = urllib.parse.urlsplit(handler.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        raw_body, read_err = self._read_body(handler)
        if read_err is not None or raw_body is None:
            status, msg = read_err or (400, "Failed to read body")
            self._send_json(handler, status, {"ok": False, "error": msg})
            return

        # Verify cryptographic authentication on every endpoint
        headers_map = {k: v for k, v in handler.headers.items()}
        auth_ok, auth_msg = self.authenticator.verify(
            method=method,
            path=path,
            headers=headers_map,
            body=raw_body,
        )
        if not auth_ok:
            self._send_json(handler, 401, {"ok": False, "error": f"Unauthorized: {auth_msg}"})
            return

        try:
            if method == "GET" and path == "/agent/v1/health":
                self._handle_health(handler)
                return

            if method == "POST" and path == "/agent/v1/discover":
                payload = self._parse_json_object(raw_body)
                self._handle_discover(handler, payload)
                return

            if method == "POST" and path == "/agent/v1/preflight":
                payload = self._parse_json_object(raw_body)
                self._handle_preflight(handler, payload)
                return

            if method == "POST" and path == "/agent/v1/jobs":
                payload = self._parse_json_object(raw_body)
                self._handle_start_job(handler, payload)
                return

            if method == "GET" and path.startswith("/agent/v1/jobs/"):
                job_id = path[len("/agent/v1/jobs/") :].strip("/")
                self._handle_poll_job(handler, job_id, query)
                return

            if method == "POST" and path.startswith("/agent/v1/jobs/") and path.endswith("/cancel"):
                job_id = path[len("/agent/v1/jobs/") : -len("/cancel")].strip("/")
                self._handle_cancel_job(handler, job_id)
                return

            self._send_json(handler, 404, {"ok": False, "error": f"Not found: {method} {path}"})
        except ValueError as exc:
            self._send_json(handler, 400, {"ok": False, "error": str(exc)})
        except PermissionError as exc:
            self._send_json(handler, 403, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_json(handler, 500, {"ok": False, "error": f"Agent internal error: {exc}"})

    def _parse_json_object(self, raw_body: bytes) -> Dict[str, Any]:
        if not raw_body:
            return {}
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Invalid JSON payload: {exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _get_registered_app(self, app_id: str) -> AgentAppConfig:
        app = self.config.apps.get(app_id)
        if app is None:
            raise PermissionError(
                f'App "{app_id}" is not registered on agent "{self.config.agent_name}" '
                f"(allowed: {sorted(self.config.apps.keys())})"
            )
        return app

    def _handle_health(self, handler: BaseHTTPRequestHandler) -> None:
        apps_summary: Dict[str, Any] = {}
        for app_id, app in self.config.apps.items():
            try:
                fw, inv, prep = _resolve_app_runtime(app_id, app)
                apps_summary[app_id] = {
                    "framework": fw,
                    "cwd_exists": Path(app.cwd).exists(),
                    "has_prepare": prep is not None,
                    "invoke_bin": _bin_name(inv[0]),
                }
            except Exception as exc:  # noqa: BLE001
                apps_summary[app_id] = {"error": str(exc)}
        self._send_json(
            handler,
            200,
            {
                "ok": True,
                "agent_name": self.config.agent_name,
                "version": __version__,
                "apps": apps_summary,
            },
        )

    def _handle_discover(self, handler: BaseHTTPRequestHandler, payload: Dict[str, Any]) -> None:
        app_id = str(payload.get("app") or "")
        app = self._get_registered_app(app_id)
        fw, inv, _ = _resolve_app_runtime(app_id, app)
        manifest = AdapterManifest(
            name=app_id,
            framework=fw,  # type: ignore[arg-type]
            cwd=app.cwd,
            discovery=app.discovery,
            invoke=AdapterInvokeConfig(command=inv),
        )
        cases = discover_adapter_test_cases(manifest)
        self._send_json(
            handler,
            200,
            {"ok": True, "app": app_id, "cases": [to_clean_dict(c) for c in cases]},
        )

    def _handle_preflight(self, handler: BaseHTTPRequestHandler, payload: Dict[str, Any]) -> None:
        app_id = str(payload.get("app") or "")
        app = self._get_registered_app(app_id)
        fw, inv, _ = _resolve_app_runtime(app_id, app)
        raw_checks = payload.get("checks") or []
        checks = _PREFLIGHT_LIST_ADAPTER.validate_python(raw_checks)
        # Anti-RCE: validate command preflights against allowlist
        for chk in checks:
            if chk.type == "command":
                self._validate_allowed_command(app, chk.command, action="verify_bc")

        master_env = {str(k): str(v) for k, v in (payload.get("master_env") or {}).items()}
        projected_env = self._merge_agent_env(app, payload.get("projected_env") or {})
        redactor = SecretRedactor()
        for sv in payload.get("secret_values") or []:
            if isinstance(sv, str) and sv:
                redactor.add_secret(sv)

        manifest = AdapterManifest(
            name=str(payload.get("adapter_name") or app_id),
            framework=fw,  # type: ignore[arg-type]
            cwd=app.cwd,
            preflight=checks,
            invoke=AdapterInvokeConfig(command=inv),
        )
        results = run_adapter_preflights(
            adapter=manifest,
            master_env=master_env,
            projected_env=projected_env,
            redactor=redactor,
        )
        self._send_json(
            handler,
            200,
            {"ok": True, "results": [to_clean_dict(r) for r in results]},
        )

    def _validate_allowed_command(self, app: AgentAppConfig, command: List[str], *, action: str) -> None:
        if not command or not command[0]:
            raise ValueError("Command cannot be empty")
        cmd0 = command[0]
        cmd_base = _bin_name(cmd0)

        extra_prefixes = (
            app.allowed_compensation_prefixes
            if action == "compensate"
            else app.allowed_verify_prefixes
        )
        allowed_bases = set(DEFAULT_SAFE_EXEC_BASENAMES) | {_bin_name(sys.executable)}
        allowed_bases.update(_bin_name(p) for p in extra_prefixes if p)

        # Also allow exact path prefix matches configured by admin
        for pref in extra_prefixes:
            if cmd0 == pref or cmd0.startswith(pref):
                return
        if cmd_base in allowed_bases:
            return
        raise PermissionError(
            f'Command binary "{cmd0}" is not in allowed {action} prefixes on agent "{self.config.agent_name}"'
        )

    def _merge_agent_env(self, app: AgentAppConfig, incoming_env: Mapping[str, Any]) -> Dict[str, str]:
        merged: Dict[str, str] = {}
        # Start from the agent host's sanitized OS baseline (PATH, SYSTEMROOT, ANDROID_HOME, etc.)
        allow_host = set(SYSTEM_ESSENTIAL_ENV_KEYS) | set(app.passthrough_env or [])
        for key in allow_host:
            if key in os.environ:
                merged[key] = os.environ[key]
        # Overlay projected env from controller, except host-specific OS keys that must stay local to this server
        host_local_keys = {"PATH", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "COMSPEC"}
        for k, v in incoming_env.items():
            ks = str(k)
            if ks.upper() in host_local_keys:
                continue
            merged[ks] = str(v)
        if app.strict_env:
            merged["ORCH_STRICT_ENV"] = "1"
        merged["ORCH_REMOTE_MODE"] = "1"
        return merged

    def _resolve_job_command(
        self,
        app_id: str,
        app: AgentAppConfig,
        action: str,
        payload: Dict[str, Any],
    ) -> Tuple[List[str], Path]:
        _, default_inv, default_prep = _resolve_app_runtime(app_id, app)
        app_root = Path(app.cwd).resolve()

        req_cwd_raw = payload.get("cwd")
        job_cwd = app_root
        if isinstance(req_cwd_raw, str) and req_cwd_raw.strip():
            cand = Path(req_cwd_raw)
            cand_abs = cand if cand.is_absolute() else (app_root / cand).resolve()
            if _is_path_within(cand_abs, app_root) and cand_abs.exists():
                job_cwd = cand_abs

        if action == "invoke":
            args = [str(a) for a in (payload.get("args") or [])]
            return [*default_inv, *args], job_cwd

        if action == "prepare":
            if default_prep is None:
                raise PermissionError(f'App "{app_id}" has no prepare command registered on agent')
            return list(default_prep), job_cwd

        if action in ("verify_bc", "compensate"):
            req_cmd = payload.get("command")
            if isinstance(req_cmd, list) and req_cmd:
                cmd_list = [str(x) for x in req_cmd]
                # Replace controller's Python executable with agent's own Python executable if generic or mismatched
                if cmd_list[0] == "__AGENT_PYTHON__":
                    cmd_list[0] = sys.executable
                self._validate_allowed_command(app, cmd_list, action=action)
                return cmd_list, job_cwd
            if action == "verify_bc" and payload.get("args"):
                args = [str(a) for a in payload["args"]]
                return [*default_inv, *args], job_cwd
            raise ValueError(f'Action "{action}" requires an allowlisted command or args')

        raise ValueError(f'Unsupported job action: "{action}"')

    def _handle_start_job(self, handler: BaseHTTPRequestHandler, payload: Dict[str, Any]) -> None:
        app_id = str(payload.get("app") or "")
        action = str(payload.get("action") or "invoke")
        app = self._get_registered_app(app_id)
        command, job_cwd = self._resolve_job_command(app_id, app, action, payload)
        timeout_ms = int(payload.get("timeout_ms") or 300000)

        job_id = f"job_{uuid.uuid4().hex[:10]}"
        art_dir = Path(tempfile.mkdtemp(prefix=f"baton-agent-{job_id}-"))
        job_env = self._merge_agent_env(app, payload.get("env") or {})
        job_env["ORCH_ARTIFACT_DIR"] = str(art_dir)

        redactor = SecretRedactor()
        for sv in payload.get("secret_values") or []:
            if isinstance(sv, str) and sv:
                redactor.add_secret(sv)
        if job_env.get("ORCH_HUB_TOKEN"):
            redactor.add_secret(job_env["ORCH_HUB_TOKEN"])
        redactor.add_env_map(job_env, [])

        job = _AgentJobState(
            job_id=job_id,
            app_id=app_id,
            action=action,
            artifact_dir=art_dir,
        )
        with self._lock:
            self._jobs[job_id] = job

        def _worker() -> None:
            with self._job_sem:
                try:
                    def _on_out(line: str) -> None:
                        with self._lock:
                            job.stdout_buf += line + "\n"

                    def _on_err(line: str) -> None:
                        with self._lock:
                            job.stderr_buf += line + "\n"

                    res = run_process_in_group(
                        command=command,
                        cwd=job_cwd,
                        env=job_env,
                        timeout_ms=timeout_ms,
                        abort_event=job.abort_event,
                        redactor=redactor,
                        on_stdout_line=_on_out,
                        on_stderr_line=_on_err,
                    )
                    with self._lock:
                        job.result = res
                        job.status = "cancelled" if res.aborted else "completed"
                        job.ended_at = time.monotonic()
                except Exception as exc:  # noqa: BLE001
                    with self._lock:
                        job.error = str(exc)
                        job.stderr_buf += f"{exc}\n"
                        job.result = RunProcessResult(
                            exit_code=1,
                            signal_name=None,
                            timed_out=False,
                            aborted=job.abort_event.is_set(),
                            duration_ms=int((time.monotonic() - job.started_at) * 1000),
                            stdout=job.stdout_buf,
                            stderr=job.stderr_buf,
                        )
                        job.status = "completed"
                        job.ended_at = time.monotonic()
                finally:
                    if job.artifact_dir and job.artifact_dir.exists():
                        shutil.rmtree(job.artifact_dir, ignore_errors=True)

        t = threading.Thread(target=_worker, daemon=True, name=f"baton-agent-job-{job_id}")
        t.start()
        self._send_json(handler, 202, {"ok": True, "job_id": job_id})

    def _handle_poll_job(
        self,
        handler: BaseHTTPRequestHandler,
        job_id: str,
        query: Dict[str, List[str]],
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                self._send_json(handler, 404, {"ok": False, "error": f"Unknown job_id: {job_id}"})
                return
            try:
                out_off = max(0, int((query.get("stdout_offset") or ["0"])[0]))
                err_off = max(0, int((query.get("stderr_offset") or ["0"])[0]))
            except ValueError:
                out_off, err_off = 0, 0

            out_chunk = job.stdout_buf[out_off:]
            err_chunk = job.stderr_buf[err_off:]
            out_next = len(job.stdout_buf)
            err_next = len(job.stderr_buf)
            body: Dict[str, Any] = {
                "ok": True,
                "job_id": job.job_id,
                "status": job.status,
                "stdout_chunk": out_chunk,
                "stderr_chunk": err_chunk,
                "stdout_next": out_next,
                "stderr_next": err_next,
            }
            if job.result is not None:
                body.update(
                    {
                        "exit_code": job.result.exit_code,
                        "signal_name": job.result.signal_name,
                        "timed_out": job.result.timed_out,
                        "aborted": job.result.aborted,
                        "duration_ms": job.result.duration_ms,
                    }
                )
        self._send_json(handler, 200, body)

    def _handle_cancel_job(self, handler: BaseHTTPRequestHandler, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            self._send_json(handler, 404, {"ok": False, "error": f"Unknown job_id: {job_id}"})
            return
        job.abort_event.set()
        self._send_json(handler, 200, {"ok": True, "job_id": job_id, "cancelled": True})
