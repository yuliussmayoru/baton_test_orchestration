# Contributing to BatonOrch

Thank you for considering contributing to **BatonOrch**!

## Core Engineering Principles

Before opening a PR, please keep these non-negotiable rules in mind:

1. **Zero AI at Runtime:** Data handoff, schema validation, barrier sync, beginning condition checks, secret redaction, teardown, and fault attribution must remain 100% deterministic. Never introduce LLM/AI calls inside `src/baton_orch/`.
2. **Strict 2-Layer Boundary:** `src/baton_orch/` must remain completely domain-agnostic. Never add project-specific endpoints, database table names, or hardcoded local paths into core modules.
3. **Hub-and-Spoke Only:** Child frameworks only communicate with the BatonOrch ephemeral localhost Hub (`127.0.0.1:0`), never directly with one another.
4. **SDK Parity:** Changes to Hub endpoints or protocol fields should keep Python (`src/baton_orch/sdk/`), TypeScript (`sdks/typescript/index.ts`), and Groovy (`sdks/groovy/OrchClient.groovy`) SDKs in sync (including packaged copies under `src/baton_orch/templates/sdks/`).

## Local Development Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Running Tests & Linters

```bash
.venv/bin/ruff check src tests
.venv/bin/pytest -v
```

All unit tests and polyglot E2E tests must pass before merging.

## Pull Request Checklist

- [ ] Tests added/updated for new behavior or bug fixes (`pytest -v` passes).
- [ ] Code passes `ruff check src tests`.
- [ ] Cross-platform compatible (Linux, macOS, Windows — avoid hardcoded POSIX paths like `/tmp/`).
- [ ] Documentation (`docs/`, `README.md`, `CHANGELOG.md`) updated when CLI flags, DSL APIs, or protocol fields change.
