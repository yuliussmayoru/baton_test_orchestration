---
trigger: always_on
---

# Supported Frameworks & Orchestrated Test Case Standards

BatonOrch officially supports **3 First-Class Frameworks**:
1. **Playwright** (`@playwright/test` and `playwright-bdd`, TypeScript/JS)
2. **Appium** (Python Behave/pytest and WebdriverIO)
3. **Katalon Studio** (Groovy/Java via `katalonc` KRE — *currently contract-first template pending live KRE verification*)

Other runners remain possible via `framework: custom` and the universal `orch` / `baton-orch` CLI, but governance, discovery, and SDKs focus first on these 3 frameworks.

---

## The 7 Universal Orchestrated Test Case Rules

Every test case invoked by BatonOrch MUST obey these 7 contract-boundary rules (internal POM/locator style remains owned by each child repo):

### Rule 1 — Standardized Discovery Addressing
- **Playwright-BDD & Appium Behave (`.feature`)**: Tag orchestrated scenarios with `@orch`, a unique step tag `@orch-<journey>-<stage>`, and contract metadata tags `@orch-produces:<event>` / `@orch-consumes:<event>`.
  ```gherkin
  # language: id
  @orch @orch-j1-dispatch @orch-produces:sj_ready
  Skenario: [ORCH] Dispatch Surat Jalan ke Driver
  ```
- **Playwright Native (`.spec.ts`)**: Include `@orch @orch-<journey>-<stage>` in the test title or tag array.
- **Katalon Studio**: Place orchestrated suites under `Test Suites/orch/<journey>/<stage>.ts` and declare `@orch-produces:<event>` / `@orch-consumes:<event>` inside `<description>`.
- Run `orch scan --workspace <orchestrator.yaml>` to verify discovery. `orch validate` emits `WARNING` by default for missing targets and `ERROR` under `--strict-discovery` (and during `run`).

### Rule 2 — Dual-Mode Isolation (`isOrchestrated`)
- Check `isOrchestrated()` (`ORCH_HUB_URL` + `ORCH_RUN_ID`) at the boundary.
- **Standalone mode**: Existing local mocks/seeds remain untouched and 100% functional.
- **Orchestrated mode**: Disable local mocks on cross-app boundaries; read upstream inputs via `get()`/`wait()` and emit real outputs via `emit()`.

### Rule 3 — Strict Env Governance (`ORCH_STRICT_ENV=1`)
- When `ORCH_STRICT_ENV=1`, child frameworks MUST skip loading local `.env` files (`dotenv`/`load_dotenv`) and MUST fail fast if a required projected env key is missing.
- In Katalon Studio, always read config via `OrchClient.getConfig('KEY', GlobalVariable.KEY)`.

### Rule 4 — Schema-Validated & Server-Confirmed `emit()`
- Every emitted payload MUST conform to its JSON Schema Draft 2020-12 contract under `contracts/<event>.schema.json`.
- **Never emit secrets** (passwords, raw tokens, private keys).
- **Server-Confirmed Emit Rule**: Only call `emit()` after backend persistence is verified (HTTP 2xx, DB row committed, offline sync queue flushed to 0) — never immediately after clicking a UI submit button.

### Rule 5 — Deferred Cleanup & LIFO Compensation (`ORCH_DEFER_CLEANUP=1`)
- When `ORCH_DEFER_CLEANUP=1`, local teardown hooks (`afterEach`, `after_scenario`, `@TearDown`) MUST NOT delete shared records needed by downstream stages.
- Register every created persistent resource via `registerCompensation(resourceType, resourceRef, cleanupCommand)` so BatonOrch's Saga Engine executes LIFO rollback at run end (or stage-scoped rollback before retry/resume).

### Rule 6 — Unified Artifact Attachment (`ORCH_ARTIFACT_DIR`)
- Write structured runner reports (Playwright JSON, Behave JUnit, Katalon `JUnit_Report.xml`) and failure artifacts (screenshots, `trace.zip`, `logcat.txt`) to `ORCH_ARTIFACT_DIR` and register key files with `attach()`.

### Rule 7 — Deterministic Exit Code & Barrier-Safe Timeout
- Exit code `0` = passed; non-zero = failed (triggers instant Producer-Crash Early Abort for sibling waiters).
- In `mode: concurrent` stages, internal runner/test timeout MUST exceed the `wait(event, timeoutMs)` duration so the runner does not kill itself while legally waiting at a barrier.

---

## Beginning Condition Verification Standard (Hoare Triple Gate)

Every orchestrated cross-platform handoff follows `{Beginning Condition} → Execution → {Output Contract}`:
- **Upstream origin stages** (e.g., Stage 1 login on ERP): `beginning_condition=None`.
- **Downstream stages** (e.g., Stage 2 on MobileApp): declare `BeginningCondition(from_contract=SjReady, mode="pre_stage", verify_command=[...])` (or `mode="in_session"` / `"both"`).
- Verifier scripts consume the upstream JSON event via `orch.begin_condition(event)` and assert downstream reality using `equals`, `not_empty`, `count_equals`, `contains`, `set_equals`, `subset_of`, or `check`, then call `verify_or_raise()` which posts structured field diffs to `POST /runs/{run_id}/beginning-conditions` and fails fast with `BEGINNING_CONDITION_FAIL` on mismatch.
