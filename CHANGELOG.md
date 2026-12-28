# Changelog

All notable changes to **BatonOrch** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-28

### Added
- **2-File Direct Python API:** `Config`, `connect()` (deterministic auto-detection for Playwright, Appium Behave/pytest, and Katalon Studio), `env.prefix()` with automatic secret detection, `flow()`, `test.run()`, `test.parallel()`, `step()`, `verify`, and `record()`.
- **Beginning Condition Gate (Hoare Triple):** First-class `BeginningCondition` (`pre_stage`, `in_session`, `both`), deterministic `BEGINNING_CONDITION_FAIL` fault class, `POST /runs/{run_id}/beginning-conditions` Hub endpoint, `BeginningConditionGuard` SDK (with TS & Groovy parity), and field-by-field diff table in `report.html`.
- **Zero-Flag CLI Workflow:** Upward auto-discovery of `baton.config.py`, directory targets for `orch validate` and `orch run`, plus `orch init`, `orch list`, `orch --version`, and `orch sdk init <typescript|groovy>`.
- **Unified `1920x1080` Video & Interactive Replay GUI:** FFmpeg stitching across desktop Web (`1920x1080`) + mobile portrait (`9:16`, including segmented clips >180s) + concurrent split-screen, synced with HTTP traces, SQL `DB Queries`, and karaoke-style Live BDD Lyrics (`orch ui` with HTTP `206` Range streaming).
- **Cross-OS Portability & OSS Packaging:** Windows/macOS support for env projection, temp paths, PID lock checks, `.venv/Scripts`, and FFmpeg font escaping; PEP 561 `py.typed`; MIT License; GitHub Actions CI & PyPI Trusted Publishing workflows.
