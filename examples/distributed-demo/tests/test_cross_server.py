"""Distributed E2E Flow: Playwright A (Server A) -> Appium A (Server B) -> Playwright B (Server C)."""

from baton_orch import flow, record, verify

test = flow(
    "cross-server-order-to-pos",
    description="Playwright A (Server A) -> Beginning Condition + Appium A (Server B) -> Playwright B (Server C)",
    lock="driver_pool_1",
    timeout="15m",
    video=record(headed=True, resolution="1920x1080"),
)

# 1. Server A — Playwright A dispatches order
dispatched = test.run(
    "playwright_a",
    "@orch-order-dispatch",
    outputs="order_dispatched",
    schema={
        "order_no": str,
        "customer_id": int,
        "serials": list[str],
    },
    timeout="3m",
)

# 2. Server B — Remote Beginning Condition Gate + Appium A delivery
delivered = test.run(
    "appium_a",
    "@orch-driver-deliver",
    after=dispatched,
    verify_before=verify.command(".venv/bin/python -m verify_order_bc"),
    outputs="pod_synced",
    schema={
        "order_no": str,
        "delivered_serials": list[str],
        "pod_ok": True,
    },
    timeout="6m",
)

# 3. Server C — Playwright B verifies final POS receipt
test.run(
    "playwright_b",
    "@orch-pos-verify",
    after=[dispatched, delivered],
    outputs="pos_verified",
    schema={"receipt_no": str, "status": "PASSED"},
    timeout="3m",
)
