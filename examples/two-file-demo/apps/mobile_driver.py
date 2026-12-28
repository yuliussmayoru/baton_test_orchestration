"""Demo Stage 2 runner (Mobile Driver)."""

from baton_orch.sdk import OrchClient

orch = OrchClient.from_env()
dispatch = orch.get("order_dispatched")
orch.emit(
    "pod_uploaded",
    {
        "delivery_note": dispatch["delivery_note"],
        "delivered_serials": dispatch["serials"],
        "pod_ok": True,
    },
)
