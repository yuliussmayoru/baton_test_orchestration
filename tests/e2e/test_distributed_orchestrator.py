"""Multi-server distributed E2E tests: Server A (Playwright A) -> Server B (Appium A) -> Server C (Playwright B)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from baton_orch.agent import AgentAppConfig, AgentAuthConfig, AgentConfig, BatonAgentServer
from baton_orch.core import (
    OrchestratorEngine,
    is_ffmpeg_available,
    load_workspace,
    probe_video_dimensions,
    run_process_in_group,
)

ROOT = Path(__file__).resolve().parents[2]


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _make_clip(out_path: Path, size: str, color: str, duration: float = 0.8) -> None:
    res = run_process_in_group(
        command=[
            "ffmpeg",
            "-y",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={size}:d={duration}:r=30",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            str(out_path),
        ],
        cwd=out_path.parent,
        env=dict(os.environ),
        timeout_ms=30000,
    )
    assert res.exit_code == 0, f"ffmpeg failed: {res.stderr}"


def test_distributed_3_servers_playwright_a_appium_a_playwright_b_with_video_bc_and_lifo_saga():
    assert is_ffmpeg_available(), "ffmpeg required for multi-server unified video test"

    base = _tmp_dir("orch-dist-3srv-")
    cleanup_log = base / "distributed_cleanup.log"

    # Separate directories simulating 3 physically distinct servers
    srv_a_dir = base / "server_a_playwright_a"
    srv_b_dir = base / "server_b_appium_a"
    srv_c_dir = base / "server_c_playwright_b"
    ctrl_dir = base / "controller"
    for d in (srv_a_dir, srv_b_dir, srv_c_dir, ctrl_dir / "profiles", ctrl_dir / "tests"):
        d.mkdir(parents=True, exist_ok=True)

    # Pre-generate 3 video clips on Server A (16:9), Server B (9:16 portrait), Server C (16:9)
    clip_a = srv_a_dir / "pw_a.mp4"
    clip_b = srv_b_dir / "appium_b.mp4"
    clip_c = srv_c_dir / "pw_c.mp4"
    _make_clip(clip_a, "1920x1080", "0x1d4ed8", 0.8)
    _make_clip(clip_b, "360x640", "0x15803d", 0.8)
    _make_clip(clip_c, "1920x1080", "0x9333ea", 0.8)

    # Marker file on Server B for remote preflight verification
    (srv_b_dir / "app_build.flag").write_text("ready", encoding="utf-8")

    # Add a .feature file on Server A to verify remote `orch scan` discovery!
    (srv_a_dir / "flows").mkdir()
    (srv_a_dir / "flows" / "dispatch.feature").write_text(
        "@orch @orch-srvA-dispatch @orch-produces:order_created\n"
        "Scenario: Dispatch from Server A\n"
        "  Given admin logged in\n",
        encoding="utf-8",
    )

    # Cleanup helper script placed on each server
    cleanup_script = (
        "import os, pathlib, sys\n"
        "assert os.environ.get('DB_PASS'), 'Reprojected secret DB_PASS missing on remote cleanup!'\n"
        "with pathlib.Path(sys.argv[1]).open('a', encoding='utf-8') as fh:\n"
        "    fh.write(sys.argv[2] + '\\n')\n"
    )
    for d in (srv_a_dir, srv_b_dir, srv_c_dir):
        (d / "cleanup_remote.py").write_text(cleanup_script, encoding="utf-8")

    # Server A runner (Playwright A)
    (srv_a_dir / "run_pw_a.py").write_text(
        "import os, sys\n"
        "from baton_orch.sdk import OrchClient\n"
        "assert os.environ.get('ORCH_REMOTE_MODE') == '1'\n"
        "assert os.environ.get('BASE_URL') == 'https://portal-a.demo.local'\n"
        "c = OrchClient.from_env()\n"
        "print('Server A secret leak test:', os.environ.get('DB_PASS'))\n"
        f"c.register_compensation('order', 'ORD-A1', [sys.executable, 'cleanup_remote.py', {str(cleanup_log)!r}, 'server_a:ORD-A1'])\n"
        "c.bdd_step(keyword='When', text='Server A Playwright creates order', status='passed', duration_ms=400)\n"
        f"c.attach({str(clip_a)!r}, kind='video', label='Server A Playwright')\n"
        "c.emit('order_created', {'order_no': 'ORD-DIST-01', 'serials': ['SN-101', 'SN-102']})\n",
        encoding="utf-8",
    )

    # Server B Beginning Condition verifier (runs on Server B BEFORE Appium A starts!)
    (srv_b_dir / "verify_bc_b.py").write_text(
        "import os\n"
        "from baton_orch.sdk import OrchClient\n"
        "assert os.environ.get('ORCH_REMOTE_MODE') == '1'\n"
        "c = OrchClient.from_env()\n"
        "g = c.begin_condition('order_created', mode='pre_stage')\n"
        "g.equals('order_no', g.payload['order_no'], 'ORD-DIST-01')\n"
        "g.set_equals('serials', g.payload['serials'], ['SN-102', 'SN-101'])\n"
        "g.verify_or_raise()\n",
        encoding="utf-8",
    )

    # Server B runner (Appium A)
    (srv_b_dir / "run_appium_b.py").write_text(
        "import os, sys\n"
        "from baton_orch.sdk import OrchClient\n"
        "assert os.environ.get('ORCH_REMOTE_MODE') == '1'\n"
        "c = OrchClient.from_env()\n"
        "order = c.get('order_created')\n"
        f"c.register_compensation('pod', order['order_no'], [sys.executable, 'cleanup_remote.py', {str(cleanup_log)!r}, 'server_b:' + order['order_no']])\n"
        "c.trace_db('fleet_db', 'SELECT * FROM deliveries WHERE order_no = %s', row_count=1)\n"
        f"c.attach({str(clip_b)!r}, kind='video', label='Server B Appium Android')\n"
        "c.emit('pod_synced', {'order_no': order['order_no'], 'delivered_serials': order['serials']})\n",
        encoding="utf-8",
    )

    # Server C runner (Playwright B)
    (srv_c_dir / "run_pw_c.py").write_text(
        "import os, sys\n"
        "from baton_orch.sdk import OrchClient\n"
        "assert os.environ.get('ORCH_REMOTE_MODE') == '1'\n"
        "assert os.environ.get('BASE_URL') == 'https://portal-c.demo.local'\n"
        "c = OrchClient.from_env()\n"
        "order = c.get('order_created')\n"
        "pod = c.get('pod_synced')\n"
        "assert pod['order_no'] == order['order_no']\n"
        f"c.register_compensation('pos_receipt', pod['order_no'], [sys.executable, 'cleanup_remote.py', {str(cleanup_log)!r}, 'server_c:' + pod['order_no']])\n"
        f"c.attach({str(clip_c)!r}, kind='video', label='Server C Playwright B')\n"
        "c.emit('pos_verified', {'order_no': pod['order_no'], 'status': 'PASSED'})\n",
        encoding="utf-8",
    )

    # Boot 3 real BatonAgentServer HTTP instances (Server A HMAC, Server B HMAC, Server C Bearer)
    agent_a = BatonAgentServer(
        AgentConfig(
            agent_name="server-a",
            bind="127.0.0.1:0",
            auth=AgentAuthConfig(mode="hmac", keys={"ctrl": "SECRET_SERVER_A_HMAC"}),
            apps={
                "playwright_a": AgentAppConfig(
                    cwd=str(srv_a_dir),
                    framework="playwright",
                    invoke_command=[sys.executable, "run_pw_a.py"],
                )
            },
        )
    )
    agent_b = BatonAgentServer(
        AgentConfig(
            agent_name="server-b",
            bind="127.0.0.1:0",
            auth=AgentAuthConfig(mode="hmac", keys={"ctrl": "SECRET_SERVER_B_HMAC"}),
            apps={
                "appium_a": AgentAppConfig(
                    cwd=str(srv_b_dir),
                    framework="appium",
                    invoke_command=[sys.executable, "run_appium_b.py"],
                )
            },
        )
    )
    agent_c = BatonAgentServer(
        AgentConfig(
            agent_name="server-c",
            bind="127.0.0.1:0",
            auth=AgentAuthConfig(mode="bearer", tokens=["TOKEN_SERVER_C_BEARER"]),
            apps={
                "playwright_b": AgentAppConfig(
                    cwd=str(srv_c_dir),
                    framework="playwright",
                    invoke_command=[sys.executable, "run_pw_c.py"],
                )
            },
        )
    )

    url_a = agent_a.start()
    url_b = agent_b.start()
    url_c = agent_c.start()

    try:
        (ctrl_dir / "profiles" / "dev.env").write_text(
            f"SERVER_A_URL={url_a}\n"
            f"SERVER_B_URL={url_b}\n"
            f"SERVER_C_URL={url_c}\n"
            "SERVER_A_SECRET=SECRET_SERVER_A_HMAC\n"
            "SERVER_B_SECRET=SECRET_SERVER_B_HMAC\n"
            "SERVER_C_TOKEN=TOKEN_SERVER_C_BEARER\n"
            "APP_A_URL=https://portal-a.demo.local\n"
            "APP_C_URL=https://portal-c.demo.local\n"
            "SHARED_DB_PASS=UltraSecretCrossServerPw_77\n",
            encoding="utf-8",
        )

        (ctrl_dir / "baton.config.py").write_text(
            "from baton_orch import Config, auth, connect, env, hub\n\n"
            "config = Config(\n"
            "    name='distributed-3-servers',\n"
            "    profile='./profiles/dev.env',\n"
            "    hub=hub(bind='127.0.0.1:0', advertise_url='http://127.0.0.1:{port}'),\n"
            "    apps={\n"
            "        'playwright_a': connect(\n"
            "            remote=env('SERVER_A_URL'),\n"
            "            app='playwright_a',\n"
            "            auth=auth.hmac(key_id='ctrl', secret=env('SERVER_A_SECRET', secret=True)),\n"
            "            framework='playwright',\n"
            "            env={'BASE_URL': env('APP_A_URL'), 'DB_PASS': env('SHARED_DB_PASS', secret=True)},\n"
            "        ),\n"
            "        'appium_a': connect(\n"
            "            remote=env('SERVER_B_URL'),\n"
            "            app='appium_a',\n"
            "            auth=auth.hmac(key_id='ctrl', secret=env('SERVER_B_SECRET', secret=True)),\n"
            "            framework='appium',\n"
            "            require_files=['./app_build.flag'],\n"
            "            env={'DB_PASS': env('SHARED_DB_PASS', secret=True)},\n"
            "        ),\n"
            "        'playwright_b': connect(\n"
            "            remote=env('SERVER_C_URL'),\n"
            "            app='playwright_b',\n"
            "            auth=auth.bearer(env('SERVER_C_TOKEN', secret=True)),\n"
            "            framework='playwright',\n"
            "            env={'BASE_URL': env('APP_C_URL'), 'DB_PASS': env('SHARED_DB_PASS', secret=True)},\n"
            "        ),\n"
            "    },\n"
            ")\n",
            encoding="utf-8",
        )

        test_file = ctrl_dir / "tests" / "test_cross_server.py"
        test_file.write_text(
            "from baton_orch import flow, record, verify\n\n"
            "test = flow('server-a-to-b-to-c', timeout='2m', video=record(enabled=True, transition_card_ms=500))\n\n"
            "s1 = test.run(\n"
            "    'playwright_a',\n"
            "    outputs='order_created',\n"
            "    schema={'order_no': str, 'serials': list[str]},\n"
            ")\n"
            "s2 = test.run(\n"
            "    'appium_a',\n"
            "    after=s1,\n"
            f"    verify_before=verify.command([{sys.executable!r}, 'verify_bc_b.py']),\n"
            "    outputs='pod_synced',\n"
            "    schema={'order_no': str, 'delivered_serials': list[str]},\n"
            ")\n"
            "test.run(\n"
            "    'playwright_b',\n"
            "    after=[s1, s2],\n"
            "    outputs='pos_verified',\n"
            "    schema={'order_no': str, 'status': 'PASSED'},\n"
            ")\n",
            encoding="utf-8",
        )

        # 1. Verify remote scan discovers @orch-srvA-dispatch from Server A!
        ws = load_workspace(ctrl_dir / "baton.config.py")
        engine = OrchestratorEngine(ws)
        discovered = engine.scan_adapters()
        assert any(c.ref == "@orch-srvA-dispatch" and c.adapter == "playwright_a" for c in discovered)

        # 2. Run the full 3-server E2E scenario via CLI (zero --workspace flag!)
        proc = subprocess.run(
            [sys.executable, "-m", "baton_orch.cli", "run", str(test_file)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "PASSED" in proc.stdout

        # 3. Inspect generated report.json, unified-run.mp4, secrets redaction, and LIFO Saga order!
        run_dirs = sorted((ctrl_dir / "reports").glob("run_*"))
        assert len(run_dirs) == 1
        report_json_text = (run_dirs[0] / "report.json").read_text(encoding="utf-8")
        report = json.loads(report_json_text)
        assert report["status"] == "passed"
        assert len(report["events"]) == 3
        assert len(report["beginning_conditions"]) == 1
        assert report["beginning_conditions"][0]["passed"] is True
        assert len(report["artifacts"]) == 3

        # Unified 1920x1080 video stitched from Server A + Server B + Server C!
        vc = report["video_composition"]
        assert vc is not None
        assert len(vc["chapters"]) == 3
        assert probe_video_dimensions(vc["output_path"]) == (1920, 1080)

        # LIFO Saga executed remotely in exact order: server_c -> server_b -> server_a!
        cleanup_lines = [ln.strip() for ln in cleanup_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert cleanup_lines == [
            "server_c:ORD-DIST-01",
            "server_b:ORD-DIST-01",
            "server_a:ORD-A1",
        ]

        # Secrets MUST be scrubbed from report JSON & ledger!
        assert "UltraSecretCrossServerPw_77" not in report_json_text
        assert "SECRET_SERVER_A_HMAC" not in report_json_text
        assert "TOKEN_SERVER_C_BEARER" not in report_json_text
    finally:
        agent_a.stop()
        agent_b.stop()
        agent_c.stop()


def test_distributed_concurrent_early_abort_and_remote_cancel():
    base = _tmp_dir("orch-dist-cancel-")
    srv_a = base / "srv_a"
    srv_b = base / "srv_b"
    ctrl = base / "ctrl"
    for d in (srv_a, srv_b, ctrl / "profiles", ctrl / "tests"):
        d.mkdir(parents=True, exist_ok=True)

    (srv_a / "crash.py").write_text("import sys; print('boom', file=sys.stderr); sys.exit(2)\n", encoding="utf-8")
    (srv_b / "waiter.py").write_text(
        "from baton_orch.sdk import OrchClient\n"
        "OrchClient.from_env().wait('never_emitted', timeout_ms=25000)\n",
        encoding="utf-8",
    )
    (srv_b / "sleeper.py").write_text("import time; time.sleep(60)\n", encoding="utf-8")

    ag_a = BatonAgentServer(
        AgentConfig(
            agent_name="srv-a",
            bind="127.0.0.1:0",
            auth=AgentAuthConfig(mode="bearer", tokens=["TOK_A"]),
            apps={"a": AgentAppConfig(cwd=str(srv_a), framework="custom", invoke_command=[sys.executable, "crash.py"])},
        )
    )
    ag_b = BatonAgentServer(
        AgentConfig(
            agent_name="srv-b",
            bind="127.0.0.1:0",
            auth=AgentAuthConfig(mode="bearer", tokens=["TOK_B"]),
            apps={
                "b": AgentAppConfig(cwd=str(srv_b), framework="custom", invoke_command=[sys.executable, "waiter.py"]),
                "b_sleep": AgentAppConfig(cwd=str(srv_b), framework="custom", invoke_command=[sys.executable, "sleeper.py"]),
            },
        )
    )
    ua = ag_a.start()
    ub = ag_b.start()
    try:
        (ctrl / "profiles" / "dev.env").write_text(f"UA={ua}\nUB={ub}\nTA=TOK_A\nTB=TOK_B\n", encoding="utf-8")
        (ctrl / "baton.config.py").write_text(
            "from baton_orch import Config, auth, connect, env, hub\n"
            "config = Config(\n"
            "    name='dist-cancel',\n"
            "    profile='./profiles/dev.env',\n"
            "    hub=hub(bind='127.0.0.1:0', advertise_url='http://127.0.0.1:{port}'),\n"
            "    apps={\n"
            "        'a': connect(remote=env('UA'), app='a', auth=auth.bearer(env('TA', secret=True))),\n"
            "        'b': connect(remote=env('UB'), app='b', auth=auth.bearer(env('TB', secret=True))),\n"
            "        'b_sleep': connect(remote=env('UB'), app='b_sleep', auth=auth.bearer(env('TB', secret=True))),\n"
            "    },\n"
            ")\n",
            encoding="utf-8",
        )
        tfile = ctrl / "tests" / "test_race.py"
        tfile.write_text(
            "from baton_orch import flow, step\n"
            "test = flow('dist-crash-race', timeout='1m')\n"
            "test.parallel(\n"
            "    step('a', outputs='never_emitted'),\n"
            "    step('b', consumes='never_emitted'),\n"
            "    timeout='25s',\n"
            ")\n",
            encoding="utf-8",
        )
        ws = load_workspace(ctrl / "baton.config.py")
        engine = OrchestratorEngine(ws)
        t0 = time.monotonic()
        outcome = engine.run(tfile)
        elapsed = time.monotonic() - t0
        assert outcome.report["status"] == "failed"
        assert elapsed < 12.0, f"Expected remote early abort < 12s (barrier 25s), took {elapsed:.2f}s"

        # Also directly verify remote cancel endpoint kills a 60s sleeping job quickly!
        transport = engine._get_transport(ws.adapters["b_sleep"])
        abort_ev = threading.Event()
        threading.Timer(0.5, abort_ev.set).start()
        t_c0 = time.monotonic()
        res_cancel = transport.run_job(
            action="invoke",
            args=[],
            env={},
            timeout_ms=30000,
            abort_event=abort_ev,
        )
        cancel_elapsed = time.monotonic() - t_c0
        assert res_cancel.aborted is True
        assert cancel_elapsed < 6.0, f"Expected remote cancel < 6s, took {cancel_elapsed:.2f}s"
    finally:
        ag_a.stop()
        ag_b.stop()
