---
name: debug-and-resume-run
description: >-
  Use this skill when diagnosing a failed BatonOrch orchestrated test run deterministically
  (without AI), interpreting FaultClass codes and report.html, resuming from a failed stage
  with stage-scoped rollback, or cleaning up orphaned resources via orch cleanup.
---

# Debug, Resume & Clean Up a BatonOrch Run

## Steps

1. **Inspect deterministic Fault Attribution**:
   - Open `reports/<run_id>/report.html` (or read `report.json`) and check `fault_class` + `fault_summary`:
     - `VALIDATION_FAIL`: Fix YAML/schema/DAG/missing target reported by `orch validate`.
     - `PREFLIGHT_FAIL`: Fix environment mismatch (e.g., APK `zip_env_match`, Appium down, wrong HTTP status, prod guard hit).
     - `LOCK_BUSY`: Another active run holds an exclusive resource lock; wait or verify the PID in `.orch/locks/`.
     - `SCHEMA_VIOLATION`: Inspect the producer's emitted payload field diff in the timeline — fix producer output or contract.
     - `PRODUCER_CRASHED`: Look at the sibling participant whose fault is NOT `PRODUCER_CRASHED`; that is the true root cause.
     - `BARRIER_TIMEOUT`: Producer hung or forgot to `emit()`; check producer stdout/stderr logs linked in the report.
     - `READINESS_TIMEOUT`: Backend persistence did not satisfy `readiness_after_emit` within timeout.
     - `TEST_ASSERTION_FAIL`: Real test/app failure; inspect attached screenshots, `trace.zip`, `logcat.txt`, and `logs/*.stderr.log`.
     - `STAGE_TIMEOUT`: Stage exceeded `timeout_ms`; BatonOrch already killed its full process group (`-pgid`).
     - `CLEANUP_FAIL`: Saga compensation command exited non-zero; inspect `Compensations` table and re-run cleanup after fixing.

2. **Resume cleanly from the failing stage (without re-running slow upstream stages)**:
   - After fixing the failing stage/environment (and if the prior run used `--keep-data`), run:
     ```bash
     orch resume <old_run_id> --from <failed_stage_id> \
       --scenario <scenario.yaml> --workspace <orchestrator.yaml>
     ```
   - BatonOrch automatically runs **stage-scoped rollback** on `<failed_stage_id>` and later stages first, reuses prior event payloads from `<old_run_id>.jsonl`, and executes full LIFO teardown at completion.

3. **Clean up orphaned resources from a crashed or `--keep-data` run**:
   ```bash
   orch cleanup <run_id> --workspace <orchestrator.yaml>
   ```
   Verify exit code `0` and all compensations marked `executed` in the ledger.
