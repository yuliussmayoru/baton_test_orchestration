"""Cross-platform FFmpeg video stitcher (1920x1080 H.264 +faststart, split-screen, offset sync)."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from baton_orch.core.process_runner import run_process_in_group
from baton_orch.core.secret_redactor import SecretRedactor

FONT_CANDIDATES = (
    "/usr/share/fonts/liberation-sans-fonts/LiberationSans-Regular.ttf",
    "/usr/share/fonts/google-noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/adwaita-sans-fonts/AdwaitaSans-Regular.ttf",
    "/usr/share/fonts/google-noto-vf/NotoSans[wght].ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
)

_DRAWTEXT_SUPPORTED_CACHE: Optional[bool] = None


@dataclass
class VideoComposeResult:
    composition: Optional[Dict[str, Any]]
    skipped_reason: Optional[str] = None


def _find_font_file() -> Optional[str]:
    for c in FONT_CANDIDATES:
        if os.path.exists(c):
            return c
    return None


def _ffmpeg_supports_drawtext(font_file: Optional[str] = None) -> bool:
    """Detect whether the host ffmpeg build can actually render drawtext quickly (cached)."""
    global _DRAWTEXT_SUPPORTED_CACHE
    if _DRAWTEXT_SUPPORTED_CACHE is not None:
        return _DRAWTEXT_SUPPORTED_CACHE
    if not is_ffmpeg_available():
        _DRAWTEXT_SUPPORTED_CACHE = False
        return False
    res = run_process_in_group(
        command=["ffmpeg", "-hide_banner", "-filters"],
        cwd=Path.cwd(),
        env=os.environ,
        timeout_ms=10000,
    )
    if res.exit_code != 0 or not re.search(r"\bdrawtext\b", res.stdout):
        _DRAWTEXT_SUPPORTED_CACHE = False
        return False
    # Fast 1-frame 64x64 probe (5s cap) to catch broken fontconfig / .ttc hangs (e.g. headless macOS)
    probe_font = font_file or _find_font_file()
    if not probe_font:
        _DRAWTEXT_SUPPORTED_CACHE = False
        return False
    probe = run_process_in_group(
        command=[
            "ffmpeg",
            "-y",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x0f172a:s=64x64:d=0.1:r=10",
            "-frames:v",
            "1",
            "-vf",
            f"drawtext=fontfile={_escape_drawtext_path(probe_font)}:text=ok:fontcolor=0xffffff:fontsize=12:x=2:y=2",
            "-f",
            "null",
            "-",
        ],
        cwd=Path.cwd(),
        env=os.environ,
        timeout_ms=5000,
    )
    _DRAWTEXT_SUPPORTED_CACHE = probe.exit_code == 0 and not probe.timed_out
    return _DRAWTEXT_SUPPORTED_CACHE


def _escape_drawtext_path(raw_path: str) -> str:
    return (
        raw_path.replace("\\", "/")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace(" ", "\\ ")
    )


def _escape_drawtext(raw: str) -> str:
    return (
        raw.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace(":", "\\:")
        .replace("%", "\\%")
        .replace("\r\n", " ")
        .replace("\n", " ")
    )


def _write_drawtext_file(work_dir: Path, name: str, text: str) -> str:
    tf = work_dir / name
    tf.write_text(text.replace("\r\n", " ").replace("\n", " "), encoding="utf-8")
    return name


def parse_resolution(raw: str = "1920x1080") -> Tuple[int, int]:
    m = re.match(r"^(\d+)x(\d+)$", raw.strip())
    if not m:
        return 1920, 1080
    w = max(320, (int(m.group(1)) // 2) * 2)
    h = max(240, (int(m.group(2)) // 2) * 2)
    return w, h


def is_ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def probe_video_duration(file_path: str | Path) -> float:
    p = Path(file_path)
    res = run_process_in_group(
        command=[
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(p),
        ],
        cwd=p.parent,
        env=os.environ,
        timeout_ms=10000,
    )
    if res.exit_code != 0:
        return 0.0
    try:
        val = float(res.stdout.strip())
        return val if val > 0 else 0.0
    except ValueError:
        return 0.0


def probe_video_dimensions(file_path: str | Path) -> Optional[Tuple[int, int]]:
    p = Path(file_path)
    res = run_process_in_group(
        command=[
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(p),
        ],
        cwd=p.parent,
        env=os.environ,
        timeout_ms=10000,
    )
    if res.exit_code != 0:
        return None
    m = re.match(r"^(\d+)x(\d+)$", res.stdout.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _parse_iso_ms(iso_ts: Optional[str]) -> Optional[float]:
    if not iso_ts:
        return None
    try:
        s = iso_ts[:-1] + "+00:00" if iso_ts.endswith("Z") else iso_ts
        return datetime.fromisoformat(s).timestamp() * 1000.0
    except ValueError:
        return None


def map_timestamps_to_video_offsets(
    chapters: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
    traces: List[Dict[str, Any]],
    bdd_steps: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Deterministically map ISO timestamps to exact seconds inside unified-run.mp4."""

    def _find_chapter(stage_id: str, participant: str) -> Optional[Dict[str, Any]]:
        for c in chapters:
            if c.get("stage_id") == stage_id and c.get("participant") == participant:
                return c
        for c in chapters:
            if c.get("stage_id") == stage_id:
                return c
        return None

    def _offset(chapter: Dict[str, Any], iso_ts: Optional[str]) -> float:
        t = _parse_iso_ms(iso_ts)
        s = _parse_iso_ms(chapter.get("source_started_at"))
        e = _parse_iso_ms(chapter.get("source_ended_at"))
        if t is None or s is None or e is None or e <= s:
            return round(float(chapter["start_sec"]), 2)
        ratio = max(0.0, min(1.0, (t - s) / (e - s)))
        return round(float(chapter["start_sec"]) + ratio * float(chapter["duration_sec"]), 2)

    for ev in events:
        ch = _find_chapter(str(ev.get("stage_id") or ""), str(ev.get("producer") or ""))
        if ch is not None:
            ev["video_offset_sec"] = _offset(ch, ev.get("timestamp"))

    for tr in traces:
        ch = _find_chapter(str(tr.get("stage_id") or ""), str(tr.get("participant") or ""))
        if ch is not None:
            tr["video_offset_sec"] = _offset(ch, tr.get("timestamp"))

    for step in bdd_steps or []:
        ch = _find_chapter(str(step.get("stage_id") or ""), str(step.get("participant") or ""))
        if ch is not None:
            start_off = _offset(ch, step.get("started_at"))
            end_off = start_off
            if step.get("ended_at"):
                end_off = _offset(ch, step.get("ended_at"))
            elif isinstance(step.get("duration_ms"), (int, float)) and step["duration_ms"] > 0:
                end_off = round(min(float(ch["end_sec"]), start_off + float(step["duration_ms"]) / 1000.0), 2)
            step["video_start_sec"] = start_off
            step["video_end_sec"] = max(start_off, end_off)


def compose_unified_video(
    *,
    report_dir: str | Path,
    stages: List[Dict[str, Any]],
    artifacts: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
    traces: List[Dict[str, Any]],
    bdd_steps: Optional[List[Dict[str, Any]]] = None,
    adapter_frameworks: Optional[Mapping[str, str]] = None,
    resolution: str = "1920x1080",
    fps: int = 30,
    transition_card_ms: int = 1500,
    show_overlay: bool = True,
    output_file_name: str = "unified-run.mp4",
    redactor: Optional[SecretRedactor] = None,
) -> VideoComposeResult:
    video_artifacts = [
        a
        for a in artifacts
        if a.get("kind") == "video" and a.get("stored_path") and Path(str(a["stored_path"])).exists()
    ]
    if not video_artifacts:
        return VideoComposeResult(composition=None, skipped_reason="No video artifacts attached during this run")

    if not is_ffmpeg_available():
        return VideoComposeResult(composition=None, skipped_reason="ffmpeg binary not found on host")

    active_redactor = redactor or SecretRedactor()
    width, height = parse_resolution(resolution)
    transition_sec = max(0.0, transition_card_ms / 1000.0)
    candidate_font = _find_font_file()
    font_file = candidate_font if (candidate_font and _ffmpeg_supports_drawtext(candidate_font)) else None
    out_dir = Path(report_dir)
    output_path = out_dir / output_file_name
    work_dir = out_dir / "_video_tmp"
    work_dir.mkdir(parents=True, exist_ok=True)

    segment_files: List[Path] = []
    chapters: List[Dict[str, Any]] = []
    encode_errors: List[str] = []
    cursor_sec = 0.0
    seg_idx = 0

    try:
        stage_order = [str(s["id"]) for s in stages]
        videos_by_stage: Dict[str, List[Dict[str, Any]]] = {}
        for art in video_artifacts:
            videos_by_stage.setdefault(str(art["stage_id"]), []).append(art)

        ordered_stage_ids = [sid for sid in stage_order if sid in videos_by_stage] + [
            sid for sid in videos_by_stage if sid not in stage_order
        ]
        total_stages = len(ordered_stage_ids)
        fw_map = adapter_frameworks or {}

        for s_idx, stage_id in enumerate(ordered_stage_ids):
            stage_videos = videos_by_stage[stage_id]
            stage_meta = next((s for s in stages if s["id"] == stage_id), None)
            is_concurrent = bool(stage_meta and stage_meta.get("mode") == "concurrent" and len(stage_videos) >= 2)
            first_art = stage_videos[0]
            participants = (stage_meta or {}).get("participants") or []
            p_meta = next((p for p in participants if p["id"] == first_art["participant"]), None)
            adapter_name = str((p_meta or {}).get("adapter") or first_art["participant"])
            framework = fw_map.get(adapter_name, "custom")

            if is_concurrent:
                trans_dur = 0.0
                if transition_sec > 0:
                    trans_path = work_dir / f"seg_{seg_idx:03d}_trans.mp4"
                    seg_idx += 1
                    ok, err = _render_transition_card(
                        out_path=trans_path,
                        width=width,
                        height=height,
                        fps=fps,
                        duration_sec=transition_sec,
                        font_file=font_file,
                        eyebrow=f"STAGE {s_idx + 1} / {total_stages}  ·  CONCURRENT SPLIT-SCREEN",
                        title=stage_id,
                        subtitle="  |  ".join(str(v["participant"]) for v in stage_videos),
                        redactor=active_redactor,
                    )
                    if ok:
                        segment_files.append(trans_path)
                        trans_dur = transition_sec
                        cursor_sec += trans_dur
                    elif err:
                        encode_errors.append(f"transition({stage_id}): {err}")

                left, right = stage_videos[0], stage_videos[1]
                clip_path = work_dir / f"seg_{seg_idx:03d}_split.mp4"
                seg_idx += 1
                banner = f"{stage_id} (concurrent): {left['participant']} | {right['participant']}"
                ok_split, err_split = _render_split_screen_segment(
                    left_path=Path(str(left["stored_path"])),
                    right_path=Path(str(right["stored_path"])),
                    out_path=clip_path,
                    width=width,
                    height=height,
                    fps=fps,
                    banner_text=banner if show_overlay else None,
                    font_file=font_file,
                    redactor=active_redactor,
                )
                if ok_split:
                    dur = probe_video_duration(clip_path)
                    segment_files.append(clip_path)
                    chapters.append(
                        {
                            "index": len(chapters) + 1,
                            "stage_id": stage_id,
                            "participant": f"{left['participant']}+{right['participant']}",
                            "adapter": adapter_name,
                            "framework": framework,
                            "mode": "concurrent",
                            "label": banner,
                            "start_sec": round(cursor_sec, 2),
                            "end_sec": round(cursor_sec + dur, 2),
                            "duration_sec": round(dur, 2),
                            "transition_sec": trans_dur,
                            "source_started_at": (p_meta or stage_meta or {}).get("started_at"),
                            "source_ended_at": (p_meta or stage_meta or {}).get("ended_at"),
                        }
                    )
                    cursor_sec += dur
                elif err_split:
                    encode_errors.append(f"split({stage_id}): {err_split}")
            else:
                # Group segmented clips from the same participant into a single seamless chapter
                participant_groups: Dict[str, List[Dict[str, Any]]] = {}
                for art in stage_videos:
                    participant_groups.setdefault(str(art["participant"]), []).append(art)

                for participant_id, p_arts in participant_groups.items():
                    first_p_art = p_arts[0]
                    p_info = next((p for p in participants if p["id"] == participant_id), None)
                    ad_name = str((p_info or {}).get("adapter") or participant_id)
                    fw = fw_map.get(ad_name, "custom")
                    trans_dur = 0.0
                    if transition_sec > 0:
                        trans_path = work_dir / f"seg_{seg_idx:03d}_trans.mp4"
                        seg_idx += 1
                        ok, err = _render_transition_card(
                            out_path=trans_path,
                            width=width,
                            height=height,
                            fps=fps,
                            duration_sec=transition_sec,
                            font_file=font_file,
                            eyebrow=f"STAGE {s_idx + 1} / {total_stages}  ·  {fw.upper()}",
                            title=stage_id,
                            subtitle=f"{ad_name}  ·  {first_p_art.get('label') or participant_id}",
                            redactor=active_redactor,
                        )
                        if ok:
                            segment_files.append(trans_path)
                            trans_dur = transition_sec
                            cursor_sec += trans_dur
                        elif err:
                            encode_errors.append(f"transition({stage_id}/{participant_id}): {err}")

                    banner = f"[{s_idx + 1}/{total_stages}] {stage_id}  ·  {ad_name} ({fw})"
                    group_files: List[Path] = []
                    group_dur = 0.0
                    for p_art in p_arts:
                        clip_path = work_dir / f"seg_{seg_idx:03d}_clip.mp4"
                        seg_idx += 1
                        ok_clip, err_clip = _normalize_video_segment(
                            src_path=Path(str(p_art["stored_path"])),
                            out_path=clip_path,
                            width=width,
                            height=height,
                            fps=fps,
                            banner_text=banner if show_overlay else None,
                            font_file=font_file,
                            redactor=active_redactor,
                        )
                        if ok_clip:
                            group_files.append(clip_path)
                            group_dur += probe_video_duration(clip_path)
                        elif err_clip:
                            encode_errors.append(f"clip({stage_id}/{participant_id}): {err_clip}")

                    if group_files:
                        segment_files.extend(group_files)
                        label = (
                            str(first_p_art.get("label") or banner)
                            if len(p_arts) == 1
                            else f"{banner} ({len(group_files)} segments)"
                        )
                        chapters.append(
                            {
                                "index": len(chapters) + 1,
                                "stage_id": stage_id,
                                "participant": participant_id,
                                "adapter": ad_name,
                                "framework": fw,
                                "mode": "sequential",
                                "label": label,
                                "start_sec": round(cursor_sec, 2),
                                "end_sec": round(cursor_sec + group_dur, 2),
                                "duration_sec": round(group_dur, 2),
                                "transition_sec": trans_dur,
                                "source_started_at": (p_info or stage_meta or {}).get("started_at"),
                                "source_ended_at": (p_info or stage_meta or {}).get("ended_at"),
                            }
                        )
                        cursor_sec += group_dur

        if not segment_files:
            detail = f" ({'; '.join(encode_errors[:2])})" if encode_errors else ""
            return VideoComposeResult(
                composition=None,
                skipped_reason=f"No valid video segments could be encoded{detail}",
            )

        concat_list = work_dir / "concat.txt"
        # Use relative segment filenames inside work_dir to avoid Windows drive/backslash escaping issues
        lines = [f"file '{f.name}'" for f in segment_files]
        concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

        concat_res = run_process_in_group(
            command=[
                "ffmpeg",
                "-y",
                "-nostdin",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_list.name,
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(output_path),
            ],
            cwd=work_dir,
            env=os.environ,
            timeout_ms=120000,
            redactor=active_redactor,
        )
        if concat_res.exit_code != 0 or not output_path.exists():
            return VideoComposeResult(
                composition=None,
                skipped_reason=f"ffmpeg concat failed (exit={concat_res.exit_code}): {concat_res.stderr[-400:]}",
            )

        total_dur = probe_video_duration(output_path) or cursor_sec
        map_timestamps_to_video_offsets(chapters, events, traces, bdd_steps or [])

        return VideoComposeResult(
            composition={
                "output_path": str(output_path),
                "file_name": output_file_name,
                "width": width,
                "height": height,
                "fps": fps,
                "duration_sec": round(total_dur, 2),
                "size_bytes": output_path.stat().st_size,
                "chapters": chapters,
            }
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _compact_ffmpeg_error(exit_code: Optional[int], timed_out: bool, stderr: str) -> str:
    tail = " | ".join(ln.strip() for ln in stderr.splitlines()[-4:] if ln.strip())
    return f"exit={exit_code} timeout={timed_out}: {tail[-260:]}"


def _normalize_video_segment(
    *,
    src_path: Path,
    out_path: Path,
    width: int,
    height: int,
    fps: int,
    banner_text: Optional[str],
    font_file: Optional[str],
    redactor: SecretRedactor,
) -> Tuple[bool, Optional[str]]:
    def _attempt(with_text: bool) -> Tuple[bool, Optional[str]]:
        filters = [
            f"scale={width}:{height}:force_original_aspect_ratio=decrease",
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x0f172a",
            f"fps={fps}",
        ]
        if with_text and banner_text and font_file:
            bar_h = max(36, round(height * 0.044))
            font_size = max(16, round(bar_h * 0.5))
            txt_file = _write_drawtext_file(out_path.parent, f"{out_path.stem}_banner.txt", banner_text)
            filters.append(f"drawbox=x=0:y=0:w={width}:h={bar_h}:color=0x0f172a@0.78:t=fill")
            filters.append(
                f"drawtext=fontfile={_escape_drawtext_path(font_file)}:textfile={txt_file}:"
                f"fontcolor=0xe2e8f0:fontsize={font_size}:x=22:y=({bar_h}-th)/2"
            )
        filters.append("format=yuv420p")

        res = run_process_in_group(
            command=[
                "ffmpeg",
                "-y",
                "-nostdin",
                "-i",
                str(src_path),
                "-an",
                "-vf",
                ",".join(filters),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-r",
                str(fps),
                "-video_track_timescale",
                "90000",
                str(out_path),
            ],
            cwd=out_path.parent,
            env=os.environ,
            timeout_ms=120000,
            redactor=redactor,
        )
        if res.exit_code == 0 and out_path.exists():
            return True, None
        return False, _compact_ffmpeg_error(res.exit_code, res.timed_out, res.stderr)

    if banner_text and font_file:
        ok, err = _attempt(with_text=True)
        if ok:
            return True, None
        # Graceful fallback without drawtext if font/freetype fails on host
        ok2, err2 = _attempt(with_text=False)
        return (True, None) if ok2 else (False, err2 or err)
    return _attempt(with_text=False)


def _render_split_screen_segment(
    *,
    left_path: Path,
    right_path: Path,
    out_path: Path,
    width: int,
    height: int,
    fps: int,
    banner_text: Optional[str],
    font_file: Optional[str],
    redactor: SecretRedactor,
) -> Tuple[bool, Optional[str]]:
    half_w = width // 2

    def _attempt(with_text: bool) -> Tuple[bool, Optional[str]]:
        filters = [
            f"[0:v]scale={half_w}:{height}:force_original_aspect_ratio=decrease,pad={half_w}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x0f172a,fps={fps},setsar=1[l]",
            f"[1:v]scale={half_w}:{height}:force_original_aspect_ratio=decrease,pad={half_w}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x0f172a,fps={fps},setsar=1[r]",
            "[l][r]hstack=inputs=2:shortest=0[s]",
        ]
        if with_text and banner_text and font_file:
            bar_h = max(36, round(height * 0.044))
            font_size = max(16, round(bar_h * 0.5))
            txt_file = _write_drawtext_file(out_path.parent, f"{out_path.stem}_banner.txt", banner_text)
            filters.append(
                f"[s]drawbox=x=0:y=0:w={width}:h={bar_h}:color=0x0f172a@0.82:t=fill,"
                f"drawtext=fontfile={_escape_drawtext_path(font_file)}:textfile={txt_file}:"
                f"fontcolor=0xe2e8f0:fontsize={font_size}:x=22:y=({bar_h}-th)/2,format=yuv420p[out]"
            )
        else:
            filters.append("[s]format=yuv420p[out]")

        res = run_process_in_group(
            command=[
                "ffmpeg",
                "-y",
                "-nostdin",
                "-i",
                str(left_path),
                "-i",
                str(right_path),
                "-an",
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[out]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-r",
                str(fps),
                "-video_track_timescale",
                "90000",
                str(out_path),
            ],
            cwd=out_path.parent,
            env=os.environ,
            timeout_ms=120000,
            redactor=redactor,
        )
        if res.exit_code == 0 and out_path.exists():
            return True, None
        return False, _compact_ffmpeg_error(res.exit_code, res.timed_out, res.stderr)

    if banner_text and font_file:
        ok, err = _attempt(with_text=True)
        if ok:
            return True, None
        ok2, err2 = _attempt(with_text=False)
        return (True, None) if ok2 else (False, err2 or err)
    return _attempt(with_text=False)


def _render_transition_card(
    *,
    out_path: Path,
    width: int,
    height: int,
    fps: int,
    duration_sec: float,
    font_file: Optional[str],
    eyebrow: str,
    title: str,
    subtitle: str,
    redactor: SecretRedactor,
) -> Tuple[bool, Optional[str]]:
    def _attempt(with_text: bool) -> Tuple[bool, Optional[str]]:
        vf_parts: List[str] = []
        if with_text and font_file:
            eyebrow_sz = round(height * 0.026)
            title_sz = round(height * 0.056)
            sub_sz = round(height * 0.028)
            safe_font = _escape_drawtext_path(font_file)
            f_eye = _write_drawtext_file(out_path.parent, f"{out_path.stem}_eye.txt", eyebrow)
            f_title = _write_drawtext_file(out_path.parent, f"{out_path.stem}_title.txt", title)
            f_sub = _write_drawtext_file(out_path.parent, f"{out_path.stem}_sub.txt", subtitle)
            vf_parts.extend(
                [
                    f"drawbox=x={round(width * 0.08)}:y={round(height * 0.34)}:w=8:h={round(height * 0.32)}:color=0x38bdf8:t=fill",
                    f"drawtext=fontfile={safe_font}:textfile={f_eye}:fontcolor=0x38bdf8:fontsize={eyebrow_sz}:x={round(width * 0.11)}:y={round(height * 0.36)}",
                    f"drawtext=fontfile={safe_font}:textfile={f_title}:fontcolor=0xf8fafc:fontsize={title_sz}:x={round(width * 0.11)}:y={round(height * 0.44)}",
                    f"drawtext=fontfile={safe_font}:textfile={f_sub}:fontcolor=0x94a3b8:fontsize={sub_sz}:x={round(width * 0.11)}:y={round(height * 0.56)}",
                ]
            )
        vf_parts.append("format=yuv420p")

        res = run_process_in_group(
            command=[
                "ffmpeg",
                "-y",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                f"color=c=0x0f172a:s={width}x{height}:d={duration_sec}:r={fps}",
                "-vf",
                ",".join(vf_parts),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-r",
                str(fps),
                "-video_track_timescale",
                "90000",
                str(out_path),
            ],
            cwd=out_path.parent,
            env=os.environ,
            timeout_ms=30000,
            redactor=redactor,
        )
        if res.exit_code == 0 and out_path.exists():
            return True, None
        return False, _compact_ffmpeg_error(res.exit_code, res.timed_out, res.stderr)

    if font_file:
        ok, err = _attempt(with_text=True)
        if ok:
            return True, None
        ok2, err2 = _attempt(with_text=False)
        return (True, None) if ok2 else (False, err2 or err)
    return _attempt(with_text=False)
