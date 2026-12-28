"""Demo Stage 1 runner (Web Admin)."""

from baton_orch.sdk import OrchClient

orch = OrchClient.from_env()
orch.emit(
    "order_dispatched",
    {
        "delivery_note": f"DN-{orch.run_id[-6:]}",
        "customer_id": 5001,
        "driver_email": "driver@example.test",
        "serials": ["SN-DEMO-01", "SN-DEMO-02"],
    },
)
