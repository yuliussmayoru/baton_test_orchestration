"""Python mock runner simulating a Web Admin portal for BatonOrch E2E tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from baton_orch.sdk import OrchClient, is_orchestrated_env  # noqa: E402


def main() -> None:
    if not is_orchestrated_env():
        raise RuntimeError("Expected ORCH_HUB_URL and ORCH_RUN_ID")

    mode = sys.argv[1] if len(sys.argv) > 1 else "dispatch"
    client = OrchClient.from_env()

    if os.environ.get("BASE_URL") != "http://admin.demo.local":
        raise RuntimeError(f"Unexpected BASE_URL projection: {os.environ.get('BASE_URL')}")
    if os.environ.get("DB_NAME") != "demo_erp_dev":
        raise RuntimeError(f"Unexpected DB_NAME projection: {os.environ.get('DB_NAME')}")
    if os.environ.get("ORCH_STRICT_ENV") != "1":
        raise RuntimeError("Expected ORCH_STRICT_ENV=1")

    # Deliberately print secret to prove SecretRedactor scrubs logs & reports
    print(f"[web_admin_mock] mode={mode} db_pass={os.environ.get('DB_PASS')}")
    cleanup_log = os.environ.get("MOCK_CLEANUP_LOG")

    if mode == "dispatch":
        sj_number = f"DN-MOCK-{client.run_id[-6:]}"
        order_no = f"ORD-MOCK-{client.run_id[-6:]}"

        if cleanup_log:
            client.register_compensation(
                resource_type="erp_delivery_note",
                resource_ref=sj_number,
                command=[sys.executable, "record_cleanup.py", cleanup_log, f"web_admin:{sj_number}"],
                cwd=os.getcwd(),
            )

        artifact_file = Path(os.environ["ORCH_ARTIFACT_DIR"]) / "web_admin_dispatch.txt"
        artifact_file.write_text(f"Dispatched {sj_number} for {order_no}\n", encoding="utf-8")
        client.attach(str(artifact_file), kind="log", label="Web Admin Dispatch Proof")

        client.emit(
            "sj_ready",
            {
                "sj_number": sj_number,
                "nomer_order": order_no,
                "customer_id": 5001,
                "driver_email": "driver.demo@example.test",
                "expected_serials": ["SN-MOCK-001", "SN-MOCK-002", "SN-MOCK-003"],
                "debug_token": "SHOULD_BE_REDACTED_JWT_XYZ987",
            },
            step_id="create_and_print_dn",
        )
        return

    if mode == "approve_cancel":
        req = client.wait("cancel_requested", timeout_ms=15000)
        print(f"[web_admin_mock] Approving {req['cancellation_type']} for {req['sj_number']}")
        if cleanup_log:
            client.register_compensation(
                resource_type="erp_cancel_approval",
                resource_ref=req["sj_number"],
                command=[
                    sys.executable,
                    "record_cleanup.py",
                    cleanup_log,
                    f"web_admin_cancel:{req['sj_number']}",
                ],
                cwd=os.getcwd(),
            )
        client.emit(
            "cancel_approved",
            {
                "sj_number": req["sj_number"],
                "approved_by": "admin_demo",
                "excluded_serials": req["rejected_serials"],
            },
        )
        return

    if mode == "bad_schema":
        client.emit(
            "sj_ready",
            {
                "sj_number": "DN-BAD",
                "driver_email": "not-an-email",
                "expected_serials": [],
            },
        )
        return

    if mode == "crash":
        print("[web_admin_mock] Simulated fatal crash before emitting event!", file=sys.stderr)
        sys.exit(2)

    raise RuntimeError(f"Unknown web_admin_mock mode: {mode}")


if __name__ == "__main__":
    main()
