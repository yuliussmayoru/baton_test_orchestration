"""Local Replay GUI HTTP server with HTTP 206 Partial Content video Range streaming."""

from __future__ import annotations

import json
import re
import threading
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List

MIME_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".zip": "application/zip",
}

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


@dataclass
class UiServerHandle:
    url: str
    port: int
    _server: ThreadingHTTPServer
    _thread: threading.Thread

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)


def start_report_ui_server(reports_dir: str | Path, port: int = 4173) -> UiServerHandle:
    root_abs = Path(reports_dir).resolve()
    root_abs.mkdir(parents=True, exist_ok=True)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            clean_path = urllib.parse.unquote(parsed.path)

            if clean_path == "/api/runs":
                runs: List[Dict[str, object]] = []
                for entry in root_abs.iterdir():
                    if not entry.is_dir() or entry.name.startswith("_"):
                        continue
                    jf = entry / "report.json"
                    if not jf.exists():
                        continue
                    try:
                        data = json.loads(jf.read_text(encoding="utf-8"))
                        runs.append(
                            {
                                "run_id": data.get("run_id"),
                                "scenario_name": data.get("scenario_name"),
                                "status": data.get("status"),
                                "fault_class": data.get("fault_class"),
                                "started_at": data.get("started_at"),
                                "duration_ms": data.get("duration_ms"),
                                "has_video": bool((data.get("video_composition") or {}).get("file_name")),
                                "report_url": f"/{data.get('run_id')}/report.html",
                            }
                        )
                    except Exception:  # noqa: BLE001
                        pass
                runs.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
                body = json.dumps({"runs": runs}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            rel = "index.html" if clean_path == "/" else clean_path.lstrip("/")
            target = (root_abs / rel).resolve()
            try:
                target.relative_to(root_abs)
            except ValueError:
                self._send_text(403, "Forbidden")
                return

            file_path = (target / "index.html") if target.exists() and target.is_dir() else target
            if not file_path.exists() or not file_path.is_file():
                self._send_text(404, "Not Found")
                return

            size = file_path.stat().st_size
            ext = file_path.suffix.lower()
            content_type = MIME_TYPES.get(ext, "application/octet-stream")
            range_header = self.headers.get("Range")

            if range_header and ext in (".mp4", ".webm"):
                m = _RANGE_RE.match(range_header.strip())
                start = int(m.group(1)) if (m and m.group(1)) else 0
                end = min(size - 1, int(m.group(2))) if (m and m.group(2)) else size - 1
                if start >= size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                self.send_header("Content-Type", content_type)
                self.end_headers()
                with file_path.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return

            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            with file_path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

        def _send_text(self, status: int, text: str) -> None:
            raw = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="baton_orch-ui")
    thread.start()
    return UiServerHandle(
        url=f"http://127.0.0.1:{actual_port}",
        port=actual_port,
        _server=server,
        _thread=thread,
    )
