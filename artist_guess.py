"""
Who a song is by, when its tags don't say: worked out from the file's name and the folder it was in.
Organize, artist pictures and lyrics all ask here, so they agree. "I can't tell" is a good answer:
a wrong artist makes a wrong folder, a wrong picture and wrong lyrics.
"""

import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher

from fix_album_art import clean_text, word_list
from fix_misidentified_tags import parse_filename

# Tags and folder names that say "nothing here" in words
PLACEHOLDER_NAMES = {"unknown", "unknown album", "unknown artist", "null", "none", "n/a", "na", "nan", "<unknown>",
                     "untitled"}
# Folders that hold songs but don't say who they are by
GENERIC_FOLDERS = PLACEHOLDER_NAMES | {"", "singles", "music", "downloads", "download", "youtube", "your music", "mixes",
                                       "playlists", "playlist", "songs", "audio", "misc", "new folder"}
# A part of a filename made with one of these is a label ("Title - Radio Edit"), not somebody's name
LABEL_WORDS = {"remix", "edit", "mix", "version", "ver", "remaster", "remastered", "live", "instrumental", "acoustic",
               "slowed", "reverb", "sped", "speed", "nightcore", "official", "video", "audio", "lyrics", "lyric", "mv",
               "ost", "soundtrack", "theme", "demo", "cover", "trailer", "teaser", "extended", "radio", "original",
               "interlude", "intro", "outro", "part", "pt", "playlist", "album", "single", "feat", "ft"}

_BRACKETS_RE = re.compile(r"\s*[\(\[\{（【][^\(\)\[\]\{\}（）【】]*[\)\]\}）】]")
_END_NAME_RE = re.compile(r"[\[【]\s*([^\[\]【】]+?)\s*[\]】]\s*$")     # "Title [Artist]"
_PIPE_RE = re.compile(r"\s[|｜]\s")
_DASH_RE = re.compile(r"\s[-–—]{1,2}\s")
_SOUNDTRACK_RE = re.compile(r"\b(?:ost|soundtrack)\b", re.IGNORECASE)
# "'Some Song Name' ft. Somebody": a quoted phrase at the front is the song, not the artist
_QUOTED_TITLE_RE = re.compile(r"^['\"“‘].+?\s.+?['\"”’](?:$|\s+(?:feat|ft)\.?\s)", re.IGNORECASE)
_PRODUCER_NAME_RE = re.compile(r"^(?:prod\.?\s*(?:by\s+)?|prodby)\S+", re.IGNORECASE)


def key(name: str) -> str:
    """'prod.neonstorm', 'Prod NeonStorm' and 'prod. neonstorm' are one name."""
    return "".join(word_list(str(name))) or str(name).casefold().strip()


def is_placeholder(text: str) -> bool:
    return str(text).strip().casefold() in PLACEHOLDER_NAMES


def bare(text: str) -> str:
    """Without (bracketed) additions; the text itself when that would leave nothing."""
    return _BRACKETS_RE.sub("", text).strip() or text.strip()


def _dash(stem: str):
    parsed = parse_filename(clean_text(stem))
    return (parsed["artist"], parsed["title"]) if parsed["pattern"] == "artist_dash_title" else None


def reversed_artists(songs) -> dict:
    """
    {key: spelling} of artists whose files are named "Title - Artist" instead of the usual way round: the same name
    ends at least three different songs that have no artist tag (or are tagged with that very name).
    `songs` is (filename stem, artist tag or "") for every song.
    """
    ends, starts, spellings = defaultdict(set), defaultdict(set), defaultdict(Counter)
    for stem, tagged in songs:
        parts = _dash(stem)
        if not parts:
            continue
        left, right = parts[0], bare(parts[1])
        starts[key(left)].add(key(right))
        if (not tagged or key(tagged) == key(right)) and not set(word_list(right)) & LABEL_WORDS and not right.isdigit():
            ends[key(right)].add(key(left))
            spellings[key(right)][right] += 1
    return {k: spellings[k].most_common(1)[0][0] for k, others in ends.items()
            if k and len(others) >= 3 and len(starts.get(k, ())) < len(others)}


def from_filename(stem: str, known=(), backwards=()) -> tuple:
    """
    (artist, title) from a filename, or ("", "") when it doesn't name an artist. `known` holds the keys of artists
    the library's tags mention, `backwards` the result of reversed_artists().
    """
    text = clean_text(stem)
    parsed = parse_filename(text)
    if parsed["pattern"] == "artist_dash_title":
        left, right = parsed["artist"], parsed["title"]
        if (key(bare(right)) in backwards or _PRODUCER_NAME_RE.match(bare(right))) \
                and key(left) not in backwards and key(left) not in known and not _PRODUCER_NAME_RE.match(left):
            return bare(right), left
        if _QUOTED_TITLE_RE.match(left):
            return "", ""
        if _PIPE_RE.search(text) and not _DASH_RE.search(text) and _SOUNDTRACK_RE.search(right):
            return "", ""   # "Song Name | Some Game OST"
        return left, right
    named = _END_NAME_RE.search(text)
    if named and (key(named.group(1)) in known or key(named.group(1)) in backwards):
        return named.group(1), text[:named.start()].strip()
    if parsed["pattern"] == "artist_paren_details":
        # "Artist (venue, date)" is a live set, but "Song Name (breakcore mix)" looks the same: only a name the
        # library already knows counts
        whole = parsed["artist"]
        if any(key(n) in known for n in [whole] + re.split(r"\s*(?:&|,|\sx\s)\s*", whole) if n):
            return whole, parsed["title"]
    return "", ""


def from_folder(stem: str, folder: str, neighbours) -> tuple:
    """
    (artist, title) for downloads whose names start with their folder's name run together
    ("prod.neonstorm/prod.neonstormKNIFE"), when at least three songs there do that. ("", "") otherwise.
    """
    name = folder.casefold()
    if name in GENERIC_FOLDERS or len(name) < 4:
        return "", ""

    def glued(s: str) -> bool:
        return s.casefold().startswith(name) and len(s) > len(name) and s[len(name)] not in " -_.,([{'"

    if not glued(stem) or sum(map(glued, neighbours)) < 3:
        return "", ""
    return folder, clean_text(stem[len(folder):]).strip()


def usual_spelling(name: str, spellings: dict) -> str:
    """The way the library already writes this artist ({key: spelling}), forgiving one typo in a long name."""
    k = key(name)
    if k in spellings:
        return spellings[k]
    if len(k) >= 10:
        for other, spelling in spellings.items():
            if SequenceMatcher(None, k, other).ratio() >= 0.95:
                return spelling
    return name
