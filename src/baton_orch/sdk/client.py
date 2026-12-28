"""Zero-dependency Python SDK for the Deterministic E2E Test Orchestrator Hub."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from baton_orch.sdk.beginning_condition import BeginningConditionGuard


class OrchClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        status: int,
        fault_class: Optional[str] = None,
        details: Any = None,
    ) -> None:
        prefix = f"[{fault_class}] " if fault_class else ""
        super().__init__(f"{prefix}{message}")
        self.status = status
        self.fault_class = fault_class
        self.details = details


def is_orchestrated_env(env: Optional[Dict[str, str]] = None) -> bool:
    source = env if env is not None else os.environ
    return bool(source.get("ORCH_HUB_URL") and source.get("ORCH_RUN_ID"))


class OrchClient:
    def __init__(
        self,
        hub_url: str,
        run_id: str,
        stage_id: str = "default",
        participant: str = "default",
        hub_token: Optional[str] = None,
        adapter: Optional[str] = None,
    ) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.run_id = run_id
        self.stage_id = stage_id
        self.participant = participant
        self.hub_token = hub_token
        self.adapter = adapter
        self.base_url = f"{self.hub_url}/runs/{self.run_id}"

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "OrchClient":
        source = env if env is not None else os.environ
        hub_url = source.get("ORCH_HUB_URL")
        run_id = source.get("ORCH_RUN_ID")
        if not hub_url or not run_id:
            raise RuntimeError("OrchClient.from_env() requires ORCH_HUB_URL and ORCH_RUN_ID")
        return cls(
            hub_url=hub_url,
            run_id=run_id,
            stage_id=source.get("ORCH_STAGE_ID", "default"),
            participant=source.get("ORCH_PARTICIPANT", "default"),
            hub_token=source.get("ORCH_HUB_TOKEN"),
            adapter=source.get("ORCH_ADAPTER"),
        )

    def emit(
        self,
        event: str,
        payload: Dict[str, Any],
        step_id: Optional[str] = None,
        schema_version: str = "1.0",
        allow_overwrite: bool = False,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "event": event,
            "payload": payload,
            "producer": self.participant,
            "stage_id": self.stage_id,
            "schema_version": schema_version,
            "allow_overwrite": allow_overwrite,
        }
        if step_id:
            body["step_id"] = step_id
        resp = self._request("POST", "/events", body)
        return resp["envelope"]

    def wait(self, event: str, timeout_ms: int = 60000) -> Dict[str, Any]:
        query = urllib.parse.urlencode(
            {"timeout_ms": str(timeout_ms), "consumer": self.participant}
        )
        encoded_event = urllib.parse.quote(event, safe="")
        resp = self._request(
            "GET",
            f"/events/{encoded_event}/wait?{query}",
            timeout_sec=(timeout_ms / 1000.0) + 10.0,
        )
        return resp["envelope"]["payload"]

    def get(self, event: str) -> Dict[str, Any]:
        encoded_event = urllib.parse.quote(event, safe="")
        resp = self._request("GET", f"/events/{encoded_event}")
        return resp["envelope"]["payload"]

    def report_beginning_condition(self, report: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "stage_id": self.stage_id,
            "participant": self.participant,
            **report,
        }
        resp = self._request("POST", "/beginning-conditions", body)
        return resp["beginning_condition"]

    def begin_condition(
        self,
        event: str,
        *,
        mode: Optional[str] = None,
    ) -> BeginningConditionGuard:
        """Fetch an upstream event JSON contract and return a BeginningConditionGuard."""
        payload = self.get(event)
        resolved_mode = mode or os.environ.get("ORCH_BEGINNING_CONDITION_MODE") or "in_session"
        return BeginningConditionGuard(
            source_event=event,
            payload=payload,
            mode=resolved_mode,
            reporter=self.report_beginning_condition,
        )

    def _should_upload_artifact(self) -> bool:
        if os.environ.get("ORCH_REMOTE_MODE") == "1":
            return True
        host = (urllib.parse.urlsplit(self.hub_url).hostname or "").lower()
        return host not in ("127.0.0.1", "localhost", "::1", "")

    def attach(
        self,
        file_path: str,
        kind: str = "file",
        label: Optional[str] = None,
        step_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._should_upload_artifact():
            return self.upload_artifact(file_path, kind=kind, label=label, step_id=step_id)
        body: Dict[str, Any] = {
            "file_path": file_path,
            "kind": kind,
            "participant": self.participant,
            "stage_id": self.stage_id,
        }
        if label:
            body["label"] = label
        if step_id:
            body["step_id"] = step_id
        resp = self._request("POST", "/artifacts", body)
        return resp["artifact"]

    def upload_artifact(
        self,
        file_path: str,
        kind: str = "file",
        label: Optional[str] = None,
        step_id: Optional[str] = None,
        timeout_sec: float = 120.0,
    ) -> Dict[str, Any]:
        """Stream a local file over HTTP to Controller Hub (`POST /runs/{id}/artifacts/upload`)."""
        from pathlib import Path as _Path

        fp = _Path(file_path).resolve()
        if not fp.exists():
            raise FileNotFoundError(f"Artifact file not found for upload: {fp}")
        raw_bytes = fp.read_bytes()
        headers: Dict[str, str] = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(raw_bytes)),
            "X-Orch-Filename": urllib.parse.quote(fp.name, safe=""),
            "X-Orch-Kind": urllib.parse.quote(kind, safe=""),
            "X-Orch-Label": urllib.parse.quote(label or fp.name, safe=""),
            "X-Orch-Participant": urllib.parse.quote(self.participant, safe=""),
            "X-Orch-Stage-Id": urllib.parse.quote(self.stage_id, safe=""),
        }
        if step_id:
            headers["X-Orch-Step-Id"] = urllib.parse.quote(step_id, safe="")
        if self.hub_token:
            headers["Authorization"] = f"Bearer {self.hub_token}"
        url = f"{self.hub_url}/runs/{self.run_id}/artifacts/upload"
        req = urllib.request.Request(url, data=raw_bytes, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                return parsed["artifact"]
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            raise OrchClientError(
                f"Artifact upload failed ({err.code}): {raw}",
                status_code=int(err.code),
                fault_class="INTERNAL_ERROR",
            ) from None

    def register_compensation(
        self,
        resource_type: str,
        resource_ref: str,
        command: List[str],
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        adapter: Optional[str] = None,
    ) -> str:
        body: Dict[str, Any] = {
            "stage_id": self.stage_id,
            "participant": self.participant,
            "resource_type": resource_type,
            "resource_ref": resource_ref,
            "command": command,
            "cwd": cwd or os.getcwd(),
        }
        resolved_adapter = adapter or self.adapter
        if resolved_adapter:
            body["adapter"] = resolved_adapter
        if env:
            body["env"] = env
        resp = self._request("POST", "/compensations", body)
        return resp["compensation_id"]

    def trace(
        self,
        label: str,
        kind: str = "http",
        method: Optional[str] = None,
        url: Optional[str] = None,
        status_code: Optional[int] = None,
        duration_ms: Optional[int] = None,
        request: Any = None,
        response: Any = None,
        db_name: Optional[str] = None,
        db_table: Optional[str] = None,
        db_operation: Optional[str] = None,
        sql: Optional[str] = None,
        row_count: Optional[int] = None,
        affected_rows: Optional[int] = None,
        timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "stage_id": self.stage_id,
            "participant": self.participant,
            "kind": kind,
            "label": label,
        }
        if timestamp:
            body["timestamp"] = timestamp
        if method:
            body["method"] = method
        if url:
            body["url"] = url
        if status_code is not None:
            body["status_code"] = status_code
        if duration_ms is not None:
            body["duration_ms"] = duration_ms
        if request is not None:
            body["request"] = request
        if response is not None:
            body["response"] = response
        if db_name:
            body["db_name"] = db_name
        if db_table:
            body["db_table"] = db_table
        if db_operation:
            body["db_operation"] = db_operation
        if sql:
            body["sql"] = sql
        if row_count is not None:
            body["row_count"] = row_count
        if affected_rows is not None:
            body["affected_rows"] = affected_rows
        resp = self._request("POST", "/traces", body)
        return resp["trace"]

    def trace_db(
        self,
        db_name: str,
        sql: str,
        params: Any = None,
        duration_ms: Optional[int] = None,
        row_count: Optional[int] = None,
        affected_rows: Optional[int] = None,
        sample_rows: Optional[List[Any]] = None,
        error: Optional[str] = None,
        timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        import re

        clean = re.sub(r"/\*[\s\S]*?\*/", " ", sql)
        clean = re.sub(r"--[^\n]*", " ", clean).strip()
        first_m = re.match(r"^([A-Za-z]+)", clean)
        first = first_m.group(1).upper() if first_m else ""
        if first in ("SELECT", "SHOW", "DESCRIBE", "WITH"):
            op = "SELECT"
        elif first in ("INSERT", "REPLACE"):
            op = "INSERT"
        elif first == "UPDATE":
            op = "UPDATE"
        elif first == "DELETE":
            op = "DELETE"
        elif first in ("CREATE", "ALTER", "DROP", "TRUNCATE"):
            op = "DDL"
        else:
            op = "OTHER"

        table = "query"
        for pat in (
            r"(?:INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO)\s+`?([A-Za-z0-9_.]+)`?",
            r"UPDATE\s+`?([A-Za-z0-9_.]+)`?",
            r"DELETE\s+FROM\s+`?([A-Za-z0-9_.]+)`?",
            r"FROM\s+`?([A-Za-z0-9_.]+)`?",
        ):
            m = re.search(pat, clean, re.IGNORECASE)
            if m:
                table = m.group(1)
                break

        compact_sql = re.sub(r"\s+", " ", sql).strip()[:2000]
        return self.trace(
            label=f"{op} {db_name}.{table}",
            kind="db",
            db_name=db_name,
            db_table=table,
            db_operation=op,
            sql=compact_sql,
            duration_ms=duration_ms,
            row_count=row_count,
            affected_rows=affected_rows,
            status_code=500 if error else None,
            request={"params": list(params) if isinstance(params, (list, tuple)) else (params if params is not None else [])},
            response={"error": error} if error else {
                "rows": (sample_rows or [])[:5],
                "row_count": row_count,
                "affected_rows": affected_rows,
            },
            timestamp=timestamp,
        )

    def bdd_step(
        self,
        keyword: str,
        text: str,
        status: str = "passed",
        step_id: Optional[str] = None,
        feature_name: str = "",
        scenario_name: str = "",
        started_at: Optional[str] = None,
        ended_at: Optional[str] = None,
        duration_ms: Optional[int] = None,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "stage_id": self.stage_id,
            "participant": self.participant,
            "feature_name": feature_name,
            "scenario_name": scenario_name,
            "keyword": keyword,
            "text": text,
            "status": status,
        }
        if step_id:
            body["id"] = step_id
        if started_at:
            body["started_at"] = started_at
        if ended_at:
            body["ended_at"] = ended_at
        if duration_ms is not None:
            body["duration_ms"] = duration_ms
        if error:
            body["error"] = error
        resp = self._request("POST", "/bdd-steps", body)
        return resp["step"]

    def heartbeat(self) -> None:
        self._request("POST", "/heartbeat", {"participant": self.participant})

    def _request(
        self,
        method: str,
        sub_path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout_sec: float = 30.0,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{sub_path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.hub_token:
            headers["Authorization"] = f"Bearer {self.hub_token}"
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"error": raw}
            raise OrchClientError(
                message=str(parsed.get("error", f"HTTP {err.code}")),
                status=err.code,
                fault_class=parsed.get("fault_class"),
                details=parsed.get("details"),
            ) from None
