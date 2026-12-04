#!/usr/bin/env python3
"""
Extract YouTube chapters / tracklist timestamps for long mixes and playlists,
and save them as synced .lrc (and .html) lyrics sidecars so you can click any
song, remix, or transition in your player's lyrics view to jump straight to it.

Usage:
  python3 mix_chapters.py                          # scan music_dir for mixes >= 10 min
  python3 mix_chapters.py "My Mix.flac"            # one specific mix file
  python3 mix_chapters.py "My Mix.flac" --url LINK # use this YouTube video's chapters
  python3 mix_chapters.py --dry-run                # preview found chapters without writing
  python3 mix_chapters.py --force                  # overwrite existing .lrc/.html sidecars
"""

import argparse
import html
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from common import (STOP, atomic_write, bold, dim, find_audio, green, heading, install_hint,
                    install_stop_handler, load_config, log, progress, red, require,
                    require_places, resolve, start_log, subprocess_text, yellow, ytdlp_command)

require("mutagen")

from mutagen import File as MutagenFile

from fix_album_art import AUDIO_EXTS, YT_ID_RE, clean_text, read_tags

DEFAULT_MIN_DURATION = 600.0  # 10 minutes: typical threshold separating songs from mixes/sets

# Matches timestamps like 0:00, 00:00, 1:02:30, [00:00], (1:02:30)
_TS_TOKEN = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})"
_LEADING_TS_RE = re.compile(
    rf"^\s*(?:[\[\(])?{_TS_TOKEN}(?:[\]\)])?\s*(?:[-–—:|•·]\s*|\s+)(.+?)\s*$"
)
_TRAILING_TS_RE = re.compile(
    rf"^\s*(.+?)\s*(?:[-–—:|•·]\s*|\s+)(?:[\[\(])?{_TS_TOKEN}(?:[\]\)])?\s*$"
)


@dataclass
class Chapter:
    start: float
    title: str


@dataclass
class ChapterJob:
    path: Path
    duration: float = 0.0
    video_id: str = ""
    video_title: str = ""
    chapters: list = field(default_factory=list)
    status: str = "pending"   # pending | ready | skipped | failed | done
    detail: str = ""


def format_lrc_time(seconds: float) -> str:
    """Format seconds as LRC [mm:ss.00] (minutes may exceed 59 for hour-long mixes)."""
    seconds = max(0.0, float(seconds))
    mins = int(seconds // 60)
    secs = seconds - mins * 60
    return f"[{mins:02d}:{secs:05.2f}]"


def format_clock(seconds: float) -> str:
    """Human-readable clock time: H:MM:SS or M:SS."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _hms_to_seconds(h, m, s) -> float | None:
    hours = int(h) if h is not None else 0
    mins = int(m)
    secs = int(s)
    if secs >= 60 or (h is not None and mins >= 60):
        return None
    return float(hours * 3600 + mins * 60 + secs)


def parse_description_chapters(description: str, max_duration: float = 0.0) -> list[Chapter]:
    """Parse timestamped tracklists from a YouTube video description."""
    if not description:
        return []
    found = []
    seen_starts = set()
    for raw in description.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _LEADING_TS_RE.match(line)
        if m:
            t = _hms_to_seconds(m.group(1), m.group(2), m.group(3))
            title = m.group(4).strip(" -–—:|•·\t")
        else:
            m = _TRAILING_TS_RE.match(line)
            if not m:
                continue
            title = m.group(1).strip(" -–—:|•·\t")
            t = _hms_to_seconds(m.group(2), m.group(3), m.group(4))
        if t is None or not title:
            continue
        if max_duration and t > max_duration + 30:
            continue
        if t in seen_starts:
            continue
        seen_starts.add(t)
        found.append(Chapter(start=t, title=title))
    found.sort(key=lambda c: c.start)
    # Require at least 2 timestamps so random single mentions ("skip to 1:20") aren't treated as a tracklist
    return found if len(found) >= 2 else []


def extract_chapters_from_info(info: dict, max_duration: float = 0.0) -> list[Chapter]:
    """Extract chapters from yt-dlp JSON info (structured chapters first, then description timestamps)."""
    raw_chapters = info.get("chapters") or []
    chapters = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        start = ch.get("start_time")
        title = str(ch.get("title") or "").strip()
        if start is not None and title:
            chapters.append(Chapter(start=float(start), title=title))
    if len(chapters) >= 2:
        chapters.sort(key=lambda c: c.start)
        return chapters
    return parse_description_chapters(str(info.get("description") or ""), max_duration=max_duration)


def render_chapters_lrc(chapters: list[Chapter], title: str = "", artist: str = "", video_id: str = "") -> str:
    """Render chapters as a time-synced LRC file for clickable seeking in music players."""
    lines = []
    if title:
        lines.append(f"[ti:{title}]")
    if artist:
        lines.append(f"[ar:{artist}]")
    if video_id:
        lines.append(f"[re:https://youtu.be/{video_id}]")
    lines.append("[by:music-tools-chapters]")
    lines.append("")
    for ch in chapters:
        lines.append(f"{format_lrc_time(ch.start)} {ch.title}")
    return "\n".join(lines) + "\n"


def render_chapters_html(chapters: list[Chapter], title: str = "", artist: str = "", video_id: str = "") -> str:
    """Render chapters as a clean standalone HTML tracklist page."""
    esc_title = html.escape(title or "Mix Tracklist")
    esc_artist = html.escape(artist)
    yt_base = f"https://youtu.be/{video_id}" if video_id else ""
    rows = []
    for i, ch in enumerate(chapters, 1):
        ts = format_clock(ch.start)
        ts_cell = (f'<a href="{yt_base}?t={int(ch.start)}" target="_blank" rel="noopener">{ts}</a>'
                   if yt_base else ts)
        rows.append(
            f'      <tr><td class="idx">{i:02d}</td><td class="ts">{ts_cell}</td>'
            f'<td class="name">{html.escape(ch.title)}</td></tr>'
        )
    subtitle = f"<p class=\"sub\">{esc_artist}</p>" if esc_artist else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="generator" content="music-tools">
<title>{esc_title}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #111318; color: #eceff4; max-width: 780px; margin: 2rem auto; padding: 0 1.25rem; }}
  h1 {{ font-size: 1.35rem; margin-bottom: 0.25rem; }}
  .sub {{ color: #9aa4b2; margin-top: 0; margin-bottom: 1.5rem; }}
  table {{ width: 100%; border-collapse: collapse; }}
  tr {{ border-bottom: 1px solid #232733; }}
  td {{ padding: 0.55rem 0.5rem; vertical-align: top; }}
  .idx {{ color: #6b7280; width: 2.5rem; font-variant-numeric: tabular-nums; }}
  .ts {{ width: 5.5rem; font-family: ui-monospace, SFMono-Regular, monospace; color: #7dd3fc; }}
  .ts a {{ color: inherit; text-decoration: none; }}
  .ts a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
  <h1>{esc_title}</h1>
  {subtitle}
  <table>
{chr(10).join(rows)}
  </table>
</body>
</html>
"""


def _fetch_yt_json(url_or_id: str) -> dict | None:
    command = ytdlp_command()
    if not command:
        return None
    target = f"https://www.youtube.com/watch?v={url_or_id}" if len(url_or_id) == 11 and "://" not in url_or_id else url_or_id
    try:
        r = subprocess.run([*command, "--no-warnings", "--skip-download", "-J", target],
                           timeout=90, **subprocess_text())
    except (subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def _search_mix_video(query: str, duration: float) -> str:
    """Find the YouTube video ID matching a mix's title and approximate duration."""
    command = ytdlp_command()
    if not command:
        return ""
    try:
        r = subprocess.run([*command, "--no-warnings", "--flat-playlist", "-J", f"ytsearch5:{query}"],
                           timeout=90, **subprocess_text())
    except (subprocess.TimeoutExpired, OSError):
        return ""
    if r.returncode != 0 or not r.stdout.strip():
        return ""
    try:
        entries = json.loads(r.stdout).get("entries") or []
    except (json.JSONDecodeError, AttributeError):
        return ""
    best_id, best_score = "", -1.0
    for e in entries:
        if not isinstance(e, dict) or not e.get("id"):
            continue
        vid_dur = float(e.get("duration") or 0)
        if duration > 0 and vid_dur > 0:
            diff = abs(vid_dur - duration)
            if diff > max(180.0, duration * 0.2):
                continue
            score = 1.0 / (1.0 + diff)
        else:
            score = 0.5
        if score > best_score:
            best_id, best_score = e["id"], score
    return best_id


def _file_duration(path: Path) -> float:
    try:
        audio = MutagenFile(path)
        return float(audio.info.length) if audio and audio.info else 0.0
    except Exception:
        return 0.0


def _embed_lrc_tag(path: Path, lrc_text: str) -> None:
    audio = MutagenFile(path)
    if audio is None or audio.tags is None:
        return
    ext = path.suffix.lower()
    if ext in (".flac", ".ogg", ".opus"):
        audio["lyrics"] = lrc_text
        audio.save()
    elif ext in (".m4a", ".mp4"):
        audio["\xa9lyr"] = [lrc_text]
        audio.save()


def process_job(job: ChapterJob, opts: dict) -> ChapterJob:
    if STOP.is_set():
        job.status, job.detail = "failed", "stopped"
        return job
    lrc_path = job.path.with_suffix(".lrc")
    if lrc_path.is_file() and not opts["force"]:
        job.status, job.detail = "skipped", "already has .lrc"
        return job

    tags = read_tags(job.path)
    vid = job.video_id
    if not vid:
        for text in (job.path.stem, tags.get("text", "")):
            m = YT_ID_RE.search(text)
            if m:
                vid = m.group(1)
                break
    if not vid:
        query = clean_text(job.path.stem)
        vid = _search_mix_video(query, job.duration)
    if not vid:
        job.status, job.detail = "failed", "no matching YouTube mix found"
        return job

    info = _fetch_yt_json(vid)
    if not info:
        job.status, job.detail = "failed", f"could not fetch YouTube metadata for {vid}"
        return job

    job.video_id = str(info.get("id") or vid)
    job.video_title = str(info.get("title") or job.path.stem)
    chapters = extract_chapters_from_info(info, max_duration=job.duration)
    if not chapters:
        job.status, job.detail = "failed", f"no chapters or tracklist timestamps on YouTube ({job.video_id})"
        return job

    job.chapters = chapters
    if opts["dry_run"]:
        job.status, job.detail = "ready", f"{len(chapters)} chapters from https://youtu.be/{job.video_id}"
        return job

    artist = tags.get("artist") or str(info.get("uploader") or "")
    title = tags.get("title") or job.video_title
    lrc_text = render_chapters_lrc(chapters, title=title, artist=artist, video_id=job.video_id)
    atomic_write(lrc_path, lrc_text)
    if opts["html"]:
        html_text = render_chapters_html(chapters, title=title, artist=artist, video_id=job.video_id)
        atomic_write(job.path.with_suffix(".html"), html_text)
    if opts["embed"]:
        try:
            _embed_lrc_tag(job.path, lrc_text)
        except Exception:
            pass
    job.status, job.detail = "done", f"{len(chapters)} chapters saved (.lrc{', .html' if opts['html'] else ''})"
    return job


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="mix files or folders (default: music_dir)")
    ap.add_argument("--config", help="path to a config.toml")
    ap.add_argument("--url", help="YouTube link or 11-char video ID for one mix file (implies --force)")
    ap.add_argument("--min-duration", type=float, default=DEFAULT_MIN_DURATION,
                    help="minimum length in seconds when scanning folders (default: 600 = 10 min)")
    ap.add_argument("--force", action="store_true", help="overwrite existing .lrc/.html files")
    ap.add_argument("--dry-run", action="store_true", help="preview found chapters without writing files")
    ap.add_argument("--embed", action="store_true", help="also write the chapter LRC into the file's LYRICS tag")
    ap.add_argument("--no-html", action="store_true", help="only write .lrc, skip .html tracklist")
    ap.add_argument("--workers", type=int, choices=range(1, 33), metavar="1-32", help="parallel lookups")
    ap.add_argument("--no-progress", action="store_true", help="hide progress bars")
    args = ap.parse_args()

    cfg = load_config(args.config)
    start_log("chapters", cfg)
    install_stop_handler()

    if not ytdlp_command():
        sys.exit(f"yt-dlp is required ({install_hint('yt-dlp')}).")

    url_id = ""
    if args.url:
        m = YT_ID_RE.search(args.url.strip())
        if len(args.paths) != 1 or not (m or len(args.url.strip()) == 11):
            sys.exit("--url needs exactly one mix file path and a YouTube link or 11-character video ID.")
        url_id = m.group(1) if m else args.url.strip()
        args.force = True

    paths = args.paths or [resolve(".", cfg["music_dir"])]
    require_places(paths)
    explicit_files = {Path(p).expanduser().resolve() for p in args.paths if Path(p).expanduser().is_file()}
    all_files = list(find_audio(paths, AUDIO_EXTS))

    jobs = []
    for p in all_files:
        dur = _file_duration(p)
        if p.resolve() in explicit_files or dur >= args.min_duration:
            jobs.append(ChapterJob(path=p, duration=dur, video_id=url_id))

    heading("Mix chapters", "YouTube sections -> clickable .lrc lyrics")
    log(f"  Mixes      {len(jobs)} found (out of {len(all_files)} audio files)")
    if not jobs:
        log(dim("  No mixes matched. Pass a specific file or lower --min-duration."))
        return

    opts = {
        "force": args.force,
        "dry_run": args.dry_run,
        "embed": args.embed,
        "html": not args.no_html,
    }
    workers = min(args.workers or cfg["workers"], 6)
    with ThreadPoolExecutor(workers) as pool:
        results = list(progress(pool.map(lambda j: process_job(j, opts), jobs), len(jobs), "Finding chapters", args.no_progress))

    saved = [j for j in results if j.status in ("done", "ready")]
    skipped = [j for j in results if j.status == "skipped"]
    failed = [j for j in results if j.status == "failed"]

    log("")
    for j in saved:
        log(f"  {green('✓')} {bold(j.path.name)}  {dim(j.detail)}")
        if args.dry_run:
            for ch in j.chapters[:10]:
                log(f"      {format_clock(ch.start):>7}  {ch.title}")
            if len(j.chapters) > 10:
                log(dim(f"      … and {len(j.chapters) - 10} more"))
    for j in failed:
        log(f"  {red('✗')} {j.path.name}  {dim(j.detail)}")

    verb = "would save" if args.dry_run else "saved"
    log("")
    log(f"  {green(f'✓ {len(saved)} {verb}')}   • {len(skipped)} skipped   {yellow(f'✗ {len(failed)} not found')}")


if __name__ == "__main__":
    main()
