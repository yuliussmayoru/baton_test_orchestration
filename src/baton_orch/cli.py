"""BatonOrch CLI (`orch` / alias `baton-orch`) — all 14 orchestration & runner commands."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def _parse_flags(argv: List[str]) -> Tuple[List[str], Dict[str, str | bool]]:
    positional: List[str] = []
    flags: Dict[str, str | bool] = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("--"):
            eq_idx = arg.find("=")
            if eq_idx > 2:
                flags[arg[2:eq_idx]] = arg[eq_idx + 1 :]
            else:
                key = arg[2:]
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    flags[key] = argv[i + 1]
                    i += 1
                else:
                    flags[key] = True
        else:
            positional.append(arg)
        i += 1
    return positional, flags


def _get_str(flags: Dict[str, str | bool], key: str) -> Optional[str]:
    v = flags.get(key)
    return v if isinstance(v, str) else None


def _require_hub_env() -> Dict[str, Optional[str]]:
    hub_url = os.environ.get("ORCH_HUB_URL")
    run_id = os.environ.get("ORCH_RUN_ID")
    if not hub_url or not run_id:
        raise RuntimeError("ORCH_HUB_URL and ORCH_RUN_ID must be set in environment")
    return {
        "hub_url": hub_url.rstrip("/"),
        "run_id": run_id,
        "stage_id": os.environ.get("ORCH_STAGE_ID") or "cli",
        "participant": os.environ.get("ORCH_PARTICIPANT") or "cli",
        "hub_token": os.environ.get("ORCH_HUB_TOKEN"),
        "adapter": os.environ.get("ORCH_ADAPTER"),
    }


def _hub_request(
    method: str,
    url: str,
    hub_token: Optional[str],
    body: Optional[Dict[str, object]] = None,
    timeout_sec: float = 30.0,
) -> Tuple[int, Dict[str, object]]:
    headers: Dict[str, str] = {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if hub_token:
        headers["Authorization"] = f"Bearer {hub_token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            parsed = {"error": raw}
        return int(err.code), parsed


def _discover_test_files(target: str | Path) -> List[Path]:
    p = Path(target).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Test file or directory not found: {p}")
    if p.is_file():
        return [p]
    # Directory: prefer tests/ subfolder if user passed workspace root containing baton.config.py
    search_dir = (p / "tests") if (p / "tests").is_dir() and (p / "baton.config.py").exists() else p
    found = sorted(
        f for f in search_dir.glob("test_*.py") if f.is_file()
    )
    if not found:
        found = sorted(
            f
            for f in search_dir.glob("*.py")
            if f.is_file() and f.name not in ("baton.config.py", "workspace.py", "contracts.py", "__init__.py")
        )
    if not found:
        found = sorted(f for f in search_dir.glob("*.yaml") if f.is_file())
    if not found:
        raise FileNotFoundError(f"No orchestration test files found in directory: {search_dir}")
    return found


def _resolve_workspace_for_cli(
    workspace_flag: Optional[str],
    target_path: Optional[str],
    profile_flag: Optional[str],
):
    from baton_orch.core.engine import LoadedWorkspace, load_workspace
    from baton_orch.core.env_projector import load_master_profile
    from baton_orch.core.schemas import AdapterManifest
    from baton_orch.dsl.flow import find_config_upward
    from baton_orch.dsl.scenario import load_python_scenario

    # 1. Explicit --workspace flag (file or directory containing baton.config.py)
    if workspace_flag:
        wf = Path(workspace_flag).resolve()
        if wf.is_dir():
            found = find_config_upward(wf)
            if found is None:
                raise FileNotFoundError(f"No baton.config.py / workspace.py / orchestrator.yaml found in {wf}")
            return load_workspace(found, profile_flag)
        return load_workspace(wf, profile_flag)

    # 2. Walk upward from target path (file or directory) to find baton.config.py
    if target_path:
        found = find_config_upward(target_path)
        if found is not None:
            return load_workspace(found, profile_flag)

    # 3. Embedded Workspace inside a standalone Python scenario file (legacy Scenario(workspace=...))
    if target_path and Path(target_path).is_file() and Path(target_path).suffix == ".py":
        compiled = load_python_scenario(target_path)
        if compiled.workspace is not None:
            py_ws = compiled.workspace
            ws_dir = py_ws.source_path.parent if py_ws.source_path else Path(target_path).resolve().parent
            ws_manifest = py_ws.to_manifest()
            raw_profile = profile_flag or ws_manifest.default_profile
            profile_path = Path(raw_profile)
            if not profile_path.is_absolute():
                cwd_candidate = profile_path.resolve()
                ws_candidate = (ws_dir / raw_profile).resolve()
                profile_path = cwd_candidate if profile_flag and cwd_candidate.exists() else ws_candidate
            master_env = load_master_profile(profile_path)
            adapters: Dict[str, AdapterManifest] = {}
            for name, loaded in py_ws.to_adapter_manifests().items():
                cwd_path = Path(loaded.cwd)
                resolved_cwd = cwd_path if cwd_path.is_absolute() else (ws_dir / cwd_path).resolve()
                adapters[name] = loaded.model_copy(update={"cwd": str(resolved_cwd)})

            return LoadedWorkspace(
                workspace_path=py_ws.source_path or Path(target_path).resolve(),
                workspace_dir=ws_dir,
                workspace=ws_manifest,
                profile_path=profile_path,
                master_env=master_env,
                adapters=adapters,
                reports_dir=(ws_dir / ws_manifest.reports_dir).resolve(),
                ledger_dir=(ws_dir / ws_manifest.ledger_dir).resolve(),
                locks_dir=(ws_dir / ws_manifest.locks_dir).resolve(),
            )

    # 4. Walk upward from CWD
    cwd_found = find_config_upward(Path.cwd())
    if cwd_found is not None:
        return load_workspace(cwd_found, profile_flag)

    raise FileNotFoundError(
        "Could not locate baton.config.py (or workspace.py / orchestrator.yaml). "
        "Pass --workspace <path> or run `orch init` to create one."
    )


def _run_init_command(positional: List[str], flags: Dict[str, str | bool]) -> None:
    from baton_orch.dsl.autodetect import detect_framework

    if flags.get("help"):
        print(
            "Usage: orch init [repo_path_1 repo_path_2 ...] [--dir <out_dir>] [--name <workspace_name>]\n"
            "Auto-detects Playwright, Appium, or Katalon repositories and scaffolds a 2-file BatonOrch workspace:\n"
            "  - baton.config.py\n"
            "  - profiles/dev.env.example\n"
            "  - tests/test_example.py"
        )
        return

    out_dir = Path(_get_str(flags, "dir") or ".").resolve()
    ws_name = _get_str(flags, "name") or out_dir.name
    connect_targets: List[str] = list(positional)
    connect_flag = _get_str(flags, "connect")
    if connect_flag:
        connect_targets.extend(p.strip() for p in connect_flag.split(",") if p.strip())

    app_entries: List[str] = []
    app_names: List[str] = []
    for raw in connect_targets:
        abs_repo = Path(raw).resolve()
        det = detect_framework(abs_repo)
        app_name = abs_repo.name.lower().replace("-", "_").replace(" ", "_")
        app_names.append(app_name)
        comment = f"# auto-detected: {det.framework}" + (" (bdd)" if det.bdd else "")
        app_entries.append(
            f'        "{app_name}": connect(\n'
            f"            {str(abs_repo)!r},  {comment}\n"
            f'            env={{"BASE_URL": env("{app_name.upper()}_BASE_URL", required=False)}},\n'
            f"        ),"
        )

    if not app_entries:
        app_names = ["web_app", "mobile_app"]
        app_entries.append(
            '        "web_app": connect("../path-to-playwright-repo", env={"BASE_URL": env("WEB_BASE_URL")}),'
        )
        app_entries.append(
            '        "mobile_app": connect("../path-to-appium-repo", env={"API_BASE_URL": env("API_BASE_URL")}),'
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "profiles").mkdir(exist_ok=True)
    (out_dir / "tests").mkdir(exist_ok=True)

    cfg_path = out_dir / "baton.config.py"
    if not cfg_path.exists():
        cfg_path.write_text(
            '"""BatonOrch Configuration — auto-detect & connect child test frameworks."""\n\n'
            "from baton_orch import Config, connect, env\n\n"
            "config = Config(\n"
            f'    name="{ws_name}",\n'
            '    profile=["./profiles/dev.env", "./profiles/dev.env.example"],\n'
            "    apps={\n"
            + "\n".join(app_entries)
            + "\n    },\n"
            ")\n",
            encoding="utf-8",
        )

    env_ex = out_dir / "profiles" / "dev.env.example"
    if not env_ex.exists():
        env_lines = [f"{n.upper()}_BASE_URL=http://localhost" for n in app_names]
        env_ex.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    sample_test = out_dir / "tests" / "test_example.py"
    if not sample_test.exists():
        first_app = app_names[0]
        second_app = app_names[1] if len(app_names) > 1 else app_names[0]
        sample_test.write_text(
            '"""Example BatonOrch Orchestration Test Case (2-file model)."""\n\n'
            "from baton_orch import flow, verify\n\n"
            'test = flow("example-e2e-flow", timeout="10m")\n\n'
            "# 1. Upstream platform (starts from login, no beginning condition)\n"
            "step1 = test.run(\n"
            f'    "{first_app}",\n'
            '    "@orch-example-step1",\n'
            '    outputs="step1_ready",\n'
            '    schema={"id": str},\n'
            ")\n\n"
            "# 2. Downstream platform (verifies upstream output before main execution)\n"
            "test.run(\n"
            f'    "{second_app}",\n'
            '    "@orch-example-step2",\n'
            "    after=step1,\n"
            '    verify_before=verify.in_session(),\n'
            ")\n",
            encoding="utf-8",
        )

    print(f"Initialized BatonOrch 2-file workspace in {out_dir}:")
    print(f"  1. Config : {cfg_path}")
    print(f"  2. Profile: {env_ex}")
    print(f"  3. Test   : {sample_test}")


def _run_sdk_command(positional: List[str], flags: Dict[str, str | bool]) -> None:
    if not positional or positional[0] in ("--help", "-h", "help") or flags.get("help"):
        print(
            "Usage: orch sdk init <typescript|groovy> [--out <target_dir>]\n"
            "Copies a zero-dependency BatonOrch client SDK template into your child test repository:\n"
            "  - typescript -> <out>/index.ts (for Playwright / Node.js)\n"
            "  - groovy     -> <out>/OrchClient.groovy (for Katalon Studio Keywords/baton_orch/)"
        )
        return
    if positional[0] != "init" or len(positional) < 2:
        raise RuntimeError("Usage: orch sdk init <typescript|groovy> [--out <target_dir>]")
    lang = positional[1].lower()
    templates_root = Path(__file__).resolve().parent / "templates" / "sdks"
    mapping = {
        "typescript": (templates_root / "typescript" / "index.ts", "index.ts"),
        "ts": (templates_root / "typescript" / "index.ts", "index.ts"),
        "groovy": (templates_root / "groovy" / "OrchClient.groovy", "OrchClient.groovy"),
        "katalon": (templates_root / "groovy" / "OrchClient.groovy", "OrchClient.groovy"),
    }
    if lang not in mapping:
        raise RuntimeError(f'Unsupported SDK language "{lang}". Choose "typescript" or "groovy".')
    src_file, out_name = mapping[lang]
    if not src_file.exists():
        raise FileNotFoundError(f"Packaged SDK template not found: {src_file}")
    out_dir = Path(_get_str(flags, "out") or ".").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    dst_file = out_dir / out_name
    dst_file.write_text(src_file.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"Copied BatonOrch {lang} SDK template to: {dst_file}")


def _run_agent_command(positional: List[str], flags: Dict[str, str | bool]) -> None:
    import secrets as _secrets

    if not positional or positional[0] in ("--help", "-h", "help") or flags.get("help"):
        print(
            "Usage:\n"
            "  orch agent init [repo_path] [--dir <dir>] [--name <agent_name>] [--app <app_id>] [--port <9501>] [--auth hmac|bearer]\n"
            "  orch agent start [--config <baton-agent.yaml>]\n\n"
            "Runs an authenticated BatonOrch Remote Runner Agent on Server A/B/C so a central\n"
            "BatonOrch Controller can trigger Playwright, Appium, or Katalon tests across servers."
        )
        return

    sub = positional[0].lower()
    if sub == "init":
        from baton_orch.dsl.autodetect import detect_framework

        out_dir = Path(_get_str(flags, "dir") or ".").resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        agent_name = _get_str(flags, "name") or out_dir.name
        port = _get_str(flags, "port") or "9501"
        auth_mode = (_get_str(flags, "auth") or "hmac").lower()
        repo_path = Path(positional[1]).resolve() if len(positional) > 1 else out_dir
        det = detect_framework(repo_path)
        app_id = _get_str(flags, "app") or repo_path.name.lower().replace("-", "_").replace(" ", "_")
        secret_val = _secrets.token_hex(24)

        cfg_path = out_dir / "baton-agent.yaml"
        if auth_mode == "bearer":
            auth_block = (
                "auth:\n"
                "  mode: bearer\n"
                "  tokens:\n"
                '    - "${BATON_AGENT_TOKEN}"\n'
            )
            env_hint = f"export BATON_AGENT_TOKEN={secret_val}"
        else:
            auth_block = (
                "auth:\n"
                "  mode: hmac\n"
                "  keys:\n"
                '    orch-ctrl: "${BATON_AGENT_SECRET}"\n'
            )
            env_hint = f"export BATON_AGENT_SECRET={secret_val}"

        cfg_path.write_text(
            f'version: "1"\n'
            f"agent_name: {json.dumps(agent_name)}\n"
            f'bind: "0.0.0.0:{port}"\n'
            f"{auth_block}"
            f"max_concurrent_jobs: 4\n"
            f"apps:\n"
            f"  {app_id}:\n"
            f"    framework: {det.framework}\n"
            f"    cwd: {json.dumps(str(repo_path))}\n"
            f"    strict_env: true\n",
            encoding="utf-8",
        )
        print(f"Created BatonOrch Remote Agent config: {cfg_path}")
        print(f"  Detected app : {app_id} (framework={det.framework}, cwd={repo_path})")
        print(f"  1. Set secret: {env_hint}")
        print(f"  2. Start     : orch agent start --config {cfg_path}")
        return

    if sub == "start":
        from baton_orch.agent import BatonAgentServer, load_agent_config

        cfg_raw = _get_str(flags, "config") or (positional[1] if len(positional) > 1 else "baton-agent.yaml")
        cfg = load_agent_config(cfg_raw)
        agent = BatonAgentServer(cfg)
        url = agent.start()
        print(
            f'BatonOrch Remote Agent "{cfg.agent_name}" listening at {url} '
            f"(auth={cfg.auth.mode}, apps={sorted(cfg.apps.keys())}). Press Ctrl+C to stop."
        )
        stop_ev = threading.Event()

        def _sig(_s, _f):
            stop_ev.set()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)
        try:
            while not stop_ev.is_set():
                stop_ev.wait(timeout=0.5)
        finally:
            agent.stop()
        return

    raise RuntimeError(f'Unknown agent subcommand "{sub}". Use `orch agent init` or `orch agent start`.')


def _print_help() -> None:
    print(
        """orch (BatonOrch CLI, alias: baton-orch) — Zero-AI Deterministic Multi-Platform Test Orchestrator (Python)
Supported First-Class Frameworks: Playwright, Appium, Katalon Studio

2-File Workflow (auto-discovers baton.config.py upward):
  orch init [repo1 repo2 ...] [--dir <dir>] [--name <name>]
  orch sdk init <typescript|groovy> [--out <dir>]
  orch list [workspace_or_dir] [--adapter <name>] [--profile <env>]
  orch validate <test_file_or_dir> [--workspace <config>] [--profile <env>] [--strict-discovery]
  orch run <test_file_or_dir> [--workspace <config>] [--profile <env>] [--headed] [--record-video] [--keep-data] [--skip-preflight] [--skip-prepare]
  orch doctor [workspace_or_dir] [--scenario <test_file>] [--workspace <config>] [--profile <env>]
  orch resume <run_id> --from <stage_id> --scenario <test_file> [--workspace <config>] [--profile <env>] [--headed] [--record-video] [--keep-data]
  orch cleanup <run_id> [--workspace <config>] [--profile <env>]
  orch ui [workspace_or_dir] [--workspace <config>] [--port 4173]
  orch scan [workspace_or_dir] [--workspace <config>] [--adapter <name>] [--profile <env>]
  orch agent init [repo_path] [--dir <dir>] [--name <agent>] [--port 9501] [--auth hmac|bearer]
  orch agent start [--config <baton-agent.yaml>]
  orch --version

Runner protocol commands (uses ORCH_HUB_URL & ORCH_RUN_ID from env):
  orch emit <event_name> --payload '<json>' [--payload-file <path>] [--step <step_id>] [--allow-overwrite]
  orch wait <event_name> [--timeout <ms>]
  orch get <event_name>
  orch trace --label <label> [--kind http|db|step|note] [--method <M>] [--url <url>] [--status <code>] [--req '<json>'] [--res '<json>'] [--db <name>] [--table <tbl>] [--op <op>] [--sql '<sql>']
  orch bdd-step --keyword <kw> --text <text> [--status passed|failed|skipped|running] [--feature <name>] [--scenario <name>] [--started <iso>] [--ended <iso>] [--duration <ms>] [--id <id>]
  orch attach <file_path> [--kind <kind>] [--label <label>] [--step <step_id>]
  orch compensate --type <resource_type> --ref <resource_ref> --cmd '<json_array>' [--cwd <dir>]"""
    )


def main(argv: Optional[List[str]] = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        _run_cli(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(str(exc), file=sys.stderr)
        sys.exit(1)


def _run_cli(args: List[str]) -> None:
    if not args or args[0] in ("--help", "-h", "help"):
        _print_help()
        return

    if args[0] in ("--version", "-V", "version"):
        from baton_orch import __version__

        print(f"baton-orch {__version__}")
        return

    cmd = args[0]
    positional, flags = _parse_flags(args[1:])

    if cmd == "init":
        _run_init_command(positional, flags)
        return

    if cmd == "sdk":
        _run_sdk_command(positional, flags)
        return

    if cmd == "agent":
        _run_agent_command(positional, flags)
        return

    if cmd == "validate":
        from baton_orch.core.engine import OrchestratorEngine

        target = positional[0] if positional else "."
        files = _discover_test_files(target)
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), str(files[0]), _get_str(flags, "profile"))
        engine = OrchestratorEngine(ws)
        all_ok = True
        for fpath in files:
            _, _, validation = engine.validate_scenario(
                fpath, strict_discovery=bool(flags.get("strict-discovery"))
            )
            prefix = f"{fpath.name}: " if len(files) > 1 else ""
            for issue in validation.issues:
                print(f"{prefix}[{issue.level.upper()}] ({issue.code}) {issue.message}")
            if not validation.valid:
                all_ok = False
                print(f"{prefix}Validation FAILED", file=sys.stderr)
            else:
                print(f"{prefix}Validation PASSED")
        if not all_ok:
            sys.exit(1)
        return

    if cmd in ("scan", "list"):
        from baton_orch.core.engine import OrchestratorEngine

        target_dir = positional[0] if positional else None
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), target_dir, _get_str(flags, "profile"))
        engine = OrchestratorEngine(ws)

        if cmd == "list":
            tests_dir = ws.workspace_dir / "tests"
            if tests_dir.is_dir():
                test_files = sorted(tests_dir.glob("test_*.py"))
                print(f"Orchestration test cases ({len(test_files)}) in {tests_dir}:")
                for tf in test_files:
                    print(f"  - {tf.name}")
                print("")

        discovered = engine.scan_adapters(_get_str(flags, "adapter"))
        if not discovered:
            print("No @orch-* test cases or Katalon Test Suites discovered.")
            return
        print(f"Discovered {len(discovered)} child framework target(s):")
        for item in discovered:
            parts = []
            if item.produces:
                parts.append(f"produces=[{','.join(item.produces)}]")
            if item.consumes:
                parts.append(f"consumes=[{','.join(item.consumes)}]")
            suffix = f" {' '.join(parts)}" if parts else ""
            print(f"  - [{item.adapter}/{item.framework}] {item.kind}:{item.ref}{suffix} ({item.file_path})")
        return

    if cmd == "doctor":
        from baton_orch.core.engine import OrchestratorEngine

        target_hint = _get_str(flags, "scenario") or (positional[0] if positional else None)
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), target_hint, _get_str(flags, "profile"))
        engine = OrchestratorEngine(ws)
        res = engine.doctor(_get_str(flags, "scenario"))
        if res["validation"] is not None:
            for issue in res["validation"].issues:
                print(f"[{issue.level.upper()}] ({issue.code}) {issue.message}")
        for p in res["preflights"]:
            tag = "PASS" if p["ok"] else "FAIL"
            print(f"[{tag}] {p['adapter']}/{p['name']} ({p['duration_ms']}ms): {p['message']}")
        sys.exit(0 if res["ok"] else 1)

    if cmd == "run":
        from baton_orch.core.engine import OrchestratorEngine, RunOptions

        if not positional:
            raise RuntimeError("Usage: orch run <test_file_or_dir> [--profile <env>]")
        files = _discover_test_files(positional[0])
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), str(files[0]), _get_str(flags, "profile"))
        engine = OrchestratorEngine(ws)
        any_failed = False
        for fpath in files:
            outcome = engine.run(
                fpath,
                RunOptions(
                    keep_data=bool(flags.get("keep-data")),
                    skip_preflight=bool(flags.get("skip-preflight")),
                    skip_prepare=bool(flags.get("skip-prepare")),
                    headed=True if flags.get("headed") else None,
                    record_video=True if flags.get("record-video") else None,
                ),
            )
            r = outcome.report
            print(f"Run {r['run_id']}: {r['status'].upper()} ({r['duration_ms']}ms) [fault={r['fault_class']}]")
            vc = r.get("video_composition")
            if vc:
                print(f"Unified Video: {vc['output_path']} ({vc['width']}x{vc['height']}, {vc['duration_sec']}s)")
            print(f"HTML Report: {outcome.html_report_path}")
            print(f"JSON Report: {outcome.json_report_path}")
            if r.get("fault_summary"):
                print(f"Fault Summary: {r['fault_summary']}", file=sys.stderr)
            if r["status"] != "passed":
                any_failed = True
        sys.exit(1 if any_failed else 0)

    if cmd == "resume":
        from baton_orch.core.engine import OrchestratorEngine, RunOptions

        from_stage = _get_str(flags, "from")
        scenario_path = _get_str(flags, "scenario")
        if not positional or not from_stage or not scenario_path:
            raise RuntimeError(
                "Usage: orch resume <run_id> --from <stage_id> --scenario <test_file> [--workspace <config>]"
            )
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), scenario_path, _get_str(flags, "profile"))
        engine = OrchestratorEngine(ws)
        outcome = engine.run(
            scenario_path,
            RunOptions(
                keep_data=bool(flags.get("keep-data")),
                skip_preflight=bool(flags.get("skip-preflight")),
                skip_prepare=bool(flags.get("skip-prepare")),
                headed=True if flags.get("headed") else None,
                record_video=True if flags.get("record-video") else None,
                resume_from_run_id=positional[0],
                resume_from_stage_id=from_stage,
            ),
        )
        r = outcome.report
        print(f"Resumed Run {r['run_id']}: {r['status'].upper()} ({r['duration_ms']}ms)")
        print(f"HTML Report: {outcome.html_report_path}")
        sys.exit(0 if r["status"] == "passed" else 1)

    if cmd == "cleanup":
        from baton_orch.core.engine import OrchestratorEngine

        if not positional:
            raise RuntimeError("Usage: orch cleanup <run_id> [--workspace <config>]")
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), None, _get_str(flags, "profile"))
        engine = OrchestratorEngine(ws)
        summary = engine.cleanup_run(positional[0])
        print(f"Cleanup {positional[0]}: {summary.succeeded}/{summary.attempted} succeeded, {summary.failed} failed")
        for err in summary.errors:
            print(f"  - {err}", file=sys.stderr)
        sys.exit(0 if summary.failed == 0 else 1)

    if cmd == "ui":
        from baton_orch.core.ui_server import start_report_ui_server

        target_hint = positional[0] if positional else None
        ws = _resolve_workspace_for_cli(_get_str(flags, "workspace"), target_hint, _get_str(flags, "profile"))
        raw_port = _get_str(flags, "port") or "4173"
        port = int(raw_port) if raw_port.isdigit() else 4173
        srv = start_report_ui_server(ws.reports_dir, port)
        print(f"BatonOrch Replay GUI running at {srv.url}")
        print(f"Serving reports from: {ws.reports_dir}")
        print("Press Ctrl+C to stop.")
        stop_ev = threading.Event()
        signal.signal(signal.SIGINT, lambda *_: stop_ev.set())
        signal.signal(signal.SIGTERM, lambda *_: stop_ev.set())
        stop_ev.wait()
        srv.close()
        return

    if cmd == "emit":
        if not positional:
            raise RuntimeError("Usage: orch emit <event> --payload <json>")
        env = _require_hub_env()
        payload_file = _get_str(flags, "payload-file")
        payload_raw = Path(payload_file).read_text(encoding="utf-8") if payload_file else (_get_str(flags, "payload") or "{}")
        status, parsed = _hub_request(
            "POST",
            f"{env['hub_url']}/runs/{env['run_id']}/events",
            env["hub_token"],
            {
                "event": positional[0],
                "payload": json.loads(payload_raw),
                "producer": env["participant"],
                "stage_id": env["stage_id"],
                "step_id": _get_str(flags, "step"),
                "allow_overwrite": bool(flags.get("allow-overwrite")),
            },
        )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(parsed.get("envelope")))
        return

    if cmd == "wait":
        if not positional:
            raise RuntimeError("Usage: orch wait <event> [--timeout <ms>]")
        env = _require_hub_env()
        timeout_ms = _get_str(flags, "timeout") or "60000"
        qs = urllib.parse.urlencode({"timeout_ms": timeout_ms, "consumer": env["participant"] or "cli"})
        enc_ev = urllib.parse.quote(positional[0], safe="")
        status, parsed = _hub_request(
            "GET",
            f"{env['hub_url']}/runs/{env['run_id']}/events/{enc_ev}/wait?{qs}",
            env["hub_token"],
            timeout_sec=(float(timeout_ms) / 1000.0) + 10.0,
        )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        envelope = parsed.get("envelope") if isinstance(parsed.get("envelope"), dict) else {}
        print(json.dumps(envelope.get("payload")))
        return

    if cmd == "get":
        if not positional:
            raise RuntimeError("Usage: orch get <event>")
        env = _require_hub_env()
        enc_ev = urllib.parse.quote(positional[0], safe="")
        status, parsed = _hub_request(
            "GET",
            f"{env['hub_url']}/runs/{env['run_id']}/events/{enc_ev}",
            env["hub_token"],
        )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        envelope = parsed.get("envelope") if isinstance(parsed.get("envelope"), dict) else {}
        print(json.dumps(envelope.get("payload")))
        return

    if cmd == "trace":
        label = _get_str(flags, "label")
        if not label:
            raise RuntimeError("Usage: orch trace --label <label> [--kind http|db|step|note]")
        env = _require_hub_env()
        req_raw = _get_str(flags, "req")
        res_raw = _get_str(flags, "res")
        st_raw = _get_str(flags, "status")
        dur_raw = _get_str(flags, "duration")
        body: Dict[str, object] = {
            "stage_id": env["stage_id"],
            "participant": env["participant"],
            "kind": _get_str(flags, "kind") or "http",
            "label": label,
            "method": _get_str(flags, "method"),
            "url": _get_str(flags, "url"),
            "status_code": int(st_raw) if st_raw else None,
            "duration_ms": int(dur_raw) if dur_raw else None,
            "request": json.loads(req_raw) if req_raw else None,
            "response": json.loads(res_raw) if res_raw else None,
            "db_name": _get_str(flags, "db"),
            "db_table": _get_str(flags, "table"),
            "db_operation": _get_str(flags, "op"),
            "sql": _get_str(flags, "sql"),
        }
        status, parsed = _hub_request(
            "POST", f"{env['hub_url']}/runs/{env['run_id']}/traces", env["hub_token"], body
        )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(parsed.get("trace")))
        return

    if cmd == "bdd-step":
        text = _get_str(flags, "text")
        if not text:
            raise RuntimeError("Usage: orch bdd-step --keyword <kw> --text <text>")
        env = _require_hub_env()
        dur_raw = _get_str(flags, "duration")
        body = {
            "id": _get_str(flags, "id"),
            "stage_id": env["stage_id"],
            "participant": env["participant"],
            "feature_name": _get_str(flags, "feature") or "",
            "scenario_name": _get_str(flags, "scenario") or "",
            "keyword": _get_str(flags, "keyword") or "STEP",
            "text": text,
            "status": _get_str(flags, "status") or "passed",
            "started_at": _get_str(flags, "started"),
            "ended_at": _get_str(flags, "ended"),
            "duration_ms": int(dur_raw) if dur_raw else None,
            "error": _get_str(flags, "error"),
        }
        status, parsed = _hub_request(
            "POST", f"{env['hub_url']}/runs/{env['run_id']}/bdd-steps", env["hub_token"], body
        )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(parsed.get("step")))
        return

    if cmd == "attach":
        if not positional:
            raise RuntimeError("Usage: orch attach <file_path> [--kind <kind>] [--label <label>]")
        env = _require_hub_env()
        file_p = Path(positional[0]).resolve()
        kind = _get_str(flags, "kind") or "file"
        label = _get_str(flags, "label") or file_p.name
        step_id = _get_str(flags, "step")
        hub_host = urllib.parse.urlsplit(str(env["hub_url"])).hostname or ""
        use_upload = os.environ.get("ORCH_REMOTE_MODE") == "1" or hub_host not in ("127.0.0.1", "localhost", "::1")
        if use_upload:
            if not file_p.exists():
                raise FileNotFoundError(f"Artifact file not found: {file_p}")
            raw_bytes = file_p.read_bytes()
            headers: Dict[str, str] = {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(raw_bytes)),
                "X-Orch-Filename": urllib.parse.quote(file_p.name, safe=""),
                "X-Orch-Kind": urllib.parse.quote(kind, safe=""),
                "X-Orch-Label": urllib.parse.quote(label, safe=""),
                "X-Orch-Participant": urllib.parse.quote(str(env["participant"] or "cli"), safe=""),
                "X-Orch-Stage-Id": urllib.parse.quote(str(env["stage_id"] or "cli"), safe=""),
            }
            if step_id:
                headers["X-Orch-Step-Id"] = urllib.parse.quote(step_id, safe="")
            if env["hub_token"]:
                headers["Authorization"] = f"Bearer {env['hub_token']}"
            req = urllib.request.Request(
                f"{env['hub_url']}/runs/{env['run_id']}/artifacts/upload",
                data=raw_bytes,
                method="POST",
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=120.0) as resp:
                    status, parsed = int(resp.status), json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                raw = err.read().decode("utf-8", errors="replace")
                status, parsed = int(err.code), {"error": raw}
        else:
            status, parsed = _hub_request(
                "POST",
                f"{env['hub_url']}/runs/{env['run_id']}/artifacts",
                env["hub_token"],
                {
                    "file_path": positional[0],
                    "kind": kind,
                    "label": label,
                    "participant": env["participant"],
                    "stage_id": env["stage_id"],
                    "step_id": step_id,
                },
            )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(parsed.get("artifact")))
        return

    if cmd == "compensate":
        rtype = _get_str(flags, "type")
        rref = _get_str(flags, "ref")
        cmd_raw = _get_str(flags, "cmd")
        if not rtype or not rref or not cmd_raw:
            raise RuntimeError("Usage: orch compensate --type <type> --ref <ref> --cmd <json_array>")
        env = _require_hub_env()
        status, parsed = _hub_request(
            "POST",
            f"{env['hub_url']}/runs/{env['run_id']}/compensations",
            env["hub_token"],
            {
                "stage_id": env["stage_id"],
                "participant": env["participant"],
                "adapter": env["adapter"],
                "resource_type": rtype,
                "resource_ref": rref,
                "command": json.loads(cmd_raw),
                "cwd": _get_str(flags, "cwd") or os.getcwd(),
            },
        )
        if status >= 400:
            print(json.dumps(parsed), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(parsed))
        return

    print(f"Unknown command: {cmd}", file=sys.stderr)
    _print_help()
    sys.exit(1)


if __name__ == "__main__":
    main()
