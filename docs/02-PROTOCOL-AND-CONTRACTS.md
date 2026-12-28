# 02 — Protocol, Manifests & CLI Reference

## 1. CLI Commands (`orch` / alias `baton-orch`)

### Orchestration Commands
```bash
# Static validation (schema, DAG, env projection, test discovery warning by default)
orch validate <scenario.yaml> --workspace <orchestrator.yaml> [--profile <env>] [--strict-discovery]

# List all discovered @orch-* tags and Katalon Test Suites across adapters
orch scan --workspace <orchestrator.yaml> [--adapter <name>] [--profile <env>]

# Run read-only adapter preflight checks (safety guards, APK env, Appium /status, HTTP pings)
orch doctor --workspace <orchestrator.yaml> [--scenario <scenario.yaml>] [--profile <env>]

# Execute scenario end-to-end (enforces strict discovery by default)
orch run <scenario.yaml> --workspace <orchestrator.yaml> [--profile <env>] [--headed] [--record-video] [--keep-data] [--skip-preflight] [--skip-prepare]

# Resume from a failed stage (runs stage-scoped rollback first, reuses prior event payloads)
orch resume <run_id> --from <stage_id> --scenario <scenario.yaml> --workspace <orchestrator.yaml> [--profile <env>] [--headed] [--record-video] [--keep-data]

# Manually trigger remaining LIFO Saga compensations for a crashed or --keep-data run
orch cleanup <run_id> --workspace <orchestrator.yaml> [--profile <env>]

# Launch local BatonOrch Interactive Replay GUI server (HTTP 206 video Range streaming)
orch ui --workspace <orchestrator.yaml> [--port 4173]

# Distributed multi-server Remote Runner Agent (run on Server A, Server B, Server C)
orch agent init [repo_path] [--dir <dir>] [--name <agent>] [--app <app_id>] [--port 9501] [--auth hmac|bearer]
orch agent start [--config <baton-agent.yaml>]
```

### Runner Protocol Commands (inside child processes)
```bash
orch emit <event_name> --payload '<json>' [--payload-file <path>] [--step <step_id>] [--allow-overwrite]
orch wait <event_name> [--timeout <ms>]
orch get <event_name>
orch trace --label <label> [--kind http|db|step|note] [--method <METHOD>] [--url <url>] [--status <code>] [--req '<json>'] [--res '<json>'] [--db <name>] [--table <tbl>] [--op <op>] [--sql '<sql>']
orch bdd-step --keyword <kw> --text <text> [--status passed|failed|skipped|running] [--feature <name>] [--scenario <name>] [--started <iso>] [--ended <iso>] [--duration <ms>] [--id <id>]
orch attach <file_path> [--kind <kind>] [--label <label>] [--step <step_id>]
orch compensate --type <resource_type> --ref <resource_ref> --cmd '<json_array>' [--cwd <dir>]
```

---

## 2. Environment Variables Injected by BatonOrch

Every spawned runner receives:

| Variable | Purpose |
|---|---|
| `ORCH_HUB_URL` | Ephemeral localhost Hub URL (`http://127.0.0.1:<port>`) |
| `ORCH_HUB_TOKEN` | Per-run cryptographic Bearer token required on all `/runs/{run_id}/*` requests (auto-redacted) |
| `ORCH_RUN_ID` | Correlation ID unique to the run (`run_YYYYMMDD_HHMMSS_<hex>`) |
| `ORCH_STAGE_ID` | Active stage ID from `scenario.yaml` |
| `ORCH_PARTICIPANT` | Active participant ID (equals `ORCH_STAGE_ID` in sequential mode) |
| `ORCH_ADAPTER` | Adapter name used for Saga env re-projection during cleanup/resume |
| `ORCH_ARTIFACT_DIR` | Run-isolated artifact output folder for traces, screenshots, JUnit/JSON |
| `ORCH_STRICT_ENV` | `"1"` when `adapter.strict_env: true` (child MUST skip local `.env`) |
| `ORCH_BEGINNING_CONDITION_EVENT` | Upstream contract event name when stage declares a `BeginningCondition` |
| `ORCH_BEGINNING_CONDITION_MODE` | Beginning condition execution mode (`pre_stage`, `in_session`, or `both`) |

---

## 3. Hub HTTP API (`127.0.0.1:<ephemeral>`)

All `/runs/{run_id}/*` routes require `Authorization: Bearer <ORCH_HUB_TOKEN>` when enabled by the Engine (default in `orch run`/`resume`), enforce a 5 MiB JSON body limit (`413`), and validate artifact path boundaries (`403`).

| Method & Path | Purpose | Status Codes |
|---|---|---|
| `GET /health` | Hub liveness check | `200` |
| `POST /runs/{run_id}/events` | Emit event (`event`, `payload`, `producer`, `stage_id`, `step_id?`, `allow_overwrite?`). Supports `${event.<field>}` interpolation & `ORCH_EVENT_PAYLOAD` in `readiness_after_emit`. | `200`, `400`, `401`, `409` (duplicate emit), `413`, `422 SCHEMA_VIOLATION`, `504 READINESS_TIMEOUT` |
| `GET /runs/{run_id}/events/{event}/wait?timeout_ms=&consumer=` | Long-poll barrier wait (cleans up on client disconnect) | `200`, `401`, `408 BARRIER_TIMEOUT`, `409 PRODUCER_CRASHED` |
| `GET /runs/{run_id}/events/{event}` | Non-blocking read of emitted event | `200`, `401`, `404` |
| `POST /runs/{run_id}/artifacts` | Copy & register local evidence file (`file_path`, `kind`, `label`, `participant`, `stage_id`) | `201`, `400`, `401`, `403`, `404` |
| `POST /runs/{run_id}/artifacts/upload` | Stream binary upload for remote agents (up to `500 MiB`; metadata in `X-Orch-Filename/Kind/Label/Participant/Stage-Id`; auto-used by SDKs when `ORCH_REMOTE_MODE=1`) | `201`, `400`, `401`, `413` |
| `POST /runs/{run_id}/traces` | Record redacted HTTP/DB/step trace (`db_name`, `db_table`, `db_operation`, `sql`, `row_count`, `affected_rows` for `kind: 'db'`) synced to `unified-run.mp4` replay GUI | `201`, `400`, `401` |
| `POST /runs/{run_id}/bdd-steps` | Record/upsert Gherkin BDD step timings (`id?`, `feature_name`, `scenario_name`, `keyword`, `text`, `status`, `started_at`, `ended_at?`, `duration_ms?`) for karaoke-synced lyrics | `201`, `400`, `401` |
| `POST /runs/{run_id}/beginning-conditions` | Record structured Beginning Condition verification checks (`source_event`, `mode`, `passed`, `checks[]`, `duration_ms?`, `error?`). Failed checks fail fast with `BEGINNING_CONDITION_FAIL`. | `201`, `400`, `401` |
| `POST /runs/{run_id}/compensations` | Register LIFO compensation command (`stage_id`, `participant`, `adapter?`, `resource_type`, `resource_ref`, `command[]`, `cwd?`) | `201`, `400`, `401` |
| `POST /runs/{run_id}/heartbeat` | Keep-alive signal for long-running sessions | `200`, `401` |

---

## 4. Manifest Schemas Summary

### `orchestrator.yaml` (Workspace)
- `workspace`: Workspace name
- `default_profile`: Path to namespaced master `.env`
- `reports_dir`, `ledger_dir`, `locks_dir`: Output directories
- `resources`: Map of lockable resource names → `{ concurrency: number }`
- `adapters`: Map of adapter name → path to adapter YAML

### `adapters/<name>.yaml`
- `name`: Adapter identifier
- `framework`: `playwright | appium | katalon | custom`
- `cwd`: Child repo root directory
- `strict_env`: Boolean (default `true`)
- `passthrough_env`: Extra host env keys allowed through sanitizer
- `discovery`: Optional `{ scan_dirs?: string[], tag_pattern?: string }`
- `prepare`: Optional `{ command: string[], timeout_ms?: number }` (runs once per adapter)
- `preflight`: Array of `http`, `file_exists`, `assert_not_matches`, `command`, `zip_env_match`
- `env_projection`: Key mapping (`"VALUE"`, `"${REF}"`, `{ ref, secret, required, default }`, `{ value, secret }`)
- `invoke`: `{ command: string[], env_extra?: Record<string, string> }`

### `scenarios/<name>.yaml`
- `name`, `version`, `description`, `timeout_ms`, `locks[]`, `contracts` (`event -> .schema.json`)
- `steps[]`:
  - `mode: sequential` (`adapter`, `args`, `target_tag?`, `target_suite?`, `produces[]`, `consumes[]`, `retries`, `readiness_after_emit`)
  - `mode: concurrent` (`timeout_ms?`, `participants[]` with the same fields)

---

## 5. Distributed Remote Agent Protocol (`/agent/v1/*`)

Every `/agent/v1/*` request requires authentication configured in `baton-agent.yaml`:
- **HMAC-SHA256 (`mode: hmac`, recommended):** `X-Baton-Key-Id`, `X-Baton-Timestamp` (max ±60s skew), `X-Baton-Nonce` (one-time replay guard), `X-Baton-Signature: sha256=<HMAC(secret, METHOD\nPATH\nTS\nNONCE\nSHA256(BODY))>`.
- **Bearer Token (`mode: bearer`):** `Authorization: Bearer <token>`.
- **Optional TLS / mTLS:** `tls: { certfile, keyfile, ca_cert?, require_client_cert? }`.

| Method & Path | Purpose | Status Codes |
|---|---|---|
| `GET /agent/v1/health` | Agent liveness, version, and registered `apps` list | `200`, `401` |
| `POST /agent/v1/discover` | Remote pure-text test discovery (`orch scan`) for a registered `app` | `200`, `401`, `403` |
| `POST /agent/v1/preflight` | Execute adapter preflights (`file_exists`, `zip_env_match`, `http`, allowlisted `command`) on the target server | `200`, `401`, `403` |
| `POST /agent/v1/jobs` | Trigger allowlisted `invoke`, `prepare`, `verify_bc`, or `compensate` job in a detached process group | `202`, `400`, `401`, `403` |
| `GET /agent/v1/jobs/{job_id}?stdout_offset=&stderr_offset=` | Poll job status + incremental redacted stdout/stderr chunks + exit code | `200`, `401`, `404` |
| `POST /agent/v1/jobs/{job_id}/cancel` | Kill remote process tree (`-pgid` / `taskkill /T /F`) on Ctrl+C or early abort | `200`, `401`, `404` |
