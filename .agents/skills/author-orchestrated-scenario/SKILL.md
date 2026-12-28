---
name: author-orchestrated-scenario
description: >-
  Use this skill when creating a new cross-platform E2E scenario in BatonOrch (Python DSL
  preferred, YAML supported), defining typed Pydantic Contract classes (auto Draft 2020-12),
  configuring BeginningCondition verification gates, tagging Playwright/Appium/Katalon tests,
  and validating with orch validate.
---

# Author an Orchestrated E2E Test Case (2-File Model Standard)

Use BatonOrch only for **critical cross-platform journeys & release gates** (5–15 high-value flows). Users only maintain **2 file types**: `baton.config.py` and `tests/test_*.py`.

## Steps

1. **Connect child frameworks once in `baton.config.py`**:
   - Use `Config(name=..., profile=["./profiles/dev.env", "./profiles/dev.env.example"], apps={...})`.
   - Use `connect("/path/to/repo", env={..., "DB_*": env.prefix("ERP_DB_")}, block_prod=[...])` — BatonOrch auto-detects Playwright (native/BDD/`batonqaReporter.ts`), Appium (`behave`/`pytest`), or Katalon (`*.prj`) deterministically.
   - Run `orch init <repo1> <repo2>` to scaffold a starter workspace automatically.

2. **Create a test file directly in `tests/test_<journey>.py`**:
   - Create a flow with `test = flow("name", lock="...", timeout="10m", video=record(headed=True))`.
   - **Upstream origin step** (starts from login): `sj = test.run("web_admin", "@orch-...", project="ui-chromium", outputs="sj_ready", schema={"sj_number": str, "expected_serials": list[str]})`.
   - **Downstream step**: wire directly via `after=sj` and attach `verify_before=verify.command(...)` (or `verify.fn(...)` / `verify.in_session()`) to fail fast with `BEGINNING_CONDITION_FAIL`.
   - **Concurrent barrier** (only when two platforms must stay alive simultaneously): use `test.parallel(step(...), step(...), timeout="5m")`.

3. **Tag child test cases following the 7 Universal Rules**:
   - Add `@orch`, `@orch-<journey>-<stage>`, `@orch-produces:<event>`, `@orch-consumes:<event>` tags in Playwright/Appium (or `Test Suites/orch/<journey>/<stage>.ts` in Katalon).
   - Ensure `emit()` runs ONLY after server-side persistence is confirmed, register LIFO cleanup via `registerCompensation()`, and attach evidence via `attach()`.

4. **Validate and run (zero `--workspace` flag needed)**:
   ```bash
   .venv/bin/orch list my-workspace/
   .venv/bin/orch validate examples/two-file-demo/tests/ --strict-discovery
   .venv/bin/orch run examples/two-file-demo/tests/test_<journey>.py
   ```
