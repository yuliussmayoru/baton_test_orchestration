# Security Policy

## Security Model

BatonOrch is designed to orchestrate E2E test suites safely on local workstations and CI runners:

- **Loopback-Only Ephemeral Hub:** The orchestration Hub binds strictly to `127.0.0.1:0` (never `0.0.0.0`) and enforces per-run cryptographic Bearer tokens (`ORCH_HUB_TOKEN`, constant-time `hmac.compare_digest` comparison), 5 MiB JSON body caps (`413`), and artifact root path boundaries (`403`).
- **Strict Environment Isolation:** Child processes receive only an allowlisted set of system variables plus explicitly projected env keys, with `ORCH_STRICT_ENV=1` preventing ghost `.env` leakage.
- **Secret Redaction:** `SecretRedactor` scrubs secret-flagged env values (including URL-encoded forms) using line-buffered stream redaction across logs, JSONL ledgers, traces, BDD steps, beginning conditions, and HTML reports. Secrets are never persisted into Saga compensation ledgers.

## Reporting a Vulnerability

If you discover a security vulnerability in BatonOrch, please **do not open a public GitHub issue**.

Instead, report it privately via **GitHub Security Advisories** on the repository (or contact the maintainers directly) with:
- A clear description of the vulnerability and reproduction steps
- Affected BatonOrch version and OS/Python version
- Any suggested fix or mitigation

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.
