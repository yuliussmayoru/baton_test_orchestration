"""Demo Stage 3 runner (Store POS)."""

from baton_orch.sdk import OrchClient

orch = OrchClient.from_env()
dispatch = orch.get("order_dispatched")
pod = orch.get("pod_uploaded")
assert pod["delivery_note"] == dispatch["delivery_note"]
orch.emit(
    "pos_reconciled",
    {
        "receipt_no": f"POS-{orch.run_id[-6:]}",
        "status": "PASSED",
    },
)
