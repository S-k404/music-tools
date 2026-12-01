#!/usr/bin/env python3
"""
identify_music.py

Identify unknown or misnamed audio files using Shazam acoustic fingerprinting,
guarded by multi-stage confidence checks (duration parity, time/frequency skew,
and metadata consistency) to achieve near-100% confidence and prevent misidentifying
DJ mixes, extended live sets, or uncataloged tracks.

Features:
  - Scans folders recursively (.flac, .mp3, .m4a, .mp4, .ogg, .opus, .wav, .aiff)
  - Fingerprints audio via Shazam (shazamio)
  - Fetches exact catalog metadata & track length via Apple Music / iTunes API
  - Enforces strict guardrails:
      * Duration parity: compares file length to catalog track duration
        (blocks renaming an hour-long DJ mix to a 3-minute single!)
      * Skew check: rejects pitch/speed distorted tracks from false matches
      * Token consistency: detects mislabeled files vs confirmed cleanups
  - Rewrites audio tags (Artist, Title, Album, Year, Genre)
  - Renames audio files and companion sidecars (.lrc, .lrc.bak, .jpg, .html, .txt)
  - Dry run by default: previews changes with confidence scores and details
  - Undo support: writes an undo manifest to logs/ so changes can be reverted

Usage:
  python3 identify_music.py                      # uses identify.folders from config.toml
  python3 identify_music.py --dry-run            # preview only, changes nothing
  python3 identify_music.py --apply              # write tags and rename matched files
  python3 identify_music.py "track01.mp3"        # test a single file or folder
  python3 identify_music.py --only-misnamed      # only files with placeholder/generic names
  python3 identify_music.py --tolerance 6.0      # max duration difference in seconds (default: 6.0)
  python3 identify_music.py --min-confidence 0.8 # minimum confidence score (0.0 to 1.0)
  python3 identify_music.py --no-rename          # update tags without renaming files
  python3 identify_music.py --undo               # restore tags and filenames from last run
"""

import argparse
import asyncio
import copy
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp

from common import (DEFAULTS, HERE, IS_WINDOWS, LOG_DIR, STOP,
                    atomic_write, bold, clean_path, cyan, dim,
                    find_audio, fit, folder_problem, green, heading,
                    install_stop_handler, load_config, log, normal_ctrl_c, plural, progress,
                    red, require, require_some_folder, resolve, section, shell_quote, start_log,
                    text_width, windows_safe, yellow)

require("mutagen", "shazamio")

import mutagen
from mutagen import File as MutagenFile
from mutagen.id3 import (ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK,
                         ID3NoHeaderError)
from mutagen.mp4 import MP4

from artist_guess import key, is_placeholder
from fix_album_art import clean_text, word_list
from fix_misidentified_tags import (SUPPORTED_EXTENSIONS as TAG_EXTS,
                                    MUSICBRAINZ_VORBIS_EXACT,
                                    MUSICBRAINZ_VORBIS_PREFIXES,
                                    PICARD_ID3_FRAMES, PICARD_MARKERS,
                                    PICARD_TXXX_MARKERS, TRACK_KEYS_VORBIS,
                                    is_picard_key, tag_kind)
from organize_music import ILLEGAL_CHARS_RE, PLACEHOLDER_NAMES, SIDECAR_EXTS, sanitize_name

# Additional generic names that signify an unlabelled or misnamed track
GENERIC_STEM_RE = re.compile(
    r"^(?:track|audiotrack|audio|song|sound|recording|videoplayback|untitled|new recording|voice)[\s._-]*\d*$",
    re.IGNORECASE,
)
HEX_OR_NUMBER_RE = re.compile(r"^[0-9a-fA-F_-]{1,16}$")
# Shazam refuses a burst of lookups (HTTP 429), so they go a couple at a time, spaced out, and a refusal makes
# every later one wait
SHAZAM_AT_ONCE = 2
SHAZAM_GAP = 1.0           # seconds between the starts of two lookups
RECOGNIZE_TIMEOUT = 30     # seconds for one lookup
BACKOFF = (2, 5, 10, 20, 30, 60)   # seconds to wait after the 1st, 2nd, ... refusal in a row
# failures in a row before the rest of a run isn't asked about. A rate limit passes, so it gets about three
# minutes of waiting; no network (or anything else) gets a quarter of one
GIVE_UP_AFTER = 4
GIVE_UP_RATE_LIMITED = 8
SAVE_EVERY = 10            # new answers between writes of the cache, so a stopped run keeps them
# Words that make a recording a different version: a match that lacks one of them is the wrong song to tag as.
# Compared as whole words ("edit" is not in "Credits").
VERSION_WORDS = {"remix", "bootleg", "flip", "vip", "edit", "dub", "mashup", "cover", "live", "acoustic",
                 "instrumental", "hardstyle", "slowed", "sped", "nightcore"}

# Regex patterns for detecting messy, unformatted, or noisy filenames
LEADING_TRACK_RE = re.compile(
    r"^(?:(?:cd|disc)?\s*\d{1,2}[-._\s]+|\d{1,3}[\s._-]+|\d{1,3}\s+)(.*)$",
    re.IGNORECASE,
)
MEDIA_TAG_RE = re.compile(
    r"[\(\[](?:official\s*(?:video|audio|music\s*video|lyric\s*video|visualizer|clip|version)?|mv|hd|4k|hq|lyrics?|visualizer|audio|full\s*track|preview|teaser)[\)\]]",
    re.IGNORECASE,
)
WEBSITE_TAG_RE = re.compile(
    r"\b(?:soundloadmate(?:\.com)?|y2mate(?:\.is|\.com)?|yt-dlp|freemp3(?:downloads)?|mp3juice|mp3clan|musicpleer|songslover|myfreemp3|spotifydown|cobalt|loader\.to|qload|www\.[a-z0-9-]+\.[a-z]{2,}|\.com|\.net|\.org|\.ru|\.is|\.cc)\b",
    re.IGNORECASE,
)
JUNK_ANNOTATION_RE = re.compile(
    r"[\(\[](?:skip\s+to\b[^\]\)]*|320\s*kbps|128\s*kbps|256\s*kbps|flac|mp3|lossless|remaster(?:ed)?|rip|web-dl|dvdrip|cd\s*rip|v0|v2)[\)\]]",
    re.IGNORECASE,
)


# ==============================================================================
# DATA STRUCTURES
# ==============================================================================
@dataclass
class LocalTrackInfo:
    path: Path
    duration: float
    stem: str
    artist: Optional[str] = None
    title: Optional[str] = None
    album: Optional[str] = None
    tracknumber: Optional[str] = None
    year: Optional[str] = None
    genre: Optional[str] = None
    picard_keys: List[str] = field(default_factory=list)
    raw_tags: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CatalogTrackInfo:
    title: str
    artist: str
    album: Optional[str] = None
    duration: Optional[float] = None
    year: Optional[str] = None
    genre: Optional[str] = None
    track_number: Optional[str] = None
    apple_track_id: Optional[str] = None
    cover_url: Optional[str] = None


@dataclass
class MatchEvaluation:
    local: LocalTrackInfo
    catalog: Optional[CatalogTrackInfo]
    status: str  # CONFIRMED, IDENTIFIED, MISLABELED, POTENTIAL_REMIX, REJECT_MIX, REJECT_SNIPPET, REJECT_SKEW, NO_MATCH
    confidence: float
    duration_diff: Optional[float]
    detail: str
    proposed_title: Optional[str] = None
    proposed_artist: Optional[str] = None
    proposed_album: Optional[str] = None
    proposed_filename: Optional[str] = None
    filename_issue: Optional[str] = None


# ==============================================================================
# AUDIO INSPECTION & GENERIC DETECTION
# ==============================================================================
def read_local_info(path: Path) -> Optional[LocalTrackInfo]:
    """Reads duration and existing tags from a local audio file."""
    try:
        audio = MutagenFile(path)
        if audio is None:
            return None
        length = float(getattr(audio.info, "length", 0.0) or 0.0)
    except Exception:
        return None

    kind = tag_kind(audio)
    tags = audio.tags
    info = LocalTrackInfo(path=path, duration=length, stem=path.stem)

    if not kind or not tags:
        return info

    if kind == "vorbis":
        info.title = _first(tags, "title")
        info.artist = _first(tags, "artist") or _first(tags, "albumartist")
        info.album = _first(tags, "album")
        info.tracknumber = _first(tags, "tracknumber")
        info.year = _first(tags, "date")
        info.genre = _first(tags, "genre")
        items = [(k, None) for k in tags.keys()]
    elif kind == "id3":
        for field, key in (("title", "TIT2"), ("artist", "TPE1"), ("album", "TALB"),
                           ("tracknumber", "TRCK"), ("year", "TDRC"), ("genre", "TCON")):
            if key in tags:
                val = str(tags[key])
                setattr(info, field, val)
        items = list(tags.items())
    else:  # mp4
        info.title = _first(tags, "\xa9nam")
        info.artist = _first(tags, "\xa9ART") or _first(tags, "aART")
        info.album = _first(tags, "\xa9alb")
        info.tracknumber = _first(tags, "trkn")
        info.year = _first(tags, "\xa9day")
        info.genre = _first(tags, "\xa9gen")
        items = [(k, None) for k in tags.keys()]

    info.picard_keys = [k for k, frame in items if is_picard_key(kind, k, frame)]
    return info


def _first(tags: Any, key: str) -> Optional[str]:
    if not tags:
        return None
    val = tags.get(key)
    if isinstance(val, (list, tuple)):
        val = val[0] if val else None
    if isinstance(val, tuple):  # mp4 trkn = (track, total)
        val = val[0]
    return str(val).strip() if val is not None else None


def detect_filename_issue(stem: str, info: Optional[LocalTrackInfo] = None) -> Optional[str]:
    """
    Detects if an audio filename stem is messy, unformatted, or misnamed.
    Returns a human-readable description of the issue if found, or None if the filename is clean.
    """
    clean_stem = stem.strip()
    low = clean_stem.lower()

    if GENERIC_STEM_RE.match(low) or HEX_OR_NUMBER_RE.match(low):
        return "Generic or placeholder filename"

    if info and (not info.artist or info.artist.strip().lower() in PLACEHOLDER_NAMES):
        return "Missing artist tag"

    if info and (not info.title or info.title.strip().lower() in PLACEHOLDER_NAMES):
        return "Missing title tag"

    if LEADING_TRACK_RE.match(clean_stem):
        return "Leading track number in filename"

    if WEBSITE_TAG_RE.search(clean_stem):
        return "Website/ripper tag in filename"

    if MEDIA_TAG_RE.search(clean_stem):
        return "Video/media annotation in filename"

    if JUNK_ANNOTATION_RE.search(clean_stem):
        return "Junk annotation in filename"

    if "_" in clean_stem:
        return "Underscores in filename"

    # Missing artist separator (e.g. lone "Song.flac" where only title exists)
    if not (" - " in clean_stem or " | " in clean_stem or " – " in clean_stem or " — " in clean_stem):
        return "Missing artist separator in filename"

    # Inconsistency between filename stem and existing tags
    if info and info.artist and info.title:
        stem_tokens = extract_tokens(clean_stem)
        tag_tokens = extract_tokens(f"{info.artist} {info.title}")
        if stem_tokens and tag_tokens and not (stem_tokens & tag_tokens):
            return "Filename does not match audio tags"

    return None


def is_messy_or_misnamed(info: LocalTrackInfo) -> bool:
    """Returns True if the file has messy, placeholder, generic, or misformatted names."""
    return bool(detect_filename_issue(info.stem, info))


def is_generic_or_misnamed(info: LocalTrackInfo) -> bool:
    """Returns True if the file has missing, placeholder, or generic names."""
    stem = info.stem.strip()
    low_stem = stem.lower()

    # 1. Bare numbers or generic words like track01, audio_02
    if GENERIC_STEM_RE.match(low_stem) or HEX_OR_NUMBER_RE.match(low_stem):
        return True

    # 2. Artist is missing or placeholder
    if not info.artist or info.artist.strip().lower() in PLACEHOLDER_NAMES:
        return True

    # 3. Title is missing, placeholder, or literally equals the raw stem
    if not info.title or info.title.strip().lower() in PLACEHOLDER_NAMES:
        return True
    if info.title.strip() == stem and not (" - " in stem or " | " in stem):
        return True

    return False


# ==============================================================================
# PERSISTENT CACHE & CATALOG LOOKUP (APPLE MUSIC / ITUNES)
# ==============================================================================
IDENTIFY_CACHE_FILE = HERE / "identify_cache.json"
_ITUNES_CACHE: Dict[str, Optional[CatalogTrackInfo]] = {}


def get_file_cache_key(path: Path) -> str:
    """Fast cache key based on resolved path, size, and mtime."""
    try:
        st = path.stat()
        return f"{path.resolve()}:{st.st_size}:{int(st.st_mtime)}"
    except Exception:
        return str(path)


def load_identify_cache() -> Dict[str, Any]:
    """Loads cached Shazam matches and iTunes queries from disk."""
    if IDENTIFY_CACHE_FILE.is_file():
        try:
            return json.loads(IDENTIFY_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"tracks": {}, "itunes": {}}


def save_identify_cache(cache: Dict[str, Any]) -> None:
    """Atomically writes cached results to disk."""
    try:
        atomic_write(IDENTIFY_CACHE_FILE, json.dumps(cache, indent=2))
    except Exception:
        pass


def _catalog_urls(apple_track_id: Optional[str], artist: Optional[str], title: Optional[str]) -> List[Tuple[str, bool]]:
    """(url, is a search) to try in order. The id isn't in every country's store, so a search backs it up."""
    urls = []
    if apple_track_id:
        urls.append((f"https://itunes.apple.com/lookup?id={apple_track_id}", False))
    if artist and title:
        query = urllib.parse.quote(f"{artist} {title}")
        urls.append((f"https://itunes.apple.com/search?term={query}&entity=song&limit=5", True))
    return urls


def _catalog_from(data: Dict[str, Any], by_search: bool, apple_track_id: Optional[str],
                  title: Optional[str]) -> Optional[CatalogTrackInfo]:
    for r in data.get("results", []):
        t_name = r.get("trackName")
        a_name = r.get("artistName")
        if not t_name or not a_name:
            continue
        # a search can answer with another song: its length would prove nothing
        if by_search and key(re.sub(r"\(.*?\)", "", t_name)) != key(re.sub(r"\(.*?\)", "", title or "")):
            continue
        millis = r.get("trackTimeMillis")
        return CatalogTrackInfo(
            title=t_name.strip(),
            artist=a_name.strip(),
            album=(r.get("collectionName") or "").strip() or None,
            duration=(millis / 1000.0) if millis else None,
            year=(r.get("releaseDate") or "")[:4] or None,
            genre=(r.get("primaryGenreName") or "").strip() or None,
            track_number=str(r.get("trackNumber")) if r.get("trackNumber") else None,
            apple_track_id=str(r.get("trackId")) if r.get("trackId") else apple_track_id,
            cover_url=r.get("artworkUrl100"),
        )
    return None


def _catalog_key(apple_track_id: Optional[str], artist: Optional[str], title: Optional[str]) -> str:
    return f"id:{apple_track_id}" if apple_track_id else f"search:{artist} - {title}".lower()


async def async_fetch_catalog_info(
    session: Optional[aiohttp.ClientSession],
    apple_track_id: Optional[str] = None,
    artist: Optional[str] = None,
    title: Optional[str] = None,
    cache: Optional[Dict[str, Any]] = None,
) -> Optional[CatalogTrackInfo]:
    """Asynchronously look up official catalog metadata and duration from iTunes / Apple Music."""
    cache_key = _catalog_key(apple_track_id, artist, title)

    # 1. In-memory check
    if cache_key in _ITUNES_CACHE:
        return _ITUNES_CACHE[cache_key]

    # 2. Disk cache check (an empty entry is asked again: older runs saved failures that way)
    if cache and (entry := cache.get("itunes", {}).get(cache_key)):
        cat = CatalogTrackInfo(**entry)
        _ITUNES_CACHE[cache_key] = cat
        return cat

    # 3. Check if fetch_catalog_info is mocked in unit tests
    if getattr(fetch_catalog_info, "_mock_return_value", None) is not None or "unittest.mock" in sys.modules:
        import unittest.mock as umock
        if isinstance(fetch_catalog_info, (umock.Mock, umock.MagicMock)):
            cat = fetch_catalog_info(apple_track_id, artist, title)
            _ITUNES_CACHE[cache_key] = cat
            return cat

    urls = _catalog_urls(apple_track_id, artist, title)
    if not urls:
        return None
    if not session:
        return fetch_catalog_info(apple_track_id, artist, title)

    cat = None
    for url, by_search in urls:
        try:
            async with session.get(url, headers={"User-Agent": "music-tools/1.0"},
                                   timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status != 200:
                    return None   # busy or refused: nothing learnt, so nothing remembered
                data = await resp.json(content_type=None)
        except Exception:
            return None
        cat = _catalog_from(data, by_search, apple_track_id, title)
        if cat:
            break

    _ITUNES_CACHE[cache_key] = cat
    if cache is not None and cat:
        cache.setdefault("itunes", {})[cache_key] = cat.__dict__
    return cat


def fetch_catalog_info(apple_track_id: Optional[str] = None,
                       artist: Optional[str] = None,
                       title: Optional[str] = None) -> Optional[CatalogTrackInfo]:
    """Look up official catalog metadata and duration from iTunes / Apple Music."""
    cache_key = _catalog_key(apple_track_id, artist, title)
    if cache_key in _ITUNES_CACHE:
        return _ITUNES_CACHE[cache_key]

    urls = _catalog_urls(apple_track_id, artist, title)
    if not urls:
        return None

    cat = None
    for url, by_search in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "music-tools/1.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None
        cat = _catalog_from(data, by_search, apple_track_id, title)
        if cat:
            break

    _ITUNES_CACHE[cache_key] = cat
    return cat


def extract_section_album(track: Dict[str, Any]) -> Optional[str]:
    """Extract Album name from Shazam track sections metadata if present."""
    for s in track.get("sections", []):
        for m in s.get("metadata", []):
            if m.get("title") == "Album" and m.get("text"):
                return m["text"].strip()
    return None


def extract_section_year(track: Dict[str, Any]) -> Optional[str]:
    """Extract Released year from Shazam track sections metadata if present."""
    for s in track.get("sections", []):
        for m in s.get("metadata", []):
            if m.get("title") == "Released" and m.get("text"):
                m_year = re.search(r"\b(19\d\d|20\d\d)\b", m["text"])
                if m_year:
                    return m_year.group(1)
    return None


# ==============================================================================
# MULTI-STAGE EVALUATION & CONFIDENCE ENGINE
# ==============================================================================
def format_seconds(secs: Optional[float]) -> str:
    if secs is None:
        return "--:--"
    m = int(secs) // 60
    s = int(secs) % 60
    return f"{m}:{s:02d}"


def extract_tokens(text: Optional[str]) -> Set[str]:
    """The words of a name in any script, accents removed ("Beyoncé" == "Beyonce", 米津玄師 stays 米津玄師)."""
    if not text:
        return set()
    s = unicodedata.normalize("NFKD", clean_text(text))
    s = unicodedata.normalize("NFC", "".join(c for c in s if not unicodedata.combining(c))).casefold()
    tokens = re.findall(r"[^\W_]+", s)
    stop = {"the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of", "with", "by", "official", "video", "audio"}
    return {w for w in tokens if w not in stop and (len(w) > 1 or not w.isascii())}


def names_agree(local_text: str, cat: CatalogTrackInfo) -> bool:
    """Whether the file's own words and the matched song have anything in common."""
    if extract_tokens(local_text) & extract_tokens(f"{cat.artist} {cat.title}"):
        return True
    # scripts written without spaces: 青い、濃い and 青い濃い are the same words
    here = key(local_text) if local_text.strip() else ""
    return any(len(there) >= 2 and not there.isascii() and (there in here or here in there)
               for there in (key(cat.title), key(cat.artist)) if here)


def has_other_script(text: str) -> bool:
    return any(c.isalpha() and not unicodedata.name(c, "").startswith(("LATIN", "FULLWIDTH LATIN")) for c in text)


def is_placeholder_stem(stem: str) -> bool:
    """A filename that says nothing about the song: "track01", "07", "a3f9c1e2"."""
    low = stem.strip().lower()
    return bool(GENERIC_STEM_RE.match(low) or low.isdigit()
                or (HEX_OR_NUMBER_RE.match(low) and len(low) >= 6 and any(c.isdigit() for c in low)))


def evaluate_shazam_result(
    local: LocalTrackInfo,
    shazam_data: Dict[str, Any],
    tolerance_seconds: float = 6.0,
    min_confidence: float = 0.8,
    catalog: Optional[CatalogTrackInfo] = None,
    filename_issue: Optional[str] = None,
) -> MatchEvaluation:
    """
    Applies strict confidence guardrails to a Shazam recognition response:
      - Skew check (timeskew / frequencyskew)
      - Duration parity check vs catalog track
      - Token consistency vs local filename and existing tags
    """
    matches = shazam_data.get("matches", [])
    track = shazam_data.get("track", {})
    shazam_title = track.get("title")
    shazam_artist = track.get("subtitle")

    if filename_issue is None:
        filename_issue = detect_filename_issue(local.stem, local)

    if not matches or not shazam_title or not shazam_artist:
        return MatchEvaluation(
            local=local,
            catalog=None,
            status="NO_MATCH",
            confidence=0.0,
            duration_diff=None,
            detail="No acoustic match found in Shazam catalog",
            filename_issue=filename_issue,
        )

    # 1. Check acoustic skew
    m0 = matches[0]
    timeskew = abs(float(m0.get("timeskew", 0.0) or 0.0))
    freqskew = abs(float(m0.get("frequencyskew", 0.0) or 0.0))
    if timeskew > 0.05 or freqskew > 0.05:
        return MatchEvaluation(
            local=local,
            catalog=None,
            status="REJECT_SKEW",
            confidence=0.2,
            duration_diff=None,
            detail=f"Acoustic skew too high (time: {timeskew:.4f}, freq: {freqskew:.4f}); audio may be pitch/speed altered",
            filename_issue=filename_issue,
        )

    # 2. Extract Apple Track ID if available
    apple_track_id = None
    hub = track.get("hub", {})
    for act in hub.get("actions", []):
        if act.get("id"):
            apple_track_id = str(act["id"])
            break

    # Look up official catalog metadata if not supplied
    cat = catalog
    if cat is None:
        cat = fetch_catalog_info(apple_track_id, shazam_artist, shazam_title)
    if not cat:
        # Fallback catalog info from Shazam's own payload
        cat = CatalogTrackInfo(
            title=shazam_title.strip(),
            artist=shazam_artist.strip(),
            album=extract_section_album(track),
            duration=None,
            year=extract_section_year(track),
            genre=track.get("genres", {}).get("primary"),
            apple_track_id=apple_track_id,
        )

    # 3. Check Duration Parity (The DJ Mix & Snippet Killer)
    dur_diff = None
    if cat.duration and local.duration > 0:
        dur_diff = abs(local.duration - cat.duration)

        # File is substantially longer than matched track -> DJ mix or full live set!
        if local.duration > cat.duration * 1.5 or (local.duration - cat.duration) > 60.0:
            return MatchEvaluation(
                local=local,
                catalog=cat,
                status="REJECT_MIX",
                confidence=0.0,
                duration_diff=dur_diff,
                detail=f"Likely DJ mix or live set: file is {format_seconds(local.duration)}, but matched single is {format_seconds(cat.duration)}",
                filename_issue=filename_issue,
            )

        # File is substantially shorter than matched track -> Snippet / preview
        if local.duration < cat.duration * 0.4:
            return MatchEvaluation(
                local=local,
                catalog=cat,
                status="REJECT_SNIPPET",
                confidence=0.2,
                duration_diff=dur_diff,
                detail=f"Audio clip is too short: file is {format_seconds(local.duration)}, full song is {format_seconds(cat.duration)}",
                filename_issue=filename_issue,
            )

    # 4. Name Consistency Check
    own_artist = local.artist if local.artist and not is_placeholder(local.artist) else ""
    local_text = " ".join(filter(None, [local.stem, own_artist, local.title]))
    cat_words = set(word_list(f"{cat.artist} {cat.title}"))
    missing_version = set(word_list(f"{local.stem} {local.title or ''}")) & VERSION_WORDS - cat_words
    agree = names_agree(local_text, cat)
    unnamed = is_generic_or_misnamed(local)

    # Compute confidence
    confidence = 0.95
    status = "CONFIRMED"
    detail = "Exact acoustic and metadata match"

    # Evaluate duration diff against tolerance
    if dur_diff is not None:
        if dur_diff <= tolerance_seconds:
            confidence = 1.0
        elif dur_diff <= 15.0:
            confidence = 0.88
            detail = f"Minor duration difference ({dur_diff:.1f}s) - likely music video or radio edit"
        else:
            confidence = 0.65
            detail = f"Duration difference of {dur_diff:.1f}s exceeds tolerance ({tolerance_seconds:.1f}s)"
    else:
        # No remote duration to compare: only the names can back the fingerprint up
        confidence = 0.85 if agree else 0.65
        detail = "Acoustic match confirmed (catalog duration unavailable)"

    # Check naming context
    if missing_version:
        status = "POTENTIAL_REMIX"
        confidence = min(confidence, 0.70)
        detail = f"Matched original studio track, but filename indicates a remix/edit ('{local.stem}')"
    elif not agree and not is_placeholder_stem(local.stem) and has_other_script(local_text) != has_other_script(
            f"{cat.artist} {cat.title}"):
        status = "REVIEW"
        confidence = min(confidence, 0.70)
        detail = "The file and the match are written in different scripts, so the names can't be compared"
    elif not agree and not is_placeholder_stem(local.stem) and unnamed:
        status = "REVIEW"
        confidence = min(confidence, 0.70)
        detail = f"The file is called '{local.stem}', which has nothing in common with this song"
    elif unnamed:
        status = "IDENTIFIED"
        if confidence >= 0.85 and dur_diff is not None:
            confidence = 1.0
            detail = f"Identified unnamed file ({format_seconds(local.duration)} == {format_seconds(cat.duration)})"
    elif not agree:
        status = "MISLABELED"
        detail = f"Mislabeled track: file '{local.stem}' matches different song '{cat.artist} - {cat.title}'"
        if dur_diff is None or dur_diff > tolerance_seconds:   # replacing good-looking tags needs the length too
            confidence = min(confidence, 0.70)
    elif filename_issue:
        if confidence >= 0.85 and dur_diff is not None:
            confidence = 1.0
        detail = f"Fixes: {filename_issue}"

    # the extension is added afterwards, so a very long name is cut and the extension isn't
    proposed_filename = sanitize_name(f"{cat.artist} - {cat.title}") + local.path.suffix

    return MatchEvaluation(
        local=local,
        catalog=cat,
        status=status,
        confidence=confidence,
        duration_diff=dur_diff,
        detail=detail,
        proposed_title=cat.title,
        proposed_artist=cat.artist,
        proposed_album=cat.album,
        proposed_filename=proposed_filename,
        filename_issue=filename_issue,
    )


# ==============================================================================
# TAGGING, RENAMING & ROLLBACK (UNDO)
# ==============================================================================
# our field -> the tag's name in each tag system
TAG_NAMES = {
    "vorbis": {"title": "title", "artist": "artist", "album": "album", "albumartist": "albumartist",
               "year": "date", "genre": "genre", "tracknumber": "tracknumber"},
    "id3": {"title": "TIT2", "artist": "TPE1", "album": "TALB", "albumartist": "TPE2",
            "year": "TDRC", "genre": "TCON", "tracknumber": "TRCK"},
    "mp4": {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "albumartist": "aART",
            "year": "\xa9day", "genre": "\xa9gen", "tracknumber": "trkn"},
}
ID3_FRAMES = {"TIT2": TIT2, "TPE1": TPE1, "TALB": TALB, "TPE2": TPE2, "TDRC": TDRC, "TCON": TCON, "TRCK": TRCK}


def _tag_value(tags: Any, name: str) -> Optional[str]:
    if name not in tags:
        return None
    value = tags[name]
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, tuple):
        value = value[0]
    return None if value is None else str(value)


def _set_tag(tags: Any, kind: str, name: str, value: Optional[str]) -> None:
    """Write one tag; an empty value removes it."""
    number = str(value or "").split("/")[0]
    if not value or (name == "trkn" and not number.isdigit()):
        if name in tags:
            del tags[name]
    elif kind == "id3":
        tags.setall(name, [ID3_FRAMES[name](encoding=3, text=[str(value)])])
    elif name == "trkn":
        tags[name] = [(int(number), 0)]
    else:
        tags[name] = [str(value)]


def new_tag_values(item: "MatchEvaluation", album_artist: Optional[str]) -> Dict[str, str]:
    """
    What to write for this match. Title and artist always. The album (with its track number, year and genre) only
    where the song has none or was mislabeled: your album is not swapped for a compilation Shazam happens to know,
    and "Song - Single" is not an album. The Album Artist follows the artist, as players group songs by it.
    """
    local, cat = item.local, item.catalog
    wrong = item.status == "MISLABELED"
    values = {"title": item.proposed_title, "artist": item.proposed_artist}

    album = item.proposed_album or ""
    if album.lower().endswith((" - single", " (single)")):
        album = ""
    has_album = bool(local.album) and not is_placeholder(local.album) and local.album.strip().lower() != "singles"
    if album and (wrong or not has_album):
        values["album"] = album
        if cat.track_number:
            values["tracknumber"] = cat.track_number
    if cat.year and (wrong or not local.year):
        values["year"] = cat.year
    if cat.genre and (wrong or not local.genre):
        values["genre"] = cat.genre

    if album_artist and album_artist.strip().lower() != "various artists":
        stale = (is_placeholder(album_artist) or key(album_artist) == key(local.artist or "")
                 or key(album_artist) not in key(item.proposed_artist))
        if stale:
            values["albumartist"] = item.proposed_artist
    return values


def apply_tags_and_rename(
    eval_item: MatchEvaluation,
    update_tags: bool = True,
    rename_file: bool = True,
    clear_picard: bool = True,
) -> Tuple[bool, Dict[str, Any], List[str]]:
    """Applies proposed tags and renames the file along with companion sidecars."""
    actions: List[str] = []
    local = eval_item.local
    undo_record: Dict[str, Any] = {
        "original_path": str(local.path),
        "new_path": str(local.path),
        "sidecar_moves": [],
        "original_tags": {
            "title": local.title,
            "artist": local.artist,
            "album": local.album,
            "year": local.year,
            "genre": local.genre,
            "tracknumber": local.tracknumber,
        },
    }

    p = local.path
    if not p.is_file():
        return False, undo_record, ["File not found on disk"]

    # 1. Update Tags
    if update_tags and eval_item.catalog:
        try:
            audio = MutagenFile(p)
            if audio is not None:
                kind = tag_kind(audio)
                if kind not in TAG_NAMES:
                    return False, undo_record, ["Tags of this kind of file can't be written"]
                if audio.tags is None:
                    audio.add_tags()
                tags = audio.tags
                names = TAG_NAMES[kind]
                undo_record["original_tags"]["artist"] = _tag_value(tags, names["artist"])
                album_artist = _tag_value(tags, names["albumartist"])
                undo_record["original_tags"]["albumartist"] = album_artist
                for field_name, value in new_tag_values(eval_item, album_artist).items():
                    _set_tag(tags, kind, names[field_name], value)
                if clear_picard:
                    for k, frame in list(tags.items()) if kind == "id3" else [(k, None) for k in list(tags.keys())]:
                        if is_picard_key(kind, k, frame):
                            if kind == "id3":
                                tags.delall(k)
                            else:
                                del tags[k]
                audio.save()
                actions.append(f"Updated tags: '{eval_item.proposed_artist} - {eval_item.proposed_title}'")
        except Exception as e:
            return False, undo_record, [f"Failed to write tags: {e}"]

    # 2. Rename File & Sidecars
    if rename_file and eval_item.proposed_filename:
        target_dir = p.parent
        target_path = target_dir / eval_item.proposed_filename

        if target_path != p:
            # Prevent overwriting an existing file (a change of capitals alone is the same file, not another one)
            if target_path.exists() and not target_path.samefile(p):
                stem_base = target_path.stem
                counter = 1
                while target_path.exists():
                    target_path = target_dir / f"{stem_base} ({counter}){p.suffix}"
                    counter += 1

            try:
                # Find sidecars before moving
                old_stem = p.stem
                new_stem = target_path.stem
                sidecars = []
                # not glob(): "[...]" in a name is a pattern to it, and those lyrics would be left behind
                for sc in sorted(target_dir.iterdir()):
                    rest = sc.name[len(old_stem):]
                    if sc != p and sc.name.startswith(old_stem) and rest.lower() in SIDECAR_EXTS | {".lrc.bak"} \
                            and sc.is_file():
                        sidecars.append((sc, target_dir / f"{new_stem}{rest}"))

                # Move audio file
                p.rename(target_path)
                undo_record["new_path"] = str(target_path)
                actions.append(f"Renamed: {p.name} -> {target_path.name}")

                # Move companion sidecars
                for sc, new_sc in sidecars:
                    if not new_sc.exists() or new_sc.samefile(sc):
                        sc.rename(new_sc)
                        undo_record["sidecar_moves"].append([str(sc), str(new_sc)])
                        actions.append(f"Renamed sidecar: {sc.name} -> {new_sc.name}")

            except Exception as e:
                return False, undo_record, [f"Failed to rename file: {e}"]

    return True, undo_record, actions


def undo_last_identify_run() -> int:
    """Restores files and tags from the most recent identify undo log."""
    undo_files = sorted(LOG_DIR.glob("identify_undo_*.json"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    if not undo_files:
        print("No identify undo file found in logs/.")
        return 0

    latest = undo_files[0]
    print(f"Undoing {latest.name}...")
    try:
        data = json.loads(latest.read_text(encoding="utf-8"))
    except Exception as e:
        sys.exit(f"Could not read undo file {latest}: {e}")

    actions = data.get("actions", [])
    restored = 0
    errors = 0

    for act in actions:
        orig_p = Path(act["original_path"])
        curr_p = Path(act["new_path"])

        # 1. Reverse sidecar moves
        for orig_sc, curr_sc in act.get("sidecar_moves", []):
            sc_from = Path(curr_sc)
            sc_to = Path(orig_sc)
            if sc_from.exists() and not sc_to.exists():
                try:
                    sc_from.rename(sc_to)
                except Exception:
                    pass

        # 2. Reverse audio rename
        if curr_p.exists() and curr_p != orig_p:
            try:
                curr_p.rename(orig_p)
                target_audio = orig_p
            except Exception as e:
                print(red(f"✗ Failed to rename {curr_p.name} back: {e}"))
                errors += 1
                continue
        else:
            target_audio = orig_p if orig_p.exists() else curr_p

        # 3. Restore original tags
        orig_tags = act.get("original_tags", {})
        if target_audio.exists() and orig_tags:
            try:
                audio = MutagenFile(target_audio)
                if audio is not None and audio.tags is not None:
                    kind = tag_kind(audio)
                    # a tag the file didn't have before (None in the record) is removed again, not left behind
                    for field_name, name in TAG_NAMES.get(kind, {}).items():
                        if field_name in orig_tags:
                            _set_tag(audio.tags, kind, name, orig_tags[field_name])
                    audio.save()
            except Exception:
                pass

        restored += 1

    if not errors:   # done: the next --undo goes one run further back instead of repeating this one
        try:
            latest.rename(latest.with_suffix(".undone"))
        except OSError:
            pass
    print(green(f"✓ Restored {restored} file(s).") + (yellow(f" ({errors} failed)") if errors else ""))
    return 0 if errors == 0 else 1


# ==============================================================================
# ASKING SHAZAM
# ==============================================================================
class ShazamGate:
    """
    Every lookup goes through here. A refusal (rate limit, timeout, no network) is waited out and the same song
    asked again; too many in a row and the rest of the run is not asked at all.
    """

    def __init__(self, shazam):
        self.shazam = shazam
        self.refused = 0         # in a row
        self.gave_up = False
        self.quiet_until = 0.0   # nobody asks before this
        self.next_start = 0.0

    async def recognize(self, path: Path) -> Dict[str, Any]:
        """Shazam's answer, {"unreadable": why} for a file it can't fingerprint, or {"error": why} if not asked."""
        while not (self.gave_up or STOP.is_set()):
            now = time.monotonic()
            wait = max(self.quiet_until, self.next_start) - now
            if wait > 0:
                await asyncio.sleep(min(wait, 0.5))   # short naps, so Ctrl-C is noticed
                continue
            self.next_start = now + SHAZAM_GAP
            try:
                result = await asyncio.wait_for(self.shazam.recognize(path), RECOGNIZE_TIMEOUT)
            except Exception as e:
                if type(e).__name__ == "SignatureError":   # the file's fault: asking again won't help
                    return {"unreadable": str(e) or "not readable as audio"}
                now = time.monotonic()
                if now >= self.quiet_until:   # lookups refused together count once
                    self.refused += 1
                    delay = BACKOFF[min(self.refused, len(BACKOFF)) - 1]
                    self.quiet_until = now + delay
                    limit = GIVE_UP_RATE_LIMITED if type(e).__name__ == "RateLimited" else GIVE_UP_AFTER
                    if self.refused >= limit:
                        self.gave_up = True
                        log(yellow("  ! Shazam keeps refusing; not asking about the rest."))
                    elif delay >= 10:
                        log(dim(f"  … Shazam is busy; trying again in {delay}s (Ctrl-C stops)"))
                continue
            self.refused = 0
            return result
        return {"error": "Shazam stopped answering"}


def _shazam_client(factory):
    """
    (Shazam, its web client or None). shazamio on its own retries a refusal 20 times inside one call, which
    looks like a hang; with one attempt the refusal comes back here and ShazamGate does the waiting.
    """
    try:
        from aiohttp_retry import ExponentialRetry
        from shazamio.client import HTTPClient
        client = HTTPClient(retry_options=ExponentialRetry(attempts=1))
        return factory(http_client=client), client
    except (ImportError, TypeError):
        return factory(), None


# ==============================================================================
# MAIN ASYNC SCANNER
# ==============================================================================
async def scan_and_identify(
    files: List[Path],
    tolerance_seconds: float = 6.0,
    min_confidence: float = 0.8,
    only_misnamed: bool = False,
    fix_filenames: bool = False,
    workers: int = 8,
    use_cache: bool = True,
    hide_progress: bool = False,
    refresh: bool = False,
) -> List[MatchEvaluation]:
    """Recognizes audio tracks in parallel using Shazam and applies evaluation guardrails."""
    from shazamio import Shazam

    # Fast parallel inspection of local file metadata and filename issues
    def inspect_local(p: Path) -> Optional[Tuple[Path, LocalTrackInfo, Optional[str]]]:
        try:
            info = read_local_info(p)
            if not info:
                return None
            issue = detect_filename_issue(info.stem, info)
            return p, info, issue
        except Exception:
            return None

    pool_workers = min(32, max(4, workers * 4))
    with ThreadPoolExecutor(max_workers=pool_workers) as pool:
        local_results = list(pool.map(inspect_local, files))

    queue: List[Tuple[Path, LocalTrackInfo, Optional[str]]] = []
    unreadable = [   # reported, not silently dropped
        MatchEvaluation(local=LocalTrackInfo(path=p, duration=0.0, stem=p.stem), catalog=None, status="UNREADABLE",
                        confidence=0.0, duration_diff=None, detail="Can't be read as audio (damaged or empty file?)")
        for p, item in zip(files, local_results) if not item]
    for item in local_results:
        if not item:
            continue
        p, info, issue = item
        if fix_filenames and not issue:
            continue
        if only_misnamed and not (is_generic_or_misnamed(info) or issue):
            continue
        queue.append((p, info, issue))

    if not queue:
        return unreadable

    # --refresh-cache asks again but keeps the new answers, so the --apply that follows doesn't have to ask
    cache = load_identify_cache() if use_cache else {"tracks": {}, "itunes": {}}
    tracks_cache = cache.setdefault("tracks", {})

    evaluations: List[MatchEvaluation] = list(unreadable)
    sem = asyncio.Semaphore(max(1, min(workers, SHAZAM_AT_ONCE)))
    unsaved = 0
    shazam_obj, web_client = _shazam_client(Shazam)

    try:
        async with shazam_obj as shazam, aiohttp.ClientSession() as itunes_session:
            gate = ShazamGate(shazam)

            async def worker(item: Tuple[Path, LocalTrackInfo, Optional[str]]) -> MatchEvaluation:
                nonlocal unsaved
                p, info, issue = item

                def not_judged(status: str, detail: str) -> MatchEvaluation:
                    return MatchEvaluation(local=info, catalog=None, status=status, confidence=0.0,
                                           duration_diff=None, detail=detail, filename_issue=issue)

                if STOP.is_set():
                    return not_judged("ABORTED", "Interrupted")

                cache_key = get_file_cache_key(p)
                cached_entry = None if refresh else tracks_cache.get(cache_key)

                if cached_entry:
                    shazam_res = cached_entry.get("shazam", {})
                    cat_dict = cached_entry.get("catalog")
                    cat = CatalogTrackInfo(**cat_dict) if cat_dict else None
                else:
                    async with sem:
                        shazam_res = await gate.recognize(p)
                    if shazam_res.get("unreadable"):
                        return not_judged("UNREADABLE", "Can't be read as audio (damaged or empty file?)")
                    if shazam_res.get("error"):   # not asked is not the same as "no match"
                        return not_judged("ERROR", "Shazam couldn't be asked (rate limited or offline)")
                    cat = None

                matches = shazam_res.get("matches", [])
                track = shazam_res.get("track", {})
                s_title = track.get("title")
                s_artist = track.get("subtitle")

                if cat is None and matches and s_title and s_artist:
                    apple_track_id = None
                    for act in track.get("hub", {}).get("actions", []):
                        if act.get("id"):
                            apple_track_id = str(act["id"])
                            break
                    cat = await async_fetch_catalog_info(
                        itunes_session, apple_track_id, s_artist, s_title, cache=cache
                    )

                if use_cache and (not cached_entry or (cat and not cached_entry.get("catalog"))):
                    try:
                        st = p.stat()
                        tracks_cache[cache_key] = {
                            "mtime": int(st.st_mtime),
                            "size": st.st_size,
                            "shazam": {
                                "matches": matches[:1],
                                "track": {
                                    "title": s_title,
                                    "subtitle": s_artist,
                                    "sections": track.get("sections", []),
                                    "genres": track.get("genres", {}),
                                    "hub": track.get("hub", {}),
                                } if track else {},
                            },
                            "catalog": cat.__dict__ if cat else None,
                            "timestamp": time.time(),
                        }
                        unsaved += 1
                        if unsaved >= SAVE_EVERY:
                            unsaved = 0
                            save_identify_cache(cache)
                    except OSError:
                        pass

                return evaluate_shazam_result(
                    info, shazam_res, tolerance_seconds, min_confidence, catalog=cat, filename_issue=issue
                )

            tasks = [asyncio.ensure_future(worker(item)) for item in queue]

            # Process with visual progress bar
            pbar = progress(tasks, len(tasks), "Identifying audio fingerprints", hide_progress)
            for coro in asyncio.as_completed(tasks):
                ev = await coro
                evaluations.append(ev)   # after Ctrl-C the ones still waiting come straight back as ABORTED
                if hasattr(pbar, "update"):
                    pbar.update(1)
            if hasattr(pbar, "close"):
                pbar.close()
    finally:
        if use_cache:
            save_identify_cache(cache)
        if web_client:
            await web_client.close()

    return evaluations


# ==============================================================================
# CLI & WORKFLOW
# ==============================================================================
def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Identify unknown or misnamed audio files using Shazam acoustic fingerprinting with duration guardrails."
    )
    parser.add_argument("paths", nargs="*", help="Specific files or folders to identify (default: identify.folders)")
    parser.add_argument("--dry-run", "-n", action="store_true", help="Preview matches without writing tags or renaming")
    parser.add_argument("--apply", action="store_true", help="Apply proposed tags and rename files")
    parser.add_argument("--yes", "-y", action="store_true", help="Never prompt for confirmation")
    parser.add_argument("--tolerance", type=float, default=None, help="Max duration difference in seconds (default from config: 6.0)")
    parser.add_argument("--min-confidence", type=float, default=None, help="Minimum confidence score between 0.0 and 1.0 (default: 0.8)")
    parser.add_argument("--only-misnamed", action="store_true", default=None, help="Only check files with missing or generic names")
    parser.add_argument("--fix-filenames", "--fix-names", action="store_true", default=None, help="Only check files with messy, unformatted, or misnamed filenames")
    parser.add_argument("--all", action="store_true", help="Check all files regardless of current name")
    parser.add_argument("--rename", action="store_true", default=None, help="Rename files to 'Artist - Title.ext'")
    parser.add_argument("--no-rename", action="store_true", help="Keep original filenames; update tags only")
    parser.add_argument("--no-tags", action="store_true", help="Do not update tags in the audio file")
    parser.add_argument("--no-cache", action="store_true", help="Do not read or write identification cache")
    parser.add_argument("--refresh-cache", action="store_true", help="Bypass cache and query Shazam freshly")
    parser.add_argument("--clear-picard", action="store_true", default=None, help="Purge Picard/AcoustID tags from identified files")
    parser.add_argument("--keep-picard-tags", action="store_true", help="Keep existing Picard/AcoustID tags")
    parser.add_argument("--undo", action="store_true", help="Revert the latest identification run")
    parser.add_argument("--report", type=str, help="Save identification report to a text file")
    parser.add_argument("--workers", type=int, default=None,
                        help="files to read at once (Shazam itself is asked at most two at a time)")
    parser.add_argument("--no-progress", action="store_true", help="Hide progress bar")
    parser.add_argument("--config", type=str, help="Path to config file")
    return parser.parse_args()


def main() -> int:
    args = parse_arguments()
    install_stop_handler()

    if args.undo:
        return undo_last_identify_run()

    cfg = load_config(args.config)
    ident_cfg = cfg.get("identify", {})
    tolerance = args.tolerance if args.tolerance is not None else ident_cfg.get("tolerance_seconds", 6.0)
    min_confidence = args.min_confidence if args.min_confidence is not None else ident_cfg.get("min_confidence", 0.8)
    fix_filenames = args.fix_filenames if args.fix_filenames is not None else ident_cfg.get("fix_filenames", False)
    only_misnamed = False if args.all else (args.only_misnamed if args.only_misnamed is not None else ident_cfg.get("only_misnamed", False))
    rename_files = False if args.no_rename else (args.rename if args.rename is not None else ident_cfg.get("rename", True))
    update_tags = not args.no_tags and ident_cfg.get("update_tags", True)
    clear_picard = False if args.keep_picard_tags else (args.clear_picard if args.clear_picard is not None else ident_cfg.get("clear_picard", True))
    workers = args.workers or cfg.get("workers", 8)
    use_cache = not args.no_cache

    # Resolve input audio files
    music_dir = cfg.get("music_dir", "~/Music")
    scope_folders = args.paths or [resolve(f, music_dir) for f in ident_cfg.get("folders", ["."])]
    require_some_folder(scope_folders)
    audio_files = list(find_audio(scope_folders, TAG_EXTS))

    if not audio_files:
        print("No audio files found in the specified path(s).")
        return 0

    log_file = start_log("identify", cfg) if cfg.get("save_logs") else None

    # Print banner & header
    print(bold(cyan("\n  ♫ Identify & rename  via Shazam acoustic fingerprint")))
    print("  " + dim("─" * 46))
    print(f"  Songs      {bold(str(len(audio_files)))} found in {len(scope_folders)} location(s)")
    print(f"  Guardrails {bold(f'±{tolerance:.1f}s')} duration parity  ·  {bold(f'{int(min_confidence*100)}%')} min confidence")
    if fix_filenames:
        print(f"  Mode       {yellow('Fix messy / unformatted filenames')}")
    elif only_misnamed:
        print(f"  Mode       {yellow('Only misnamed / untagged files')}")
    print()

    # Run asynchronous scanner
    evaluations = asyncio.run(
        scan_and_identify(
            audio_files,
            tolerance_seconds=tolerance,
            min_confidence=min_confidence,
            only_misnamed=only_misnamed,
            fix_filenames=fix_filenames,
            workers=workers,
            use_cache=use_cache,
            refresh=args.refresh_cache,
            hide_progress=args.no_progress,
        )
    )

    if not evaluations:
        print(dim("  No files matched the scan criteria (or all files were skipped).\n"))
        return 0

    # Categorize results
    high_confidence: List[MatchEvaluation] = []
    unsure_matches: List[MatchEvaluation] = []
    rejected_mixes: List[MatchEvaluation] = []
    no_matches: List[MatchEvaluation] = []

    unasked = [ev for ev in evaluations if ev.status == "ERROR"]
    if unasked:
        print(yellow(f"\n  ! Shazam couldn't be asked about {plural(len(unasked), 'song')} (rate limited or offline). "
                     "Run the same command again later: answers already given are remembered."))
    unreadable = [ev for ev in evaluations if ev.status == "UNREADABLE"]
    if unreadable:
        print(yellow(f"\n  ! {plural(len(unreadable), 'file')} can't be read as audio (damaged or empty):"))
        for ev in unreadable[:10]:
            print(f"    {dim(ev.local.path.name)}")
    for ev in (ev for ev in evaluations if ev.status not in ("ERROR", "UNREADABLE", "ABORTED")):
        if ev.status in ("CONFIRMED", "IDENTIFIED", "MISLABELED") and ev.confidence >= min_confidence:
            high_confidence.append(ev)
        elif ev.status in ("REJECT_MIX", "REJECT_SNIPPET", "REJECT_SKEW"):
            rejected_mixes.append(ev)
        elif ev.status in ("POTENTIAL_REMIX", "REVIEW") or (ev.catalog and ev.confidence < min_confidence):
            unsure_matches.append(ev)
        else:
            no_matches.append(ev)

    print()
    # Print High-Confidence Matches
    if high_confidence:
        print(bold(green(f"  Matches ({len(high_confidence)}):")))
        for ev in high_confidence:
            dur_str = f"({format_seconds(ev.local.duration)} vs {format_seconds(ev.catalog.duration)})" if ev.catalog and ev.catalog.duration else f"({format_seconds(ev.local.duration)})"
            writes = new_tag_values(ev, None).get("album") if ev.catalog and update_tags else None
            tag_info = f" [Album: {writes}]" if writes else (f" [keeps album: {ev.local.album}]" if ev.local.album else "")
            pct = int(ev.confidence * 100)
            tag_label = "100%" if pct >= 100 else f"{pct}%"
            rename_note = ""
            if ev.proposed_filename and ev.proposed_filename != ev.local.path.name:
                rename_note = f"  ->  {ev.proposed_filename}"
            print(f"    {green('✓')} [{green(tag_label)}] {bold(ev.local.path.name)}")
            print(f"        -> {bold(f'{ev.proposed_artist} - {ev.proposed_title}')}{dim(tag_info)}  {dim(dur_str)}")
            if ev.filename_issue:
                print(f"           {cyan(f'Fix: {ev.filename_issue}')}{dim(rename_note)}")

    # Print Unsure / Potential Remix Matches
    if unsure_matches:
        print(bold(yellow(f"\n  Review Needed ({len(unsure_matches)}):")))
        for ev in unsure_matches:
            pct = int(ev.confidence * 100)
            print(f"    {yellow('?')} [{yellow(f'{pct}%')}] {ev.local.path.name}")
            if ev.catalog:
                print(f"        -> Matched '{ev.catalog.artist} - {ev.catalog.title}': {dim(ev.detail)}")

    # Print Rejected Mixes & Live Sets
    if rejected_mixes:
        print(bold(red(f"\n  Rejected Mixes / Sets ({len(rejected_mixes)}):")))
        for ev in rejected_mixes:
            print(f"    {red('✗')} [BLOCKED] {ev.local.path.name}")
            print(f"        -> {dim(ev.detail)}")

    # Print Unrecognized Tracks
    if no_matches and len(no_matches) <= 10:
        print(bold(dim(f"\n  Unrecognized ({len(no_matches)}):")))
        for ev in no_matches:
            print(f"    {dim('•')} {dim(ev.local.path.name)}")
    elif no_matches:
        print(dim(f"\n  • {len(no_matches)} track(s) had no match in the Shazam database."))

    # Summary
    print("\n  " + dim("─" * 46))
    summary_str = f"  ✓ {len(high_confidence)} match(es)   • {len(unsure_matches)} to review   ✗ {len(rejected_mixes)} blocked mix(es)   • {len(no_matches)} unrecognized"
    print(summary_str)

    # Save report if requested
    if args.report:
        try:
            report_lines = [
                f"music-tools identify report - {time.strftime('%Y-%m-%d %H:%M:%S')}",
                "=" * 60,
                "",
                f"HIGH CONFIDENCE MATCHES ({len(high_confidence)}):",
            ]
            for ev in high_confidence:
                report_lines.append(f"  {ev.local.path} -> {ev.proposed_artist} - {ev.proposed_title} (conf: {ev.confidence:.2f})")
            report_lines.extend(["", f"REVIEW NEEDED ({len(unsure_matches)}):"])
            for ev in unsure_matches:
                report_lines.append(f"  {ev.local.path} -> {ev.detail}")
            report_lines.extend(["", f"BLOCKED MIXES ({len(rejected_mixes)}):"])
            for ev in rejected_mixes:
                report_lines.append(f"  {ev.local.path} -> {ev.detail}")
            Path(args.report).write_text("\n".join(report_lines) + "\n", encoding="utf-8")
            print(f"  Report written to: {args.report}")
        except Exception as e:
            print(yellow(f"  Could not save report: {e}"))

    # Apply changes or dry-run exit
    if STOP.is_set():
        print(yellow("\n  Stopped: nothing was changed. Answers already given are remembered.\n"))
        return 130
    unfinished = 1 if unasked else 0   # scripts need to know the job isn't done
    if not args.apply:
        print(bold(yellow("\n  Dry run: nothing was changed. Run with --apply to write tags and rename.\n")))
        return unfinished

    if not high_confidence:
        print(yellow("\n  Nothing to apply.\n"))
        return unfinished

    # Prompt user unless --yes is given
    if not args.yes:
        msg = f"\n  Apply changes to {len(high_confidence)} track(s) (update tags={update_tags}, rename={rename_files})? [y/N]: "
        try:
            with normal_ctrl_c():
                answer = input(msg).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\n  Aborted: nothing was changed. (--yes skips the question.)")
            return 1
        if answer not in ("y", "yes"):
            print("  Aborted.")
            return 0

    # Execute changes and record undo log
    undo_manifest = {
        "timestamp": time.strftime("%Y-%m-%d_%H-%M-%S"),
        "actions": [],
    }

    applied_count = 0
    fail_count = 0

    undo_path = LOG_DIR / f"identify_undo_{undo_manifest['timestamp']}.json"

    def save_undo() -> None:
        try:
            LOG_DIR.mkdir(exist_ok=True)
            atomic_write(undo_path, json.dumps(undo_manifest, indent=2, ensure_ascii=False))
        except OSError as e:
            print(yellow(f"  Could not write undo manifest: {e}"))

    print(bold("\n  Applying changes..."))
    for ev in high_confidence:
        ok, undo_rec, acts = apply_tags_and_rename(
            ev,
            update_tags=update_tags,
            rename_file=rename_files,
            clear_picard=clear_picard,
        )
        if ok:
            applied_count += 1
            undo_manifest["actions"].append(undo_rec)
            save_undo()   # after every song: an interrupted run can still be taken back
            for a in acts:
                print(f"    {green('✓')} {a}")
        else:
            fail_count += 1
            for a in acts:
                print(f"    {red('✗')} {a}")

    if undo_path.is_file():
        print(dim(f"\n  Undo file saved to: {undo_path.name} (run 'mt identify --undo' to revert)"))

    print(bold(green(f"\n  ✓ Finished: {applied_count} updated, {fail_count} failed.\n")))
    return 1 if fail_count else unfinished


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
