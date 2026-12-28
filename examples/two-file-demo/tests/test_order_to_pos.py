"""BatonOrch 2-File Demo Test Case (File 2 of 2): Web Admin -> Mobile Driver -> Store POS."""

from baton_orch import flow, verify

test = flow(
    "order-delivery-pos-e2e",
    description="Web Admin dispatches order -> Beginning Condition Gate -> Mobile Driver delivers -> Store POS confirms",
    lock="demo_driver_1",
    timeout="5m",
)

# 1. Upstream platform (starts from login, no beginning condition needed)
dispatch = test.run(
    "web_admin",
    outputs="order_dispatched",
    schema={
        "delivery_note": str,
        "customer_id": int,
        "driver_email": str,
        "serials": list[str],
    },
    timeout="1m",
)


# 2. Downstream platform with Beginning Condition Gate before execution
def verify_driver_received_dispatch(guard, ctx):
    expected = ctx.events["order_dispatched"]
    # Simulate verifying downstream mobile state against upstream JSON contract
    guard.equals("driver_email", expected["driver_email"], ctx.env["TEST_DRIVER_USERNAME"])
    guard.equals("customer_id", expected["customer_id"], 5001)
    guard.count_equals("serial_count", 2, expected["serials"])
    guard.set_equals("serials", expected["serials"], ["SN-DEMO-02", "SN-DEMO-01"])


pod = test.run(
    "mobile_driver",
    after=dispatch,
    verify_before=verify.fn(verify_driver_received_dispatch),
    outputs="pod_uploaded",
    schema={
        "delivery_note": str,
        "delivered_serials": list[str],
        "pod_ok": True,
    },
    timeout="1m",
)

# 3. Final Store POS verification
test.run(
    "store_pos",
    after=[dispatch, pod],
    outputs="pos_reconciled",
    schema={"receipt_no": str, "status": "PASSED"},
    timeout="1m",
)
