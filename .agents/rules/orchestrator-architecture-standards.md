---
trigger: always_on
---

# BatonOrch Architecture Standards (15 Mandatory Mitigations)

These rules govern all changes to BatonOrch Core (`src/baton_orch/`) and workspace configurations.

## 1. Strict 2-Layer Separation
- **Layer 1 (`src/baton_orch/`)** MUST remain domain-agnostic and publishable as `pip install baton-orch`.
- **Layer 2 (domain workspaces such as `my-workspace/`)** holds project-specific profiles, adapters, contracts, and scenarios.
- Built-in Python SDK (`baton_orch.sdk`) and thin client templates (`sdks/typescript/index.ts`, `sdks/groovy/OrchClient.groovy`) remain zero-heavy-dependency standards.

## 2. Logical Container & `.env` Governance
- BatonOrch acts as a **Logical Host Container** (isolated `cwd`, sanitized projected env, dedicated process group, unique `ORCH_ARTIFACT_DIR`), NOT a requirement to force Android emulators into Docker.
- Master profiles MUST use **namespaced keys** (`WEB_ADMIN_BASE_URL`, `STORE_POS_BASE_URL`, `ERP_DB_NAME`, `STORE_POS_DB_NAME`).
- Adapters map namespaced keys to each child framework's expected keys via `env_projection`.
- Host env passthrough is allowlist-only (`SYSTEM_ESSENTIAL_ENV_KEYS` + `passthrough_env`) to eliminate cross-app env collisions and ghost `.env` leakage.
- `strict_env: true` injects `ORCH_STRICT_ENV=1`.

## 3. All 15 Mandatory Failure-Mode Mitigations
1. **Env Key Collision** → Namespaced Master `.env` + per-adapter `env_projection`.
2. **Ghost Local `.env` Leakage** → `ORCH_STRICT_ENV=1` skips child `dotenv` / `load_dotenv`.
3. **Compile-Time Baked APK `.env`** → `zip_env_match` preflight verifies `assets/flutter_assets/.env` inside APK matches projected backend URL.
4. **Docker vs Android Host Coupling** → Logical Host Container design preserves local ADB/AVD/gRPC camera access.
5. **Premature Cleanup & Orphan Multi-DB State** → `ORCH_DEFER_CLEANUP=1` + persistent JSONL ledger + LIFO Saga (`orch cleanup <run_id>`).
6. **Dual-Mode Drift (Mock vs Live)** → Child repos keep standalone mode intact via `isOrchestrated()` DataSource switch.
7. **Compounding Flakiness** → Scope BatonOrch strictly to **5–15 Critical Cross-Platform Release Gates**, supported by checkpoint `orch resume`.
8. **BDD Timeout & Shared Build Dir Race** → Default to `mode: sequential`; run `prepare` (e.g. `npx bddgen`) once per adapter; enforce unique `ORCH_ARTIFACT_DIR` per run.
9. **Global Setup & External Side Effects** → Inject `ORCH_SKIP_GLOBAL_SEED=1`; run safety regex preflights blocking `prod`/`production`/`live` DBs and hosts.
10. **Parallel Resource Contention** → Acquire atomic `O_EXCL` locks (`resources` with `concurrency`) with stale PID reclaim; pass `--workers=1` to child Playwright adapters.
11. **Non-Idempotent Replay / Retry Trap** → Tag compensations with `stage_id`; run **stage-scoped rollback** before retrying or resuming a stage.
12. **Async Persistence Lag (Premature `emit`)** → Server-confirmed emit rule in child tests + optional `readiness_after_emit` polling gate in Hub (supporting `${event.<field>}` interpolation & `ORCH_EVENT_PAYLOAD`).
13. **Secret Leakage & Local Hub Hardening** → `SecretRedactor` scrubs secret-flagged env values (including URL-encoded variants) with line-buffered stream redaction and 512 KiB in-memory tail cap; Hub enforces per-run `ORCH_HUB_TOKEN` Bearer auth (`401`), 5 MiB body limit (`413`), artifact root boundaries (`403`), duplicate-emit rejection (`409` unless `allow_overwrite: true`), and post-stage `produces[]` enforcement.
14. **Orphan Child Processes, Graceful Shutdown & Saga Env** → Spawn participants in detached process groups (`pgid`), handle `SIGINT`/`SIGTERM` by killing active process trees (`-pgid` / Windows `taskkill /T /F`), re-projecting adapter env for LIFO Saga compensations (without writing secrets to ledger), and releasing locks; bind Hub to ephemeral `127.0.0.1:0`.
15. **Generalizability Trap** → Never leak ERP concepts into `src/baton_orch/core/`.
16. **Cross-Platform Headed UI Video & Replay GUI (`1920x1080`)** → Opt-in `--headed` / `--record-video` (or `recording:` in YAML / `Recording(...)` in Python DSL) stitches Playwright desktop (`1920x1080 .webm`), Appium Android portrait (`9:16 .mp4`, auto-pillarboxed), and concurrent split-screen (`hstack`) into one `unified-run.mp4` (`1920x1080 H.264 +faststart`) with transition cards & stage banners. `POST /runs/{run_id}/traces` captures redacted HTTP/DB/step Req/Res payloads (including `db_name`, `db_table`, `db_operation`, `sql`, `row_count`/`affected_rows` for `DB Queries` tab & emerald scrubber pins), and `POST /runs/{run_id}/bdd-steps` captures Gherkin step timings mapped to `[video_start_sec, video_end_sec]` for **Karaoke-Style Live BDD Lyrics** inside `report.html` (served with HTTP `206` Range streaming via `orch ui`).
17. **2-File Direct Python API, Framework Auto-Detection & Beginning Condition Gate** → Users only maintain 2 file types: **`baton.config.py`** (`Config`, `connect(path)` auto-detecting Playwright/Appium/Katalon + `env.prefix(...)` with auto-secret detection, and fallback `profile=["./profiles/dev.env", "./profiles/dev.env.example"]`) and **`tests/test_*.py`** (`flow`, `test.run(..., after=handle, verify_before=verify.command(...), outputs=..., schema={...})`, `test.parallel(...)`, `record(...)`). CLI auto-discovers `baton.config.py` upward (no `--workspace` required) and supports directory targets, `orch list`, and `orch init`. Hub exposes `POST /runs/{run_id}/beginning-conditions`; Python/TS/Groovy SDKs provide `begin_condition()` / `report_beginning_condition()`. Upstream stages omit `verify_before`; downstream stages fail fast with `BEGINNING_CONDITION_FAIL` before launching heavy UI/emulator sessions. Layer 2 (`my-workspace/`) uses the pure 2-file model (`baton.config.py` + `tests/test_*.py`); Layer 1 retains YAML & lower-level DSL compatibility.
18. **Distributed Multi-Server Execution (`orch agent`, Auth & Streaming Upload)** → Pluggable `ExecutionTransport` (`LocalTransport` + `RemoteAgentTransport`) lets one Controller orchestrate Playwright/Appium/Katalon deployed across separate servers (Server A/B/C) with zero changes to child test code. Remote servers run `orch agent start --config baton-agent.yaml` enforcing **HMAC-SHA256 replay-protected auth** (`X-Baton-Key-Id`/`Timestamp`/`Nonce`/`Signature`, ±60s skew, nonce cache), **Bearer token**, optional **TLS/mTLS**, and an **anti-RCE app & binary allowlist** (never arbitrary shell execution). Controller Hub supports configurable network binding (`hub(bind=..., advertise_url=..., tls_cert=...)`) and `POST /runs/{run_id}/artifacts/upload` (500 MiB streaming upload with filename sanitization); all 3 SDKs + `orch attach` auto-upload artifacts/videos when `ORCH_REMOTE_MODE=1` or Hub is non-loopback; preflight, discovery (`orch scan`), Beginning Condition gates, cancel (`POST /agent/v1/jobs/{id}/cancel`), and LIFO Saga rollbacks execute transparently across servers.

## 4. Deterministic Fault Attribution Classes
Every failed run or stage MUST map to one deterministic `FaultClass`:
`VALIDATION_FAIL`, `PREFLIGHT_FAIL`, `LOCK_BUSY`, `SCHEMA_VIOLATION`, `BEGINNING_CONDITION_FAIL`, `PRODUCER_CRASHED`, `BARRIER_TIMEOUT`, `READINESS_TIMEOUT`, `TEST_ASSERTION_FAIL`, `STAGE_TIMEOUT`, `CLEANUP_FAIL`, or `INTERNAL_ERROR`.

Never introduce LLM/AI calls inside `src/baton_orch/`.
