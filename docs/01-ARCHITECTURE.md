# 01 — BatonOrch Architecture

**BatonOrch** (`pip install baton-orch`) is a **zero-AI-at-runtime, deterministic multi-platform E2E Test Orchestrator Framework** built on a **Hub-and-Spoke** architecture in **Python 3.11+**.

It coordinates critical cross-platform user journeys across **Playwright**, **Appium**, and **Katalon Studio** (plus custom CLI runners) without locking teams into a single test framework or building fragile point-to-point bridges.

---

## 1. Strict 2-Layer Separation

```mermaid
flowchart TB
    subgraph L2["Layer 2 — Domain Workspace (e.g., my-workspace/)"]
        WS["orchestrator.yaml"]
        ENV["profiles/*.env (Namespaced Master Env)"]
        ADP["adapters/*.yaml (Env Projection & Preflight)"]
        CTR["contracts/*.schema.json (JSON Schema Draft 2020-12)"]
        SCN["scenarios/*.yaml (Sequential & Concurrent Stages)"]
    end

    subgraph L1["Layer 1 — BatonOrch Core Framework (src/baton_orch/)"]
        CLI["baton_orch / orch CLI"]
        DISC["Test Case Discovery (Playwright / Appium / Katalon)"]
        PRE["Preflight Engine (Safety, HTTP, File, Command, APK ZIP Env)"]
        LOCK["Atomic Resource Lock Manager (O_EXCL + Stale PID Reclaim)"]
        HUB["Ephemeral HTTP Hub (127.0.0.1:0) + AJV + Barrier Sync + Readiness Gate"]
        PG["Process Group Runner (setsid / -pgid Tree Kill)"]
        SAGA["Persistent JSONL Ledger + Stage/Run LIFO Saga Engine"]
        RED["Deterministic Secret Redactor"]
        REP["Unified HTML & JSON Timeline Reporter"]
    end

    subgraph RUN["Child Test Runners"]
        PW["Playwright / playwright-bdd (TS SDK)"]
        AP["Appium / Behave / pytest (Python SDK)"]
        KT["Katalon Studio / KRE (Groovy SDK)"]
    end

    L2 --> CLI
    CLI --> DISC --> PRE --> LOCK --> PG
    PG -- "Projected Env + ORCH_HUB_URL + ORCH_RUN_ID" --> RUN
    RUN -- "emit / wait / get / attach / compensate" --> HUB
    HUB --> RED --> SAGA --> REP
```

---

## 2. Why Hub-and-Spoke (Not Point-to-Point Bridges)?

| Approach | How It Works | Maintenance Cost |
|---|---|---|
| Point-to-Point Bridges | Playwright adapter directly talks to Appium adapter & Katalon adapter | $O(N^2)$ — explodes on every new framework/version |
| **BatonOrch Hub-and-Spoke** | Every framework speaks a single thin HTTP/CLI protocol to the Hub | $O(1)$ protocol surface — frameworks stay decoupled |

---

## 3. Execution Modes

### Mode A — Sequential Stage Pipeline (Default)
- Each stage spawns, produces validated events, registers compensations, attaches artifacts, and exits before the next stage starts.
- Saves RAM/CPU (e.g., Chromium and Android Emulator do not run simultaneously).
- Enables fast **Checkpoint & Resume** (`orch resume <run_id> --from <stage_id>`) reusing upstream payloads.

### Mode B — Concurrent Live Barrier Sync
- Multiple participants run simultaneously inside a `mode: concurrent` stage.
- Enables true **bidirectional handoff** (e.g., Mobile submits cancellation → waits on `cancel_approved` → Web Admin approves → releases Mobile → Mobile finishes POD) and **controlled race conditions** (e.g., POS confirms RO before offline Mobile syncs POD).
- **Producer-Crash Early Abort**: If all declared producers of an event crash before emitting it, waiters abort immediately (`409 PRODUCER_CRASHED`) instead of hanging until timeout.

---

## 4. Matrix of 15 Failure Modes & Built-In Mitigations

| # | Weakness / Failure Mode | Built-In BatonOrch Mitigation |
|---|---|---|
| 1 | Env key collisions across repos (`BASE_URL`, `DB_NAME`) | Namespaced master `.env` + per-adapter `env_projection` |
| 2 | Ghost local `.env` fallback leakage | Allowlist host env + `ORCH_STRICT_ENV=1` guard |
| 3 | Compile-time baked `.env` inside Flutter APK | Native Python `zipfile` `zip_env_match` preflight inspects `assets/flutter_assets/.env` |
| 4 | Android emulator/gRPC host coupling inside Docker | Logical Host Container (isolated `cwd`, env, PGID, artifact dir) |
| 5 | Premature cleanup & orphaned multi-DB state | `ORCH_DEFER_CLEANUP=1` + persistent JSONL ledger + LIFO Saga (`cleanup`) |
| 6 | Dual-mode drift (mock vs orchestrated spaghetti) | Clean `isOrchestrated()` DataSource boundary; standalone intact |
| 7 | Compounding E2E flakiness across 3 platforms | Scope to 5–15 release gates + stage checkpoint `resume` |
| 8 | Shared generated dirs & low runner timeouts | Once-per-adapter `prepare` hook + unique `ORCH_ARTIFACT_DIR` per run |
| 9 | Repeated heavy `globalSetup` & prod side effects | `ORCH_SKIP_GLOBAL_SEED=1` + `assert_not_matches` prod safety preflights |
| 10 | Parallel contention on shared emulator/store | Atomic `O_EXCL` resource locks + forced `--workers=1` |
| 11 | Non-idempotent stage retry/resume | Stage-scoped Saga rollback before retrying/resuming a stage |
| 12 | Async persistence lag (premature `emit`) | Server-confirmed emit rule + Hub `readiness_after_emit` polling gate |
| 13 | Secret leakage in logs, ledger, and HTML reports | Recursive `SecretRedactor` (`***REDACTED***`) prior to persistence |
| 14 | Orphan grandchild processes & port collisions | Detached PGID tree kill (`-pgid`) + ephemeral port `127.0.0.1:0` (and Linux zombie PID detection) |
| 15 | Domain leakage into core framework | Strict 2-layer separation (`src/baton_orch/` vs domain workspace) |
| 16 | Cross-platform headed video & trace visibility | Unified `1920x1080` FFmpeg stitcher + Interactive Replay GUI (`report.html` + `orch ui`) |
| 17 | Boilerplate & missing downstream preconditions | 2-file Python API (`baton.config.py` + `tests/test_*.py`) + Hoare-Triple `BeginningCondition` gate |
| 18 | Multi-server framework deployments (Server A/B/C) | Authenticated `orch agent` daemon (HMAC-SHA256 replay protection / Bearer / TLS + anti-RCE allowlist), network-bound Hub, HTTP streaming artifact/video upload, and remote LIFO Saga rollback |

---

## 5. Deterministic Fault Classification

Without AI/LLM calls, BatonOrch deterministically classifies every failure into one of:

| `FaultClass` | Meaning |
|---|---|
| `VALIDATION_FAIL` | Invalid manifest, schema file, missing producer, self-wait cycle, or strict missing target test |
| `PREFLIGHT_FAIL` | Safety check, file check, HTTP check, command check, or APK `zip_env_match` failed |
| `LOCK_BUSY` | Required exclusive resource lock is currently held by a live PID |
| `SCHEMA_VIOLATION` | Emitted payload violated JSON Schema Draft 2020-12 (`HTTP 422`) |
| `PRODUCER_CRASHED` | Sibling producer exited non-zero before emitting an event a consumer waited for (`HTTP 409`) |
| `BARRIER_TIMEOUT` | Consumer wait exceeded `timeout_ms` while producer stayed alive (`HTTP 408`) |
| `READINESS_TIMEOUT` | `readiness_after_emit` gate did not pass within timeout (`HTTP 504`) |
| `TEST_ASSERTION_FAIL` | Runner exited non-zero (test failure or error guard) |
| `STAGE_TIMEOUT` | Stage exceeded `timeout_ms`; entire process group was terminated |
| `CLEANUP_FAIL` | One or more LIFO Saga compensation commands failed |
| `INTERNAL_ERROR` | Unexpected Hub/engine error |
