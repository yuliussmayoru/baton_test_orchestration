"""Python mock runner simulating a Mobile Driver Appium runner for BatonOrch E2E tests."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from baton_orch.sdk import OrchClient, is_orchestrated_env  # noqa: E402


def main() -> None:
    if not is_orchestrated_env():
        raise RuntimeError("Expected ORCH_HUB_URL and ORCH_RUN_ID")

    mode = sys.argv[1] if len(sys.argv) > 1 else "deliver"
    client = OrchClient.from_env()

    assert os.environ.get("DB_NAME") == "demo_erp_dev", f"Bad DB_NAME: {os.environ.get('DB_NAME')}"
    assert "BASE_URL" not in os.environ, "BASE_URL should not leak into mobile_driver_mock"
    assert os.environ.get("ORCH_STRICT_ENV") == "1"

    print(
        f"[mobile_driver_mock] mode={mode} driver={os.environ.get('TEST_DRIVER_USERNAME')} "
        f"pw={os.environ.get('TEST_DRIVER_PASSWORD')}"
    )
    cleanup_log = os.environ.get("MOCK_CLEANUP_LOG")

    if mode == "deliver":
        sj = client.get("sj_ready")
        sj_number = sj["sj_number"]
        serials = sj["expected_serials"]

        if cleanup_log:
            client.register_compensation(
                resource_type="mobile_pod",
                resource_ref=sj_number,
                command=[sys.executable, "record_cleanup.py", cleanup_log, f"mobile_driver:{sj_number}"],
                cwd=os.getcwd(),
            )

        artifact_path = Path(os.environ["ORCH_ARTIFACT_DIR"]) / "driver_pod.txt"
        artifact_path.write_text(f"Driver POD for {sj_number}: {serials}\n", encoding="utf-8")
        client.attach(str(artifact_path), kind="pod_proof", label="Driver POD Proof")

        client.emit(
            "driver_pod_synced",
            {
                "sj_number": sj_number,
                "customer_id": sj["customer_id"],
                "delivered_serials": serials,
                "pod_uploaded": True,
            },
            step_id="upload_pod",
        )
        return

    if mode == "bidirectional_cancel":
        sj = client.get("sj_ready")
        sj_number = sj["sj_number"]
        all_serials = list(sj["expected_serials"])
        rejected = [all_serials[-1]]
        delivered = all_serials[:-1]

        client.emit(
            "cancel_requested",
            {
                "sj_number": sj_number,
                "customer_id": sj["customer_id"],
                "cancellation_type": "PARTIAL_REJECT",
                "rejected_serials": rejected,
            },
        )
        approval = client.wait("cancel_approved", timeout_ms=15000)
        assert approval["excluded_serials"] == rejected, f"Unexpected excluded: {approval}"

        if cleanup_log:
            client.register_compensation(
                resource_type="mobile_partial_pod",
                resource_ref=sj_number,
                command=[
                    sys.executable,
                    "record_cleanup.py",
                    cleanup_log,
                    f"mobile_driver_partial:{sj_number}",
                ],
                cwd=os.getcwd(),
            )

        client.emit(
            "driver_pod_synced",
            {
                "sj_number": sj_number,
                "customer_id": sj["customer_id"],
                "delivered_serials": delivered,
                "pod_uploaded": True,
            },
        )
        return

    if mode == "wait_on_crash":
        started = time.monotonic()
        client.wait("sj_ready", timeout_ms=30000)
        elapsed = time.monotonic() - started
        raise RuntimeError(f"Should never have received sj_ready after {elapsed:.2f}s")

    raise RuntimeError(f"Unknown mobile_driver_mock mode: {mode}")


if __name__ == "__main__":
    main()
