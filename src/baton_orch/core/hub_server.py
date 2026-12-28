"""Ephemeral localhost HTTP Hub Server (Hub-and-Spoke barrier sync & contract gate)."""

from __future__ import annotations

import hmac
import json
import re
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from baton_orch.core.contract_validator import ContractValidator
from baton_orch.core.ledger import RunLedger
from baton_orch.core.process_runner import run_process_in_group
from baton_orch.core.schemas import ReadinessGate
from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import FaultClass

DEFAULT_MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # 500 MiB (videos/traces from remote agents)

_ALLOWED_TRACE_KINDS = {"http", "db", "step", "note"}
_ALLOWED_DB_OPS = {"SELECT", "INSERT", "UPDATE", "DELETE", "DDL", "OTHER"}
_ALLOWED_BDD_STATUS = {"passed", "failed", "skipped", "running"}
_EVENT_TEMPLATE_RE = re.compile(r"\$\{event\.([A-Za-z0-9_.-]+)\}")


@dataclass
class ReadinessGateEntry:
    gate: ReadinessGate
    cwd: str
    env: Dict[str, str]


class _HttpInputError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lookup_dot_path(obj: Any, dot_path: str) -> Any:
    cur = obj
    for part in dot_path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _interpolate_event_template(template: str, payload: Any, encode_for_url: bool) -> str:
    def _rep(match: re.Match[str]) -> str:
        val = _lookup_dot_path(payload, match.group(1))
        if val is None:
            return ""
        text = json.dumps(val) if isinstance(val, (dict, list)) else str(val)
        return urllib.parse.quote(text, safe="") if encode_for_url else text

    return _EVENT_TEMPLATE_RE.sub(_rep, template)


def _is_within_any_root(target: Path, roots: List[Path]) -> bool:
    for root in roots:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            continue
    return False


class OrchestratorHubServer:
    def __init__(
        self,
        *,
        run_id: str,
        artifacts_root_dir: str | Path,
        validator: ContractValidator,
        ledger: RunLedger,
        redactor: SecretRedactor,
        auth_token: Optional[str] = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
        advertise_url: Optional[str] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
        allowed_artifact_roots: Optional[List[str | Path]] = None,
        readiness_gates: Optional[Dict[str, ReadinessGateEntry]] = None,
        on_timeline: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_schema_violation: Optional[Callable[[str, str, str], None]] = None,
    ) -> None:
        self.run_id = run_id
        self.artifacts_root_dir = Path(artifacts_root_dir)
        self.validator = validator
        self.ledger = ledger
        self.redactor = redactor
        self.auth_token = auth_token
        self.max_body_bytes = max_body_bytes
        self.max_upload_bytes = max_upload_bytes
        self.bind_host = bind_host or "127.0.0.1"
        self.bind_port = int(bind_port)
        self.advertise_url = advertise_url
        self.ssl_context = ssl_context
        self.allowed_artifact_roots: List[Path] = [
            Path(r).resolve() for r in (allowed_artifact_roots or [])
        ]
        self.readiness_gates: Dict[str, ReadinessGateEntry] = (
            readiness_gates if readiness_gates is not None else {}
        )
        self.on_timeline = on_timeline
        self.on_schema_violation = on_schema_violation

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._events: Dict[str, Dict[str, Any]] = {}
        self._event_history: List[Dict[str, Any]] = []
        self._traces: List[Dict[str, Any]] = []
        self._bdd_steps: List[Dict[str, Any]] = []
        self._beginning_conditions: List[Dict[str, Any]] = []
        self._artifacts: List[Dict[str, Any]] = []
        self._compensations: List[Dict[str, Any]] = []
        self._event_producers: Dict[str, Set[str]] = {}
        self._participant_adapters: Dict[str, str] = {}
        self._failed_producers: Dict[str, str] = {}
        self._heartbeats: Dict[str, str] = {}
        self._shutdown_reason: Optional[Tuple[str, FaultClass]] = None

        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._url = ""

    @property
    def base_url(self) -> str:
        return self._url

    def register_producers(
        self, producer_id: str, event_names: List[str], adapter_name: Optional[str] = None
    ) -> None:
        with self._lock:
            if adapter_name:
                self._participant_adapters[producer_id] = adapter_name
            for ev in event_names:
                self._event_producers.setdefault(ev, set()).add(producer_id)

    def register_participant_adapter(self, participant_id: str, adapter_name: str) -> None:
        with self._lock:
            self._participant_adapters[participant_id] = adapter_name

    def preload_events(self, envelopes: List[Dict[str, Any]]) -> None:
        with self._lock:
            for env in envelopes:
                self._events[str(env["event"])] = dict(env)
                self._event_history.append(dict(env))

    def preload_traces(self, traces: List[Dict[str, Any]]) -> None:
        with self._lock:
            self._traces.extend(dict(t) for t in traces)

    def preload_bdd_steps(self, steps: List[Dict[str, Any]]) -> None:
        with self._lock:
            self._bdd_steps.extend(dict(s) for s in steps)

    def preload_beginning_conditions(self, items: List[Dict[str, Any]]) -> None:
        with self._lock:
            self._beginning_conditions.extend(dict(bc) for bc in items)

    def preload_compensations(self, comps: List[Dict[str, Any]]) -> None:
        with self._lock:
            for c in comps:
                if c.get("status") == "registered":
                    self._compensations.append(dict(c))

    def get_events(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._event_history]

    def get_traces(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(t) for t in self._traces]

    def get_bdd_steps(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self._bdd_steps]

    def get_beginning_conditions(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(bc) for bc in self._beginning_conditions]

    def record_beginning_condition(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Record a Beginning Condition report directly (e.g. from engine inline verifier)."""
        raw_checks = data.get("checks")
        checks = raw_checks if isinstance(raw_checks, list) else []
        safe_checks = [self.redactor.redact_value(c) for c in checks if isinstance(c, dict)]
        passed = bool(data.get("passed")) and all(bool(c.get("passed", True)) for c in safe_checks)
        mode = str(data.get("mode") or "pre_stage")
        if mode not in ("pre_stage", "in_session", "both"):
            mode = "pre_stage"
        rec_id = str(data.get("id") or "").strip() or f"bc_{uuid.uuid4().hex[:8]}"
        record: Dict[str, Any] = {
            "id": rec_id,
            "run_id": self.run_id,
            "stage_id": str(data.get("stage_id") or "unknown"),
            "participant": str(data.get("participant") or "unknown"),
            "source_event": str(data.get("source_event") or "unknown"),
            "mode": mode,
            "passed": passed,
            "checks": safe_checks,
            "duration_ms": int(data.get("duration_ms") or 0),
            "timestamp": str(data.get("timestamp") or _now_iso()),
        }
        if data.get("error"):
            record["error"] = self.redactor.redact_string(str(data["error"]))
        with self._lock:
            self._beginning_conditions.append(record)
        self.ledger.append("beginning_condition", record)
        self._record_timeline(
            {
                "timestamp": record["timestamp"],
                "type": "BEGINNING_CONDITION_CHECK",
                "stage_id": record["stage_id"],
                "participant": record["participant"],
                "fault_class": "NONE" if passed else "BEGINNING_CONDITION_FAIL",
                "message": (
                    f"[BC {'PASS' if passed else 'FAIL'} ({mode})] "
                    f"{record['source_event']} ({sum(1 for c in safe_checks if c.get('passed'))}/{len(safe_checks)} checks)"
                    + (f" — {record.get('error')}" if record.get("error") else "")
                ),
            }
        )
        return record

    def get_artifacts(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(a) for a in self._artifacts]

    def get_compensations(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._compensations]

    def get_event(self, event_name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            found = self._events.get(event_name)
            return dict(found) if found else None

    def get_heartbeat(self, participant: str) -> Optional[str]:
        with self._lock:
            return self._heartbeats.get(participant)

    def start(self) -> str:
        if self._server is not None:
            return self._url
        hub = self

        class _HubHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                hub._dispatch("GET", self)

            def do_POST(self) -> None:  # noqa: N802
                hub._dispatch("POST", self)

        self._server = ThreadingHTTPServer((self.bind_host, self.bind_port), _HubHandler)
        self._server.daemon_threads = True
        scheme = "http"
        if self.ssl_context is not None:
            self._server.socket = self.ssl_context.wrap_socket(self._server.socket, server_side=True)
            scheme = "https"
        port = self._server.server_address[1]
        if self.advertise_url:
            self._url = self.advertise_url.replace("{port}", str(port)).rstrip("/")
        else:
            host_for_url = "127.0.0.1" if self.bind_host in ("0.0.0.0", "::", "") else self.bind_host
            self._url = f"{scheme}://{host_for_url}:{port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name=f"baton-orch-hub-{self.run_id}"
        )
        self._thread.start()
        return self._url

    def stop(self) -> None:
        self.abort_all_waiters("Orchestrator Hub shutting down", "INTERNAL_ERROR")
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._server = None
        self._thread = None

    def notify_producer_failed(self, producer_id: str, reason: str) -> None:
        with self._cond:
            self._failed_producers[producer_id] = reason
            self._cond.notify_all()

    def abort_all_waiters(self, reason: str, fault_class: FaultClass) -> None:
        with self._cond:
            self._shutdown_reason = (reason, fault_class)
            self._cond.notify_all()

    def _record_timeline(self, entry: Dict[str, Any]) -> None:
        safe = self.redactor.redact_value(entry)
        self.ledger.append("timeline", safe)
        if self.on_timeline is not None:
            self.on_timeline(safe)

    def _is_authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        if not self.auth_token:
            return True
        header = handler.headers.get("Authorization") or ""
        if not header.startswith("Bearer "):
            return False
        supplied = header[7:].strip()
        return hmac.compare_digest(supplied.encode("utf-8"), self.auth_token.encode("utf-8"))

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

    def _read_json_body(self, handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
        cl_header = handler.headers.get("Content-Length")
        if cl_header is not None:
            try:
                content_length = int(cl_header)
            except ValueError:
                raise _HttpInputError(400, f"Invalid Content-Length header: {cl_header}") from None
            if content_length > self.max_body_bytes:
                raise _HttpInputError(
                    413,
                    f"Request body exceeds maximum allowed size ({self.max_body_bytes} bytes)",
                )
            raw_bytes = handler.rfile.read(content_length) if content_length > 0 else b""
        else:
            raw_bytes = b""

        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _HttpInputError(400, f"Invalid JSON body: {exc}") from None
        if not isinstance(parsed, dict):
            raise _HttpInputError(400, "JSON body must be an object")
        return parsed

    def _dispatch(self, method: str, handler: BaseHTTPRequestHandler) -> None:
        try:
            req_url = urllib.parse.urlsplit(handler.path)
            pathname = req_url.path

            if method == "GET" and pathname == "/health":
                self._send_json(handler, 200, {"ok": True, "run_id": self.run_id})
                return

            prefix = f"/runs/{self.run_id}"
            if not pathname.startswith(prefix):
                self._send_json(handler, 404, {"ok": False, "error": f"Unknown run or route: {pathname}"})
                return

            if not self._is_authorized(handler):
                self._send_json(
                    handler,
                    401,
                    {"ok": False, "error": "Unauthorized: invalid or missing ORCH_HUB_TOKEN bearer token"},
                )
                return

            sub = pathname[len(prefix) :]

            # POST /runs/{run_id}/events
            if method == "POST" and sub == "/events":
                body = self._read_json_body(handler)
                ev = body.get("event")
                if not ev or not isinstance(ev, str):
                    self._send_json(handler, 400, {"ok": False, "error": 'Missing required field "event"'})
                    return
                self._handle_emit(
                    handler,
                    event=ev,
                    payload=body.get("payload", {}),
                    producer=str(body.get("producer") or "unknown"),
                    stage_id=str(body.get("stage_id") or "unknown"),
                    step_id=body.get("step_id"),
                    schema_version=str(body.get("schema_version") or "1.0"),
                    allow_overwrite=bool(body.get("allow_overwrite")),
                )
                return

            # GET /runs/{run_id}/events/{event}/wait
            wait_m = re.match(r"^/events/([^/]+)/wait$", sub)
            if method == "GET" and wait_m:
                qs = urllib.parse.parse_qs(req_url.query)
                event_name = urllib.parse.unquote(wait_m.group(1))
                timeout_raw = (qs.get("timeout_ms") or ["60000"])[0]
                consumer = (qs.get("consumer") or ["unknown"])[0]
                try:
                    timeout_ms = float(timeout_raw)
                except ValueError:
                    timeout_ms = 60000.0
                self._handle_wait(handler, event_name, consumer, timeout_ms)
                return

            # GET /runs/{run_id}/events/{event}
            get_m = re.match(r"^/events/([^/]+)$", sub)
            if method == "GET" and get_m:
                event_name = urllib.parse.unquote(get_m.group(1))
                found = self.get_event(event_name)
                if found is None:
                    self._send_json(handler, 404, {"ok": False, "error": f'Event "{event_name}" not emitted yet'})
                    return
                self._send_json(handler, 200, {"ok": True, "envelope": found})
                return

            # POST /runs/{run_id}/artifacts/upload (streaming binary upload for remote agents)
            if method == "POST" and sub == "/artifacts/upload":
                self._handle_upload_artifact(handler)
                return

            # POST /runs/{run_id}/artifacts
            if method == "POST" and sub == "/artifacts":
                body = self._read_json_body(handler)
                fp = body.get("file_path")
                if not fp or not isinstance(fp, str):
                    self._send_json(handler, 400, {"ok": False, "error": 'Missing required field "file_path"'})
                    return
                self._handle_attach(
                    handler,
                    file_path=fp,
                    kind=str(body.get("kind") or "file"),
                    label=str(body.get("label") or Path(fp).name),
                    participant=str(body.get("participant") or "unknown"),
                    stage_id=str(body.get("stage_id") or "unknown"),
                    step_id=body.get("step_id"),
                )
                return

            # POST /runs/{run_id}/compensations
            if method == "POST" and sub == "/compensations":
                body = self._read_json_body(handler)
                rt = body.get("resource_type")
                rr = body.get("resource_ref")
                cmd = body.get("command")
                if not rt or not rr or not isinstance(cmd, list) or len(cmd) == 0:
                    self._send_json(
                        handler,
                        400,
                        {"ok": False, "error": "Required fields: resource_type, resource_ref, command[]"},
                    )
                    return
                participant = str(body.get("participant") or "unknown")
                with self._lock:
                    adapter = body.get("adapter") or self._participant_adapters.get(participant)
                    record: Dict[str, Any] = {
                        "id": f"comp_{uuid.uuid4().hex[:8]}",
                        "run_id": self.run_id,
                        "stage_id": str(body.get("stage_id") or "unknown"),
                        "participant": participant,
                        "adapter": adapter,
                        "resource_type": str(rt),
                        "resource_ref": str(rr),
                        "command": [str(c) for c in cmd],
                        "cwd": body.get("cwd"),
                        "env": body.get("env"),
                        "timestamp": _now_iso(),
                        "status": "registered",
                    }
                    self._compensations.append(record)
                self.ledger.append("compensation_register", record)
                self._record_timeline(
                    {
                        "timestamp": record["timestamp"],
                        "type": "COMPENSATION_REGISTER",
                        "stage_id": record["stage_id"],
                        "participant": record["participant"],
                        "message": f"Registered compensation {record['id']} for {record['resource_type']}:{record['resource_ref']}",
                    }
                )
                self._send_json(handler, 201, {"ok": True, "compensation_id": record["id"]})
                return

            # POST /runs/{run_id}/traces
            if method == "POST" and sub == "/traces":
                body = self._read_json_body(handler)
                label = body.get("label")
                if not label or not isinstance(label, str):
                    self._send_json(handler, 400, {"ok": False, "error": 'Missing required field "label"'})
                    return
                kind = str(body.get("kind") or "http")
                if kind not in _ALLOWED_TRACE_KINDS:
                    kind = "http"
                raw_op = str(body.get("db_operation") or "").upper()
                db_op = raw_op if raw_op in _ALLOWED_DB_OPS else None
                record = {
                    "id": f"tr_{uuid.uuid4().hex[:8]}",
                    "run_id": self.run_id,
                    "stage_id": str(body.get("stage_id") or "unknown"),
                    "participant": str(body.get("participant") or "unknown"),
                    "timestamp": str(body.get("timestamp") or _now_iso()),
                    "kind": kind,
                    "label": self.redactor.redact_string(label),
                }
                if body.get("method"):
                    record["method"] = str(body["method"])
                if body.get("url"):
                    record["url"] = self.redactor.redact_string(str(body["url"]))
                if isinstance(body.get("status_code"), (int, float)):
                    record["status_code"] = int(body["status_code"])
                if isinstance(body.get("duration_ms"), (int, float)):
                    record["duration_ms"] = int(body["duration_ms"])
                if "request" in body and body["request"] is not None:
                    record["request"] = self.redactor.redact_value(body["request"])
                if "response" in body and body["response"] is not None:
                    record["response"] = self.redactor.redact_value(body["response"])
                if body.get("db_name"):
                    record["db_name"] = self.redactor.redact_string(str(body["db_name"]))
                if body.get("db_table"):
                    record["db_table"] = self.redactor.redact_string(str(body["db_table"]))
                if db_op:
                    record["db_operation"] = db_op
                if body.get("sql"):
                    record["sql"] = self.redactor.redact_string(str(body["sql"]))
                if isinstance(body.get("row_count"), (int, float)):
                    record["row_count"] = int(body["row_count"])
                if isinstance(body.get("affected_rows"), (int, float)):
                    record["affected_rows"] = int(body["affected_rows"])

                with self._lock:
                    self._traces.append(record)
                self.ledger.append("trace", record)
                sc_suffix = f" ({record['status_code']})" if "status_code" in record else ""
                self._record_timeline(
                    {
                        "timestamp": record["timestamp"],
                        "type": "TRACE_RECORD",
                        "stage_id": record["stage_id"],
                        "participant": record["participant"],
                        "message": f"[{kind.upper()}] {record['label']}{sc_suffix}",
                    }
                )
                self._send_json(handler, 201, {"ok": True, "trace": record})
                return

            # POST /runs/{run_id}/bdd-steps
            if method == "POST" and sub == "/bdd-steps":
                body = self._read_json_body(handler)
                text = body.get("text")
                if not text or not isinstance(text, str):
                    self._send_json(handler, 400, {"ok": False, "error": 'Missing required field "text"'})
                    return
                status = str(body.get("status") or "passed")
                if status not in _ALLOWED_BDD_STATUS:
                    status = "passed"
                raw_id = body.get("id")
                step_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"bdd_{uuid.uuid4().hex[:8]}"
                now_iso = _now_iso()
                record = {
                    "id": step_id,
                    "run_id": self.run_id,
                    "stage_id": str(body.get("stage_id") or "unknown"),
                    "participant": str(body.get("participant") or "unknown"),
                    "feature_name": self.redactor.redact_string(str(body.get("feature_name") or "")),
                    "scenario_name": self.redactor.redact_string(str(body.get("scenario_name") or "")),
                    "keyword": self.redactor.redact_string(str(body.get("keyword") or "STEP").strip()),
                    "text": self.redactor.redact_string(text),
                    "status": status,
                    "started_at": str(body.get("started_at") or now_iso),
                }
                if body.get("ended_at"):
                    record["ended_at"] = str(body["ended_at"])
                if isinstance(body.get("duration_ms"), (int, float)):
                    record["duration_ms"] = int(body["duration_ms"])
                if body.get("error"):
                    record["error"] = self.redactor.redact_string(str(body["error"]))

                with self._lock:
                    existing_idx = next(
                        (i for i, s in enumerate(self._bdd_steps) if s.get("id") == step_id), -1
                    )
                    if existing_idx >= 0:
                        merged = {**self._bdd_steps[existing_idx], **record}
                        if not body.get("started_at"):
                            merged["started_at"] = self._bdd_steps[existing_idx]["started_at"]
                        self._bdd_steps[existing_idx] = merged
                        saved = merged
                    else:
                        self._bdd_steps.append(record)
                        saved = record
                self.ledger.append("bdd_step", saved)
                self._record_timeline(
                    {
                        "timestamp": saved.get("ended_at") or saved["started_at"],
                        "type": "BDD_STEP",
                        "stage_id": saved["stage_id"],
                        "participant": saved["participant"],
                        "message": f"[BDD {saved['status'].upper()}] {saved['keyword']} {saved['text']}",
                    }
                )
                self._send_json(handler, 201, {"ok": True, "step": saved})
                return

            # POST /runs/{run_id}/beginning-conditions
            if method == "POST" and sub == "/beginning-conditions":
                body = self._read_json_body(handler)
                source_event = str(body.get("source_event") or "").strip()
                if not source_event:
                    self._send_json(
                        handler,
                        400,
                        {"ok": False, "error": 'Missing required field "source_event"'},
                    )
                    return
                saved = self.record_beginning_condition(body)
                self._send_json(handler, 201, {"ok": True, "beginning_condition": saved})
                return

            # POST /runs/{run_id}/heartbeat
            if method == "POST" and sub == "/heartbeat":
                body = self._read_json_body(handler)
                participant = str(body.get("participant") or "unknown")
                with self._lock:
                    self._heartbeats[participant] = _now_iso()
                self._send_json(handler, 200, {"ok": True})
                return

            self._send_json(handler, 404, {"ok": False, "error": f"Unknown endpoint: {method} {pathname}"})
        except _HttpInputError as exc:
            self._send_json(handler, exc.status, {"ok": False, "error": exc.message})
        except Exception as exc:  # noqa: BLE001
            self._send_json(handler, 500, {"ok": False, "error": str(exc)})

    def _handle_emit(
        self,
        handler: BaseHTTPRequestHandler,
        *,
        event: str,
        payload: Any,
        producer: str,
        stage_id: str,
        step_id: Optional[str],
        schema_version: str,
        allow_overwrite: bool,
    ) -> None:
        # 0. Reject duplicate emit by default
        with self._lock:
            already_exists = event in self._events
        if already_exists and not allow_overwrite:
            msg = (
                f'Duplicate emit rejected: event "{event}" was already emitted in run '
                f'"{self.run_id}" (pass allow_overwrite: true to override)'
            )
            self._record_timeline(
                {
                    "timestamp": _now_iso(),
                    "type": "EVENT_SCHEMA_ERROR",
                    "stage_id": stage_id,
                    "participant": producer,
                    "fault_class": "SCHEMA_VIOLATION",
                    "message": msg,
                }
            )
            if self.on_schema_violation:
                self.on_schema_violation(event, producer, msg)
            self._send_json(handler, 409, {"ok": False, "fault_class": "SCHEMA_VIOLATION", "error": msg})
            return

        # 1. Validate raw payload against JSON Schema Draft 2020-12 BEFORE redacting
        validation = self.validator.validate(event, payload)
        if not validation.valid:
            formatted = self.validator.format_errors(event, validation)
            self._record_timeline(
                {
                    "timestamp": _now_iso(),
                    "type": "EVENT_SCHEMA_ERROR",
                    "stage_id": stage_id,
                    "participant": producer,
                    "fault_class": "SCHEMA_VIOLATION",
                    "message": formatted,
                    "data": {"errors": validation.errors},
                }
            )
            if self.on_schema_violation:
                self.on_schema_violation(event, producer, formatted)
            self._send_json(
                handler,
                422,
                {
                    "ok": False,
                    "fault_class": "SCHEMA_VIOLATION",
                    "error": formatted,
                    "details": validation.errors,
                },
            )
            return

        # 2. Optional Readiness Gate (Mitigation #12)
        gate_entry = self.readiness_gates.get(event)
        if gate_entry is not None:
            ok, attempts, gate_msg = self._evaluate_readiness_gate(event, payload, gate_entry)
            if not ok:
                self._record_timeline(
                    {
                        "timestamp": _now_iso(),
                        "type": "READINESS_CHECK",
                        "stage_id": stage_id,
                        "participant": producer,
                        "fault_class": "READINESS_TIMEOUT",
                        "message": f'Readiness gate failed for "{event}": {gate_msg}',
                    }
                )
                self._send_json(handler, 504, {"ok": False, "fault_class": "READINESS_TIMEOUT", "error": gate_msg})
                return
            self._record_timeline(
                {
                    "timestamp": _now_iso(),
                    "type": "READINESS_CHECK",
                    "stage_id": stage_id,
                    "participant": producer,
                    "message": f'Readiness gate passed for "{event}" ({attempts} attempt(s))',
                }
            )

        # 3. Redact secrets before persisting & waking waiters
        envelope: Dict[str, Any] = {
            "run_id": self.run_id,
            "event": event,
            "schema_version": schema_version,
            "producer": producer,
            "stage_id": stage_id,
            "timestamp": _now_iso(),
            "payload": self.redactor.redact_value(payload),
        }
        if step_id:
            envelope["step_id"] = step_id

        with self._cond:
            self._events[event] = envelope
            self._event_history.append(envelope)
            self._cond.notify_all()

        self.ledger.append("event", envelope)
        self._record_timeline(
            {
                "timestamp": envelope["timestamp"],
                "type": "EVENT_EMIT",
                "stage_id": envelope["stage_id"],
                "participant": envelope["producer"],
                "message": f'Emitted event "{envelope["event"]}"',
                "data": envelope["payload"],
            }
        )
        self._send_json(handler, 200, {"ok": True, "envelope": envelope})

    def _handle_wait(
        self,
        handler: BaseHTTPRequestHandler,
        event_name: str,
        consumer: str,
        timeout_ms: float,
    ) -> None:
        with self._cond:
            existing = self._events.get(event_name)
            if existing is not None:
                self._record_timeline_unlocked_safe(
                    consumer, "EVENT_WAIT_RESOLVED", f'Waiter "{consumer}" received already-emitted event "{event_name}"'
                )
                self._send_json(handler, 200, {"ok": True, "envelope": existing})
                return

            producers = self._event_producers.get(event_name, set())
            if producers and all(p in self._failed_producers for p in producers):
                reasons = "; ".join(f"{p}: {self._failed_producers[p]}" for p in producers)
                msg = f'Early abort: all producers for "{event_name}" already failed ({reasons})'
                self._send_json(handler, 409, {"ok": False, "fault_class": "PRODUCER_CRASHED", "error": msg})
                return

            deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
            wait_started = True
            outcome_status = 408
            outcome_body: Dict[str, Any] = {}

            while True:
                if event_name in self._events:
                    env = self._events[event_name]
                    outcome_status = 200
                    outcome_body = {"ok": True, "envelope": env}
                    break
                if self._shutdown_reason is not None:
                    reason, fclass = self._shutdown_reason
                    outcome_status = 409
                    outcome_body = {"ok": False, "fault_class": fclass, "error": reason}
                    break
                producers = self._event_producers.get(event_name, set())
                if producers and all(p in self._failed_producers for p in producers):
                    failed_one = next(iter(producers))
                    msg = (
                        f'Early abort: producer "{failed_one}" failed before emitting '
                        f'"{event_name}" ({self._failed_producers[failed_one]})'
                    )
                    outcome_status = 409
                    outcome_body = {"ok": False, "fault_class": "PRODUCER_CRASHED", "error": msg}
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    msg = (
                        f'Barrier timeout after {int(timeout_ms)}ms waiting for event '
                        f'"{event_name}" (consumer="{consumer}")'
                    )
                    outcome_status = 408
                    outcome_body = {"ok": False, "fault_class": "BARRIER_TIMEOUT", "error": msg}
                    break
                self._cond.wait(timeout=min(remaining, 0.25))

        if wait_started:
            self._record_timeline(
                {
                    "timestamp": _now_iso(),
                    "type": "EVENT_WAIT_RESOLVED" if outcome_status == 200 else "EVENT_WAIT_ABORTED",
                    "participant": consumer,
                    "fault_class": None if outcome_status == 200 else outcome_body.get("fault_class"),
                    "message": (
                        f'Waiter "{consumer}" released by event "{event_name}"'
                        if outcome_status == 200
                        else str(outcome_body.get("error", ""))
                    ),
                }
            )
        self._send_json(handler, outcome_status, outcome_body)

    def _record_timeline_unlocked_safe(self, consumer: str, ttype: str, msg: str) -> None:
        # Called when holding self._lock; defer callback out? Safe because RunLedger has its own lock.
        entry = {"timestamp": _now_iso(), "type": ttype, "participant": consumer, "message": msg}
        self.ledger.append("timeline", self.redactor.redact_value(entry))
        if self.on_timeline is not None:
            self.on_timeline(entry)

    def _handle_attach(
        self,
        handler: BaseHTTPRequestHandler,
        *,
        file_path: str,
        kind: str,
        label: str,
        participant: str,
        stage_id: str,
        step_id: Optional[str],
    ) -> None:
        src_abs = Path(file_path).resolve()
        if self.allowed_artifact_roots and not _is_within_any_root(src_abs, self.allowed_artifact_roots):
            self._send_json(
                handler,
                403,
                {"ok": False, "error": f"Artifact path outside allowed workspace roots: {src_abs}"},
            )
            return
        if not src_abs.exists():
            self._send_json(handler, 404, {"ok": False, "error": f"Artifact file not found: {src_abs}"})
            return

        aid = f"art_{uuid.uuid4().hex[:8]}"
        dest_dir = self.artifacts_root_dir / stage_id / participant
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / f"{aid}_{src_abs.name}"
        shutil.copy2(str(src_abs), str(dest_path))

        record: Dict[str, Any] = {
            "id": aid,
            "run_id": self.run_id,
            "stage_id": stage_id,
            "participant": participant,
            "kind": kind,
            "label": label,
            "original_path": str(src_abs),
            "stored_path": str(dest_path),
            "size_bytes": dest_path.stat().st_size,
            "timestamp": _now_iso(),
        }
        if step_id:
            record["step_id"] = step_id
        with self._lock:
            self._artifacts.append(record)
        self.ledger.append("artifact", record)
        self._record_timeline(
            {
                "timestamp": record["timestamp"],
                "type": "ARTIFACT_ATTACH",
                "stage_id": stage_id,
                "participant": participant,
                "message": f'Attached {kind} artifact "{label}" ({record["size_bytes"]} bytes)',
            }
        )
        self._send_json(handler, 201, {"ok": True, "artifact": record})

    def _handle_upload_artifact(self, handler: BaseHTTPRequestHandler) -> None:
        cl_header = handler.headers.get("Content-Length")
        if cl_header is None:
            self._send_json(handler, 400, {"ok": False, "error": "Missing Content-Length for artifact upload"})
            return
        try:
            content_length = int(cl_header)
        except ValueError:
            self._send_json(handler, 400, {"ok": False, "error": f"Invalid Content-Length: {cl_header}"})
            return
        if content_length < 0 or content_length > self.max_upload_bytes:
            self._send_json(
                handler,
                413,
                {
                    "ok": False,
                    "error": f"Artifact upload ({content_length} bytes) exceeds limit ({self.max_upload_bytes} bytes)",
                },
            )
            return

        raw_filename = urllib.parse.unquote(handler.headers.get("X-Orch-Filename") or "artifact.bin")
        # Strictly strip directory segments & unsafe chars (anti path-traversal)
        base_name = Path(raw_filename.replace("\\", "/")).name or "artifact.bin"
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", base_name) or "artifact.bin"
        kind = urllib.parse.unquote(handler.headers.get("X-Orch-Kind") or "file")
        label = urllib.parse.unquote(handler.headers.get("X-Orch-Label") or safe_name)
        participant = urllib.parse.unquote(handler.headers.get("X-Orch-Participant") or "unknown")
        stage_id = urllib.parse.unquote(handler.headers.get("X-Orch-Stage-Id") or "unknown")
        step_id = handler.headers.get("X-Orch-Step-Id")
        if step_id is not None:
            step_id = urllib.parse.unquote(step_id)

        aid = f"art_{uuid.uuid4().hex[:8]}"
        safe_stage = re.sub(r"[^A-Za-z0-9._-]", "_", stage_id) or "stage"
        safe_part = re.sub(r"[^A-Za-z0-9._-]", "_", participant) or "participant"
        dest_dir = self.artifacts_root_dir / safe_stage / safe_part
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / f"{aid}_{safe_name}"

        remaining = content_length
        with dest_path.open("wb") as fh:
            while remaining > 0:
                chunk = handler.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)

        record: Dict[str, Any] = {
            "id": aid,
            "run_id": self.run_id,
            "stage_id": stage_id,
            "participant": participant,
            "kind": kind,
            "label": label,
            "original_path": f"remote://{participant}/{safe_name}",
            "stored_path": str(dest_path),
            "size_bytes": dest_path.stat().st_size,
            "timestamp": _now_iso(),
        }
        if step_id:
            record["step_id"] = step_id
        with self._lock:
            self._artifacts.append(record)
        self.ledger.append("artifact", record)
        self._record_timeline(
            {
                "timestamp": record["timestamp"],
                "type": "ARTIFACT_ATTACH",
                "stage_id": stage_id,
                "participant": participant,
                "message": f'Uploaded remote {kind} artifact "{label}" ({record["size_bytes"]} bytes)',
            }
        )
        self._send_json(handler, 201, {"ok": True, "artifact": record})

    def _evaluate_readiness_gate(
        self, event_name: str, payload: Any, entry: ReadinessGateEntry
    ) -> Tuple[bool, int, str]:
        gate = entry.gate
        deadline = time.monotonic() + (gate.timeout_ms / 1000.0)
        attempts = 0
        last_error = "no readiness check configured"
        payload_json = json.dumps(payload if payload is not None else {})

        while time.monotonic() <= deadline:
            attempts += 1
            try:
                if gate.http is not None:
                    resolved_url = _interpolate_event_template(gate.http.url, payload, True)
                    req = urllib.request.Request(resolved_url, method="GET")
                    try:
                        with urllib.request.urlopen(
                            req, timeout=min(5.0, max(0.5, gate.timeout_ms / 1000.0))
                        ) as resp:
                            status = int(resp.status)
                    except urllib.error.HTTPError as exc:
                        status = int(exc.code)
                    if status == gate.http.expect_status:
                        return True, attempts, "HTTP ready"
                    last_error = f"HTTP {status} (expected {gate.http.expect_status})"
                elif gate.command:
                    resolved_cmd = [
                        _interpolate_event_template(part, payload, False) for part in gate.command
                    ]
                    res = run_process_in_group(
                        command=resolved_cmd,
                        cwd=entry.cwd,
                        env={
                            **entry.env,
                            "ORCH_EVENT_NAME": event_name,
                            "ORCH_EVENT_PAYLOAD": payload_json,
                        },
                        timeout_ms=min(5000, gate.timeout_ms),
                        redactor=self.redactor,
                    )
                    if res.exit_code == 0:
                        return True, attempts, "Command ready"
                    last_error = f"Exit {res.exit_code}: {res.stderr.strip() or res.stdout.strip()}"
                else:
                    return True, attempts, "No-op gate"
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)

            interval_sec = gate.interval_ms / 1000.0
            if time.monotonic() + interval_sec > deadline:
                break
            time.sleep(interval_sec)

        return (
            False,
            attempts,
            f'Readiness gate for "{event_name}" timed out after {attempts} attempts: {last_error}',
        )
