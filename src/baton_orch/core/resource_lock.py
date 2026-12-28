"""Atomic O_CREAT|O_EXCL resource locks with dead-PID stale lock reclamation."""

from __future__ import annotations

import errno
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping

from baton_orch.core.schemas import ResourceSpec


@dataclass
class LockHandle:
    resource: str
    slot: int
    lock_file: Path


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED -> alive
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM

    # On Linux (e.g. Docker/Podman containers or CI subreapers like GitHub Actions Runner),
    # terminated child processes can remain in Zombie (Z) state where os.kill(pid, 0) still succeeds.
    if sys.platform.startswith("linux"):
        try:
            status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore")
            for line in status_text.splitlines():
                if line.startswith("State:"):
                    state_code = line.split(":", 1)[1].strip()[:1]
                    if state_code in ("Z", "X"):
                        return False
                    break
        except OSError:
            return False
    return True


class ResourceLockManager:
    def __init__(
        self,
        locks_dir: str | Path,
        resource_specs: Mapping[str, ResourceSpec],
    ) -> None:
        self.locks_dir = Path(locks_dir)
        self.resource_specs: Dict[str, ResourceSpec] = dict(resource_specs)

    def acquire_all(self, resources: List[str], run_id: str) -> List[LockHandle]:
        unique_sorted = sorted(set(resources))
        acquired: List[LockHandle] = []
        try:
            for resource in unique_sorted:
                acquired.append(self.acquire_one(resource, run_id))
            return acquired
        except Exception:
            self.release_all(acquired)
            raise

    def acquire_one(self, resource: str, run_id: str) -> LockHandle:
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        spec = self.resource_specs.get(resource)
        concurrency = spec.concurrency if spec else 1
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", resource)

        for slot in range(concurrency):
            lock_file = self.locks_dir / f"{safe_name}.slot{slot}.lock"
            if self._try_create_lock(lock_file, resource, slot, run_id):
                return LockHandle(resource=resource, slot=slot, lock_file=lock_file)
            if self._reclaim_if_stale(lock_file):
                if self._try_create_lock(lock_file, resource, slot, run_id):
                    return LockHandle(resource=resource, slot=slot, lock_file=lock_file)

        raise RuntimeError(
            f'Resource lock busy: "{resource}" (concurrency={concurrency}) '
            "is currently held by another active run"
        )

    def release_all(self, handles: List[LockHandle]) -> None:
        for handle in reversed(handles):
            try:
                if handle.lock_file.exists():
                    handle.lock_file.unlink()
            except OSError:
                pass

    def _try_create_lock(self, lock_file: Path, resource: str, slot: int, run_id: str) -> bool:
        payload = {
            "resource": resource,
            "slot": slot,
            "run_id": run_id,
            "pid": os.getpid(),
            "acquired_at": datetime.now(timezone.utc).isoformat(),
        }
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(lock_file), flags, 0o644)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                return False
            raise
        try:
            os.write(fd, json.dumps(payload, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        return True

    def _reclaim_if_stale(self, lock_file: Path) -> bool:
        try:
            parsed = json.loads(lock_file.read_text(encoding="utf-8"))
            pid = parsed.get("pid")
            if isinstance(pid, int) and not _is_pid_alive(pid):
                lock_file.unlink(missing_ok=True)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False
