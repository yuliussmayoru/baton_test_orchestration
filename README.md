# BatonOrch (`pip install baton-orch`)

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![100% Deterministic Runtime](https://img.shields.io/badge/runtime-100%25%20deterministic-0f172a.svg)](docs/01-ARCHITECTURE.md)

**Deterministic Multi-Platform E2E Test Orchestrator Framework** (`Hub-and-Spoke`) written in **Python 3.11+**.

BatonOrch connects existing test suites across **Playwright**, **Appium** (Python Behave/pytest), and **Katalon Studio** *(experimental contract-first template)* into reliable end-to-end release gates — passing **JSON Schema Draft 2020-12** contracts, verifying **Beginning Conditions** before downstream stages launch, rolling back shared state via a **LIFO Saga**, and stitching cross-platform Web (`1920x1080`) + Mobile (`9:16`) recordings into an **Interactive Replay GUI** with time-synced API payloads, DB queries, and karaoke-style BDD lyrics.

---

## Why BatonOrch?

- **2-File Mental Model:** Maintain only **`baton.config.py`** (auto-detect & connect child repos) and **`tests/test_*.py`** (wire existing tests directly with `after=` and `verify_before=`).
- **100% Deterministic Runtime:** Every handoff, barrier wait, schema check, secret redaction, lock, and rollback is strictly deterministic and reproducible.
- **Hoare-Triple Beginning Condition Gates:** Verify upstream JSON outputs actually exist in the downstream platform (`BEGINNING_CONDITION_FAIL`) in seconds before booting heavy Android emulators or browsers.
- **Logical Host Container (`.env` Isolation):** Namespaced master `.env` profiles + `env.prefix(...)` projection + automatic secret redaction (`SecretRedactor`) + ephemeral localhost Hub (`127.0.0.1:0`) with per-run Bearer token auth.
- **LIFO Saga Cleanup & Stage Resume:** Deferred cleanup (`ORCH_DEFER_CLEANUP=1`), persistent JSONL ledger, stage-scoped rollback, and `orch resume` from any failed stage.
- **Unified `1920x1080` Video + Replay GUI (`orch ui`):** Stitches Playwright `.webm` + Appium `.mp4` (including segmented recordings >180s) + concurrent split-screen into `unified-run.mp4`, synchronized with HTTP req/res traces, SQL `DB Queries`, and live Gherkin lyrics.
- **Distributed Multi-Server Execution (`orch agent`):** Orchestrate Playwright A on Server A, Appium A on Server B, and Playwright B on Server C with **HMAC-SHA256 replay-protected auth** (or Bearer + TLS/mTLS), anti-RCE app allowlists, streaming HTTP video/artifact upload, and remote LIFO Saga rollback — with zero changes to child test code.

---

## Architecture Overview

```mermaid
flowchart LR
    S1["Stage 1: Web Admin<br/>(Playwright)"] -->|emit JSON| HUB["BatonOrch Ephemeral Hub<br/>127.0.0.1:0 + Bearer Auth<br/>JSON Schema Draft 2020-12"]
    HUB -->|BeginningCondition Gate| S2["Stage 2: Mobile Driver<br/>(Appium)"]
    S2 -->|emit JSON| HUB
    HUB -->|verify & consume| S3["Stage 3: Store POS<br/>(Playwright / Katalon)"]
    HUB --> RPT["unified-run.mp4 + report.html<br/>+ LIFO Saga Cleanup"]
```

---

## 60-Second Quick Start

### 1. Install
```bash
pip install baton-orch
```
*(Or from source: `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`)*

### 2. Scaffold a 2-File Workspace
```bash
orch init ../my-playwright-repo ../my-appium-repo --dir my-e2e
```

Or try the built-in working demo right away:
```bash
orch validate examples/two-file-demo/tests/
orch run examples/two-file-demo/tests/test_order_to_pos.py
```

### 3. Write Your 2 Files

**File 1 — `baton.config.py`** (deterministic framework auto-detection + `env.prefix`):
```python
from baton_orch import Config, connect, env

config = Config(
    name="order-delivery-pos",
    profile=["./profiles/dev.env", "./profiles/dev.env.example"],
    locks={"driver_primary": 1},
    apps={
        "web_admin": connect(
            "../web-admin-playwright",
            env={
                "BASE_URL": env("ADMIN_BASE_URL"),
                "DB_*": env.prefix("ERP_DB_"),  # maps ERP_DB_HOST/NAME/PASS -> DB_* & auto-redacts secrets
            },
            block_prod=["ERP_DB_NAME"],
        ),
        "mobile_driver": connect(
            "../driver-appium",
            apk=env("DRIVER_APK_PATH"),
            appium_url=env("APPIUM_URL"),
            env={
                "API_BASE_URL": env("ADMIN_API_URL"),
                "DB_*": env.prefix("ERP_DB_"),
            },
            block_prod=["ERP_DB_NAME"],
        ),
    },
)
```

**File 2 — `tests/test_order_delivery.py`** (direct handoff + Beginning Condition gate):
```python
from baton_orch import flow, record, verify

test = flow(
    "order-to-delivery-e2e",
    lock="driver_primary",
    timeout="10m",
    video=record(headed=True, resolution="1920x1080"),
)

# 1. Upstream platform (starts from login, no beginning condition)
dispatch = test.run(
    "web_admin",
    "@orch-create-dispatch",
    project="ui-chromium",
    outputs="order_dispatched",
    schema={"delivery_note": str, "customer_id": int, "serials": list[str]},
    timeout="3m",
)

# 2. Downstream platform (fails fast with BEGINNING_CONDITION_FAIL if upstream data is missing)
pod = test.run(
    "mobile_driver",
    "@orch-driver-deliver",
    after=dispatch,
    verify_before=verify.command(".venv/bin/python -m core.orch.verify_dispatch"),
    outputs="pod_uploaded",
    schema={"delivery_note": str, "delivered_serials": list[str], "pod_ok": True},
    timeout="5m",
)

# 3. Final verification stage
test.run("web_admin", "@orch-verify-pod", project="ui-chromium", after=[dispatch, pod])
```

### 4. Run & Inspect Replay GUI
```bash
orch list my-e2e/                                      # discover tests & child @orch-* tags
orch validate my-e2e/tests/ --strict-discovery         # static DAG, schema, env & tag check
orch run my-e2e/tests/test_order_delivery.py           # zero --workspace flag needed
orch ui my-e2e/ --port 4173                            # launch Interactive Replay GUI
```

### 5. Distributed Multi-Server Execution (Server A / Server B / Server C)
Run `orch agent start` on each test server (`examples/distributed-demo/`), then point `baton.config.py` at them using `hub(...)`, `connect(remote=..., app=..., auth=auth.hmac(...))` — your `tests/test_*.py` scenarios and child test code stay 100% unchanged!

### 6. Install Client SDK into Non-Python Child Repos
- **Python / Appium:** Built in (`from baton_orch.sdk import OrchClient, is_orchestrated_env`).
- **Playwright (TypeScript):** `orch sdk init typescript --out ./core/orch`
- **Katalon Studio (Groovy):** `orch sdk init groovy --out ./Keywords/baton_orch` *(contract-first template)*

---

## Documentation

- [01 — Architecture & 18 Failure-Mode Mitigations](docs/01-ARCHITECTURE.md)
- [02 — Hub Protocol, Contracts, Environment & CLI Reference](docs/02-PROTOCOL-AND-CONTRACTS.md)
- [03 — Framework Adapter Guides (Playwright, Appium, Katalon Studio)](docs/03-FRAMEWORK-ADAPTER-GUIDES.md)
- [Contributing Guide](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Changelog](CHANGELOG.md)

## License

MIT — see [LICENSE](LICENSE).
