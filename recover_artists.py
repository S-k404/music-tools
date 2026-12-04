"""
Find the artist of songs whose tags don't name one, so they aren't filed as "Unknown Artist" and their
pictures and lyrics can be looked up. In order: the filename, the folder the download came in, then Shazam
(an audio fingerprint, as `mt identify` uses). A song that stays unknown is left alone.

`organize_music.py` uses this before filing songs, `fix_misidentified_tags.py --missing-artists` on its own.
"""

import asyncio
import importlib.util
import json
import re
import time
from collections import defaultdict
from pathlib import Path

import mutagen

from artist_guess import from_filename, from_folder, key, bare, reversed_artists, usual_spelling
from common import LOG_DIR, atomic_write, bold, dim, green, log, plural, red, shell_quote, yellow
from fix_album_art import clean_text, word_list
from fix_misidentified_tags import apply_tags_to_file, get_current_tags

# Shorter than this there's too little to fingerprint; longer is a mix or playlist, which has no single artist
MIN_SECONDS, MAX_SECONDS = 30, 15 * 60
# Words in a filename that mean somebody else made this version: a match without them is the wrong artist
VERSION_WORDS = {"remix", "bootleg", "flip", "vip", "edit", "hardstyle", "mashup", "cover", "vs"}
NUMBERED_NAME_RE = re.compile(r"^(?:track|audiotrack|audio|song|recording|videoplayback|untitled)[\s._-]*\d*$", re.IGNORECASE)
MOVE_LINE_RE = re.compile(r"^\s*✓ (.+?) → (.+?)(?: \[album: .*\])?\s*$")


def origins_from_logs(logs_dir: Path) -> dict:
    """{where `mt organize` put a song: where it first had it from}, relative to the music folder, from its logs."""
    came_from = {}
    try:
        logs = sorted(Path(logs_dir).glob("*_organize*.log"))
    except OSError:
        return {}
    for path in logs:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if m := MOVE_LINE_RE.match(line):
                source, dest = m.groups()
                came_from[dest] = came_from.get(source, source)
    return came_from


def _title_agrees(stem: str, title: str) -> bool:
    a, b = key(bare(clean_text(stem))), key(bare(title))
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 4 and short in long and len(short) >= 0.6 * len(long)


def sure_enough(match, stem: str, tolerance: float, min_confidence: float) -> bool:
    """
    Whether a Shazam match may be written without anybody looking at it: the fingerprint, the length and the name
    of the file all have to point at the same song.
    """
    if match.status not in ("CONFIRMED", "IDENTIFIED", "MISLABELED") or match.confidence < min_confidence:
        return False
    if not match.proposed_artist or match.duration_diff is None or match.duration_diff > tolerance:
        return False
    if set(word_list(stem)) & VERSION_WORDS - set(word_list(match.proposed_title or "")):
        return False
    return bool(NUMBERED_NAME_RE.match(stem)) or _title_agrees(stem, match.proposed_title or "")


def shazam(paths: list, tolerance: float, min_confidence: float, workers: int, quiet: bool) -> dict:
    """{path: match} for the files Shazam was asked about; {} when it can't be asked."""
    if not paths:
        return {}
    if not all(importlib.util.find_spec(name) for name in ("shazamio", "aiohttp")):
        log(yellow("  ! Shazam isn't installed (run ./setup.sh), so unknown songs weren't fingerprinted."))
        return {}
    try:
        import identify_music
        matches = asyncio.run(identify_music.scan_and_identify(paths, tolerance_seconds=tolerance,
                                                               min_confidence=min_confidence,
                                                               workers=workers, hide_progress=quiet))
    except Exception as e:   # no network, Shazam down: the songs just stay unknown this time
        log(yellow(f"  ! couldn't ask Shazam: {e}"))
        return {}
    return {m.local.path: m for m in matches}


def resolve(metas: dict, music_dir: Path, fallback_artist: str = "Unknown Artist", identify: bool = True,
            tolerance: float = 6.0, min_confidence: float = 0.8, workers: int = 8, quiet: bool = False,
            logs_dir: Path = None) -> None:
    """
    Fill in the artist of every song in `metas` ({path: organize_music.read_track_meta(path)}) that has none in its
    tags. Sets "artist_from" (tags, filename, folder, shazam or ""), "write" (the tag should be written, as other
    tools couldn't work it out), "origin" (where a song filed under the fallback folder came from) and "why".
    """
    for meta in metas.values():
        meta.setdefault("write", False)
        meta.setdefault("origin", "")
        meta.setdefault("why", "")
    lost = [p for p, m in metas.items() if m.get("artist_from") != "tags"]
    if not lost:
        return

    music_dir = Path(music_dir)
    known = {}
    for meta in metas.values():
        if meta.get("artist_from") == "tags":
            known.setdefault(key(meta["artist"]), meta["artist"])
    backwards = reversed_artists((p.stem, m["artist"] if m.get("artist_from") == "tags" else "") for p, m in metas.items())
    spellings = {**backwards, **known}

    # where each song belongs: a song filed as unknown is judged by the folder it came from
    origins, homes, neighbours = None, {}, defaultdict(list)
    for path in metas:
        try:
            rel = path.relative_to(music_dir)
        except ValueError:
            rel = Path(path.parent.name) / path.name
        if len(rel.parts) > 1 and rel.parts[0].casefold() == fallback_artist.casefold():
            origins = origins_from_logs(logs_dir or LOG_DIR) if origins is None else origins
            origin = origins.get(rel.as_posix(), "")
            if origin and Path(origin).parts[0].casefold() != fallback_artist.casefold() and ".." not in Path(origin).parts \
                    and not Path(origin).is_absolute():
                metas[path]["origin"] = origin
                rel = Path(origin)
        homes[path] = rel.parent
        neighbours[rel.parent].append(path.stem)

    for path in lost:
        meta, home = metas[path], homes[path]
        how = "folder"
        artist, title = from_folder(path.stem, home.name, neighbours[home])
        if not artist:
            how = "filename"
            artist, title = from_filename(path.stem, known, backwards)
        if not artist:
            meta["artist"], meta["artist_from"] = "", ""
            continue
        artist = usual_spelling(artist, spellings)
        meta["artist"], meta["artist_from"] = artist, how
        if not meta.get("title_from_tag"):
            meta["title"] = title or meta["title"]
        # a plain "Artist - Title" name speaks for itself; anything cleverer has to be put in the tags to be seen
        meta["write"] = bool(meta.get("placeholder_tag")) or how == "folder" or key(artist) in backwards or key(from_filename(path.stem)[0]) != key(artist)

    unknown = [p for p in lost if not metas[p]["artist"]]
    asked = []
    for path in unknown:
        length = metas[path].get("duration") or 0
        if length > MAX_SECONDS:
            metas[path]["why"] = "a long mix or playlist"
        elif length >= MIN_SECONDS and identify:
            asked.append(path)
    matches = shazam(asked, tolerance, min_confidence, workers, quiet)
    for path in unknown:
        meta, match = metas[path], matches.get(path)
        if match and match.status == "ERROR":
            meta["why"] = "couldn't ask Shazam this time (rate limited or offline): run again later"
        elif match and match.status == "UNREADABLE":
            meta["why"] = "its audio couldn't be read (damaged file?)"
        elif match and sure_enough(match, path.stem, tolerance, min_confidence):
            meta["artist"] = usual_spelling(match.proposed_artist, spellings)
            meta["artist_from"], meta["write"] = "shazam", True
        elif match and match.proposed_artist:
            meta["why"] = f"Shazam suggests {match.proposed_artist} - {match.proposed_title}, but it isn't certain"
        elif match:
            meta["why"] = "Shazam doesn't know it"
        elif not meta["why"]:
            meta["why"] = "no artist in its tags, name or folder"


def write_tags(items: list) -> tuple:
    """
    Put the artist (and a title, where there was none) into the tags of each (path, meta). Returns
    (paths written, [(path, problem)], undo file or None). `mt identify --undo` puts the old tags back.
    """
    written, failed, undo = [], [], []
    for path, meta in items:
        try:
            audio = mutagen.File(str(path))
            if audio is None:
                raise ValueError("not a file whose tags can be written")
            current = get_current_tags(audio)
            before = {"title": current["title"], "artist": current["artist"]}
            tags = audio.tags
            for name in ("albumartist", "aART", "TPE2"):
                if tags is not None and name in tags:
                    value = tags[name]
                    before["albumartist"] = str(value[0] if isinstance(value, list) else value)
            held = []
            ok, notes = apply_tags_to_file(audio, current["title"] or meta["title"], meta["artist"],
                                           clear_picard=False, clear_tracks=False, before_save=held.append)
            if not ok:
                raise ValueError("; ".join(notes))
        except Exception as e:
            failed.append((path, str(e) or type(e).__name__))
            continue
        written.append(path)
        undo.append({"original_path": str(path), "new_path": str(path), "sidecar_moves": [], "original_tags": before,
                     "saved_tags": held[0] if held else {}})

    manifest = None
    if undo:
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        manifest = LOG_DIR / f"identify_undo_{stamp}.json"
        try:
            LOG_DIR.mkdir(exist_ok=True)
            atomic_write(manifest, json.dumps({"timestamp": stamp, "actions": undo}, indent=2, ensure_ascii=False))
        except OSError as e:
            log(yellow(f"  ! couldn't write the undo file: {e.strerror or e}"))
            manifest = None
        forget_lyrics_misses(written)
    return written, failed, manifest


def forget_lyrics_misses(paths: list) -> None:
    """A song that now has an artist is worth asking for lyrics again, whatever an earlier run remembered."""
    import find_lyrics
    checked = find_lyrics.load_checked()
    stale = [str(p) for p in paths if (checked.get(str(p)) or {}).get("status") == "notfound"]
    for name in stale:
        del checked[name]
    if stale:
        find_lyrics.save_checked(checked)


def report_found(found: list) -> None:
    """One line for each (path, meta) whose artist was worked out beyond a plain "Artist - Title" name."""
    how = {"filename": "from the filename", "folder": "from its folder", "shazam": "identified by Shazam"}
    for path, meta in found:
        log(f"  {green('✓')} {path.name} {dim('→')} {bold(meta['artist'])}  {dim(how.get(meta['artist_from'], ''))}")


def report_unknown(unknown: list, limit: int = 40) -> None:
    """The (path, meta) songs nobody could name, and what to do about them."""
    if not unknown:
        return
    log("\n" + bold(f"No known artist ({len(unknown)}), left where they are:"))
    for path, meta in unknown[:limit]:
        log(f"  {yellow('?')} {path.name}  {dim(meta.get('why', ''))}")
    if len(unknown) > limit:
        log(dim(f"  … and {len(unknown) - limit} more"))
    log(dim(f"\n  Name one yourself:  mt tags {shell_quote(str(unknown[0][0]))} --set-artist NAME --apply"))


def run(files: list, cfg: dict, apply: bool, identify: bool = True, workers: int = 8, quiet: bool = False) -> int:
    """Fill in missing artist tags without moving anything. Returns the number of tags that couldn't be written."""
    from organize_music import read_track_meta
    music_dir = Path(cfg["music_dir"]).expanduser().resolve()
    metas = {p.parent.resolve() / p.name: read_track_meta(p) for p in files}
    ident = cfg.get("identify", {})
    resolve(metas, music_dir, cfg["organize"]["fallback_artist"], identify, ident.get("tolerance_seconds", 6.0),
            ident.get("min_confidence", 0.8), workers, quiet)

    found = [(p, m) for p, m in metas.items() if m["artist"] and m["write"]]
    unknown = [(p, m) for p, m in metas.items() if not m["artist"]]
    log("\n" + bold(f"Songs without an artist tag: {len(found)} worked out, {len(unknown)} unknown"))
    report_found(found)
    failed = []
    if apply and found:
        written, failed, manifest = write_tags(found)
        for path, problem in failed:
            log(f"  {red('✗')} {path.name}: {problem}")
        log(f"\n  Wrote the artist into {plural(len(written), 'song')}.")
        if manifest:
            log(dim(f"  To put the old tags back: mt identify --undo"))
    elif found:
        log(dim("\n  Preview: nothing was written. Add --apply to put these artists in the tags."))
    report_unknown(unknown)
    return len(failed)
