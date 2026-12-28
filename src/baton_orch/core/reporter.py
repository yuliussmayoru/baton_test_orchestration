"""HTML Interactive Replay GUI (Karaoke BDD Lyrics + DB Queries tab) & JSON reporter."""

from __future__ import annotations

import html
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from baton_orch.core.secret_redactor import SecretRedactor
from baton_orch.core.types import to_clean_dict

_TEMPLATE_PATH = Path(__file__).parent / "templates" / "report_shell.html"


def _esc(raw: Any) -> str:
    return html.escape("" if raw is None else str(raw), quote=True)


def _safe_json_for_script(value: Any) -> str:
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_sec(sec: Any) -> str:
    if not isinstance(sec, (int, float)) or sec < 0:
        return "--:--"
    m = int(sec // 60)
    s = int(sec % 60)
    d = int((sec - int(sec)) * 10)
    return f"{m:02d}:{s:02d}.{d}"


def write_run_reports(
    report_dir: str | Path,
    report: Dict[str, Any],
    redactor: SecretRedactor,
) -> Dict[str, Path]:
    out_dir = Path(report_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_report = redactor.redact_value(to_clean_dict(report))

    json_path = out_dir / "report.json"
    html_path = out_dir / "report.html"

    json_path.write_text(json.dumps(safe_report, indent=2, ensure_ascii=False), encoding="utf-8")
    html_path.write_text(_render_html_report(safe_report, out_dir), encoding="utf-8")

    index_path = update_workspace_index_html(out_dir.parent)
    return {"json_path": json_path, "html_path": html_path, "index_path": index_path}


def update_workspace_index_html(workspace_reports_dir: str | Path) -> Path:
    root = Path(workspace_reports_dir)
    root.mkdir(parents=True, exist_ok=True)
    index_path = root / "index.html"

    runs: List[Dict[str, Any]] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        try:
            if not entry.is_dir() or entry.name.startswith("_"):
                continue
            jf = entry / "report.json"
            if not jf.exists():
                continue
            runs.append(json.loads(jf.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue

    runs.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    passed_count = sum(1 for r in runs if r.get("status") == "passed")
    failed_count = len(runs) - passed_count
    video_count = sum(1 for r in runs if (r.get("video_composition") or {}).get("file_name"))

    rows_html = "".join(
        f"""
      <tr>
        <td><code>{_esc(r.get('run_id'))}</code></td>
        <td>{_esc(r.get('scenario_name'))}</td>
        <td><span class="badge {'ok' if r.get('status') == 'passed' else 'fail'}">{_esc(str(r.get('status', '')).upper())}</span></td>
        <td>{f'<span class="badge info">VIDEO {_esc(r["video_composition"]["width"])}x{_esc(r["video_composition"]["height"])}</span>' if r.get('video_composition') else '<span class="muted">-</span>'}</td>
        <td><code>{_esc(r.get('fault_class'))}</code></td>
        <td>{_esc(r.get('started_at'))}</td>
        <td>{_esc(r.get('duration_ms'))} ms</td>
        <td>{len(r.get('stages') or [])}</td>
        <td>{len(r.get('events') or [])}</td>
        <td>{len(r.get('traces') or [])}</td>
        <td>{len(r.get('bdd_steps') or [])}</td>
        <td>
          <a href="{_esc(r.get('run_id'))}/report.html">Replay GUI</a> ·
          <a href="{_esc(r.get('run_id'))}/report.json">JSON</a>
        </td>
      </tr>"""
        for r in runs
    )

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="dark light" />
  <title>BatonOrch — Test Runs Dashboard</title>
  <style>
    :root {{
      --bg-light:#f8fafc; --bg-dark:#0b1120;
      --card-light:#ffffff; --card-dark:#111c33;
      --border-light:#cbd5e1; --border-dark:#243451;
      --text-light:#0f172a; --text-dark:#e2e8f0;
      --muted-light:#475569; --muted-dark:#94a3b8;
      --bg: var(--bg-dark); --card: var(--card-dark); --border: var(--border-dark); --text: var(--text-dark); --muted: var(--muted-dark);
      color-scheme: dark light;
    }}
    @media (prefers-color-scheme: light) {{
      :root {{ --bg: var(--bg-light); --card: var(--card-light); --border: var(--border-light); --text: var(--text-light); --muted: var(--muted-light); }}
    }}
    @supports (color: light-dark(white, black)) {{
      :root {{
        --bg: light-dark(var(--bg-light), var(--bg-dark));
        --card: light-dark(var(--card-light), var(--card-dark));
        --border: light-dark(var(--border-light), var(--border-dark));
        --text: light-dark(var(--text-light), var(--text-dark));
        --muted: light-dark(var(--muted-light), var(--muted-dark));
      }}
    }}
    body {{ font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 24px; line-height: 1.45; }}
    .header {{ background: var(--card); border: 1px solid var(--border); border-left: 6px solid #0284c7; border-radius: 10px; padding: 18px 22px; margin-bottom: 20px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-bottom: 20px; }}
    .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }}
    .kpi .label {{ font-size: 12px; color: var(--muted); text-transform: uppercase; }}
    .kpi .val {{ font-size: 22px; font-weight: 700; margin-top: 4px; }}
    .section {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 18px; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ border-bottom: 1px solid var(--border); padding: 9px 10px; text-align: left; }}
    th {{ color: var(--muted); font-weight: 600; }}
    code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}
    a {{ color: #0ea5e9; text-decoration: none; font-weight: 600; }}
    a:hover {{ text-decoration: underline; }}
    .muted {{ color: var(--muted); }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }}
    .badge.ok {{ background: #14532d; color: #86efac; }}
    .badge.fail {{ background: #7f1d1d; color: #fca5a5; }}
    .badge.info {{ background: #0c4a6e; color: #7dd3fc; }}
  </style>
</head>
<body>
  <div class="header">
    <h1 style="margin:0;">BatonOrch — Unified Test Runs Dashboard</h1>
    <div style="color:var(--muted);font-size:13px;margin-top:4px;">Zero-AI Deterministic Multi-Platform E2E Replay GUI (Python) · Last updated: {_esc(datetime.now(timezone.utc).isoformat())}</div>
  </div>
  <div class="grid">
    <div class="kpi"><div class="label">Total Runs</div><div class="val">{len(runs)}</div></div>
    <div class="kpi"><div class="label">Passed</div><div class="val" style="color:#22c55e;">{passed_count}</div></div>
    <div class="kpi"><div class="label">Failed</div><div class="val" style="color:#ef4444;">{failed_count}</div></div>
    <div class="kpi"><div class="label">With Video</div><div class="val" style="color:#38bdf8;">{video_count}</div></div>
  </div>
  <div class="section">
    <table>
      <thead><tr><th>Run ID</th><th>Scenario</th><th>Status</th><th>Media</th><th>Fault Class</th><th>Started</th><th>Duration</th><th>Stages</th><th>Events</th><th>Traces</th><th>BDD</th><th>Reports</th></tr></thead>
      <tbody>{rows_html or '<tr><td colspan="12">No runs recorded yet</td></tr>'}</tbody>
    </table>
  </div>
</body>
</html>"""
    index_path.write_text(page, encoding="utf-8")
    return index_path


def _rel_link(report_dir: Path, abs_path: Optional[str]) -> str:
    if not abs_path:
        return "-"
    rel = os.path.relpath(abs_path, report_dir).replace("\\", "/")
    return f'<a href="{_esc(rel)}" target="_blank">{_esc(Path(abs_path).name)}</a>'


def _render_html_report(report: Dict[str, Any], report_dir: Path) -> str:
    tmpl = _TEMPLATE_PATH.read_text(encoding="utf-8")
    status = str(report.get("status") or "failed")
    status_color = "#16a34a" if status == "passed" else "#dc2626"
    vc = report.get("video_composition") or {}
    has_video = bool(vc.get("file_name"))
    video_file = str(vc.get("file_name") or "")
    chapters = vc.get("chapters") or []
    traces = report.get("traces") or []
    bdd_steps = report.get("bdd_steps") or []
    beginning_conditions = report.get("beginning_conditions") or []
    events = report.get("events") or []
    stages = report.get("stages") or []
    preflight = report.get("preflight") or []
    artifacts = report.get("artifacts") or []
    compensations = report.get("compensations") or []
    timeline = report.get("timeline") or []

    db_count = sum(1 for t in traces if t.get("kind") == "db")
    api_count = len(traces) - db_count

    replay_data = {
        "run_id": report.get("run_id"),
        "has_video": has_video,
        "video_file": video_file,
        "duration_sec": vc.get("duration_sec") or max(1, (report.get("duration_ms") or 1000) / 1000.0),
        "width": vc.get("width") or 1920,
        "height": vc.get("height") or 1080,
        "chapters": chapters,
        "bdd_steps": [
            {
                "id": s.get("id"),
                "stage_id": s.get("stage_id"),
                "participant": s.get("participant"),
                "feature_name": s.get("feature_name") or "",
                "scenario_name": s.get("scenario_name") or "",
                "keyword": s.get("keyword") or "STEP",
                "text": s.get("text") or "",
                "status": s.get("status") or "passed",
                "started_at": s.get("started_at"),
                "ended_at": s.get("ended_at"),
                "duration_ms": s.get("duration_ms"),
                "video_start_sec": s.get("video_start_sec"),
                "video_end_sec": s.get("video_end_sec"),
                "error": s.get("error"),
            }
            for s in bdd_steps
        ],
        "events": [
            {
                "id": f"ev_{i}",
                "kind": "event",
                "event": e.get("event"),
                "stage_id": e.get("stage_id"),
                "participant": e.get("producer"),
                "timestamp": e.get("timestamp"),
                "video_offset_sec": e.get("video_offset_sec"),
                "payload": e.get("payload"),
            }
            for i, e in enumerate(events)
        ],
        "traces": [
            {
                "id": t.get("id"),
                "kind": t.get("kind"),
                "label": t.get("label"),
                "method": t.get("method") or "",
                "url": t.get("url") or "",
                "status_code": t.get("status_code"),
                "duration_ms": t.get("duration_ms"),
                "stage_id": t.get("stage_id"),
                "participant": t.get("participant"),
                "timestamp": t.get("timestamp"),
                "video_offset_sec": t.get("video_offset_sec"),
                "request": t.get("request"),
                "response": t.get("response"),
                "db_name": t.get("db_name") or "",
                "db_table": t.get("db_table") or "",
                "db_operation": t.get("db_operation") or "",
                "sql": t.get("sql") or "",
                "row_count": t.get("row_count"),
                "affected_rows": t.get("affected_rows"),
            }
            for t in traces
        ],
        "timeline": timeline,
    }

    chapter_buttons = "".join(
        f'<button type="button" class="chapter-pill" data-seek="{ch.get("start_sec", 0)}" title="{_esc(ch.get("label"))}">'
        f'<span class="ch-idx">{ch.get("index")}</span>'
        f'<span>{_esc(ch.get("adapter"))}</span>'
        f'<span class="ch-time">{_fmt_sec(ch.get("start_sec"))}</span>'
        f"</button>"
        for ch in chapters
    )

    stage_rows = "".join(
        f"""
        <tr>
          <td>{_esc(s.get('id'))}</td>
          <td>{_esc(s.get('mode'))}</td>
          <td>{_esc(p.get('id'))} ({_esc(p.get('adapter'))})</td>
          <td><span class="badge {'ok' if p.get('status') == 'passed' else 'fail'}">{_esc(str(p.get('status', '')).upper())}</span></td>
          <td><code>{_esc(p.get('fault_class'))}</code></td>
          <td>{_esc(p.get('exit_code') if p.get('exit_code') is not None else '-')}</td>
          <td>{_esc(p.get('duration_ms'))} ms</td>
          <td>{_rel_link(report_dir, p.get('stdout_log_path'))} / {_rel_link(report_dir, p.get('stderr_log_path'))}</td>
          <td>{_esc(p.get('error') or '')}</td>
        </tr>"""
        for s in stages
        for p in (s.get("participants") or [])
    )

    event_rows = "".join(
        f"""
      <tr>
        <td><code>{_esc(ev.get('event'))}</code></td>
        <td>{_esc(ev.get('stage_id'))} / {_esc(ev.get('producer'))}</td>
        <td class="mono">{_fmt_sec(ev.get('video_offset_sec'))}</td>
        <td class="mono">{_esc(ev.get('timestamp'))}</td>
        <td><pre>{_esc(json.dumps(ev.get('payload'), indent=2, ensure_ascii=False))}</pre></td>
      </tr>"""
        for ev in events
    )

    bc_rows = ""
    for bc in beginning_conditions:
        bc_badge = '<span class="badge ok">PASS</span>' if bc.get("passed") else '<span class="badge fail">FAIL</span>'
        checks = bc.get("checks") or []
        if not checks:
            bc_rows += (
                f'<tr><td>{_esc(bc.get("stage_id"))}</td>'
                f'<td><code>{_esc(bc.get("source_event"))}</code></td>'
                f'<td><code>{_esc(bc.get("mode"))}</code></td>'
                f'<td colspan="4">{_esc(bc.get("error") or "No checks recorded")}</td>'
                f"<td>{bc_badge}</td></tr>"
            )
        else:
            for c in checks:
                c_badge = '<span class="badge ok">PASS</span>' if c.get("passed") else '<span class="badge fail">FAIL</span>'
                exp_txt = json.dumps(c.get("expected"), ensure_ascii=False) if isinstance(c.get("expected"), (dict, list)) else str(c.get("expected"))
                act_txt = json.dumps(c.get("actual"), ensure_ascii=False) if isinstance(c.get("actual"), (dict, list)) else str(c.get("actual"))
                msg_html = f' <span class="muted">({_esc(c.get("message"))})</span>' if c.get("message") else ""
                bc_rows += (
                    f'<tr><td>{_esc(bc.get("stage_id"))}</td>'
                    f'<td><code>{_esc(bc.get("source_event"))}</code></td>'
                    f'<td><code>{_esc(bc.get("mode"))}</code></td>'
                    f'<td><code>{_esc(c.get("field"))}</code></td>'
                    f'<td><code>{_esc(c.get("operator"))}</code></td>'
                    f'<td class="mono">{_esc(exp_txt)}</td>'
                    f'<td class="mono">{_esc(act_txt)}{msg_html}</td>'
                    f"<td>{c_badge}</td></tr>"
                )

    preflight_rows = "".join(
        f"""
      <tr>
        <td>{_esc(p.get('adapter'))}</td>
        <td>{_esc(p.get('name'))}</td>
        <td><span class="badge {'ok' if p.get('ok') else 'fail'}">{'PASS' if p.get('ok') else 'FAIL'}</span></td>
        <td>{_esc(p.get('duration_ms'))} ms</td>
        <td>{_esc(p.get('message'))}</td>
      </tr>"""
        for p in preflight
    )

    artifact_rows = "".join(
        f"""
      <tr>
        <td><code>{_esc(a.get('kind'))}</code></td>
        <td>{_esc(a.get('label'))}</td>
        <td>{_esc(a.get('stage_id'))} / {_esc(a.get('participant'))}</td>
        <td>{_esc(a.get('size_bytes'))} B</td>
        <td>{_rel_link(report_dir, a.get('stored_path'))}</td>
      </tr>"""
        for a in artifacts
    )

    comp_rows = "".join(
        f"""
      <tr>
        <td><code>{_esc(c.get('id'))}</code></td>
        <td>{_esc(c.get('stage_id'))} / {_esc(c.get('participant'))}</td>
        <td>{_esc(c.get('resource_type'))}: <code>{_esc(c.get('resource_ref'))}</code></td>
        <td><span class="badge {'ok' if c.get('status') == 'executed' else ('fail' if c.get('status') == 'failed' else 'warn')}">{_esc(str(c.get('status', '')).upper())}</span></td>
        <td>{_esc(c.get('error') or '')}</td>
      </tr>"""
        for c in compensations
    )

    timeline_rows = "".join(
        f"""
      <tr>
        <td class="mono">{_esc(t.get('timestamp'))}</td>
        <td><code>{_esc(t.get('type'))}</code></td>
        <td>{_esc(t.get('stage_id') or '-')} / {_esc(t.get('participant') or '-')}</td>
        <td>{f'<span class="badge fail">{_esc(t.get("fault_class"))}</span>' if t.get('fault_class') and t.get('fault_class') != 'NONE' else ''}</td>
        <td>{_esc(t.get('message'))}</td>
      </tr>"""
        for t in timeline
    )

    video_meta = (
        f" · Video: <code>{_esc(vc.get('width'))}x{_esc(vc.get('height'))} @ {_esc(vc.get('fps'))}fps ({_esc(vc.get('duration_sec'))}s)</code>"
        if has_video
        else ""
    )
    fault_box = (
        f'<div class="fault-box"><strong>Deterministic Fault Attribution:</strong> <code>{_esc(report.get("fault_class"))}</code><br/>{_esc(report.get("fault_summary") or "")}</div>'
        if report.get("fault_class") != "NONE"
        else ""
    )
    video_el = (
        f'<video id="unified-video" controls preload="metadata" src="{_esc(video_file)}"></video>'
        if has_video
        else '<div class="no-video">No unified video recorded for this run.<br/>Re-run with <code>--headed --record-video</code> to capture &amp; stitch Web + Android video.<br/>You can still click any BDD step, event, API trace, or DB query below.</div>'
    )
    bdd_empty = (
        ""
        if bdd_steps
        else '<div class="bdd-empty">No BDD step timings captured for this run. Enable the Playwright/Behave BatonOrch step hook to see karaoke-synced Gherkin lyrics.</div>'
    )

    out = tmpl
    out = out.replace("border-left: 6px solid #16a34a;", f"border-left: 6px solid {status_color};", 1)
    out = out.replace("__SCENARIO_NAME__", _esc(report.get("scenario_name")))
    out = out.replace("__RUN_ID__", _esc(report.get("run_id")))
    out = out.replace("__STARTED_AT__", _esc(report.get("started_at")))
    out = out.replace("Duration: 0 ms", f"Duration: {_esc(report.get('duration_ms'))} ms", 1)
    out = out.replace(" · Video: <code>1920x1080 @ 30fps (1s)</code>", video_meta, 1)
    out = out.replace(
        '<span class="badge ok" style="font-size:13px;padding:6px 12px;">PASSED</span>',
        f'<span class="badge {"ok" if status == "passed" else "fail"}" style="font-size:13px;padding:6px 12px;">{_esc(status.upper())}</span>',
        1,
    )
    out = out.replace("  \n\n  <div class=\"grid\">", f"  {fault_box}\n\n  <div class=\"grid\">", 1)
    out = out.replace('<div class="label">Stages</div><div class="val">0</div>', f'<div class="label">Stages</div><div class="val">{len(stages)}</div>', 1)
    out = out.replace('<div class="label">BDD Steps</div><div class="val" style="color:#38bdf8;">0</div>', f'<div class="label">BDD Steps</div><div class="val" style="color:#38bdf8;">{len(bdd_steps)}</div>', 1)
    out = out.replace('<div class="label">API Traces</div><div class="val">0</div>', f'<div class="label">API Traces</div><div class="val">{api_count}</div>', 1)
    out = out.replace('<div class="label">DB Queries</div><div class="val" style="color:#10b981;">0</div>', f'<div class="label">DB Queries</div><div class="val" style="color:#10b981;">{db_count}</div>', 1)
    out = out.replace('<div class="label">Handoff Events</div><div class="val" style="color:#f59e0b;">0</div>', f'<div class="label">Handoff Events</div><div class="val" style="color:#f59e0b;">{len(events)}</div>', 1)
    out = out.replace('<div class="label">Compensations</div><div class="val">0</div>', f'<div class="label">Compensations</div><div class="val">{len(compensations)}</div>', 1)
    out = out.replace('<video id="unified-video" controls preload="metadata" src="__VIDEO_FILE__"></video>', video_el, 1)
    out = out.replace('<div class="chapter-pills" id="chapter-pills"></div>', f'<div class="chapter-pills" id="chapter-pills">{chapter_buttons}</div>', 1)
    out = out.replace('id="bdd-counter">0 / 0</span>', f'id="bdd-counter">0 / {len(bdd_steps)}</span>', 1)
    out = out.replace(
        '<div class="bdd-empty">No BDD step timings captured for this run. Enable the Playwright/Behave BatonOrch step hook to see karaoke-synced Gherkin lyrics.</div>',
        bdd_empty,
        1,
    )
    out = out.replace('id="tab-api" aria-selected="true">API Req / Res (0)</button>', f'id="tab-api" aria-selected="true">API Req / Res ({api_count})</button>', 1)
    out = out.replace('id="tab-db" aria-selected="false">DB Queries (0)</button>', f'id="tab-db" aria-selected="false">DB Queries ({db_count})</button>', 1)
    out = out.replace('id="tab-event" aria-selected="false">Payload Handoff (0)</button>', f'id="tab-event" aria-selected="false">Payload Handoff ({len(events)})</button>', 1)
    empty_stage_row = '<tr><td colspan="9">No stages executed</td></tr>'
    empty_event_row = '<tr><td colspan="5">No events emitted</td></tr>'
    empty_bc_row = '<tr><td colspan="8">No beginning conditions evaluated</td></tr>'
    empty_preflight_row = '<tr><td colspan="5">No preflight checks</td></tr>'
    empty_artifact_row = '<tr><td colspan="5">No artifacts attached</td></tr>'
    empty_comp_row = '<tr><td colspan="5">No compensations registered</td></tr>'
    empty_timeline_row = '<tr><td colspan="5">Empty timeline</td></tr>'
    out = out.replace(f"<tbody>{empty_stage_row}</tbody>", f"<tbody>{stage_rows or empty_stage_row}</tbody>", 1)
    out = out.replace(f"<tbody>{empty_event_row}</tbody>", f"<tbody>{event_rows or empty_event_row}</tbody>", 1)
    out = out.replace(f"<tbody>{empty_bc_row}</tbody>", f"<tbody>{bc_rows or empty_bc_row}</tbody>", 1)
    out = out.replace(f"<tbody>{empty_preflight_row}</tbody>", f"<tbody>{preflight_rows or empty_preflight_row}</tbody>", 1)
    out = out.replace(f"<tbody>{empty_artifact_row}</tbody>", f"<tbody>{artifact_rows or empty_artifact_row}</tbody>", 1)
    out = out.replace(f"<tbody>{empty_comp_row}</tbody>", f"<tbody>{comp_rows or empty_comp_row}</tbody>", 1)
    out = out.replace(f"<tbody>{empty_timeline_row}</tbody>", f"<tbody>{timeline_rows or empty_timeline_row}</tbody>", 1)

    old_data = '{"run_id":"' + _esc(report.get("run_id")) + '","has_video":true,"video_file":"__VIDEO_FILE__","duration_sec":1,"width":1920,"height":1080,"chapters":[],"bdd_steps":[],"events":[],"traces":[],"timeline":[]}'
    out = out.replace(old_data, _safe_json_for_script(replay_data), 1)
    return out
