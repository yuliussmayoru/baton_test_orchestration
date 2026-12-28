"""Detached process-group runner with line-buffered secret redaction & capped tail."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, TextIO

from baton_orch.core.secret_redactor import SecretRedactor

DEFAULT_MAX_BUFFER_BYTES = 512 * 1024  # 512 KiB in-memory tail cap


@dataclass
class RunProcessResult:
    exit_code: Optional[int]
    signal_name: Optional[str]
    timed_out: bool
    aborted: bool
    duration_ms: int
    stdout: str
    stderr: str


def kill_process_tree(pid: int, sig: int = signal.SIGTERM) -> None:
    if not isinstance(pid, int) or pid <= 0:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return
        except OSError:
            pass
    try:
        if sys.platform != "win32":
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except OSError:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _append_capped_tail(current: str, addition: str, max_chars: int) -> str:
    combined = current + addition
    if len(combined) <= max_chars:
        return combined
    return combined[len(combined) - max_chars :]


class _LineBufferedRedactor:
    """Buffers output until newline boundaries so split secrets cannot leak unredacted."""

    def __init__(
        self,
        redactor: SecretRedactor,
        max_buffer_chars: int,
        file_handle: Optional[TextIO] = None,
        on_line: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._redactor = redactor
        self._max_buffer_chars = max_buffer_chars
        self._file_handle = file_handle
        self._on_line = on_line
        self._pending = ""
        self._tail = ""

    def push(self, chunk: str) -> None:
        self._pending += chunk
        last_nl = self._pending.rfind("\n")
        if last_nl >= 0:
            complete = self._pending[: last_nl + 1]
            self._pending = self._pending[last_nl + 1 :]
            self._emit_segment(complete)
        elif len(self._pending) > 65536:
            flush_len = len(self._pending) - 256
            head = self._pending[:flush_len]
            self._pending = self._pending[flush_len:]
            self._emit_segment(head)

    def flush(self) -> None:
        if self._pending:
            rest = self._pending
            self._pending = ""
            self._emit_segment(rest)

    def get_tail(self) -> str:
        return self._tail

    def _emit_segment(self, segment: str) -> None:
        safe = self._redactor.redact_string(segment)
        self._tail = _append_capped_tail(self._tail, safe, self._max_buffer_chars)
        if self._file_handle is not None:
            self._file_handle.write(safe)
            self._file_handle.flush()
        if self._on_line is not None:
            for line in safe.splitlines():
                if line:
                    self._on_line(line)


def run_process_in_group(
    *,
    command: List[str],
    cwd: str | Path,
    env: Mapping[str, str],
    timeout_ms: int,
    abort_event: Optional[threading.Event] = None,
    stdout_log_path: Optional[str | Path] = None,
    stderr_log_path: Optional[str | Path] = None,
    redactor: Optional[SecretRedactor] = None,
    max_buffer_bytes: int = DEFAULT_MAX_BUFFER_BYTES,
    on_stdout_line: Optional[Callable[[str], None]] = None,
    on_stderr_line: Optional[Callable[[str], None]] = None,
) -> RunProcessResult:
    if not command or not command[0]:
        raise ValueError("Cannot spawn empty command")

    started_at = time.monotonic()
    active_redactor = redactor or SecretRedactor()

    stdout_fh: Optional[TextIO] = None
    stderr_fh: Optional[TextIO] = None
    if stdout_log_path is not None:
        p = Path(stdout_log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        stdout_fh = p.open("w", encoding="utf-8")
    if stderr_log_path is not None:
        p = Path(stderr_log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        stderr_fh = p.open("w", encoding="utf-8")

    stdout_pipe = _LineBufferedRedactor(active_redactor, max_buffer_bytes, stdout_fh, on_stdout_line)
    stderr_pipe = _LineBufferedRedactor(active_redactor, max_buffer_bytes, stderr_fh, on_stderr_line)

    timed_out = False
    aborted = False
    sig_name: Optional[str] = None
    exit_code: Optional[int] = None

    try:
        kwargs: Dict[str, object] = {
            "cwd": str(cwd),
            "env": dict(env),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(command, **kwargs)  # type: ignore[arg-type]

        def _drain(stream, pipe: _LineBufferedRedactor) -> None:
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    pipe.push(chunk.decode("utf-8", errors="replace"))
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_pipe), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_pipe), daemon=True)
        t_out.start()
        t_err.start()

        deadline = started_at + max(0.05, timeout_ms / 1000.0)
        terminated = False

        def _terminate_tree() -> None:
            nonlocal terminated
            if terminated:
                return
            terminated = True
            kill_process_tree(proc.pid, signal.SIGTERM)
            kill_deadline = time.monotonic() + 1.5
            while proc.poll() is None and time.monotonic() < kill_deadline:
                time.sleep(0.05)
            # Always follow up with SIGKILL on POSIX process groups so stubborn grandchildren
            # cannot survive even if the group leader exited immediately on SIGTERM.
            if sys.platform != "win32" or proc.poll() is None:
                kill_process_tree(proc.pid, getattr(signal, "SIGKILL", signal.SIGTERM))

        while proc.poll() is None:
            if abort_event is not None and abort_event.is_set():
                aborted = True
                _terminate_tree()
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _terminate_tree()
                break
            time.sleep(0.05)

        raw_code = proc.wait(timeout=5.0) if proc.poll() is None else proc.returncode
        t_out.join(timeout=3.0)
        t_err.join(timeout=3.0)

        if raw_code is not None and raw_code < 0 and sys.platform != "win32":
            exit_code = None
            try:
                sig_name = signal.Signals(-raw_code).name
            except ValueError:
                sig_name = str(-raw_code)
        else:
            exit_code = raw_code
    finally:
        stdout_pipe.flush()
        stderr_pipe.flush()
        if stdout_fh is not None:
            stdout_fh.close()
        if stderr_fh is not None:
            stderr_fh.close()

    return RunProcessResult(
        exit_code=exit_code,
        signal_name=sig_name,
        timed_out=timed_out,
        aborted=aborted,
        duration_ms=int((time.monotonic() - started_at) * 1000),
        stdout=stdout_pipe.get_tail(),
        stderr=stderr_pipe.get_tail(),
    )
