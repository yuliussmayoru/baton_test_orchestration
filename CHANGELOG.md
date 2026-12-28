# Changelog

All notable changes to **BatonOrch** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Distributed Multi-Server Orchestration (`orch agent`):** Run Playwright, Appium, or Katalon test suites across separate servers (Server A/B/C) with `orch agent init` / `orch agent start`, `hub(bind=..., advertise_url=...)`, `connect(remote=..., app=..., auth=auth.hmac(...)|auth.bearer(...))`, and optional TLS/mTLS.
- **Replay-Protected Auth & Anti-RCE Allowlist:** Zero-dependency HMAC-SHA256 request signing (`X-Baton-Key-Id`, `Timestamp`, `Nonce`, `Signature` with ±60s skew & nonce cache) plus strict registered-app & binary allowlist enforcement on every remote agent.
- **Streaming Remote Artifact & Video Upload:** `POST /runs/{run_id}/artifacts/upload` (500 MiB chunked disk streaming with path-traversal sanitization) with automatic remote upload across Python, TypeScript, Groovy SDKs, and `orch attach`.
- **Remote Discovery, Preflight, Beginning Condition, Cancel & LIFO Saga:** Full feature parity across distributed servers including stitching remote videos into one `1920x1080` `unified-run.mp4`.

## [0.2.0] - 2026-12-28

### Added
- **2-File Direct Python API:** `Config`, `connect()` (deterministic auto-detection for Playwright, Appium Behave/pytest, and Katalon Studio), `env.prefix()` with automatic secret detection, `flow()`, `test.run()`, `test.parallel()`, `step()`, `verify`, and `record()`.
- **Beginning Condition Gate (Hoare Triple):** First-class `BeginningCondition` (`pre_stage`, `in_session`, `both`), deterministic `BEGINNING_CONDITION_FAIL` fault class, `POST /runs/{run_id}/beginning-conditions` Hub endpoint, `BeginningConditionGuard` SDK (with TS & Groovy parity), and field-by-field diff table in `report.html`.
- **Zero-Flag CLI Workflow:** Upward auto-discovery of `baton.config.py`, directory targets for `orch validate` and `orch run`, plus `orch init`, `orch list`, `orch --version`, and `orch sdk init <typescript|groovy>`.
- **Unified `1920x1080` Video & Interactive Replay GUI:** FFmpeg stitching across desktop Web (`1920x1080`) + mobile portrait (`9:16`, including segmented clips >180s) + concurrent split-screen, synced with HTTP traces, SQL `DB Queries`, and karaoke-style Live BDD Lyrics (`orch ui` with HTTP `206` Range streaming).
- **Cross-OS Portability & OSS Packaging:** Windows/macOS support for env projection, temp paths, PID lock checks, `.venv/Scripts`, and FFmpeg font escaping; PEP 561 `py.typed`; MIT License; GitHub Actions CI & PyPI Trusted Publishing workflows.
