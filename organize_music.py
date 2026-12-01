#!/usr/bin/env python3
"""
organize_music.py

Organize audio files into clean, media-server-friendly folder structures:
  Music/
  ├── Artist Name/
  │   ├── Album Name/
  │   │   ├── 01 - Track Title.mp3
  │   │   ├── 01 - Track Title.lrc
  │   │   └── 01 - Track Title.html
  │   └── folder.jpg (copied from Artist Art for Jellyfin / Plex)

Features:
  - Reads Artist, Album, Title, and Track from audio tags (MP3, FLAC, M4A, OGG, OPUS, WAV).
  - Falls back to filename parsing (Artist - Title) if tags are missing.
  - A song with no artist tag is also checked against its folder and Shazam; the artist found is written
    into its tags. A song nobody can name is left where it is, never filed as "Unknown Artist".
  - Re-checks songs already filed under "Unknown Artist" and moves them to their artist, or back where
    they came from.
  - Moves all sidecar files (.lrc, .lrc.bak, .html, .txt, sidecar images) together with the audio file.
  - Copies artist pictures to folder.jpg in the artist's folder for Jellyfin / Plex support.
  - Safely handles name collisions and avoids overwriting existing files.
  - Cleans up empty source directories after moving.
  - Dry run mode (--dry-run) to preview changes before anything moves.

Usage:
  python3 organize_music.py                # uses organize.folders from config.toml
  python3 organize_music.py --dry-run      # preview only, moves nothing
  python3 organize_music.py "YouTube"      # organize specific folder
  python3 organize_music.py --no-identify  # don't ask Shazam about songs with no artist
  python3 organize_music.py --move-unknown # file unnamed songs under "Unknown Artist" after all
"""

import argparse
import json
import os
import re
import shutil
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from common import (HERE, STOP, bold, cyan, dim, find_audio, folder_problem, green,
                    heading, install_stop_handler, load_config, log, progress,
                    red, require, resolve, section, start_log, windows_safe, yellow)

require("mutagen")
import mutagen
from mutagen import File as MutagenFile

import recover_artists
from artist_guess import PLACEHOLDER_NAMES, from_filename, is_placeholder
from fix_album_art import AUDIO_EXTS, UNSUPPORTED_EXTS, clean_text
from fix_misidentified_tags import parse_filename
from library_layout import album_key   # the same idea of "this is the same album" that `mt tidy` uses

# Characters not allowed in folder or file names on macOS, Linux, and Windows
ILLEGAL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f/\\:\*\?"<>\|]')
WHITESPACE_RE = re.compile(r'\s+')
SIDECAR_EXTS = {".lrc", ".bak", ".html", ".txt", ".jpg", ".jpeg", ".png", ".webp", ".nfo"}
# Linux and macOS allow 255 bytes in one name, and the file name itself needs room too, so a folder name that a
# messy tag made huge is cut here instead of failing with "File name too long"
MAX_NAME_BYTES = 200
# "Disc 1", "CD2", "Disk 03": a folder inside an album that players are happy with (Jellyfin and Plex read the disc
# number from the tags too), so songs sitting in one are left there instead of being flattened into the album folder,
# where the same track number on disc 2 would only collide
DISC_FOLDER_RE = re.compile(r"^(?:disc|disk|cd)[\s._-]*\d+\b", re.IGNORECASE)
EDITION_RE = re.compile(r"\s+(?:deluxe|expanded|remaster(?:ed)?|bonus(?:\s+tracks?)?)\b", re.IGNORECASE)
COMMON_IMAGES = {"folder.jpg", "cover.jpg", "artist.jpg", "album.jpg", "thumb.jpg"}
ALBUM_CACHE_FILE = HERE / "album_cache.json"

# Reject promotional sites, pirate watermarks, YouTube view counts, and scraper charts
JUNK_ALBUM_RE = re.compile(
    r"(?:https?://|www\.|\.(?:com|net|org|cn|ru|cc|to|xyz|me|io|top|site|tv|link|app)\b)"
    r"|(?:[【\[].*?(?:下载|无损|资源|xmwsyy|repack|flac|mp3).*?[】\]])"
    r"|(?:下载|无损音乐|視聴|views?\b|vistas?\b|visualizaciones\b|subscribe|bilibili|youtube|sound-?cloud|free download|album rip)"
    r"|(?:\b(?:billboard|hottest \d+|top \d+|chart|charts|shazam|various artists|compilation|greatest hits|now that[\x27\x27]s what i call|playlist|dj mix|best of|tik\s?tok)\b)"
    r"|(?:精选|精選|大全|神曲|ヒット|ランキング)",
    re.IGNORECASE,
)


def load_album_cache() -> dict:
    """Load cached track -> album mappings from disk."""
    if ALBUM_CACHE_FILE.is_file():
        try:
            with open(ALBUM_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
            # an answer like "Unknown" or "null" from an older run is not an album: look those songs up again
            return {k: v for k, v in cache.items() if not (isinstance(v, str) and is_placeholder(v))}
        except Exception:
            return {}
    return {}


def save_album_cache(cache: dict) -> None:
    """Persist cached track -> album mappings to disk safely."""
    try:
        tmp = ALBUM_CACHE_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        tmp.replace(ALBUM_CACHE_FILE)
    except Exception:
        pass


def clean_query_title(title: str) -> str:
    """Strip bracketed noise, featuring artists, and remaster suffixes for search."""
    t = re.sub(r'[\(\[\{].*?[\)\]\}]', '', str(title)).strip()
    t = re.sub(r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$', '', t, flags=re.IGNORECASE).strip()
    return t or str(title)


def lookup_track_album(artist: str, title: str) -> Optional[str]:
    """
    Search LRCLIB and iTunes to find the official studio album for a loose track.
    Distinguishes true standalone singles from studio albums, rejecting watermarks,
    promotional sites, and YouTube view counts. Returns clean album name or None.
    """
    if not artist or not title:
        return None

    clean_t = clean_query_title(title)
    clean_a = re.sub(r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$', '', str(artist), flags=re.IGNORECASE).strip() or artist

    # 1. Try LRCLIB API search (fast, rich multilingual catalog with full metadata)
    try:
        params = urllib.parse.urlencode({'track_name': clean_t, 'artist_name': clean_a})
        url = f"https://lrclib.net/api/search?{params}"
        req = urllib.request.Request(url, headers={'User-Agent': 'music-tools-organizer/1.0'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            if isinstance(data, list) and data:
                raw_candidates = []
                for item in data[:15]:
                    alb = (item.get('albumName') or '').strip()
                    if not alb:
                        continue
                    low = alb.lower()
                    if low in ('unknown', 'unknown album', 'single', 'singles', 'none', 'null', 'nan'):
                        continue
                    if low.endswith(' - single') or low.endswith(' (single)'):
                        continue
                    if re.match(r'^\d{1,2}:\d{2}$', alb) or alb.isdigit():
                        continue
                    if JUNK_ALBUM_RE.search(alb):
                        continue
                    raw_candidates.append(alb)

                if raw_candidates:
                    clean_t_low = clean_t.lower()
                    non_title = []
                    title_matches = []
                    for alb in raw_candidates:
                        norm = re.sub(r'[\(\[\{].*?[\)\]\}]', '', alb).strip()
                        norm = re.sub(r'\s+EP\b', '', norm, flags=re.IGNORECASE).strip()
                        target = norm or alb
                        if target.lower() == clean_t_low:
                            title_matches.append((target, alb))
                        else:
                            non_title.append((target, alb))

                    # Prefer multi-track studio album if available
                    if non_title:
                        counts = Counter(t[0].lower() for t in non_title)
                        best_norm_low, _ = counts.most_common(1)[0]
                        for target, orig in non_title:
                            if target.lower() == best_norm_low:
                                return target

                    # If only title matches exist, check if any raw candidate indicated an EP/Soundtrack
                    for target, orig in title_matches:
                        if re.search(r'\b(?:EP|LP|Album|Deluxe|Edition|Soundtrack|OST)\b', orig, re.IGNORECASE) or re.search(r'[\(\[\{]', orig):
                            return target
    except Exception:
        pass

    # 2. Try iTunes Search API
    try:
        term = f"{clean_a} {clean_t}".strip()
        params = urllib.parse.urlencode({'term': term, 'entity': 'song', 'limit': 5})
        url = f"https://itunes.apple.com/search?{params}"
        req = urllib.request.Request(
            url,
            headers={
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            results = data.get('results', [])
            for r in results:
                album = (r.get('collectionName') or '').strip()
                track_count = r.get('trackCount', 0)
                if not album:
                    continue
                low_album = album.lower()
                if low_album.endswith(' - single') or low_album.endswith(' (single)') or (low_album.endswith(' - ep') and track_count <= 2):
                    continue
                if track_count <= 2 and clean_t.lower() in low_album:
                    continue
                if JUNK_ALBUM_RE.search(album):
                    continue
                return album
    except Exception:
        pass

    return None


def resolve_missing_albums(
    tracks_to_lookup: List[Tuple[str, str]],
    cache: dict,
    max_workers: int = 8,
    hide_progress: bool = False,
) -> dict:
    """Look up albums in parallel for distinct (artist, title) pairs not in cache."""
    needed = [(a, t) for a, t in set(tracks_to_lookup) if f"{a.lower()} // {clean_query_title(t).lower()}" not in cache]
    if not needed:
        return cache

    def worker(item):
        if STOP.is_set():
            return item, None
        a, t = item
        album = lookup_track_album(a, t)
        return item, album

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for (a, t), album in progress(pool.map(worker, needed), len(needed), "Finding albums for loose songs", hide_progress):
            if STOP.is_set():
                break
            key = f"{a.lower()} // {clean_query_title(t).lower()}"
            cache[key] = album or ""

    save_album_cache(cache)
    return cache


def sanitize_name(name: str, fallback: str = "Unknown") -> str:
    """Normalize and clean a directory or file name for filesystem safety."""
    if not name:
        return fallback
    text = unicodedata.normalize("NFKC", str(name)).strip()
    # Replace slashes and colons with sensible separators
    text = text.replace("/", "-").replace("\\", "-").replace(":", " - ")
    text = ILLEGAL_CHARS_RE.sub("", text)
    text = WHITESPACE_RE.sub(" ", text).strip(" ._-")
    if len(text.encode("utf-8")) > MAX_NAME_BYTES:
        text = text.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", "ignore").strip(" ._-")
    return windows_safe(text or fallback)


def read_track_meta(path: Path) -> dict:
    """Extract artist, album, title, and track number from mutagen tags or filename."""
    meta = {
        "artist": "",
        "album": "",
        "title": "",
        "track": None,
        "artist_from": "",         # "tags", "filename" or "" (nobody named)
        "title_from_tag": False,
        "placeholder_tag": False,  # the file's Artist tag literally says "Unknown Artist" or the like
        "duration": None,
    }
    stem = clean_text(path.stem)
    try:
        f = MutagenFile(path, easy=True)
        try:
            meta["duration"] = float(f.info.length)
        except (AttributeError, TypeError, ValueError):
            pass
        if f and getattr(f, "tags", None):
            tags = f.tags
            albumartists = tags.get("albumartist") or tags.get("album_artist") or []
            artists = tags.get("artist") or []
            chosen_artist = albumartists[0] if albumartists else (artists[0] if artists else "")
            if chosen_artist:
                meta["artist"] = str(chosen_artist).strip()
            albums = tags.get("album") or []
            if albums:
                meta["album"] = str(albums[0]).strip()
            titles = tags.get("title") or []
            if titles:
                meta["title"] = str(titles[0]).strip()
            tracks = tags.get("tracknumber") or []
            if tracks:
                m = re.match(r"^(\d{1,3})", str(tracks[0]).strip())
                if m:
                    meta["track"] = m.group(1).zfill(2)
    except Exception:
        pass

    meta["placeholder_tag"] = bool(meta["artist"]) and is_placeholder(meta["artist"])
    for key in ("artist", "album"):   # a tag that literally says "null" is a missing tag
        if is_placeholder(meta[key]):
            meta[key] = ""
    meta["title_from_tag"] = bool(meta["title"])
    if meta["artist"]:
        meta["artist_from"] = "tags"

    # Fallback parsing from filename if artist or title missing
    if not (meta["artist"] and meta["title"]):
        artist, title = from_filename(path.stem)
        if artist:
            if not meta["artist"]:
                meta["artist"], meta["artist_from"] = artist, "filename"
            if not meta["title"]:
                meta["title"] = title
        parsed = parse_filename(stem)
        if not meta["track"] and parsed.get("track"):
            meta["track"] = str(parsed["track"]).zfill(2)

    if not meta["title"]:
        meta["title"] = stem

    return meta


def find_sidecars(audio_path: Path) -> List[Path]:
    """Find accompanying files (lyrics, html, images) that share the same stem."""
    stem = audio_path.stem
    parent = audio_path.parent
    sidecars = []
    try:
        for f in parent.iterdir():
            if f.is_file() and f != audio_path:
                if f.name.lower() in COMMON_IMAGES and stem.lower() not in COMMON_IMAGES:
                    continue
                # Starts with the same stem: song.lrc, song.html, song.lrc.bak, song.jpg
                if f.name == stem + f.suffix or f.name.startswith(stem + "."):
                    ext = f.suffix.lower()
                    if ext in SIDECAR_EXTS or (f.name.endswith(".lrc.bak")):
                        sidecars.append(f)
    except OSError:
        pass
    return sorted(sidecars)


@dataclass
class MovePlan:
    source_audio: Path
    dest_audio: Path
    sidecars: List[Tuple[Path, Path]] = field(default_factory=list)
    artist: str = ""
    album: str = ""
    title: str = ""
    is_noop: bool = False
    auto_album: bool = False
    error: str = ""
    warnings: List[str] = field(default_factory=list)   # companion files left behind (the song itself moved)


def match_existing_dir(parent: Path, name: str) -> Path:
    """If a subfolder with this name (or case-insensitive / Unicode NFKC equivalent) already exists, reuse it."""
    if parent.is_dir():
        try:
            norm_name = unicodedata.normalize("NFKC", name).lower()
            for entry in parent.iterdir():
                if entry.is_dir() and unicodedata.normalize("NFKC", entry.name).lower() == norm_name:
                    return entry
        except OSError:
            pass
    return parent / name


def album_identity(name: str, artist: str = "") -> str:
    """What makes two album folder names the same album: case, punctuation, quote and dash styles, a leading
    "Artist - ", a trailing "- EP", and bracketed or "Deluxe" additions are all ignored. "" = nothing to compare."""
    base = re.sub(r'[\(\[\{].*?[\)\]\}]', '', unicodedata.normalize("NFKC", name)).strip()
    base = EDITION_RE.sub('', base).strip()
    return album_key(base, artist) or album_key(name, artist)


def _audio_count(folder: Path) -> int:
    try:
        return sum(1 for f in folder.iterdir() if f.suffix.lower() in AUDIO_EXTS | UNSUPPORTED_EXTS)
    except OSError:
        return 0


def match_existing_album_dir(artist_dir: Path, album_name: str) -> Path:
    """
    Find the album subfolder inside artist_dir this album already lives in, so a song never starts a second folder
    for an album that has one (that is what `mt tidy` merges, so the organizer must not recreate them).
    1. Exact match (case-insensitive + Unicode NFKC).
    2. The same album written another way: 'TIMELY!!' / 'Timely', 'WE DON'T TRUST YOU' with a curly or straight
       apostrophe, 'SUGAR RUSH' / 'Sugar Rush - EP', a dash or a hyphen, 'OK Computer' / 'OK Computer (Deluxe)'.
       When several folders qualify, the one with the most songs wins, like in `mt tidy`.
    """
    if not artist_dir.is_dir() or not album_name:
        return artist_dir / album_name

    norm_target = unicodedata.normalize("NFKC", album_name).lower()
    target_id = album_identity(album_name, artist_dir.name)
    same_album = []
    try:
        for entry in artist_dir.iterdir():
            if not entry.is_dir():
                continue
            if unicodedata.normalize("NFKC", entry.name).lower() == norm_target:
                return entry  # Exact match!
            if target_id and len(target_id) >= 3 and album_identity(entry.name, artist_dir.name) == target_id:
                same_album.append(entry)
    except OSError:
        pass

    if same_album:
        return min(same_album, key=lambda e: (-_audio_count(e), len(e.name), e.name))
    return artist_dir / album_name


def _claimed_key(path: Path) -> str:
    """A destination as the file system sees it: Unicode-normalised and case-folded, because the default macOS
    and Windows file systems treat 'Song.mp3' and 'song.mp3' (or an NFD and an NFC name) as one file."""
    return unicodedata.normalize("NFC", str(path)).casefold()


def plan_move(
    audio_path: Path,
    music_dir: Path,
    fallback_artist: str = "Unknown Artist",
    fallback_album: str = "Singles",
    planned_dirs: Optional[Dict[str, str]] = None,
    planned_albums: Optional[Dict[str, Dict[str, str]]] = None,
    resolved_album: Optional[str] = None,
    track_meta: Optional[dict] = None,
    claimed: Optional[set] = None,
) -> MovePlan:
    """Determine destination paths for the audio file and its sidecars."""
    meta = track_meta if track_meta is not None else read_track_meta(audio_path)
    raw_artist = meta["artist"] or fallback_artist
    raw_album = meta["album"]
    was_auto_album = False

    # Filter out single-track placeholder album names
    if not raw_album or raw_album.lower() in ("youtube", raw_artist.lower(), meta["title"].lower()) or is_placeholder(raw_album):
        if resolved_album and not is_placeholder(resolved_album):
            raw_album = resolved_album
            was_auto_album = True
        else:
            raw_album = fallback_album

    safe_artist = sanitize_name(raw_artist, fallback_artist)
    safe_album = sanitize_name(raw_album, fallback_album) if raw_album and raw_album.lower() not in ("none", "flat", "") else ""

    artist_dir = match_existing_dir(music_dir, safe_artist)
    if artist_dir.is_dir():
        safe_artist = artist_dir.name
    elif planned_dirs is not None:
        lower_a = unicodedata.normalize("NFKC", safe_artist).lower()
        if lower_a in planned_dirs:
            safe_artist = planned_dirs[lower_a]
            artist_dir = music_dir / safe_artist
        else:
            planned_dirs[lower_a] = safe_artist
    else:
        safe_artist = artist_dir.name

    if safe_album:
        dest_dir = match_existing_album_dir(artist_dir, safe_album)
        if dest_dir.is_dir():
            safe_album = dest_dir.name
        elif planned_albums is not None:
            norm_a = unicodedata.normalize("NFKC", safe_artist).lower()
            base_alb = album_identity(safe_album, safe_artist) or safe_album.lower()
            artist_plans = planned_albums.setdefault(norm_a, {})
            if base_alb in artist_plans:
                safe_album = artist_plans[base_alb]
                dest_dir = artist_dir / safe_album
            else:
                artist_plans[base_alb] = safe_album
        else:
            safe_album = dest_dir.name
    else:
        dest_dir = artist_dir

    # Destination filename keeps the original audio filename
    dest_audio = dest_dir / audio_path.name
    try:
        is_noop = audio_path.samefile(dest_audio)
    except (OSError, ValueError):
        is_noop = (audio_path.resolve() == dest_audio.resolve()) if dest_audio.exists() and audio_path.exists() else (audio_path == dest_audio)

    # Collision resolution if a different file already exists at dest_audio
    if not is_noop and dest_audio.exists():
        try:
            if audio_path.samefile(dest_audio):
                is_noop = True
        except (OSError, ValueError):
            pass

    if not is_noop and DISC_FOLDER_RE.match(audio_path.parent.name):
        try:
            is_noop = audio_path.parent.parent.samefile(dest_dir)   # already in its album, in a disc folder
        except OSError:
            pass
        if is_noop:
            dest_audio = audio_path

    # A different file at the destination, or one an earlier song in this same run is already going to: take a
    # free name instead. (Plans are all made before anything moves, so "does it exist yet?" alone would let two
    # same-named songs pick the same destination and the second would replace the first.)
    if not is_noop and (dest_audio.exists() or _claimed_key(dest_audio) in (claimed or ())):
        counter = 2
        stem = audio_path.stem
        ext = audio_path.suffix
        while dest_audio.exists() or _claimed_key(dest_audio) in (claimed or ()):
            dest_audio = dest_dir / f"{stem} ({counter}){ext}"
            counter += 1
    if claimed is not None:
        claimed.add(_claimed_key(dest_audio))

    # Plan sidecar moves to match the new destination stem
    sidecar_moves = []
    old_stem = audio_path.stem
    new_stem = dest_audio.stem
    for s in find_sidecars(audio_path):
        suffix_part = s.name[len(old_stem):]
        dest_sidecar = dest_dir / f"{new_stem}{suffix_part}"
        sidecar_moves.append((s, dest_sidecar))

    return MovePlan(
        source_audio=audio_path,
        dest_audio=dest_audio,
        sidecars=sidecar_moves,
        artist=safe_artist,
        album=safe_album,
        title=meta["title"],
        is_noop=is_noop,
        auto_album=was_auto_album,
    )


def plan_return(audio_path: Path, dest_audio: Path, claimed: set) -> Optional[MovePlan]:
    """Put a song that was filed as unknown back at `dest_audio`, with its lyrics and cover files.
    None when something else is there now."""
    if os.path.lexists(dest_audio) or _claimed_key(dest_audio) in claimed:
        return None
    claimed.add(_claimed_key(dest_audio))
    sidecars = [(s, dest_audio.parent / (dest_audio.stem + s.name[len(audio_path.stem):]))
                for s in find_sidecars(audio_path)]
    return MovePlan(source_audio=audio_path, dest_audio=dest_audio, sidecars=sidecars)


def execute_plan(plan: MovePlan, dry_run: bool = False) -> bool:
    """Execute the file movements in a plan. Returns True when the song moved. Never replaces a file that is
    already there: the song is left where it is and reported. A lyrics or cover file that can't move is left
    behind with a warning (the song itself still counts as moved)."""
    if plan.is_noop:
        return True
    if dry_run:
        return True

    dest_dir = plan.dest_audio.parent
    if os.path.lexists(plan.dest_audio):   # planned as free, taken since: don't replace it
        plan.error = f"{plan.dest_audio.name} already exists there, so this song was left where it is"
        return False
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(plan.source_audio), str(plan.dest_audio))
    except OSError as e:
        plan.error = e.strerror or str(e)
        # a copy that stopped half way (disk full, drive unplugged) must not be mistaken for the song
        if plan.source_audio.exists() and plan.dest_audio.exists():
            try:
                plan.dest_audio.unlink()
            except OSError:
                pass
        return False
    for src_s, dst_s in plan.sidecars:
        if not src_s.exists():
            continue
        if os.path.lexists(dst_s):
            plan.warnings.append(f"{src_s.name} stays: {dst_s.name} is already in the new folder")
            continue
        try:
            shutil.move(str(src_s), str(dst_s))
        except OSError as e:
            plan.warnings.append(f"{src_s.name} stays: {e.strerror or e}")
    return True


def copy_jellyfin_artist_art(music_dir: Path, artist_name: str, artist_art_dir: Path, dry_run: bool = False) -> bool:
    """Ensure <music_dir>/<Artist>/ has the artist's picture as folder.jpg (Jellyfin, Plex) and artist.jpg (Plex,
    Navidrome, which only looks for artist.*), copied from the artist-picture folder. A picture already there is
    never replaced."""
    artist_dir = match_existing_dir(music_dir, artist_name)
    if not dry_run and not artist_dir.is_dir():
        return False
    if any((artist_dir / f"{base}{ext}").exists() for base in ("folder", "artist") for ext in (".jpg", ".jpeg", ".png")):
        return False

    # Look for matching picture in artist_art_dir
    candidates = [
        artist_art_dir / f"{artist_name}.jpg",
        artist_art_dir / f"{artist_name}.png",
        artist_art_dir / f"{artist_name}.jpeg",
    ]
    matched_cand = None
    for cand in candidates:
        if cand.is_file():
            matched_cand = cand
            break
    if not matched_cand and artist_art_dir.is_dir():
        lower_name = artist_name.lower()
        try:
            for f in artist_art_dir.iterdir():
                if f.is_file() and not f.name.startswith("._"):
                    if f.stem.lower() == lower_name and f.suffix.lower() in (".jpg", ".jpeg", ".png"):
                        matched_cand = f
                        break
        except OSError:
            pass

    if matched_cand:
        if not dry_run:
            ext = ".png" if matched_cand.suffix.lower() == ".png" else ".jpg"   # a PNG isn't saved under a .jpg name
            try:
                artist_dir.mkdir(parents=True, exist_ok=True)
                for base in ("folder", "artist"):
                    shutil.copyfile(str(matched_cand), str(artist_dir / f"{base}{ext}"))
            except OSError:
                return False
        return True
    return False


def clean_empty_directories(folders: List[Path], root_dir: Path) -> int:
    """Remove empty source directories up to root_dir, ignoring .DS_Store."""
    removed = 0
    resolved_root = root_dir.resolve()
    # Sort paths deepest first
    dirs_to_check = sorted(set(folders), key=lambda p: len(p.parts), reverse=True)
    for d in dirs_to_check:
        curr = d.resolve()
        while curr != resolved_root and curr.is_relative_to(resolved_root):
            try:
                entries = list(curr.iterdir())
                # If only .DS_Store or Thumbs.db, remove them
                junk = [e for e in entries if e.name in (".DS_Store", "Thumbs.db")]
                if len(junk) == len(entries):
                    for j in junk:
                        j.unlink(missing_ok=True)
                    curr.rmdir()
                    removed += 1
                    curr = curr.parent
                else:
                    break
            except OSError:
                break
    return removed


def main(argv: list = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    install_stop_handler()

    parser = argparse.ArgumentParser(
        prog="organize_music.py",
        description="Organize audio files into Artist/Album/ folders with accompanying lyrics and artist photos.",
    )
    parser.add_argument("paths", nargs="*", help="Folders or files to organize (default: organize.folders in config)")
    parser.add_argument("--dry-run", action="store_true", help="Preview what would be moved without moving anything")
    parser.add_argument("--fallback-artist", help="Folder name when artist cannot be found (default: Unknown Artist)")
    parser.add_argument("--fallback-album", help="Folder name when album cannot be found (default: Singles; '' for flat)")
    parser.add_argument("--auto-album", action=argparse.BooleanOptionalAction, default=None, help="Search online for missing album names")
    parser.add_argument("--artist-art", action=argparse.BooleanOptionalAction, default=None, help="Copy the artist picture to folder.jpg and artist.jpg")
    parser.add_argument("--clean", action=argparse.BooleanOptionalAction, default=None, help="Remove source folders that end up empty")
    parser.add_argument("--identify", action=argparse.BooleanOptionalAction, default=None, help="Ask Shazam about songs with no artist")
    parser.add_argument("--move-unknown", action="store_true",
                        help="File songs with no known artist under the fallback artist instead of leaving them")
    parser.add_argument("--no-progress", action="store_true", help="Hide progress bar")
    parser.add_argument("--config", help="Path to config.toml")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    music_dir = Path(cfg["music_dir"]).expanduser().resolve()
    org_cfg = cfg.get("organize", {})
    artist_art_cfg = cfg.get("artist_art", {})

    fallback_artist = args.fallback_artist or org_cfg.get("fallback_artist", "Unknown Artist")
    fallback_album = args.fallback_album if args.fallback_album is not None else org_cfg.get("fallback_album", "Singles")

    def chosen(flag, key: str) -> bool:  # an option on the command line wins over the setting
        return org_cfg.get(key, True) if flag is None else flag

    auto_album = chosen(args.auto_album, "auto_album")
    copy_artist_art = chosen(args.artist_art, "copy_artist_art")
    clean_empty = chosen(args.clean, "clean_empty_dirs")
    workers = int(cfg.get("workers", 8))
    identify = chosen(args.identify, "identify_unknown")
    move_unknown = args.move_unknown or org_cfg.get("move_unknown", False)
    ident_cfg = cfg.get("identify", {})

    artist_art_dir = resolve(artist_art_cfg.get("output_dir", "Artist Art"), str(music_dir))

    # Determine folders to scan
    target_paths = args.paths or org_cfg.get("folders", ["."])
    scan_paths = [resolve(p, str(music_dir)) for p in target_paths]

    for p in scan_paths:
        problem = "" if p.is_file() else folder_problem(p)   # a single song is fine too
        if problem:
            sys.exit(f"{red('✗')} Cannot read {p}: {problem}")

    start_log("organize", cfg)

    heading("Organize library into Artist/Album folders")
    if args.dry_run:
        log(yellow("Preview only (dry run): no files will be moved.\n"))

    all_exts = AUDIO_EXTS | UNSUPPORTED_EXTS
    files = list(find_audio(scan_paths, all_exts))
    if not files:
        log("No audio files found to organize.")
        return 0

    log(f"Scanning {len(files)} files...\n")
    metas: Dict[Path, dict] = {}
    for path in progress(files, len(files), "Scanning tags", args.no_progress):
        if STOP.is_set():
            log(yellow("\nStopped cleanly."))
            return 1
        # the folder is resolved, the file itself isn't: a song that is a link stays a link when it moves
        metas[path.parent.resolve() / path.name] = read_track_meta(path)

    # songs with no artist tag: work it out before anything is filed under it
    recover_artists.resolve(metas, music_dir, fallback_artist, identify, ident_cfg.get("tolerance_seconds", 6.0),
                            ident_cfg.get("min_confidence", 0.8), workers, args.no_progress)
    if STOP.is_set():
        log(yellow("\nStopped cleanly."))
        return 1

    tracks_needing_album: List[Tuple[str, str]] = []
    for meta in metas.values():
        raw_album, raw_artist = meta["album"], meta["artist"]
        if raw_artist and meta["title"] and raw_artist != fallback_artist and (
                not raw_album or raw_album.lower() in ("youtube", raw_artist.lower(), meta["title"].lower())
                or is_placeholder(raw_album)):
            tracks_needing_album.append((raw_artist, meta["title"]))

    album_cache = load_album_cache() if auto_album else {}
    if auto_album and tracks_needing_album:
        resolve_missing_albums(tracks_needing_album, album_cache, max_workers=workers, hide_progress=args.no_progress)

    plans: List[MovePlan] = []
    unknown: List[Tuple[Path, dict]] = []
    returning: set = set()   # sources going back where they came from
    source_dirs = set()
    planned_dirs: Dict[str, str] = {}
    planned_albums: Dict[str, Dict[str, str]] = {}
    claimed: set = set()   # destinations already taken by an earlier song in this run

    for path, meta in progress(metas.items(), len(metas), "Checking destinations", args.no_progress):
        if STOP.is_set():
            log(yellow("\nStopped cleanly."))
            return 1
        if not meta["artist"] and not move_unknown:
            plan = plan_return(path, music_dir / meta["origin"], claimed) if meta["origin"] else None
            if plan is None:
                unknown.append((path, meta))
                continue
            returning.add(plan.source_audio)
            unknown.append((plan.dest_audio, meta))
        else:
            raw_artist = meta["artist"] or fallback_artist
            cache_key = f"{raw_artist.lower()} // {clean_query_title(meta['title']).lower()}"
            found_album = album_cache.get(cache_key) if auto_album else None
            plan = plan_move(
                path,
                music_dir,
                fallback_artist=fallback_artist,
                fallback_album=fallback_album,
                planned_dirs=planned_dirs,
                planned_albums=planned_albums,
                resolved_album=found_album,
                track_meta=meta,
                claimed=claimed,
            )
        plans.append(plan)
        if not plan.is_noop:
            source_dirs.add(path.parent)

    moved_count = 0
    noop_count = 0
    err_count = 0
    warn_count = 0
    artists_seen = set()

    for plan in progress(plans, len(plans), "Organizing files", args.no_progress):
        if STOP.is_set():
            log(yellow("\nStopped cleanly."))
            return 1

        if plan.is_noop:
            noop_count += 1
            continue

        if plan.source_audio not in returning:
            artists_seen.add(plan.artist)
        rel_src = str(plan.source_audio.relative_to(music_dir)) if plan.source_audio.is_relative_to(music_dir) else str(plan.source_audio)
        rel_dst = str(plan.dest_audio.relative_to(music_dir)) if plan.dest_audio.is_relative_to(music_dir) else str(plan.dest_audio)
        album_tag = f" {green('[album: ' + plan.album + ']')}" if plan.auto_album else ""
        if plan.source_audio in returning:
            album_tag = f" {yellow('(back where it was: no known artist)')}"

        if args.dry_run:
            log(f"  {cyan('→')} {rel_src} {dim('→')} {green(rel_dst)}{album_tag}")
            for src_s, dst_s in plan.sidecars:
                log(f"    {dim('+ sidecar:')} {src_s.name} {dim('→')} {dst_s.name}")
            moved_count += 1
            continue

        ok = execute_plan(plan, dry_run=False)
        if ok:
            moved_count += 1
            log(f"  {green('✓')} {rel_src} {dim('→')} {rel_dst}{album_tag}")
            for src_s, dst_s in plan.sidecars:
                if not any(dst_s.name in w or src_s.name in w for w in plan.warnings):
                    log(f"    {dim('+ moved sidecar:')} {dst_s.name}")
            for warning in plan.warnings:
                warn_count += 1
                log(f"    {yellow('!')} {warning}")
        else:
            err_count += 1
            log(f"  {red('✗')} {rel_src}: {plan.error}")

    # Put the artists that were worked out into the songs' tags, where they ended up
    destinations = {p.source_audio: p.dest_audio for p in plans if not p.is_noop and (args.dry_run or not p.error)}
    to_tag = [(destinations.get(path, path), meta) for path, meta in metas.items() if meta["artist"] and meta["write"]]
    if to_tag:
        log("\n" + bold(f"Artists worked out for songs without one ({len(to_tag)}):"))
        recover_artists.report_found(to_tag)
        if not args.dry_run:
            written, failed, manifest = recover_artists.write_tags(to_tag)
            for path, problem in failed:
                warn_count += 1
                log(f"  {yellow('!')} {path.name}: couldn't write the artist tag: {problem}")
            if manifest:
                log(dim("  Wrote them into the tags. To put the old tags back: mt identify --undo"))
    recover_artists.report_unknown(unknown)

    # Copy artist pictures for Jellyfin
    art_copied = 0
    if copy_artist_art and artists_seen:
        unique_artists = {}
        for a in artists_seen:
            unique_artists.setdefault(a.lower(), a)
        for artist in sorted(unique_artists.values(), key=lambda s: s.lower()):
            if copy_jellyfin_artist_art(music_dir, artist, artist_art_dir, dry_run=args.dry_run):
                art_copied += 1
                prefix = yellow("[dry-run] Would copy") if args.dry_run else green("Copied")
                log(f"  {dim('♫')} {prefix} artist photo {dim('→')} {artist}/folder.jpg + artist.jpg (Jellyfin, Plex, Navidrome)")

    # Clean empty directories
    cleaned_count = 0
    if clean_empty and source_dirs and not args.dry_run:
        cleaned_count = clean_empty_directories(list(source_dirs), music_dir)

    auto_album_count = sum(1 for p in plans if p.auto_album)

    log("\n" + bold("Summary:"))
    action = "Would move" if args.dry_run else "Moved"
    log(f"  {green(action)}: {moved_count} songs (and companion lyrics/images)")
    log(f"  {dim('Already in place')}: {noop_count} songs")
    if unknown:
        log(f"  {yellow('No known artist')}: {len(unknown)} songs (not filed; listed above)")
    if auto_album_count:
        log(f"  {green('Albums detected')}: {auto_album_count} loose songs matched to official albums")
    if art_copied:
        log(f"  {green('Artist photos')}: {art_copied} folder.jpg + artist.jpg set up for Jellyfin, Plex and Navidrome")
    if cleaned_count:
        log(f"  {dim('Cleaned')}: {cleaned_count} empty directories removed")
    if warn_count:
        log(f"  {yellow('Warnings')}: {warn_count} (see the ! lines above)")
    if err_count:
        log(f"  {red('Errors')}: {err_count} files failed to move")

    return 1 if err_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
