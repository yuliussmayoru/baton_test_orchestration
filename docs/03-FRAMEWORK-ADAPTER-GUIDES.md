# 03 — Framework Adapter Guides (Playwright, Appium, Katalon Studio)

BatonOrch focuses on **3 First-Class Supported Frameworks** plus `custom` CLI runners. Every test case participating in BatonOrch follows the **7 Universal Rules** defined in [supported-frameworks-test-standards.md](../.agents/rules/supported-frameworks-test-standards.md).

---

## 1. Playwright (`@playwright/test` & `playwright-bdd`)

- **SDK**: [sdks/typescript/index.ts](../sdks/typescript/index.ts) (install into your repo via `orch sdk init typescript --out ./core/orch`; zero dependencies, native Node `fetch`).
- **Adapter settings**: `framework: playwright`, `prepare: ["npx", "bddgen"]` (when using `playwright-bdd`), `invoke: ["npx", "playwright", "test", "--workers=1", "--reporter=json,list"]`, `PLAYWRIGHT_JSON_OUTPUT_NAME: "${ORCH_ARTIFACT_DIR}/playwright.json"`.
- **Addressing**: `--grep @orch-<journey>-<stage>` (or explicit `target_tag`).

### Strict Env & Defer Cleanup Pattern
```ts
// config/env.ts (inside child Playwright repo)
if (process.env.ORCH_STRICT_ENV !== '1') {
  dotenv.config();
}

// bdd.fixture.ts teardown
if (process.env.ORCH_DEFER_CLEANUP !== '1') {
  await registry.flushCleanup(db);
}
```

### Example Test Case (`playwright-bdd` Gherkin ID)
```gherkin
# language: id
@orch @orch-j1-dispatch @orch-produces:sj_ready
Skenario: [ORCH] Dispatch Surat Jalan ke Driver
  Dengan saya login ke ERP sebagai admin
  Ketika saya membuat order dan mencetak surat jalan
  Maka saya kirim event "sj_ready" ke orchestrator
```

---

## 2. Appium (Python Behave / pytest & WebdriverIO)

- **SDK**: Built-in `from baton_orch.sdk import OrchClient, is_orchestrated_env` (zero dependencies, stdlib `urllib`). For WebdriverIO TS, use the TypeScript SDK.
- **Adapter settings**: `framework: appium`, `invoke: [".venv/bin/behave", "--no-color", "--junit"]`, `BEHAVE_JUNIT_DIRECTORY: "${ORCH_ARTIFACT_DIR}/junit"`.
- **Mandatory Preflights**:
  - `zip_env_match` verifying compiled APK `assets/flutter_assets/.env` matches projected backend host.
  - `http` checking Appium `/status` returns `200`.
- **Addressing**: `--tags=@orch-<journey>-<stage>` (or explicit `target_tag`).

### Example Bidirectional Step (Python)
```python
from orch_client import OrchClient, is_orchestrated_env

if is_orchestrated_env():
    client = OrchClient.from_env()
    sj = client.get("sj_ready")
    # ... perform mobile partial rejection & confirm backend persisted ...
    client.emit("cancel_requested", {
        "sj_number": sj["sj_number"],
        "customer_id": sj["customer_id"],
        "cancellation_type": "BATAL_KIRIM",
        "rejected_serials": [sj["expected_serials"][-1]],
    })
    approval = client.wait("cancel_approved", timeout_ms=120000)
    # ... finish remaining unloading & POD sync ...
    client.emit("driver_pod_synced", { ... })
```

---

## 3. Katalon Studio (Groovy / `katalonc` KRE)

> **Status Note:** Katalon Studio support is currently a **contract-first template ("blind")** pending a live Katalon automation project and `katalonc` KRE license. Update this guide after live KRE verification.

- **SDK**: [sdks/groovy/OrchClient.groovy](../sdks/groovy/OrchClient.groovy) — install via `orch sdk init groovy --out ./Keywords/baton_orch`.
- **Adapter template**: [examples/katalon-adapter-template/katalon.yaml](../examples/katalon-adapter-template/katalon.yaml).
- **Addressing**: Store orchestrated suites under `Test Suites/orch/<journey>/<stage>.ts` and pass `target_suite: "Test Suites/orch/<journey>/<stage>"` + `args: ["-testSuitePath=Test Suites/orch/<journey>/<stage>"]`.
- **Discovery Metadata**: Put `@orch-produces:<event>` and `@orch-consumes:<event>` inside `<description>` of the `.ts` XML Test Suite file so `orch scan` and `orch validate` detect them statically.

### Key Katalon Considerations
- **Config Loading**: Always read config via `OrchClient.getConfig('BASE_URL', GlobalVariable.BASE_URL)` so `ORCH_STRICT_ENV=1` blocks stale local Execution Profiles.
- **JVM Startup Overhead (15–30s)**: Group sequential UI actions inside a single Test Suite instead of invoking `katalonc` many times for micro-steps.
- **Reports**: Pass `-reportFolder=${ORCH_ARTIFACT_DIR}/katalon` so `JUnit_Report.xml` lands inside the unified BatonOrch run folder.
