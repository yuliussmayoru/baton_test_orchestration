"""Cross-OS Store POS mock runner exercising the `orch` CLI runner protocol commands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _run_orch(*args: str) -> str:
    env = dict(os.environ)
    src_str = str(ROOT / "src")
    env["PYTHONPATH"] = src_str + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "baton_orch.cli", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"orch {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "reconcile"

    if os.environ.get("BASE_URL") != "http://pos.demo.local":
        raise RuntimeError(f"Unexpected BASE_URL for store_pos_mock: {os.environ.get('BASE_URL')}")
    if os.environ.get("DB_NAME") != "demo_pos_dev":
        raise RuntimeError(f"Unexpected DB_NAME for store_pos_mock: {os.environ.get('DB_NAME')}")

    print(f"[store_pos_mock] mode={mode} db={os.environ.get('DB_NAME')} secret={os.environ.get('DB_PASS')}")

    pod = json.loads(_run_orch("get", "driver_pod_synced"))
    sj_number = pod["sj_number"]
    delivered = pod["delivered_serials"]
    ro_number = f"RO-MOCK-{os.environ['ORCH_RUN_ID'][-6:]}"

    cleanup_log = os.environ.get("MOCK_CLEANUP_LOG")
    if cleanup_log:
        cmd_json = json.dumps([sys.executable, "record_cleanup.py", cleanup_log, f"store_pos:{ro_number}"])
        _run_orch("compensate", "--type", "store_pos_ro", "--ref", ro_number, "--cmd", cmd_json, "--cwd", os.getcwd())

    if mode == "fail_if_marker":
        fail_marker = os.environ.get("MOCK_FAIL_MARKER")
        if fail_marker and Path(fail_marker).exists():
            print(f"[store_pos_mock] Intentional mid-stage failure after registering RO {ro_number}!", file=sys.stderr)
            sys.exit(1)

    artifact_file = Path(os.environ["ORCH_ARTIFACT_DIR"]) / "store_pos_ro.json"
    artifact_file.write_text(
        json.dumps({"sj_number": sj_number, "ro_number": ro_number, "received_serials": delivered}),
        encoding="utf-8",
    )
    _run_orch("attach", str(artifact_file), "--kind", "json_receipt", "--label", "Store POS RO Confirmation")

    payload = json.dumps(
        {
            "sj_number": sj_number,
            "ro_number": ro_number,
            "comparison_status": "PASSED",
            "received_serials": delivered,
        }
    )
    _run_orch("emit", "ro_confirmed", "--payload", payload, "--step", "confirm_ro")
    print(f"[store_pos_mock] Confirmed {ro_number} for {sj_number} (PASSED)")


if __name__ == "__main__":
    main()
