# BatonOrch — Project & Agent Governance Rules

**BatonOrch** (`pip install baton-orch`, CLI: `orch` / alias: `baton-orch`) is a **zero-AI-at-runtime, deterministic multi-platform E2E Test Orchestrator Framework** built in **Python 3.11+**.

## Non-Negotiable Core Principles

1. **Zero AI at Runtime**: Data transfer, contract validation, barrier synchronization, readiness checks, secret redaction, teardown, and fault attribution MUST remain 100% deterministic. AI may only be used during *development* of BatonOrch or authoring tests.
2. **Strict 2-Layer Boundary**:
   - **Layer 1 (`src/baton_orch/`)**: Generic, domain-agnostic framework core (`baton_orch.core`, `baton_orch.cli`, and built-in `baton_orch.sdk` for Appium/Python runners). NEVER put ERP-specific logic, DB table names, Playwright/Appium/Katalon-only imports, or hardcoded host paths inside `src/baton_orch/core/` (except pure-text test discovery patterns keyed by `framework` enum).
   - **Layer 2 (`my-workspace/`, `examples/`, user workspaces)**: Domain packs, namespaced `.env` profiles, adapters, JSON Schema contracts, and scenarios.
3. **3 First-Class Supported Frameworks**:
   - **Playwright** (`@playwright/test` & `playwright-bdd` TS/JS — client template in `sdks/typescript/index.ts`)
   - **Appium** (Python Behave/pytest — built-in first-class `baton_orch.sdk` standard; WebdriverIO optional via TS template)
   - **Katalon Studio** (Groovy/Java — client template in `sdks/groovy/OrchClient.groovy`, currently contract-first template pending live `katalonc` KRE setup)
4. **Hub-and-Spoke Only**: Never build point-to-point bridges (`Playwright <-> Appium`, `Appium <-> Katalon`). Every runner communicates only with the BatonOrch ephemeral HTTP Hub (`127.0.0.1:0`).
5. **Living Documentation**: Whenever an architectural decision, protocol field, framework standard, or CLI command changes, update `.agents/rules/`, `.agents/skills/`, and `docs/` in the same change set.

## Where to Look

- Rules:
  - `.agents/rules/orchestrator-architecture-standards.md`
  - `.agents/rules/supported-frameworks-test-standards.md`
  - `.agents/rules/governance-sync-standards.md`
- Skills (on-demand runbooks):
  - `.agents/skills/onboard-child-framework/SKILL.md`
  - `.agents/skills/author-orchestrated-scenario/SKILL.md`
  - `.agents/skills/debug-and-resume-run/SKILL.md`
- Direct 2-File Python API & Beginning Condition Gate:
  - `from baton_orch import Config, connect, env, flow, step, verify, record` (`baton.config.py` + `tests/test_*.py`)
  - `src/baton_orch/dsl/` (`autodetect.py`, `flow.py`, `adapters.py`, `contracts.py`, `scenario.py`)
  - `src/baton_orch/sdk/beginning_condition.py` (`BeginningConditionGuard`, `BeginningConditionError`)
- Comprehensive Docs:
  - `docs/01-ARCHITECTURE.md`
  - `docs/02-PROTOCOL-AND-CONTRACTS.md`
  - `docs/03-FRAMEWORK-ADAPTER-GUIDES.md`
  - `examples/two-file-demo/`

## Standard Verification Command

```bash
.venv/bin/pytest -v
```

Always keep `pytest` (unit + polyglot E2E tests) passing 100% before declaring any change complete.
