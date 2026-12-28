---
name: onboard-child-framework
description: >-
  Use this skill when onboarding a Playwright, Appium, or Katalon Studio test repository
  into a BatonOrch orchestrator workspace (creating adapter YAML, env projection, preflight checks,
  minimal opt-in SDK hooks, and verifying with orch scan and orch doctor).
---

# Onboard a Child Framework into BatonOrch

Follow these steps to connect a **Playwright**, **Appium**, or **Katalon Studio** repository without breaking its standalone test execution.

## Steps

1. **Identify framework & env keys**:
   - Inspect the child repo's `.env.example`, config loader (`dotenv`/`load_dotenv`/`GlobalVariable`), setup hooks, and teardown cleanup hooks.
   - Note any colliding key names (`BASE_URL`, `DB_NAME`, `DB_USER`, `DB_PASS`, `SHOW_BROWSER`).

2. **Add namespaced keys to the workspace master profile**:
   - Never share flat `BASE_URL` or `DB_NAME` keys across different apps.
   - Add prefixed keys (e.g. `APP_A_BASE_URL`, `APP_B_DB_NAME`) to `profiles/dev.env.example` (never commit real secrets).

3. **Create `adapters/<name>.yaml`**:
   - Set `framework: playwright | appium | katalon`.
   - Set `strict_env: true`, map every required child env key in `env_projection` (marking passwords/secrets with `secret: true`), and set `ORCH_DEFER_CLEANUP: "1"`.
   - Configure `prepare` (e.g. `["npx", "bddgen"]` for `playwright-bdd`) and safety `preflight` checks (`assert_not_matches` blocking prod DB/hosts, `file_exists`, `http`, or `zip_env_match` for Flutter APKs).
   - For Katalon Studio, start from [katalon.yaml](../../../examples/katalon-adapter-template/katalon.yaml) and copy [OrchClient.groovy](../../../packages/sdks/groovy/OrchClient.groovy) into `Keywords/baton_orch/OrchClient.groovy`.

4. **Install minimal opt-in hooks in the child repo** (preserving standalone mode):
   - Skip local `.env` loading when `ORCH_STRICT_ENV=1`.
   - Skip global DB seeding when `ORCH_SKIP_GLOBAL_SEED=1`.
   - Defer immediate destructive cleanup when `ORCH_DEFER_CLEANUP=1`, registering compensations with the BatonOrch Hub instead.
   - Expose thin SDK helpers (`packages/sdks/typescript`, `packages/sdks/python`, or `packages/sdks/groovy`).

5. **Verify onboarding (read-only first)**:
   ```bash
   orch scan --workspace <orchestrator.yaml> --adapter <name>
   orch doctor --workspace <orchestrator.yaml> --profile <profile.env>
   ```
   Confirm zero missing env keys, all safety preflights pass, and expected `@orch-*` tags or Katalon Test Suites appear in `scan`.
