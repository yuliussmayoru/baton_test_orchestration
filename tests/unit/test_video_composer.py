"""Unit tests for VideoComposer (1920x1080 FFmpeg), Hub /traces + /bdd-steps, and UI HTTP 206."""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from baton_orch.core import (
    ContractValidator,
    OrchestratorHubServer,
    RunLedger,
    SecretRedactor,
    compose_unified_video,
    is_ffmpeg_available,
    probe_video_dimensions,
    probe_video_duration,
    run_process_in_group,
    start_report_ui_server,
    write_run_reports,
)


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _gen_clip(out_path: Path, size: str, color: str, duration_sec: float) -> None:
    safe_color = "0x" + color[1:] if color.startswith("#") else color
    res = run_process_in_group(
        command=[
            "ffmpeg", "-y", "-nostdin", "-f", "lavfi",
            "-i", f"color=c={safe_color}:s={size}:d={duration_sec}:r=30",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            str(out_path),
        ],
        cwd=out_path.parent,
        env=dict(os.environ),
        timeout_ms=30000,
    )
    assert res.exit_code == 0, f"ffmpeg clip failed: {res.stderr}"


def test_video_composer_stitches_mixed_ratios_and_maps_bdd_db_offsets():
    assert is_ffmpeg_available(), "ffmpeg must be installed on host"
    d = _tmp_dir("orch-vid-py-")
    web_clip = d / "web.mp4"
    mob_clip = d / "mob.mp4"
    _gen_clip(web_clip, "1920x1080", "#1d4ed8", 1.5)
    _gen_clip(mob_clip, "360x640", "#15803d", 1.5)

    stages = [
        {
            "id": "s1_web", "mode": "sequential", "status": "passed", "duration_ms": 10000,
            "started_at": "2026-12-25T01:00:00.000Z", "ended_at": "2026-12-25T01:00:10.000Z", "fault_class": "NONE",
            "participants": [{"id": "s1_web", "stage_id": "s1_web", "adapter": "web_admin", "status": "passed", "exit_code": 0, "signal": None, "duration_ms": 10000, "started_at": "2026-12-25T01:00:00.000Z", "ended_at": "2026-12-25T01:00:10.000Z", "fault_class": "NONE"}],
        },
        {
            "id": "s2_mob", "mode": "sequential", "status": "passed", "duration_ms": 10000,
            "started_at": "2026-12-25T01:00:10.000Z", "ended_at": "2026-12-25T01:00:20.000Z", "fault_class": "NONE",
            "participants": [{"id": "s2_mob", "stage_id": "s2_mob", "adapter": "mobile_driver", "status": "passed", "exit_code": 0, "signal": None, "duration_ms": 10000, "started_at": "2026-12-25T01:00:10.000Z", "ended_at": "2026-12-25T01:00:20.000Z", "fault_class": "NONE"}],
        },
    ]
    artifacts = [
        {"id": "a1", "run_id": "r1", "stage_id": "s1_web", "participant": "s1_web", "kind": "video", "label": "Web", "original_path": str(web_clip), "stored_path": str(web_clip), "size_bytes": web_clip.stat().st_size, "timestamp": "2026-12-25T01:00:09.000Z"},
        {"id": "a2", "run_id": "r1", "stage_id": "s2_mob", "participant": "s2_mob", "kind": "video", "label": "Android", "original_path": str(mob_clip), "stored_path": str(mob_clip), "size_bytes": mob_clip.stat().st_size, "timestamp": "2026-12-25T01:00:19.000Z"},
    ]
    events: list[dict[str, Any]] = [{"run_id": "r1", "event": "sj_ready", "schema_version": "1.0", "producer": "s1_web", "stage_id": "s1_web", "timestamp": "2026-12-25T01:00:05.000Z", "payload": {"sj_number": "SJ-1"}}]
    traces: list[dict[str, Any]] = [
        {"id": "tr_1", "run_id": "r1", "stage_id": "s2_mob", "participant": "s2_mob", "timestamp": "2026-12-25T01:00:15.000Z", "kind": "http", "label": "POST /api/retur", "method": "POST", "status_code": 200},
        {"id": "tr_db", "run_id": "r1", "stage_id": "s2_mob", "participant": "s2_mob", "timestamp": "2026-12-25T01:00:16.000Z", "kind": "db", "label": "SELECT main_db.items", "db_name": "main_db", "db_table": "items", "db_operation": "SELECT", "sql": "SELECT * FROM items", "row_count": 1, "response": {"rows": [{"id": "SN-1"}]}},
    ]
    bdd_steps: list[dict[str, Any]] = [
        {"id": "bdd_1", "run_id": "r1", "stage_id": "s2_mob", "participant": "s2_mob", "feature_name": "F", "scenario_name": "S", "keyword": "Ketika", "text": "driver scan SN", "status": "passed", "started_at": "2026-12-25T01:00:14.000Z", "ended_at": "2026-12-25T01:00:17.000Z", "duration_ms": 3000}
    ]

    res = compose_unified_video(
        report_dir=d, stages=stages, artifacts=artifacts, events=events, traces=traces, bdd_steps=bdd_steps,
        adapter_frameworks={"web_admin": "playwright", "mobile_driver": "appium"},
        resolution="1920x1080", fps=30, transition_card_ms=1000, show_overlay=True,
    )
    assert res.composition is not None, res.skipped_reason
    assert res.composition["width"] == 1920
    assert res.composition["height"] == 1080
    assert len(res.composition["chapters"]) == 2
    assert probe_video_dimensions(res.composition["output_path"]) == (1920, 1080)
    assert probe_video_duration(res.composition["output_path"]) >= 4.5
    assert bdd_steps[0]["video_end_sec"] > bdd_steps[0]["video_start_sec"]
    assert traces[0]["video_offset_sec"] > res.composition["chapters"][1]["start_sec"]

    paths = write_run_reports(
        d / "run_r1",
        {
            "run_id": "r1", "scenario_name": "vid-test", "scenario_path": str(d), "workspace_path": str(d),
            "profile_path": str(d), "status": "passed", "fault_class": "NONE",
            "started_at": "2026-12-25T01:00:00.000Z", "ended_at": "2026-12-25T01:00:20.000Z", "duration_ms": 20000,
            "preflight": [], "stages": stages, "events": events, "traces": traces, "bdd_steps": bdd_steps,
            "artifacts": artifacts, "compensations": [], "video_composition": res.composition, "timeline": [],
        },
        SecretRedactor(),
    )
    html = paths["html_path"].read_text(encoding="utf-8")
    assert "unified-run.mp4" in html
    assert "Live BDD Lyrics" in html
    assert "DB Queries (1)" in html
    assert "driver scan SN" in html
    assert "SELECT main_db.items" in html


def test_video_composer_concurrent_split_screen_and_empty_skip():
    d = _tmp_dir("orch-vid-split-")
    assert compose_unified_video(report_dir=d, stages=[], artifacts=[], events=[], traces=[]).composition is None
    left, right = d / "l.mp4", d / "r.mp4"
    _gen_clip(left, "1920x1080", "#0284c7", 1.0)
    _gen_clip(right, "360x640", "#9333ea", 1.0)

    res = compose_unified_video(
        report_dir=d,
        stages=[{"id": "cs", "mode": "concurrent", "status": "passed", "duration_ms": 5000, "participants": [{"id": "pw", "adapter": "web_admin"}, {"id": "ap", "adapter": "mobile_driver"}]}],
        artifacts=[
            {"id": "a1", "stage_id": "cs", "participant": "pw", "kind": "video", "label": "Web", "stored_path": str(left)},
            {"id": "a2", "stage_id": "cs", "participant": "ap", "kind": "video", "label": "Mob", "stored_path": str(right)},
        ],
        events=[], traces=[], resolution="1920x1080", transition_card_ms=0,
    )
    assert res.composition is not None, res.skipped_reason
    assert res.composition["chapters"][0]["mode"] == "concurrent"
    assert probe_video_dimensions(res.composition["output_path"]) == (1920, 1080)


def test_video_composer_merges_segmented_clips_for_same_participant():
    d = _tmp_dir("orch-vid-segs-")
    seg1, seg2 = d / "seg1.mp4", d / "seg2.mp4"
    _gen_clip(seg1, "360x640", "#15803d", 1.2)
    _gen_clip(seg2, "360x640", "#0f766e", 1.2)

    stages = [
        {
            "id": "s_mob",
            "mode": "sequential",
            "status": "passed",
            "duration_ms": 20000,
            "started_at": "2026-12-25T01:00:00.000Z",
            "ended_at": "2026-12-25T01:00:20.000Z",
            "participants": [
                {
                    "id": "s_mob",
                    "adapter": "mobile_driver",
                    "started_at": "2026-12-25T01:00:00.000Z",
                    "ended_at": "2026-12-25T01:00:20.000Z",
                }
            ],
        }
    ]
    artifacts = [
        {"id": "a1", "stage_id": "s_mob", "participant": "s_mob", "kind": "video", "label": "Android (part 1/2)", "stored_path": str(seg1)},
        {"id": "a2", "stage_id": "s_mob", "participant": "s_mob", "kind": "video", "label": "Android (part 2/2)", "stored_path": str(seg2)},
    ]
    traces: list[dict[str, Any]] = [
        {"id": "t_late", "stage_id": "s_mob", "participant": "s_mob", "timestamp": "2026-12-25T01:00:18.000Z", "kind": "step", "label": "KM Akhir"},
    ]

    res = compose_unified_video(
        report_dir=d,
        stages=stages,
        artifacts=artifacts,
        events=[],
        traces=traces,
        adapter_frameworks={"mobile_driver": "appium"},
        resolution="1920x1080",
        fps=30,
        transition_card_ms=1000,
    )
    assert res.composition is not None, res.skipped_reason
    # Two segments from the same participant merge into ONE chapter with combined duration
    assert len(res.composition["chapters"]) == 1
    ch = res.composition["chapters"][0]
    assert ch["duration_sec"] >= 2.2
    assert "2 segments" in ch["label"]
    # Late trace maps into the second segment portion of the single chapter
    assert traces[0]["video_offset_sec"] > ch["start_sec"] + 1.5
    assert probe_video_dimensions(res.composition["output_path"]) == (1920, 1080)


def test_video_composer_works_without_drawtext_filter(monkeypatch):
    import baton_orch.core.video_composer as vc

    monkeypatch.setattr(vc, "_ffmpeg_supports_drawtext", lambda *_a, **_kw: False)
    d = _tmp_dir("orch-vid-nodraw-")
    clip = d / "web.mp4"
    _gen_clip(clip, "1920x1080", "#1d4ed8", 1.0)
    res = compose_unified_video(
        report_dir=d,
        stages=[{"id": "s1", "mode": "sequential", "status": "passed", "duration_ms": 5000, "participants": [{"id": "s1", "adapter": "web"}]}],
        artifacts=[{"id": "a1", "stage_id": "s1", "participant": "s1", "kind": "video", "label": "Web", "stored_path": str(clip)}],
        events=[],
        traces=[],
        resolution="1920x1080",
        fps=30,
        transition_card_ms=500,
        show_overlay=True,
    )
    assert res.composition is not None, res.skipped_reason
    assert probe_video_dimensions(res.composition["output_path"]) == (1920, 1080)


def test_hub_traces_bdd_steps_and_ui_server_range_206():
    root = _tmp_dir("orch-ui-py-")
    run_dir = root / "run_t"
    run_dir.mkdir()
    (run_dir / "unified-run.mp4").write_bytes(b"0123456789abcdefghijklmnopqrstuvwxyz")

    redactor = SecretRedactor()
    redactor.add_secret("TopSecret_999")
    ledger = RunLedger(root / "ledger", "run_t", redactor)
    hub = OrchestratorHubServer(
        run_id="run_t", artifacts_root_dir=run_dir / "art", validator=ContractValidator(),
        ledger=ledger, redactor=redactor, auth_token="tok-u",
    )
    url = hub.start()
    try:
        def _req(path: str, payload: dict, tok: str | None = None) -> int:
            headers = {"Content-Type": "application/json"}
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            req = urllib.request.Request(f"{url}{path}", data=json.dumps(payload).encode(), method="POST", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        assert _req("/runs/run_t/traces", {"label": "x"}) == 401
        assert _req("/runs/run_t/traces", {"stage_id": "s1", "participant": "p1", "kind": "db", "label": "SELECT orders", "db_name": "d1", "db_table": "orders", "db_operation": "SELECT", "sql": "SELECT * FROM orders", "request": {"password": "pw", "note": "TopSecret_999"}, "response": {"rows": [{"secret": "TopSecret_999"}]}}, "tok-u") == 201
        assert _req("/runs/run_t/bdd-steps", {"keyword": "Ketika", "text": "x"}) == 401
        assert _req("/runs/run_t/bdd-steps", {"id": "b1", "stage_id": "s1", "participant": "p1", "keyword": "Ketika", "text": "submits TopSecret_999", "status": "running", "started_at": "2026-12-25T01:00:00Z"}, "tok-u") == 201
        assert _req("/runs/run_t/bdd-steps", {"id": "b1", "stage_id": "s1", "participant": "p1", "keyword": "Ketika", "text": "submits TopSecret_999", "status": "passed", "ended_at": "2026-12-25T01:00:02Z", "duration_ms": 2000}, "tok-u") == 201

        loaded = RunLedger.load(root / "ledger", "run_t")
        assert loaded.traces[0]["db_operation"] == "SELECT"
        assert loaded.traces[0]["request"]["password"] == "***REDACTED***"
        assert loaded.traces[0]["request"]["note"] == "***REDACTED***"
        assert loaded.bdd_steps[0]["status"] == "passed"
        assert loaded.bdd_steps[0]["text"] == "submits ***REDACTED***"
        assert loaded.bdd_steps[0]["started_at"] == "2026-12-25T01:00:00Z"
    finally:
        hub.stop()

    ui = start_report_ui_server(root, 0)
    try:
        req = urllib.request.Request(f"{ui.url}/run_t/unified-run.mp4", headers={"Range": "bytes=0-9"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Range") == "bytes 0-9/36"
            assert resp.read() == b"0123456789"
    finally:
        ui.close()
