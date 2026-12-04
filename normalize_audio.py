#!/usr/bin/env python3
"""
Normalize audio loudness across your library entirely per-track, irrespective
of album, using ReplayGain 2.0 (EBU R128) tags via rsgain.

Because ReplayGain is stored as metadata tags, your lossless FLAC/Opus/MP3
audio is never re-encoded or degraded, and album gain tags are stripped so
players always normalize every track to the exact same perceived volume.

Usage:
  python3 normalize_audio.py                     # normalize all songs in music_dir (skips already done)
  python3 normalize_audio.py PATH [PATH..]       # normalize specific files/folders
  python3 normalize_audio.py --dry-run           # scan loudness without writing tags
  python3 normalize_audio.py --force             # re-scan files that already have track gain
  python3 normalize_audio.py --target-lufs -18   # custom target loudness (-30 to -5 LUFS, default -18)
  python3 normalize_audio.py --remove            # strip all ReplayGain tags
"""

import argparse
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import (STOP, bold, dim, find_audio, green, heading, install_stop_handler,
                    load_config, log, progress, red, require, require_places, resolve,
                    start_log, subprocess_text, yellow)

require("mutagen")

from mutagen import File as MutagenFile
from mutagen.id3 import ID3, ID3NoHeaderError

AUDIO_EXTS = {".mp3", ".m4a", ".mp4", ".flac", ".ogg", ".opus", ".wav", ".aiff", ".aif"}
ALBUM_GAIN_KEYS = {
    "replaygain_album_gain",
    "replaygain_album_peak",
    "replaygain_album_range",
    "r128_album_gain",
    "----:com.apple.itunes:replaygain_album_gain",
    "----:com.apple.itunes:replaygain_album_peak",
    "----:com.apple.itunes:replaygain_album_range",
}
TRACK_GAIN_KEYS = {
    "replaygain_track_gain",
    "r128_track_gain",
    "----:com.apple.itunes:replaygain_track_gain",
}


def has_track_gain(path: Path) -> bool:
    """True when the file already carries a ReplayGain track gain tag."""
    try:
        ext = path.suffix.lower()
        if ext == ".mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                return False
            for frame in tags.getall("TXXX"):
                if frame.desc.lower() in ("replaygain_track_gain", "r128_track_gain"):
                    return True
            return False
        audio = MutagenFile(path)
        if not audio or not audio.tags:
            return False
        return any(str(k).lower() in TRACK_GAIN_KEYS for k in audio.tags.keys())
    except Exception:
        return False


def strip_album_gain_tags(path: Path) -> bool:
    """Remove album-level ReplayGain tags so players always use per-track loudness."""
    try:
        ext = path.suffix.lower()
        if ext == ".mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                return False
            to_del = [k for k, v in tags.items()
                      if k.startswith("TXXX:") and getattr(v, "desc", "").lower() in ALBUM_GAIN_KEYS]
            if not to_del:
                return False
            for k in to_del:
                del tags[k]
            tags.save(path)
            return True
        audio = MutagenFile(path)
        if not audio or not audio.tags:
            return False
        to_del = [k for k in list(audio.tags.keys()) if str(k).lower() in ALBUM_GAIN_KEYS]
        if not to_del:
            return False
        for k in to_del:
            del audio.tags[k]
        audio.save()
        return True
    except Exception:
        return False


def rsgain_command(files: list[Path], target_lufs: float, dry_run: bool, remove: bool, force: bool) -> list[str]:
    """Build the rsgain custom invocation for pure track-level ReplayGain (no album gain)."""
    cmd = ["rsgain", "custom", "-q", "-p"]
    if remove:
        cmd += ["-s", "d"]
    elif dry_run:
        cmd += ["-s", "s", "-t", "-c", "p", "-l", str(target_lufs)]
    else:
        cmd += ["-s", "i", "-t", "-c", "p", "-l", str(target_lufs)]
        if not force:
            cmd.append("-S")
    cmd += [str(p) for p in files]
    return cmd


def _process_batch(batch: list[Path], target_lufs: float, dry_run: bool, remove: bool, force: bool) -> tuple[int, int, str]:
    if STOP.is_set():
        return 0, len(batch), "stopped"
    cmd = rsgain_command(batch, target_lufs, dry_run, remove, force)
    try:
        r = subprocess.run(cmd, timeout=600, **subprocess_text())
    except (subprocess.TimeoutExpired, OSError) as e:
        return 0, len(batch), str(e)
    if r.returncode != 0:
        err = (r.stderr.strip().splitlines() or ["rsgain failed"])[-1]
        return 0, len(batch), err[:160]
    if not dry_run and not remove:
        for p in batch:
            strip_album_gain_tags(p)
    return len(batch), 0, ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="files/folders (default: music_dir)")
    ap.add_argument("--config", help="path to a config.toml")
    ap.add_argument("--target-lufs", type=float, default=None,
                    help="target track loudness in LUFS (-30 to -5, default: -18.0)")
    ap.add_argument("--dry-run", action="store_true", help="scan loudness without modifying files")
    ap.add_argument("--force", action="store_true", help="re-scan files that already have track gain tags")
    ap.add_argument("--remove", action="store_true", help="remove all ReplayGain tags")
    ap.add_argument("--workers", type=int, choices=range(1, 33), metavar="1-32", help="parallel worker batches")
    ap.add_argument("--no-progress", action="store_true", help="hide progress bars")
    args = ap.parse_args()

    cfg = load_config(args.config)
    start_log("normalize", cfg)
    install_stop_handler()

    if not shutil.which("rsgain"):
        sys.exit("rsgain is required for lossless track-level normalization.\n"
                 "Install it on macOS with:  brew install rsgain")

    norm_cfg = cfg.get("normalize", {})
    target_lufs = args.target_lufs if args.target_lufs is not None else float(norm_cfg.get("target_lufs", -18.0))
    if not -30.0 <= target_lufs <= -5.0:
        sys.exit("--target-lufs must be between -30 and -5")

    paths = args.paths or [resolve(f, cfg["music_dir"]) for f in norm_cfg.get("folders", ["."])]
    require_places(paths)
    files = list(find_audio(paths, AUDIO_EXTS))

    mode = "remove tags" if args.remove else ("dry-run scan" if args.dry_run else f"track-only ReplayGain ({target_lufs:.1f} LUFS)")
    heading("Audio normalization", f"{mode}, irrespective of album")
    log(f"  Songs      {len(files)} found in {len(paths)} location(s)")
    if not files:
        return

    if args.force or args.remove or args.dry_run:
        todo = files
        already = 0
    else:
        with ThreadPoolExecutor(min(args.workers or cfg["workers"], 16)) as pool:
            flags = list(progress(pool.map(has_track_gain, files), len(files), "Checking gain tags", args.no_progress))
        todo = [p for p, ok in zip(files, flags) if not ok]
        already = len(files) - len(todo)
        # Ensure any pre-tagged files don't carry stale album gain tags
        for p, ok in zip(files, flags):
            if ok:
                strip_album_gain_tags(p)

    log(f"  Status     {already} already normalized  ·  {len(todo)} to process")
    if not todo:
        log(f"\n  {green('✓')} Every song is already track-normalized.")
        return

    batch_size = 16
    batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]
    workers = max(1, min(args.workers or cfg["workers"], 8))
    ok_total, fail_total = 0, 0
    errors = []

    with ThreadPoolExecutor(workers) as pool:
        results = list(progress(
            pool.map(lambda b: _process_batch(b, target_lufs, args.dry_run, args.remove, args.force), batches),
            len(batches), "Normalizing", args.no_progress,
        ))
    for ok_n, fail_n, err in results:
        ok_total += ok_n
        fail_total += fail_n
        if err:
            errors.append(err)

    log("")
    for err in errors[:10]:
        log(f"  {red('✗')} {err}")
    verb = "removed tags on" if args.remove else ("scanned" if args.dry_run else "normalized")
    log(f"  {green(f'✓ {ok_total} {verb}')}   • {already} already done   {yellow(f'✗ {fail_total} failed')}")


if __name__ == "__main__":
    main()
