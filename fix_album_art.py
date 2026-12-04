#!/usr/bin/env python3
"""
Find songs with no embedded cover art and add art from YouTube.

For each audio file missing art, the image source is chosen in this order:
  1. A sidecar image next to the song with the same name (song.jpg / .png / .webp)
  2. The YouTube video ID already in the file (filename "[dQw4w9WgXcQ]" or a
     youtube URL in the comment / purl / description tags) -> that video's thumbnail
  3. A YouTube search for "<artist> <title>" (or the filename). A result is used
     automatically only if its title matches exactly; otherwise you get to pick
     one, paste a link, or skip (asked after the search finishes).

Searches and downloads run in parallel. The 16:9 thumbnail is center-cropped
to a square unless crop = false.

Usage:
  python3 fix_album_art.py                     # folders from config.toml
  python3 fix_album_art.py --list-missing      # only list songs without art
  python3 fix_album_art.py --dry-run           # find art but don't write it
  python3 fix_album_art.py "song.flac" --force # redo one song
  python3 fix_album_art.py "song.flac" --url https://youtu.be/XXXXXXXXXXX
  python3 fix_album_art.py --retry             # re-run only the songs that failed last time
  python3 fix_album_art.py /some/folder --auto # never ask, skip unsure matches
"""

import argparse
import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from common import (HERE, IS_WINDOWS, STOP, fetch_url, find_audio, install_hint, install_stop_handler, load_config, log,
                    normal_ctrl_c, progress, require, require_places, resolve, shell_quote, start_log, subprocess_text,
                    temp_path, ytdlp_command)

require("mutagen", "PIL")

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from PIL import Image

AUDIO_EXTS = {".mp3", ".m4a", ".mp4", ".flac", ".ogg", ".opus"}
UNSUPPORTED_EXTS = {".webm", ".wav", ".aac"}
IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp"]
FAILED_LIST = HERE / "failed_album_art.txt"
YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|\[)([A-Za-z0-9_-]{11})(?:\]|\b)")
BARE_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
NOISE_RE = re.compile(
    r"\[[A-Za-z0-9_-]{11}\]|\((?:official|lyric|lyrics|audio|video|music video|visualizer|hd|4k|explicit)[^)]*\)",
    re.IGNORECASE,
)
# yt-dlp swaps characters that aren't allowed in filenames for look-alikes.
# Undo that, or YouTube search finds nothing.
FILENAME_LOOKALIKES = str.maketrans({
    "⧸": "/", "⧹": "\\", "｜": "|", "？": "?", "：": ":", "＊": "*",
    "＂": '"', "＜": "<", "＞": ">", "​": "", "‌": "", "‍": "", "﻿": "",
})


@dataclass
class Job:
    path: Path
    query: str = ""
    video_id: str = ""
    media_url: str = ""
    source: str = ""
    image: bytes = b""
    candidates: list = field(default_factory=list)
    status: str = "pending"  # pending | ready | unsure | failed | done


# ---------------------------------------------------------------- text matching

def clean_text(s: str) -> str:
    """NFC (macOS stores filenames decomposed) and undo yt-dlp's look-alike characters."""
    return unicodedata.normalize("NFC", s).translate(FILENAME_LOOKALIKES)


def word_list(s: str) -> list:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", s).casefold())


def match_score(query: str, title: str) -> float:
    """1.0 only when the title has exactly the same words as the query."""
    q, t = word_list(query), word_list(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    qs, ts = set(q), set(t)
    return min(len(qs & ts) / len(qs | ts), 0.99)


# ---------------------------------------------------------------- tags

def has_art(path: Path) -> bool:
    ext = path.suffix.lower()
    try:
        if ext == ".mp3":
            try:
                return bool(ID3(path).getall("APIC"))
            except ID3NoHeaderError:
                return False
        if ext in (".m4a", ".mp4"):
            tags = MP4(path).tags
            return bool(tags and tags.get("covr"))
        if ext == ".flac":
            return bool(FLAC(path).pictures)
        if ext in (".ogg", ".opus"):
            f = MutagenFile(path)
            return bool(f and f.tags and f.tags.get("metadata_block_picture"))
    except Exception as e:
        log(f"! {path.name}: could not read tags: {e}")
    return False


def read_tags(path: Path, keep_file: bool = False) -> dict:
    """Return title/artist/duration plus any free text that might hold a YouTube URL. Reads the file
    once, so callers that also need the length don't have to parse it again themselves. With
    `keep_file`, the parsed mutagen object comes back as "file" too (None if unreadable), for callers
    that want to look at more tags without opening the file a second time."""
    out = {"title": "", "artist": "", "text": "", "duration": None, "file": None}
    try:
        f = MutagenFile(path)
    except Exception:
        return out
    if keep_file:
        out["file"] = f
    if f and getattr(f, "info", None) is not None:
        try:
            out["duration"] = float(f.info.length)
        except (TypeError, ValueError, AttributeError):
            pass
    if not f or not f.tags:
        return out
    t, texts = f.tags, []
    ext = path.suffix.lower()
    if ext == ".mp3":
        out["title"] = str(t.get("TIT2", "") or "")
        out["artist"] = str(t.get("TPE1", "") or "")
        texts = [str(getattr(fr, "url", "") or fr) for k, fr in t.items() if not k.startswith("APIC")]
    elif ext in (".m4a", ".mp4"):
        out["title"] = (t.get("\xa9nam") or [""])[0]
        out["artist"] = (t.get("\xa9ART") or [""])[0]
        for k in ("\xa9cmt", "desc", "ldes", "purl"):
            texts += [str(v) for v in t.get(k, [])]
    else:
        out["title"] = (t.get("title") or [""])[0]
        out["artist"] = (t.get("artist") or [""])[0]
        for k in ("comment", "description", "purl", "url"):
            texts += t.get(k, [])
    out["text"] = " ".join(texts)
    return out


def embed(path: Path, jpeg: bytes):
    ext = path.suffix.lower()
    if ext == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=jpeg))
        tags.save(path, v2_version=3)
    elif ext in (".m4a", ".mp4"):
        f = MP4(path)
        if f.tags is None:
            f.add_tags()
        f.tags["covr"] = [MP4Cover(jpeg, imageformat=MP4Cover.FORMAT_JPEG)]
        f.save()
    else:
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", jpeg
        pic.width, pic.height = Image.open(io.BytesIO(jpeg)).size
        pic.depth = 24
        if ext == ".flac":
            f = FLAC(path)
            f.clear_pictures()
            f.add_picture(pic)
        else:
            f = MutagenFile(path)  # .ogg may hold Vorbis, Opus or FLAC audio
            if f is None or not isinstance(f, (OggOpus, OggVorbis, OggFLAC)):
                raise ValueError("not a recognised Ogg file")
            if f.tags is None:
                f.add_tags()
            f["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
        f.save()


# ---------------------------------------------------------------- image sources

def youtube_search(query: str, n: int):
    """Return (results, error message)."""
    command = ytdlp_command()
    if not command:
        return [], f"yt-dlp is not installed ({install_hint('yt-dlp')})"
    try:
        r = subprocess.run(
            [*command, "--no-warnings", "--flat-playlist", "-J", f"ytsearch{n}:{query}"],
            timeout=90, **subprocess_text(),
        )
    except subprocess.TimeoutExpired:
        return [], "YouTube search timed out"
    except OSError as e:
        return [], f"could not run yt-dlp: {e}"
    if r.returncode != 0:
        err = (r.stderr.strip().splitlines() or ["unknown error"])[-1]
        return [], f"YouTube search failed: {err[:150]}"
    try:
        entries = json.loads(r.stdout).get("entries") or []
    except (json.JSONDecodeError, AttributeError):
        return [], "YouTube search returned something unexpected"
    return [e for e in entries if isinstance(e, dict) and e.get("id")], ""


def soundcloud_search(query: str, n: int):
    """Fallback search on SoundCloud (for underground / SoundCloud-only artists like prod.neonstorm)."""
    command = ytdlp_command()
    if not command:
        return [], ""
    try:
        r = subprocess.run(
            [*command, "--no-warnings", "--flat-playlist", "-J", f"scsearch{n}:{query}"],
            timeout=90, **subprocess_text(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return [], ""
    if r.returncode != 0:
        return [], ""
    try:
        entries = json.loads(r.stdout).get("entries") or []
    except (json.JSONDecodeError, AttributeError):
        return [], ""
    return [e for e in entries if isinstance(e, dict) and (e.get("url") or e.get("webpage_url"))], ""


def download_media_thumbnail(url: str) -> bytes:
    """Download a thumbnail from any yt-dlp-supported URL (e.g. SoundCloud) or direct image URL."""
    if re.search(r"\.(?:jpe?g|png|webp)(?:\?.*)?$", url, re.IGNORECASE):
        try:
            data = fetch_url(url, timeout=20)
            Image.open(io.BytesIO(data)).verify()
            return data
        except Exception:
            return b""
    command = ytdlp_command()
    if not command:
        return b""
    try:
        r = subprocess.run([*command, "--no-warnings", "--print", "%(thumbnail)s", url],
                           timeout=60, **subprocess_text())
    except (subprocess.TimeoutExpired, OSError):
        return b""
    thumb = (r.stdout.strip().splitlines() or [""])[-1].strip()
    if not thumb.startswith("http"):
        return b""
    candidates = [thumb]
    # SoundCloud sometimes returns -original.jpg URLs that 404; -t500x500.jpg is reliably served
    if "sndcdn.com" in thumb and "-original." in thumb:
        candidates.append(thumb.replace("-original.", "-t500x500."))
    for u in candidates:
        try:
            data = fetch_url(u, timeout=20)
            if Image.open(io.BytesIO(data)).width > 120:
                return data
        except Exception:
            continue
    return b""


def _extract_embedded_art(path: Path) -> bytes:
    """Read raw embedded cover art bytes from an audio file, or b'' if none."""
    ext = path.suffix.lower()
    try:
        if ext == ".flac":
            pics = FLAC(path).pictures
            return pics[0].data if pics else b""
        if ext == ".mp3":
            apics = ID3(path).getall("APIC")
            return apics[0].data if apics else b""
        if ext in (".m4a", ".mp4"):
            covr = (MP4(path).tags or {}).get("covr")
            return bytes(covr[0]) if covr else b""
        if ext in (".ogg", ".opus"):
            f = MutagenFile(path)
            raw = (f.tags or {}).get("metadata_block_picture") if f else None
            if raw:
                return Picture(base64.b64decode(raw[0])).data
    except Exception:
        pass
    return b""


def sibling_album_art(path: Path) -> tuple:
    """If this song sits in an album folder (not Singles/Music) where another track already has art, reuse it."""
    folder_name = path.parent.name.casefold()
    if folder_name in {"singles", "music", "downloads", "mixes", "playlists", "unknown album", "unknown", ""}:
        return b"", ""
    try:
        siblings = sorted(p for p in path.parent.iterdir()
                          if p.is_file() and p != path and not p.name.startswith("._") and p.suffix.lower() in AUDIO_EXTS)
    except OSError:
        return b"", ""
    for sib in siblings[:20]:
        data = _extract_embedded_art(sib)
        if data:
            return data, f"album cover from {sib.name}"
    return b"", ""


def search_queries(path: Path, tags: dict) -> list:
    """
    Searches to try, best first: the song's tags, then the filename, then both
    with the symbols stripped. Tags can be wrong (e.g. mis-tagged by Picard),
    so the filename is always tried too.
    """
    def tidy(text):
        return re.sub(r"\s+", " ", NOISE_RE.sub("", clean_text(text))).strip(" -_")

    raw = []
    if tags["title"] and tags["artist"]:
        raw.append(tidy(f'{tags["artist"]} {tags["title"]}'))
    raw.append(tidy(path.stem))
    if tags["title"] and not tags["artist"]:
        raw.append(tidy(tags["title"]))
    raw += [" ".join(word_list(q)) for q in list(raw)]
    queries, seen = [], set()
    for q in raw:
        if q and q.casefold() not in seen:
            seen.add(q.casefold())
            queries.append(q)
    return queries


def download_thumbnail(video_id: str) -> bytes:
    for name in ("maxresdefault", "sddefault", "hqdefault"):
        try:
            data = fetch_url(f"https://i.ytimg.com/vi/{video_id}/{name}.jpg", timeout=20)
            # YouTube serves a 120x90 placeholder when a size doesn't exist
            if Image.open(io.BytesIO(data)).width > 120:
                return data
        except Exception:
            continue
    return b""


def to_jpeg(data: bytes, crop: bool, quality: int) -> bytes:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    if crop and img.width != img.height:
        side = min(img.size)
        left, top = (img.width - side) // 2, (img.height - side) // 2
        img = img.crop((left, top, left + side, top + side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def resolve_job(job: Job, opts: dict) -> Job:
    """Find an image for one song. Runs in a worker thread, never prompts or raises."""
    if STOP.is_set():
        job.status, job.source = "failed", "stopped before searching"
        return job
    try:
        return _resolve_job(job, opts)
    except Exception as e:
        job.status, job.source = "failed", f"unexpected error: {e}"
        return job


def _resolve_job(job: Job, opts: dict) -> Job:
    path = job.path
    if opts["sidecar_images"] and not job.video_id:
        for ext in IMAGE_EXTS:
            side = path.with_suffix(ext)
            if side.is_file():
                try:
                    job.image = side.read_bytes()
                    Image.open(io.BytesIO(job.image)).verify()
                except Exception:
                    log(f"! {side.name} isn't a readable image, ignoring it")
                    job.image = b""
                    continue
                job.source, job.status = f"sidecar {side.name}", "ready"
                return job

    if job.media_url:
        job.image = download_media_thumbnail(job.media_url)
        job.status = "ready" if job.image else "failed"
        if not job.image:
            job.source = f"could not download thumbnail for {job.media_url}"
        return job

    tags = read_tags(path)
    for text in (() if job.video_id else (path.stem, tags["text"])):
        m = YT_ID_RE.search(text)
        if m:
            job.video_id, job.source = m.group(1), f"video id {m.group(1)} from file"
            break

    if not job.video_id:
        queries = search_queries(path, tags)
        if not queries:
            job.status, job.source = "failed", "nothing to search for"
            return job
        seen, pool, error = set(), [], ""
        for query in queries:
            if STOP.is_set():
                break
            results, error = youtube_search(query, opts["search_results"])
            for e in results:
                score = match_score(query, e.get("title", ""))
                # a one-word search ("Guts") matches too many unrelated videos to trust
                if score >= opts["min_match"] and len(word_list(query)) >= 2:
                    job.query, job.video_id = query, e["id"]
                    job.source = f'search "{query}" -> {e.get("title", "")} ({score:.0%} match)'
                    break
                if e["id"] not in seen:
                    seen.add(e["id"])
                    pool.append((score, query, e))
            if job.video_id:
                break
        if not job.video_id:
            # Try SoundCloud search (essential for SoundCloud-only producers like prod.neonstorm)
            if not STOP.is_set() and queries:
                sc_results, _ = soundcloud_search(queries[0], opts["search_results"])
                best_sc = None
                for e in sc_results:
                    sc_title = f"{e.get('uploader') or ''} {e.get('title') or ''}".strip()
                    score = max(match_score(queries[0], e.get("title", "")), match_score(queries[0], sc_title))
                    if score >= min(opts["min_match"], 0.75) and (best_sc is None or score > best_sc[0]):
                        best_sc = (score, e)
                if best_sc:
                    score, e = best_sc
                    sc_url = e.get("webpage_url") or e.get("url") or ""
                    if sc_url:
                        img = download_media_thumbnail(sc_url)
                        if img:
                            job.query, job.media_url, job.image = queries[0], sc_url, img
                            job.source = f'SoundCloud "{queries[0]}" -> {e.get("title", "")} ({score:.0%} match)'
                            job.status = "ready"
                            return job
            # Fall back to another track's embedded cover in the exact same album folder
            sib_img, sib_src = sibling_album_art(path)
            if sib_img:
                job.image, job.source, job.status = sib_img, sib_src, "ready"
                return job
            if not pool:
                job.query = queries[0]
                job.status, job.source = "failed", error or f"no search results for {len(queries)} different searches"
                return job
            # nothing exact: offer the closest results from all searches
            pool.sort(key=lambda t: -t[0])
            job.query = pool[0][1]
            job.candidates = [e for _, _, e in pool[: opts["search_results"] + 3]]
            job.status = "unsure"
            return job

    job.image = download_thumbnail(job.video_id)
    job.status = "ready" if job.image else "failed"
    if not job.image:
        job.source = f"could not download thumbnail for {job.video_id} (offline?)"
    return job


def review(job: Job) -> None:
    """Ask the user to choose for a song without an exact match."""
    print(f"\n? {job.path.name}")
    print(f'  no exact match for "{job.query}". Top results:')
    for i, e in enumerate(job.candidates, 1):
        print(f'    {i}. {e.get("title", "")}  [{e.get("channel") or e.get("uploader") or ""}]')
    while True:
        ans = input(f"  pick 1-{len(job.candidates)}, paste a YouTube URL/ID, or Enter to skip: ").strip()
        if not ans:
            job.status, job.source = "failed", "skipped by you"
            return
        if ans.isdigit() and 1 <= int(ans) <= len(job.candidates):
            e = job.candidates[int(ans) - 1]
            job.video_id, job.source = e["id"], f'you picked -> {e.get("title", "")}'
            break
        m = YT_ID_RE.search(ans) or BARE_ID_RE.fullmatch(ans)
        if m:
            job.video_id = m.group(1) if m.re is YT_ID_RE else m.group(0)
            job.source = f"you pasted {job.video_id}"
            break
        print("  didn't understand that")
    job.image = download_thumbnail(job.video_id)
    job.status = "ready" if job.image else "failed"
    if not job.image:
        job.source = f"could not download thumbnail for {job.video_id} (offline?)"


# ---------------------------------------------------------------- main

def _probe(path: Path, entry: str) -> str:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", entry,
                        "-of", "default=nw=1:nk=1", str(path)], timeout=60, **subprocess_text())
    return r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""


def move_to_trash(path: Path) -> bool:
    """Move a file to the Trash (recoverable). Returns False if that isn't possible."""
    if sys.platform != "darwin":
        return False
    script = 'on run argv\ntell application "Finder" to delete (POSIX file (item 1 of argv) as alias)\nend run'
    r = subprocess.run(["osascript", "-e", script, str(path)], capture_output=True, timeout=60)
    return r.returncode == 0 and not path.exists()


def convert_webm(path: Path):
    """
    Copy a .webm's audio into an Ogg file (.opus or .ogg) without re-encoding,
    check it, then move the .webm to the Trash. Returns (new_path or None, message).
    """
    if STOP.is_set():
        return None, "stopped before converting"
    try:
        codec = _probe(path, "stream=codec_name")
        ext = {"opus": ".opus", "vorbis": ".ogg"}.get(codec)
        if not ext:
            if not codec:
                return None, "file is corrupted or unreadable (invalid container/audio stream)"
            return None, f"audio is {codec}, can't convert without re-encoding"
        out = path.with_suffix(ext)
        if out.exists():
            return None, f"{out.name} already exists, not overwriting it"
        tmp = temp_path(out.with_suffix(""), f".converting{ext}")
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:a:0", "-c:a", "copy",
                            "-map_metadata", "0", str(tmp)], timeout=1800, **subprocess_text())
        if r.returncode != 0:
            tmp.unlink(missing_ok=True)
            return None, f"ffmpeg failed: {(r.stderr.strip().splitlines() or ['?'])[-1][:150]}"
        # make sure the copy is complete before touching the original
        new = MutagenFile(tmp)
        src_len = float(_probe(path, "format=duration") or 0)
        if new is None or (src_len and abs(new.info.length - src_len) > 2):
            tmp.unlink(missing_ok=True)
            return None, "converted file didn't check out, original kept"
        os.replace(tmp, out)
        if move_to_trash(path):
            return out, f"converted to {out.name} (original .webm moved to the Trash)"
        return out, f"converted to {out.name} (original .webm kept; delete it yourself)"
    except Exception as e:
        return None, f"conversion failed: {e}"


def search_link(job: Job) -> str:
    q = job.query or clean_text(job.path.stem)
    return "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(q)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="files/folders (default: album_art.folders from the config)")
    ap.add_argument("--config", help="path to a config.toml")
    ap.add_argument("--list-missing", action="store_true", help="only list songs without art")
    ap.add_argument("--dry-run", action="store_true", help="find art but don't write it")
    ap.add_argument("--force", action=argparse.BooleanOptionalAction, default=None, help="replace art that's already there")
    ap.add_argument("--url", help="use this YouTube link/ID for the given song (implies --force)")
    ap.add_argument("--retry", action="store_true", help=f"re-run the songs listed in {FAILED_LIST.name}")
    ap.add_argument("--convert-webm", action=argparse.BooleanOptionalAction, default=None,
                    help="convert .webm files to .opus (no quality loss) so they can hold art")
    ap.add_argument("--auto", action="store_true", help="never ask; skip songs without an exact match")
    ap.add_argument("--crop", action=argparse.BooleanOptionalAction, default=None, help="crop covers to a square (--no-crop keeps the 16:9 thumbnail)")
    ap.add_argument("--min-match", type=float, help="0-1, how closely a title must match to auto-accept (default 1.0)")
    ap.add_argument("--workers", type=int, choices=range(1, 65), metavar="1-64", help="parallel searches/downloads")
    ap.add_argument("--no-progress", action="store_true", help="hide progress bars")
    args = ap.parse_args()

    cfg = load_config(args.config)
    start_log("album-art", cfg)
    opts = dict(cfg["album_art"])
    for name in ("force", "convert_webm", "crop"):
        if getattr(args, name) is not None:
            opts[name] = getattr(args, name)
    if args.min_match is not None:
        if not 0 <= args.min_match <= 1:
            sys.exit("--min-match must be between 0 and 1")
        opts["min_match"] = args.min_match
    workers = max(1, min(64, args.workers or cfg["workers"]))
    quiet = args.no_progress

    if args.retry:
        if not FAILED_LIST.exists():
            sys.exit(f"Nothing to retry ({FAILED_LIST.name} not found).")
        args.paths = [l for l in FAILED_LIST.read_text(encoding="utf-8").splitlines() if l.strip()]
    url_id, media_url = None, None
    if args.url:
        raw_url = args.url.strip()
        if len(args.paths) != 1:
            sys.exit("--url needs exactly one song path and a YouTube/SoundCloud/image link or 11-character YouTube ID.")
        m = YT_ID_RE.search(raw_url) or BARE_ID_RE.fullmatch(raw_url)
        if m:
            url_id = m.group(1) if m.re is YT_ID_RE else m.group(0)
        elif raw_url.startswith(("http://", "https://")):
            media_url = raw_url
        else:
            sys.exit("--url needs a YouTube link/ID, SoundCloud link, or direct image URL.")
        opts["force"] = True

    paths = args.paths or [resolve(f, cfg["music_dir"]) for f in opts["folders"]]
    if cfg.get("_path"):
        log(f"Using config {cfg['_path']}")
    require_places(paths)
    files = list(find_audio(paths, AUDIO_EXTS | UNSUPPORTED_EXTS))
    unsupported = {p: f"{p.suffix} can't hold cover art (use --convert-webm)" if p.suffix.lower() == ".webm"
                   else f"{p.suffix} can't hold cover art (convert to m4a/mp3/flac first)"
                   for p in files if p.suffix.lower() in UNSUPPORTED_EXTS}
    files = [p for p in files if p.suffix.lower() in AUDIO_EXTS]
    log(f"Found {len(files)} songs in {len(paths)} location(s).")

    webms = [p for p in unsupported if p.suffix.lower() == ".webm"]
    if opts["convert_webm"] and webms and not args.list_missing and not args.dry_run:
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            log(f"! --convert-webm needs ffmpeg ({install_hint('ffmpeg')}); skipping conversion")
        else:
            with ThreadPoolExecutor(min(workers, 4)) as pool:
                converted = list(progress(pool.map(convert_webm, webms), len(webms), "Converting webm", quiet))
            for src, (new, msg) in zip(webms, converted):
                log(f"{'↻' if new else '✗'} {src.name}: {msg}")
                if new:
                    del unsupported[src]
                    files.append(new)
                else:
                    unsupported[src] = msg
    with ThreadPoolExecutor(workers) as pool:
        # 1. which songs need art
        if opts["force"] and not args.list_missing:
            missing = files
        else:
            flags = list(progress(pool.map(has_art, files), len(files), "Checking art", quiet))
            missing = [p for p, ok in zip(files, flags) if not ok]
        log(f"{len(files) - len(missing)} already have art, {len(missing)} need it.")

        if args.list_missing:
            for p in missing:
                log(f"  {p}")
            for p, why in unsupported.items():
                log(f"  {p}  ({why})")
            return

        # 2. search + download in parallel
        jobs = [Job(p, video_id=url_id or "", media_url=media_url or "",
                    source=f"you gave {url_id or media_url}" if (url_id or media_url) else "") for p in missing]
        jobs = list(progress(pool.map(lambda j: resolve_job(j, opts), jobs), len(jobs), "Finding art", quiet))

    # 3. ask about unsure matches (after the bars, so prompts aren't interleaved)
    unsure = [j for j in jobs if j.status == "unsure"]
    if unsure:
        if args.auto or not sys.stdin.isatty():
            for j in unsure:
                j.status, j.source = "failed", "no exact match (use without --auto to choose)"
        elif not STOP.is_set():
            print(f"\n{len(unsure)} song(s) need you to pick a match (Ctrl-C to skip the rest):")
            try:
                with normal_ctrl_c():
                    for j in unsure:
                        review(j)
            except (KeyboardInterrupt, EOFError):
                print("\nSkipping the rest.")
        for j in unsure:
            if j.status == "unsure":
                j.status, j.source = "failed", "skipped"

    # 4. write
    ready = [j for j in jobs if j.status == "ready"]
    if not args.dry_run and ready:
        def write(j: Job):
            if STOP.is_set():
                j.status, j.source = "failed", "stopped before writing"
                return j
            try:
                embed(j.path, to_jpeg(j.image, opts["crop"], opts["jpeg_quality"]))
                j.status = "done"
            except Exception as e:
                j.status, j.source = "failed", f"embed failed: {e}"
            return j
        with ThreadPoolExecutor(min(workers, 4)) as pool:  # disk-bound; don't thrash the drive
            list(progress(pool.map(write, ready), len(ready), "Adding art", quiet))

    # 5. report
    ok = [j for j in jobs if j.status in ("done", "ready")]
    failed = [j for j in jobs if j.status == "failed"]
    print()
    for j in ok:
        link = f"  https://youtu.be/{j.video_id}" if j.video_id else ""
        print(f"✓ {j.path.name}\n    {j.source}{link}")
    python = "python" if IS_WINDOWS else "python3"
    script = shell_quote(str(Path(__file__).resolve()))
    if failed or unsupported:
        print("\nStill without art:")
        for j in failed:
            print(f"✗ {j.path.name}\n    reason: {j.source or 'no match'}")
            print(f"    search: {search_link(j)}")
            print(f"    fix:    {python} {script} {shell_quote(str(j.path))} --url PASTE_LINK")
        for p, why in unsupported.items():
            print(f"✗ {p.name}\n    {why}")
    if (failed or unsupported) and not args.dry_run:
        FAILED_LIST.write_text("".join(f"{p}\n" for p in [j.path for j in failed] + list(unsupported)), encoding="utf-8")
        print(f"\nRe-run just these with:  {python} {script} --retry")
    elif not failed and not unsupported and args.retry and FAILED_LIST.exists():
        FAILED_LIST.unlink()
    print(f"\nDone. already had art: {len(files) - len(missing)}, "
          f"{'would add' if args.dry_run else 'added'}: {len(ok)}, "
          f"without art: {len(failed) + len(unsupported)}")


if __name__ == "__main__":
    install_stop_handler()
    sys.exit(main())
