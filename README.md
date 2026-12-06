<!-- datasheet:banner -->
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-dark.svg">
    <img src=".github/assets/banner-light.svg" alt="music-tools: A CLI for cleaning up a local music library: art, lyrics, tags, duplicates, mix chapters and loudness. Every tool previews first." width="100%">
  </picture>
</p>
<!-- /datasheet:banner -->

# music-tools

A small toolkit for cleaning up a local music library, built for collections that come from YouTube downloads (`yt-dlp`), where cover art, artist pictures, lyrics and tags are usually missing or wrong. One command, `mt`, fronts all of it. Every tool previews before it changes anything, runs on several threads, and reads one shared `config.toml`, so you set your music folder once.

Works on macOS, Linux and Windows 10/11.

<!-- datasheet:figure -->
## At a glance

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/diagram-dark.svg">
    <img src=".github/assets/diagram-light.svg" alt="Block diagram: one command, the everyday repair tools" width="100%">
  </picture>
</p>

| Characteristic | Detail |
| --- | --- |
| **Run** | `mt` opens a menu; `mt auto` looks at your library and asks what to do |
| **Tools** | `covers`, `artists`, `lyrics`, `fix`, `identify`, `dupes`, `tidy`, `organize`, `chapters`, `normalize` and `check` |
| **Safety** | Every tool previews first; `mt undo` reverses the last tidy and `mt identify --undo` the last identify run |
| **Config** | One `config.toml` holds the music folder and every setting; command-line flags always override it |
| **Requires** | Python 3.11 or newer, yt-dlp and the packages in `requirements.txt`, installed by `setup.sh` or `setup.bat` |
<!-- /datasheet:figure -->

## Quick start

```bash
./setup.sh                                  # once: installs the packages, creates config.toml (Windows: setup.bat)
echo "alias mt='MUSIC_TOOLS_NAME=mt python3 $PWD/music-tools'" >> ~/.zshrc && source ~/.zshrc   # once: the `mt` command
mt dir "/path/to/Music"                     # point it at your library
mt auto                                     # looks at it, shows what it found, asks what to do
```

On Windows run `setup.bat` and use `mt.cmd` instead of the alias (see "The `mt` command"). Without any alias, `./music-tools` does the same as `mt`.

## Quick commands

With the alias from the Quick start in place, type these from anywhere.

| Type this | It does |
|---|---|
| `mt` | opens the menu |
| `mt auto` | looks at your library, shows what it found for each step and asks what you want: tidy folders, remove duplicate songs, art, artist pictures, lyrics (tick the steps, then Preview or Apply); `mt auto --everything` skips the questions and also does tags, duplicate removal and organizing |
| `mt tidy` (or `mt clean`) | merges duplicate folders and deletes junk (shows the list, asks first; `--dry-run` previews) |
| `mt undo` | puts back what the last tidy moved |
| `mt dupes --delete-strays` | keeps the copy of a song that sits in an album folder, removes the loose copies (previews first; add `--apply`) |
| `mt identify` (or `mt shazam`) | identifies unknown or misnamed songs via Shazam acoustic fingerprinting (previews first; add `--apply`) |
| `mt fix-names` | fixes messy, unformatted, or misnamed filenames via Shazam (previews first; add `--apply`) |
| `mt lyrics` / `mt covers` / `mt artists` | find lyrics / add album art / find artist pictures |
| `mt chapters` | turns a long mix's YouTube chapters or tracklist into a clickable `.lrc`, so you can jump to any track in it |
| `mt normalize` | evens out loudness song by song with ReplayGain tags; the audio itself is never re-encoded (needs `rsgain`) |
| `mt check` | one-screen health check |
| `mt help COMMAND` | every option of one command |

The older names (`all`, `art`, `layout`, `stats`, ...) still work, and small slips are forgiven: dashes in front
of a command (`mt -clean`, `mt --tidy`) are ignored, and in flags `--dryrun`, `--dry_run` and `-n` all mean
`--dry-run` (`-y` means `--yes`). A mistyped command gets a
"Did you mean ...?".

## Typical application

```bash
# 1. First visit: a one-screen health check, nothing is changed
mt check

# 2. A YouTube-ripped library, one step at a time, each one previewed first
mt covers --dry-run
mt artists --dry-run
mt lyrics --dry-run

# 3. Songs that arrived as track01.mp3: preview the matches, then write them
mt identify --only-misnamed
mt identify --only-misnamed --apply
```

## What's in the box

| Script | Command | What it does |
| --- | --- | --- |
| `fix_album_art.py` | `mt covers` | Finds songs with no embedded cover art and adds the matching YouTube thumbnail |
| `find_artist_art.py` | `mt artists` | Finds a picture for every artist (Deezer, with a YouTube fallback) and saves it as `<Artist>.jpg`, or `Artist/artist.jpg` |
| `find_lyrics.py` | `mt lyrics` | Finds lyrics (lrclib.net) and saves original + romanization + English next to each song; `--transcribe` falls back to local Whisper (`whisper_lyrics.py`, experimental) |
| `mix_chapters.py` | `mt chapters` | Turns a long mix's YouTube chapters (or the tracklist in its description) into a synced `.lrc` and an `.html` tracklist |
| `normalize_audio.py` | `mt normalize` | Writes per-track ReplayGain 2.0 tags with `rsgain` and strips album gain, so every song plays at the same loudness |
| `fix_misidentified_tags.py` | `mt fix` | Fixes songs that MusicBrainz Picard tagged as the wrong album track, rebuilding tags from the filename |
| `find_duplicates.py` | `mt dupes` | Reports songs that are probably the same recording saved twice and marks the best copy; on request removes the lower-quality copies and fixes the kept songs' albums (`--delete`), or only the loose copies that also sit in an album (`--delete-strays`); previews first |
| `identify_music.py` | `mt identify` | Identifies unknown or misnamed audio files using Shazam acoustic fingerprinting with duration guardrails |
| `library_layout.py` | `mt tidy` | Finds duplicate album folders, junk and odd names; merges and cleans them with an undo file |
| `organize_music.py` | `mt organize` | Sorts songs and companion lyrics/images into `Artist/Album/` folders for Jellyfin / Plex |
| `run_all.py` | `mt auto` | Looks at the library, asks what you want, then runs the tools above in the smart order |
| `library_stats.py` | `mt check` | A one-screen, read-only health check |

## Requirements

- Python 3.11 or newer (`common.py` exits with a clear message on anything older). The setup script looks for a
  new enough Python itself, so macOS's older built-in `python3` isn't a problem.
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) for the YouTube searches. The setup script installs it into `.venv`
  and the tools find it there; one you installed yourself (`brew install yt-dlp`,
  `winget install yt-dlp.yt-dlp`) is used first.
- [ffmpeg](https://ffmpeg.org/) (optional, only for `--convert-webm`): `brew install ffmpeg`,
  `winget install Gyan.FFmpeg` or `sudo apt install ffmpeg`.
- Python packages from `requirements.txt`: `mutagen` (tags), `Pillow` (cover art), `tqdm` (progress bars) and
  `shazamio` (song recognition for `mt identify` and `mt fix-names`, which needs the network).
  The setup script installs them.
- Optional, for lyrics romanization: `cutlet` + `unidic-lite` (Japanese, about 250 MB), `pypinyin`
  (Chinese) and `korean-romanizer` (Korean). Without them that column is left out (and the tool says so);
  Korean falls back to a smaller built-in table. Russian needs no package.
- Optional, for `mt normalize`: [rsgain](https://github.com/complexlogic/rsgain) on your `PATH`
  (`brew install rsgain` on macOS; packages and Windows builds are on its releases page). The command stops
  with that hint if it is missing.
- Optional, for `mt lyrics --transcribe` (experimental): one local Whisper backend: `mlx-whisper` (Apple
  Silicon), `faster-whisper`, `openai-whisper`, or a `whisper-cli` / whisper.cpp binary. `demucs` as well if
  you want `--separate-vocals`. None of these are in `requirements.txt`.

## Setup

macOS and Linux (also Git Bash on Windows):

```bash
./setup.sh
```

Windows (Command Prompt or PowerShell; needs Python 3.11+ from [python.org](https://www.python.org/downloads/)
or `winget install Python.Python.3.13`):

```bat
setup.bat
```

This installs the packages into a private `.venv` folder (so it works even where `pip install` is
blocked, e.g. Homebrew Python) and creates `config.toml` from `config.example.toml`. The
`music-tools` / `mt` command uses that `.venv` automatically; the scripts run on their own with
`.venv/bin/python` (Windows: `.venv\Scripts\python.exe`), e.g. `.venv/bin/python fix_album_art.py --list-missing`.
If the packages are already installed, plain `python3` (Windows: `python`) works too.

## The `mt` command

`mt` on its own opens an interactive menu: arrow keys to move, Enter to choose, Space to switch options
on/off, `q` to go back. From there you can do everything below, switch folders (type a path with Tab
completion or drag a folder in from Finder or File Explorer), change every setting, and read the logs of
previous runs.

```
  ╔╦╗╦ ╦╔═╗╦╔═╗  ╔╦╗╔═╗╔═╗╦  ╔═╗     /\_/\   ♪
  ║║║║ ║╚═╗║║     ║ ║ ║║ ║║  ╚═╗    ( o.o )
  ╩ ╩╚═╝╚═╝╩╚═╝   ╩ ╚═╝╚═╝╩═╝╚═╝     > ^ <  ~
  ────────────────────────────
  ♫ cover art + artist pictures + tag fixer

  Music folder  /path/to/Music  ✓
  Art folders   YouTube  ✓

 ❯  1 Do it all for me    scans your library, then asks what to do
    2 Tidy my files       junk, duplicates, folder layout, tags
    3 Add what's missing  album art, artist pictures, lyrics
    4 One song or artist  art link, lyrics, set artist, one picture
    5 Check my library   health check and lists; changes nothing
    6 Folders             change which folders are used
    7 Settings            matching, cropping, tag options…
    8 Logs                see what previous runs did
    9 Help                all commands
      Quit
```

The main menu has a colour-faded title and a cat that listens along. In a narrow window the cat steps
aside. To turn the animation off set `MUSIC_TOOLS_NO_ANIMATION=1` (and `NO_COLOR=1` for no colours).
Every run is saved to `logs/` (the last 200 are kept; turn off with `save_logs = false`).

The menu is organised by what you want to do with your files rather than by tool:

- **Do it all for me** looks at your library first (read-only), says what it found for each step ("37 of 410
  artists have no picture", "12 loose copies of songs that are also in an album") and ticks the steps that have
  something to do. Removing songs, fixing tags and sorting folders are never ticked for you. Below the steps are
  **Preview only (dry run)** and **Apply without asking again**.
- **Tidy my files**: clean up junk and duplicate folders, remove duplicate songs (by the rule, or by ticking the
  copies yourself), sort into Artist/Album folders, fix wrong tags, undo the last tidy.
- **Add what's missing**: album art, artist pictures, lyrics, retry the songs that failed.
- **One song or artist**: the options that name a single thing: add art to one song from a YouTube link, find
  lyrics for one song, use your own lyrics file, look up lyrics for any song, set a song's artist by hand, find a
  picture for one artist (or use your own link or image), save the artists still missing a picture to a file and
  read the links you filled in back.
- **Check my library**: the health check, and lists of what's missing (changes nothing), including the songs with
  no title or artist tag.

Everything is also available as direct commands; `mt help` lists them all.

```bash
mt where                          # show current folders and config
mt dir "/path/to/Music"           # set the music library folder
mt folders use "YouTube" "Mixes"  # switch the folders checked for art
mt folders add ~/Downloads/Music  # add one
mt folders remove "Mixes"         # remove one
mt set album_art.min_match 0.9    # change any setting
mt missing                        # list songs without art
```

The tools themselves are in the table above, each with its own section below; `mt help COMMAND` lists every option of one command.

To run it from anywhere as `mt`, add an alias to your shell (from the repo folder):

```bash
echo "alias mt='MUSIC_TOOLS_NAME=mt python3 $PWD/music-tools'" >> ~/.zshrc && source ~/.zshrc
```

`MUSIC_TOOLS_NAME=mt` makes the help text say `mt` instead of `music-tools`. After that every example in this README works as `mt <command>`. Without the alias use `./music-tools`.

On Windows the repo folder has an `mt.cmd`: add the folder to your `PATH` (Settings > System > About > Advanced
system settings > Environment Variables), or in PowerShell make a shortcut for it once:

```powershell
Add-Content $PROFILE 'function mt { & "C:\path\to\music-tools\mt.cmd" @args }'
```

Then open a new terminal and `mt` works there too. Without it use `.\mt.cmd` from the repo folder.

## Choosing folders and settings

Use the `music-tools` commands above, or edit `config.toml` directly
(`./music-tools edit` opens it):

```toml
music_dir = "/path/to/your/Music"         # library root

[album_art]
folders = ["YouTube", "Downloads/Mixes"]  # relative to music_dir, or absolute paths
```

Every option is explained in `config.example.toml`. You can also skip the config
and pass folders directly: `mt covers "/some/folder" "/other/folder"`.
Command-line flags always override the config. The config is looked up in this
order: `--config PATH`, `$MUSIC_TOOLS_CONFIG`, `config.toml` next to the scripts,
`%APPDATA%\music-tools\config.toml` (Windows only), `~/.config/music-tools/config.toml`.
`$MUSIC_DIR` overrides `music_dir`. In the file, write Windows paths with forward slashes
(`"C:/Users/me/Music"`) or single quotes (`'C:\Users\me\Music'`), since a backslash is an escape in TOML's
double-quoted strings. `mt dir` and the menu take care of that for you.


## Windows, macOS and Linux

The same commands work everywhere. What differs:

- **Starting it**: `setup.sh` and `./music-tools` on macOS and Linux, `setup.bat` and `mt.cmd` on Windows. In the
  examples further down, `python3` is `python` on Windows.
- **Menu**: arrow keys work in Windows Terminal, PowerShell and Command Prompt. Tab-completing a path only works
  where Python has `readline` (macOS, Linux); on Windows paste or drag the folder in. If a terminal can't do
  arrow keys, the menu falls back to numbered choices.
- **Opening files**: "open the settings file" uses TextEdit/your default text editor (macOS), Notepad (Windows)
  or `xdg-open` (Linux). Where there is no such program (a server) you're told where the file is instead.
  `mt edit` uses `$VISUAL` / `$EDITOR` first.
- **Names the tools create** (`Artist/Album` folders and artist pictures) are already free of the characters
  Windows forbids (`\ / : * ? " < > |`). On Windows, names such as `CON`, `NUL` or `COM1` get an underscore, and
  Windows' 260-character path limit applies unless you've switched on long paths.
- **Text**: files are always written as UTF-8, and a title the terminal can't draw is shown as `?` instead of
  stopping the run.
- **The Trash**: `--convert-webm` moves the original `.webm` to the Trash on macOS only; elsewhere it keeps it
  and says so.
- **Colours and the animated cat** need a terminal that understands ANSI codes (every current one does);
  `NO_COLOR=1` and `MUSIC_TOOLS_NO_ANIMATION=1` turn them off.

## Safety

- Nothing is written unless needed: `--list-missing`, `--dry-run` and the tag
  fixer's default preview mode never modify files.
- Pressing Ctrl-C lets files that are being written finish, then stops, and
  `mt auto` runs none of its remaining steps. Songs that weren't done are saved
  for `--retry`.
- If the music folder can't be reached (drive unplugged, path mistyped), the
  command says why and exits with an error.
- One unreadable, corrupt or read-only file is reported and skipped; it never
  stops the run. Bad config values are reported with the setting name.

## Speed

The slow parts (waiting on the network or the drive) run on several threads, so a big library isn't handled one song at a time. `workers` is how many (default 8, 1 to 64): change it for one run with `--workers N`, or for good with `mt set workers 16`. Writes are capped at 4 at a time so a slow drive isn't thrashed, and Ctrl-C finishes the files being written, then stops. Which command runs what in parallel, and measured timings for `mt artists`, are in [docs/SPEED.md](docs/SPEED.md).

## fix_album_art.py  (`mt covers`)

For each song without art it tries, in order:

1. An image next to the song with the same name (`song.jpg`, `.png`, `.webp`)
2. A YouTube video ID already in the file: `[dQw4w9WgXcQ]` in the filename, or
   a YouTube link in the comment/description tags
3. A YouTube search for the artist + title (or the filename)
4. A SoundCloud search, when no YouTube result matched well enough (SoundCloud-only producers often aren't on YouTube)

`--url` also takes a SoundCloud link or a direct image link, not only a YouTube one.

A search result is used automatically only when its title has exactly the same
words as the song name (`min_match = 1.0`). Otherwise, once all searches are
done, you're shown the top results and can pick one, paste a link, or skip.
Filenames are normalized first, so yt-dlp's look-alike characters (`⧸`, `｜`,
`？`) and macOS's decomposed Korean/Japanese names still match.

```bash
mt covers --list-missing      # just list songs without art
mt covers --dry-run           # find art, write nothing
mt covers                     # add art (folders from config)
mt covers --auto              # never ask; skip unsure songs
mt covers "song.flac" --url https://youtu.be/VIDEO_ID
mt covers "song.flac" --force # redo a song that already has art
mt covers --retry             # only the songs that failed last run
mt covers --convert-webm      # turn .webm into .opus so they can hold art
```

At the end, every song that still has no art is listed with the reason, a
YouTube search link, and a ready-to-paste `--url` command to fix it. Supports
mp3, m4a, flac, ogg and opus. `.webm` files can't hold cover art; `--convert-webm`
copies their audio into an `.opus` file (no re-encoding, so no quality loss),
checks the copy, and moves the original to the Trash. wav and raw aac files are skipped.

## find_artist_art.py  (`mt artists`)

Finds a picture for every artist in your library. Artists come from each song's
Artist tag, or from a filename that clearly names one (`Artist - Title`) when a song has no tag;
`A feat. B` and `A; B` count as two artists, and a name like `A & B` that Deezer
doesn't know as one artist is looked up as `A` and `B`. Placeholders such as
"Various Artists" are ignored.

The pictures come from [Deezer](https://developers.deezer.com/api) (no account or
API key needed) and are saved as `<Artist>.jpg` in one folder: `Artist Art`
inside your music folder by default (`artist_art.output_dir`). Deezer's pictures are
1000×1000, YouTube's 800×800. Your songs are never changed, and existing pictures are
never replaced unless you pass `--force`.

A picture is used automatically only when Deezer has an artist with **exactly** the
same name (the most popular one, if several do). Deezer doesn't have everyone —
smaller, YouTube-only or non-musical channels usually aren't on it — so an artist
it doesn't know, or has no picture for, is also looked up on YouTube (their channel
picture, matched the same way: only an exact name match, the most subscribed
channel if several do; "Name Official" and the same letters spaced differently count; a video that merely mentions
the artist is ignored, since its thumbnail is a frame of the video and not a picture of them). YouTube limits how fast
it answers searches, so if it starts refusing, it's dropped for the rest of the run
and those artists are reported as not found — run the tool again later to retry them.
Otherwise, after all lookups are done, you're shown the
closest artists and can pick one, paste a Deezer artist link, a YouTube channel link
(`youtube.com/@name` or `/channel/...`, needs `yt-dlp`), an image link or an
image file, or skip. Artists that can't be found are listed at the end with a
ready-to-paste fix command. Run it again any time: artists that already have a
picture are skipped, so a second run only retries the ones that failed.

**Artists with no photo anywhere** (small producers, featured guests, in-game acts) get the cover art of one of
their songs instead, their own songs before ones they only feature on. The report marks each of these, they are not
photos. Replace one with `--artist NAME --image ...`, or switch this off with `--no-cover-fallback`
(`artist_art.cover_fallback`). A cover is not used when the lookup was cut short (offline, YouTube rate limiting).

```bash
mt artists                                  # artist folders from the config
mt artists --list-missing                   # list artists without a picture (no downloading)
mt artists --dry-run                        # look them up, save nothing
mt artists "/path/to/Some Folder" --ask     # only this folder, pick from the closest artists when no exact match
mt artists --artist "Radiohead" --artist "Fred again.."   # look up specific artists
mt artists --artist "Some DJ" --image https://example.com/photo.jpg
mt artists --artist "Some DJ" --image ~/Pictures/dj.png   # or an image file
mt artists --write-missing todo.txt   # list the artists still without a picture...
mt artists --from-file todo.txt       # ...then fill in "Artist | link or image file" lines and apply them all at once
mt set artist_art.output_dir "Artist Art"   # where the pictures go
```

Media servers like Plex, Jellyfin and Navidrome look for `artist.jpg` inside each
artist's own folder instead. By default this tool uses one shared folder (YouTube
downloads are usually kept flat). If your library is `Artist/Album/Track`, switch with
`mt set artist_art.placement artist_folder` (or `mt artists --placement artist_folder`
for one run): each picture is saved as `Artist/artist.jpg`, an artist with no folder of
its own still goes to the shared folder, and pictures already in either place count as done.

## find_lyrics.py  (`mt lyrics`)

Translates songs whose lyrics aren't in English, and shows every line three
ways side by side: the **original** writing (kanji / hangul / Cyrillic), its
**romanization** (romaji / pinyin / Korean / Russian), and **English**. Time-synced
lyrics keep their timestamps. Songs that are already English are skipped
(`--include-english` to save those too).

Lyrics come from a `.lrc` file you already have, the lyrics in the song's tags,
or [lrclib.net](https://lrclib.net) (free, no account or key), matched on
artist, title **and length**, so a song it doesn't have is reported as not
found instead of getting another song's lyrics. Saved next to each song:

| File | What it is |
| --- | --- |
| `<song>.lrc` | For music players: each line followed by its romanization and English at the same timestamp (only when the lyrics have timing) |
| `<song>.html` | A page with all three in columns and one-click buttons to switch between *All*, *Original + English*, *Romanization + English* and *Original + Romanization*. If synced and opened next to a browser-playable file, the current line highlights as it plays and you can click any line to jump there |
| `<song>.txt` | Plain text, stacked (`lyrics.formats = ["lrc", "txt", "html"]` to write it) |

**Choosing what shows.** `--layers original,english` (or `romanization,english`, or
`original,romanization`) picks what each line shows in the `.lrc`/`.txt`; `mt set
lyrics.layers original,english` keeps it. Names like `kanji` and `romaji` work too. The
page always contains every layer, and `--relayer` re-applies a new choice to songs that are
already done, instantly, with no lookups (the lyrics are stored inside the page).

**Lyrics that are already romanized** (a lot of `.lrc` files are romaji only) get an English
translation too: the romaji stays as the text, English is added. Japanese romaji is written
back into kana first so Google/DeepL can read it; Korean, Chinese and Russian romanization can only
be translated by Claude (`ANTHROPIC_API_KEY`, add `claude` to `lyrics.translators`), otherwise
the song is reported clearly. `--no-romanized` leaves those songs alone. Translating from
romaji is less exact than from the original writing (kanji that sound alike can't be told
apart); Claude does noticeably better.

**Your own `.lrc` files** are never changed silently. When a song has one, it's used as the
lyrics, and before adding the translation into it the tool asks (`--yes` skips the question);
your original is kept next to it as `<song>.lrc.bak` (`lyrics.backup_dir` collects them all in
one folder, mirroring the library, instead of scattering them next to every song; `mt lyrics
--restore-lrc` puts them back, wherever they are, undoing the change - add `--dry-run` to
preview which files it would touch). Declined songs are offered again next time. Files the tool
writes are never replaced later except by `--force` or `--relayer`. Bilingual `.lrc` files (a
translation on a second line at each timestamp) are understood: an English or romanized second
line is used as that layer, other languages are dropped.

**Safe by design.** Songs are never changed. Everything is worked out before anything is
written, files are written atomically, and one bad song never stops the run. If no translation
service is answering, the original and romanization are saved anyway and the English is added
by the next run. Songs with nothing to be found, and English songs, are remembered
(`lyrics_checked.json`) so re-runs are fast; `--force` looks again. If your music drive is
mounted but macOS blocks it (Privacy & Security > Files & Folders > Removable Volumes), the
tool says exactly that instead of "not found".

Translation tries, in order, Google Translate (free), MyMemory (free, small daily quota),
DeepL (`$DEEPL_API_KEY`) and Claude (`$ANTHROPIC_API_KEY`), moving to the next if one is down,
out of quota or handing the text back untranslated (`lyrics.translators`). A service that
keeps failing is set aside for a few minutes instead of being hammered. If the tags or a
YouTube-style title find nothing, it retries with a cleaned title, the filename, and the
folder name as the artist. When lrclib answers "busy" (HTTP 429), every lookup waits and the
pace slows until it stops, so a big run takes longer instead of losing songs. A song it didn't
find is not asked about again for 30 days, unless you pass `--recheck`.

**Experimental: transcribe what nobody has written down.** With `--transcribe`, a song that has no lyrics on
disk or on lrclib.net is transcribed on your own machine by Whisper (`--transcribe-only` skips lrclib.net
altogether). The backend is picked automatically, in the order `mlx` (fastest on Apple Silicon), `faster`,
`openai` and `cli`; `--whisper-backend` forces one, `--whisper-model` picks the model (default
`large-v3-turbo`) and `--whisper-language ja` skips the language guess. `--separate-vocals` isolates the vocals
with Demucs first, which is slower but much better on dense mixes. Singing over music is hard to transcribe:
expect misheard words, missing choruses and some timing drift, which is why these lyrics are labelled
experimental in the `.lrc` header and on the `.html` page.

```bash
mt lyrics --dry-run --limit 10               # trial run on 10 songs: nothing is written
mt lyrics                                    # lyrics folders from the config
mt lyrics "song.flac" --show                 # one song, and print it side by side here
mt lyrics --layers original,english          # what each line shows
mt lyrics --relayer --layers romanization,english   # switch finished songs to another pair
mt lyrics --yes                              # add translations to your own .lrc files without asking
mt lyrics "song.flac" --lyrics lyrics.txt    # use the lyrics in this file
mt lyrics --offline                          # only .lrc files and tags you already have
mt lyrics --list-missing                     # list songs without lyrics yet (no fetching)
mt lyrics --artist "IU" --title "Through the Night"   # look up a song not in your library; prints, doesn't save
mt lyrics --no-translate                     # original + romanization only
mt lyrics --no-romanized                     # leave already-romanized lyrics alone
mt lyrics --recheck                          # look again for songs not found before
mt lyrics --report missing.txt               # save the not-found/failed list (path + reason) as a text file
mt lyrics --transcribe                       # [experimental] local Whisper when no lyrics are found
mt lyrics "song.flac" --transcribe-only --separate-vocals --whisper-language ko
mt set lyrics.translators "google,mymemory"  # which services to try, in order
```

## fix_misidentified_tags.py  (`mt fix`)

Live sets, mixes and unreleased tracks often have good filenames but wrong tags
from Picard (e.g. a Boiler Room set tagged as a studio album track). This sets
Title/Artist/Album from the filename, keeps a track number found in it
(`03 - Title`), and removes the MusicBrainz/AcoustID IDs that point at the wrong
release. It's a dry run unless you pass `--apply`. Applying first records what
each tag held, so `mt identify --undo` puts the tags back.

```bash
mt fix                     # preview the whole library
mt fix --only-severe       # only clear mismatches
mt fix --only-severe --apply
mt fix "/path/to/Music/Some Artist/Live" --apply
mt fix --filter "boiler room" --apply
```

`--only-severe` skips files where the tag is only a transliteration, a typo, or
a subtitle away from the filename. Applying to the whole library without a
filter asks for confirmation.

`--missing-artists` also works out the artist of songs that have no Artist tag, the same way
`mt organize` does (below), and writes it with `--apply`. `mt auto --tags` includes it.

## identify_music.py  (`mt identify`, `mt fix-names`)

For songs with no usable tags or a name like `track01`, `unknown` or `03 - song (official video)`: it fingerprints the audio, asks Shazam what it is, and proposes proper tags and an `Artist - Title` filename. Two guards keep it from naming the wrong thing: the length of your file has to be within `tolerance_seconds` (default 6) of the catalogue song, so DJ sets and mixes are rejected, and the match has to reach `min_confidence` (default 0.8). It is a preview unless you pass `--apply`.

A match is only listed for you to review, never applied, when the filename says remix, edit, live, slowed and the like and the matched song doesn't; when an untagged file has a real name that has nothing in common with the match; or when the two are written in different scripts. Applying writes title and artist (and the Album Artist, unless it is "Various Artists"). Album, track number, year and genre are filled in only where the song has none, or when it was plainly mislabeled, and "Song - Single" is never used as an album. `mt fix-names` is the same tool restricted to messy or unformatted filenames (`mt identify --fix-filenames`). The menu has it too, under "Tidy my files".

Shazam limits how often it can be asked and publishes no figure, so songs are asked about one at a time: every few seconds while it keeps up, and about one every half minute when it is strict. When it refuses, the run waits and tries again, and says so; after ten minutes of nothing but refusals it stops asking and exits with code 1. Every answer is saved as it arrives, so run the same command again later and it carries on where it stopped. A large library can take many hours the first time, so start with a folder or `--only-misnamed`.

```bash
mt identify                              # preview matches for identify.folders
mt identify "/path/to/Folder" --apply    # identify those songs, write tags and rename
mt fix-names                             # preview: only messy or unformatted filenames
mt identify --only-misnamed              # only generic names (track01, unknown, plain numbers)
mt identify --all --min-confidence 0.9   # check every file, accept only strong matches
mt identify --undo                       # put back the names and tags the latest run changed or removed
```

| Option | Effect |
| --- | --- |
| `--rename` / `--no-rename` | rename files to `Artist - Title.ext`, or keep the names and change tags only |
| `--no-tags` | rename only, leave the tags alone |
| `--tolerance SECONDS`, `--min-confidence 0-1` | tighten or loosen the two guards (config: `[identify]`) |
| `--clear-picard` / `--keep-picard-tags` | remove, or keep, leftover MusicBrainz / AcoustID tags on identified files |
| `--no-cache`, `--refresh-cache` | don't use or save answers (`identify_cache.json`), or ask Shazam again and save what it says |
| `--report FILE`, `--workers N`, `--yes`, `--no-progress` | save a text report, set how many files are read at once, skip questions, hide the bar |

## find_duplicates.py  (`mt dupes`)

Finds songs that are probably the same recording saved more than once —
downloaded twice into different folders, or in different formats/bitrates —
and, when you ask, removes the extra copies.
On its own it only reports: nothing is deleted, moved or changed.

Songs are grouped by artist and a cleaned-up title (YouTube upload noise and
deliberate variant words like "sped up"/"slowed"/"nightcore" stripped, so two
re-downloads of the same edit still match even if worded slightly
differently), and only flagged when their lengths are also close — a song and
its own sped-up or slowed edit share a title but have a different length, so
they're correctly never flagged together.

**Which copy is kept.** Every group shows `keep` next to the best copy and
`remove` next to the rest, with each file's format and bitrate. The best copy is
the one with the highest quality: lossless (FLAC, ALAC, WAV) beats any lossy
file, higher resolution (24-bit/96 kHz over 16-bit/44.1 kHz) beats lower, and among
lossy files the higher bitrate wins, counting AAC, Vorbis and Opus for a little
more than MP3 at the same bitrate. Files within about 8% of each other count as
the same quality; a tie goes to the copy that already has a real album tag, then
the bigger file, then the first path alphabetically. Quality is judged from the
format and bitrate each file states, so it can't tell a "lossless" file that was
made from an MP3.

**Removing the lower-quality copies** (`--delete`). Without options nothing is ever changed. `--delete`
previews, `--delete --apply` does it (it asks first; `--yes` skips the question). It and `--delete-strays` are
two different rules, so they can't be combined in one `mt dupes` run:

- the copies marked `remove` go to the **Trash** on a Mac, so *Put Back* restores one; on
  Windows and Linux they are deleted for good, and the question says so;
- lyrics and covers that belong only to a removed copy go with it, except lyrics
  the kept copy doesn't have yet, which move over to it. Files shared by two copies
  of the same name in one folder (`Song.mp3` and `Song.flac` sharing `Song.lrc`) are
  left alone;
- a group whose copies are tagged as different versions (one a remix, live take,
  instrumental or sped-up edit) is listed but **never removed**, even when the lengths
  match; so are two names for the same file;
- afterwards the kept songs are handed to `mt organize`, which files each under
  `Artist/Album/`, looking up the album of loose songs online (`organize.auto_album`),
  and empty folders left behind are removed. Kept songs outside your music folder stay
  put. `--no-fix-albums` skips this step.

```bash
mt dupes                  # duplicates.folders from config.toml; keep/remove marks, changes nothing
mt dupes "/some/folder"   # just this folder
mt dupes --tolerance 1.5  # how close two lengths must be (seconds)
mt dupes --report dupes.txt
mt dupes --delete         # preview moving the lower-quality copies to the Trash
mt dupes --delete --apply # do it (asks first), then fix the albums of the kept songs
mt dupes --delete --apply --yes --no-fix-albums
mt dupes --delete-strays                    # preview: which loose copies would go
mt dupes --delete-strays --apply            # remove them (asks first; --yes skips the question)
mt dupes --pick                             # tick the copies to remove yourself, in a list
```

**Choosing yourself** (`--pick`, or *Tidy my files → Choose which duplicate songs to delete* in the menu). Every
copy of every duplicate song is listed in one scrolling screen with where it is (loose or in an album), its length
and size. The loose copies `--delete-strays` would remove start ticked, and you can tick or untick any copy,
including in groups that rule leaves alone. At least one copy of each song always stays (ticking them all is
refused), and it asks one more time before removing anything. It needs a terminal and doesn't combine with
`--delete`, `--delete-strays`, `--apply`, `--yes` or `--dry-run`.

**Removing the loose copies** (`--delete-strays`). A copy that sits inside an `Artist/Album/` folder is kept; the
same song loose in the music folder or directly in an artist folder is removed, together with the lyrics and
cover files named after it. Only groups that have both kinds are touched, and only by these rules:

- a group with no copy in an album folder is left alone (nothing says which one to prefer), and so is a group
  where every copy is in an album;
- a copy outside the music folder is never touched;
- a loose lossless file (`.flac`, `.wav`) is held back when every album copy is lossy, so a better recording
  is never traded for a worse one. It is listed as `held`;
- nothing changes without `--apply`, and it asks first (`--yes` skips the question; without a terminal and
  without `--yes` it refuses).

On a Mac the loose copies are moved to the Trash, so they can be put back; on Windows and Linux they are
deleted for good, and the question says so. Either way the list of what was removed (and which copy was kept)
is saved to `logs/duplicates_removed_<time>.txt`. `mt auto --delete-strays` does it as one step of the pipeline,
after the folders are tidy and before art and lyrics are fetched.

## organize_music.py  (`mt organize`)

Organizes flat download folders (like YouTube downloads) into media-server-friendly
folder hierarchies ideal for **Jellyfin**, **Plex**, or **Navidrome**:

```
Music/
├── Artist Name/
│   ├── Album Name/
│   │   ├── 01 - Track Title.mp3
│   │   ├── 01 - Track Title.lrc
│   │   └── 01 - Track Title.html
│   ├── folder.jpg (copied from Artist Art: Jellyfin and Plex)
│   └── artist.jpg (the same picture: Plex and Navidrome)
```

- **Smart tag & filename reading**: Uses artist and album tags from the files,
  falling back to `Artist - Title` in the filename if tags are missing.
- **No "Unknown Artist" dumping**: see below.
- **Sidecars move together**: Accompanying `.lrc`, `.html`, `.txt`, and sidecar
  images are kept with the audio file.
- **Artist photos**: If `artist_art.output_dir` contains an image for the artist, it is copied to
  `<Artist>/folder.jpg` (Jellyfin, Plex) and `<Artist>/artist.jpg` (Plex, and Navidrome, which only looks for
  `artist.*`). A picture already in the folder is never replaced, and a PNG keeps its `.png` name.
- **Safe**: Never replaces a file. Two different songs with the same name headed for one album folder both
  stay (the second becomes `Song (2).mp3`), a lyrics file that would collide stays behind with a warning, a copy
  that stops half way is removed, and a `--dry-run` previews everything. Empty source folders are cleaned up.
- **Albums that already have a folder are reused**, written however the tag spells it (`TIMELY!!` / `Timely`,
  `SUGAR RUSH` / `Sugar Rush - EP`, curly or straight apostrophes, a dash or a hyphen, `(Deluxe)` additions), using
  the same rule as `mt tidy`, so organizing never recreates the duplicate folders tidy merged.
- **Multi-disc albums** keep their `Disc 1`, `CD2` ... folders when they are already inside the right album, as
  Jellyfin and Plex expect (they read the disc number from the tags).
- **Long names** from a messy tag are cut to 200 bytes so the disk accepts them.

### Songs with no artist

A song whose tags name no artist is worked out in this order:

1. its filename: `Artist - Title`, `Title - Artist` when at least three songs end in the same name, or
   `Title [Artist]` for an artist the library already knows;
2. its download folder, when at least three names there start with the folder name run together
   (`Name/NameSong.flac`);
3. [Shazam](#identify_musicpy--mt-identify-mt-fix-names), when the fingerprint, the length and the filename agree
   (`--no-identify` or `organize.identify_unknown = false` skips this; recordings over 15 minutes are never asked about).

An artist found beyond a plain `Artist - Title` name is written into the song's tags, so pictures and lyrics can be
looked up (`mt identify --undo` takes them out again). A song nobody can name **stays where it is** and is listed
with the reason (`--move-unknown` or `organize.move_unknown = true` files it under `Unknown Artist` instead).
Songs already under `Unknown Artist/` are checked again on every run: they move to their artist, or back to where
an earlier `mt organize` took them from, as recorded in its logs.

### What music players actually use

The folders are the half of the job this tool does; players also read the **tags**:

- **Jellyfin, Plex and Navidrome group albums and artists by the embedded tags**, not by folder names. Plex gives
  the *Album Artist* tag very high importance, and Jellyfin recommends one album per folder. The organizer prefers
  the `albumartist` tag over `artist` when it names the folder, so compilations land under *Various Artists* when
  they are tagged that way.
- A song whose **album tag spells the album differently from its folder** (`Timely` in a folder called
  `TIMELY!!`) is still shown by tag-based players as a second album, even though the folder is right. Merging
  folders with `mt tidy` doesn't rewrite tags. Check with `mt fix` and fix the album tag, or retag in a tag editor.
- **Collaboration folders** (`A & B`, `A feat. B`, `A, B`) come from an `artist` tag that names several artists.
  Real groups look the same (`Earth, Wind & Fire`), so they are listed for you to review, never changed. Setting
  the `albumartist` tag to the main artist gives players one artist page.
- An album found online for a loose song only names the **folder**; it doesn't write the tag.
- Names have `< > : " / \ | ? *` removed or replaced (these break players and shares), and lyrics sit next to the
  song with the same name, which is how Jellyfin, Plex and Navidrome find them.

```bash
mt organize --dry-run                       # preview what will move without touching disk
mt organize                                 # organize folders from config.toml
mt organize "YouTube"                       # organize a specific folder
mt organize --no-artist-art                 # don't copy artist photo to folder.jpg
mt organize --no-identify                   # don't ask Shazam about songs with no artist
```

## run_all.py  (`mt auto`)

Runs your cleanup pipeline sequentially in one pass:

0. **Tidy folders**: delete junk, move `.lrc.bak` files, merge duplicate albums, only if the library has some (skipped when you name folders or pass `--no-layout`)
1. *(Optional)* **Tags**: Fix misidentified tags from filenames and fill in missing artists (`--tags`)
2. *(Optional)* **Duplicate songs**, two ways that can be combined (see the `mt dupes` section above): `--delete-strays` removes the loose copies of songs that also sit in an album folder; `--dedupe` keeps the best-quality copy of each song and removes the others. Both run after the tags so copies are matched on corrected tags, and before art and lyrics so none are fetched for copies about to go. `--dedupe` lists exactly which copies it would remove and asks again (`--yes` skips that); without `--organize` it also files the kept songs under `Artist/Album/` itself.
3. **Album art**: Search YouTube and embed missing cover art (`--auto`)
4. **Artist pictures**: Download artist photos from Deezer / YouTube (`--auto`)
5. **Lyrics**: Fetch, romanize, and translate lyrics from lrclib.net
6. *(Optional)* **Organize**: Sort files and companion lyrics into `Artist/Album/` (`--organize`)

**Typed on its own in a terminal, `mt auto` asks what you want.** It first looks at the library (read-only, no
network: folder names, tags, and which art, pictures and lyrics exist), then shows one checklist with what it
found next to each step:

```
    1 [x] Tidy folders *                         3 duplicate album folders, 41 junk files
    2 [ ] Remove loose duplicate songs *         12 loose copies (84.1 MB), to the Trash
    3 [ ] Remove lower-quality duplicate songs * 9 copies (610.3 MB), to the Trash
    4 [ ] Fix wrong tags from filenames *        rebuild Artist and Title from 'Artist - Title'
    5 [x] Add missing cover art                  212 of 1,904 songs have none
    6 [x] Find artist pictures                   37 of 410 artists have none
    7 [x] Find and translate lyrics              1,904 songs to check (English ones are skipped)
    8 [ ] Sort into Artist/Album folders *       for Jellyfin, Plex or Navidrome
    9 [ ] Preview only (dry run)                 show what would happen, change nothing
   10 [ ] Apply without asking again             skip the yes/no questions
```

Steps with something to do start ticked, steps with nothing to do start unticked. Removing songs (either way), fixing tags
and sorting are never ticked for you, even when the scan found work for them.

**Every step marked `*` asks its own yes or no before it runs**, because it deletes, rewrites or moves files you
already have (art, artist pictures and lyrics only add files, so they don't ask):

```
  These steps delete, rewrite or move files you already have. Say yes or no to each one:

  Tidy folders: 11 duplicate album folders, 12 junk files
  merges duplicate album folders and deletes junk files
  Really tidy the folders? An undo file is saved (deleted junk can't come back). [y/N]
```

Answering no skips just that step and the others carry on; if nothing is left to run, nothing changes.
**Preview only** shows what would happen without changing anything or asking, and **Apply without asking again**
skips all the questions (what `mt auto --yes` does for scripts and cron). Ticking both is refused. If only steps
that add files are left, one "change your files?" question is asked instead.

Any option on the command line, or no terminal (a script, cron), skips the questions and does exactly what
you typed, as before. The optional steps are off unless you ask, because they rewrite tags, remove files or
move them; `--everything` switches on `--tags --dedupe --organize` at once (`--delete-strays` stays a separate
choice).

```bash
mt auto                                      # look, ask what to do, then run it
mt auto --yes                                # no questions: tidy folders (if needed) + art + artist pictures + lyrics
mt auto --no-layout                          # skip the folder tidy step
mt auto --delete-strays                      # also remove loose copies of songs that are in an album folder
mt auto --organize                           # full pass: art + artists + lyrics + folder organization
mt auto --tags --organize                    # tags + art + artists + lyrics + organize
mt auto --dry-run                            # preview all steps safely, no questions
mt auto --dedupe                             # also remove lower-quality duplicate songs (to the Trash)
mt auto --everything                         # tidy + tags + duplicates + art + artists + lyrics + organize
mt auto --everything --dry-run               # preview every step safely
mt auto "YouTube" --organize                 # process and organize a specific folder
```

## library_stats.py  (`mt check`)

A one-screen health check for your library: how much cover art, how many
artist pictures, how much lyrics coverage, and whether any tags look clearly
wrong — the same things `--list-missing` on each tool already tells you,
gathered into one view. Read-only and offline: nothing is looked up online
and nothing is written. Each section is scoped to that tool's own configured
folders; the tag check always covers the whole library, and also counts songs with no
title or no artist tag.

```bash
mt check
mt check --list-untagged   # also list those songs
```

## library_layout.py  (`mt tidy`, `mt layout`)

`mt tidy` is the everyday one-word version (it lists what it would do and asks first); `mt layout` takes the full set of options below.

Checks how your library is laid out on disk (`Artist/Album/Track`) using folder names only; no
tags are read. Run on its own it only **reports**:

- **duplicate album folders** under one artist: `Ado's Best` / `Ado’s Best`, `Ado - Show` / `Show`,
  `SUGAR RUSH` / `Sugar Rush - EP`, `TIMELY!!` / `Timely` (case, punctuation, quote and dash styles, a
  leading `Artist - ` and a trailing `- EP` / `- Single` are ignored when comparing);
- **artist folders spelled two ways** (`A$ap Rocky` / `A$AP Rocky`) and **collaboration-style** folders
  (`A, B`, `A & B`): listed for you to decide, never merged automatically;
- **junk**: macOS `._` files, `.DS_Store`, `.lrc.bak` backups lying next to songs, empty folders, odd
  names (`null`, `Unknown`, emoji-only), files loose in the library root.

Your artist-picture folder, `lyrics.backup_dir` and anything in `layout.ignore` are left out.

```bash
mt layout                          # report only
mt layout --report layout.txt      # the full lists as a text file
mt layout --clean                  # preview: delete junk, move .lrc.bak files, remove empty folders
mt layout --merge-albums           # preview: merge each duplicate album folder into the one with most songs
mt layout --merge-artists          # preview: merge artist folders spelled two ways
mt tidy                            # do all of it (asks first; --yes skips the question, --dry-run previews)
mt layout --undo --apply           # put back what the latest run moved
```

**Safe by design.** Without `--apply` nothing changes. Files are never overwritten: when a merge finds a
byte-identical file already in the kept folder it drops the duplicate, and when it finds a different file
of the same name it leaves both where they are. A song moves together with its `.lrc`, `.html`, `.txt`,
covers and backups, and the lyrics tool's `lyrics_checked.json` memory is updated for moved songs. Every
run that changes something saves `logs/layout_undo_<time>.json`; `--undo --apply` restores the moved and
de-duplicated files (junk files it deleted can't come back, they were junk). `--clean` moves `.lrc.bak`
files into `lyrics.backup_dir` (mirroring the library, the layout `mt lyrics --restore-lrc` already
reads), so set that first with `mt set lyrics.backup_dir "/some/folder/outside/the/library"`.

## mix_chapters.py  (`mt chapters`)

A two-hour DJ set is one file, so a music player can't skip to the track you liked. This finds the set's
YouTube video (from the ID in the filename or tags, a search, or `--url`), takes its chapters, or failing that
the timestamped tracklist in its description (at least two timestamps, so "skip to 1:20" doesn't count),
and saves them next to the file:

| File | What it is |
| --- | --- |
| `<mix>.lrc` | One synced line per track. In a player's lyrics view, click a line to jump to that track |
| `<mix>.html` | The tracklist as a page (`--no-html` skips it) |

Scanning a folder only picks up files of at least 10 minutes (`--min-duration` in seconds). Existing
`.lrc`/`.html` files are left alone unless you pass `--force`; `--embed` also writes the chapter list into
the file's `LYRICS` tag.

```bash
mt chapters --dry-run                         # preview the chapters it finds, write nothing
mt chapters                                   # every mix of 10 minutes or more in the music folder
mt chapters "Boiler Room.flac" --url https://youtu.be/VIDEO_ID   # this mix, this video's chapters
mt chapters --embed                           # also put the chapters in the LYRICS tag
```

## normalize_audio.py  (`mt normalize`)

Evens out loudness **per track**, ignoring albums, so a quiet ballad and a loud single play at the same
perceived volume on shuffle. It writes ReplayGain 2.0 (EBU R128) tags with `rsgain` and removes album gain
tags, so players can't fall back to album mode. Only tags change: FLAC, Opus and MP3 audio is never
re-encoded. Songs that already have track gain are skipped unless you pass `--force`.

```bash
mt normalize --dry-run                        # measure loudness, write nothing
mt normalize                                  # every song in the music folder
mt normalize "YouTube" --target-lufs -16      # one folder, a louder target (-30 to -5 LUFS, default -18)
mt normalize --remove                         # strip all ReplayGain tags again
```

Your player has to honour ReplayGain tags (foobar2000, MusicBee, Navidrome and VLC do); Apple Music ignores
them and uses its own Sound Check.

## Absolute maximum ratings

| Parameter | Limit |
|---|---|
| Python | 3.11 or newer |
| `workers` | 1 to 64, default 8; writes are capped at 4 at a time |
| Deezer lookups | about 8 searches a second (the tool stays under Deezer's 50 per 5 seconds), so more than about 8 workers stops helping |
| YouTube lookups | about 3 searches a second |
| Identify guards | 6 s length difference, 0.8 confidence (both configurable) |
| `mt normalize` target | -30 to -5 LUFS, default -18 |
| `mt chapters` folder scan | files of 10 minutes or more (`--min-duration`) |
| Windows paths | 260 characters unless long paths are switched on |
| Japanese romanization | about 250 MB for `cutlet` and `unidic-lite`, optional |
| Files changed without `--apply` or a confirmation | 0 |

## Errata

* Without the optional romanization packages the lyrics romanization column is left out (the tool says so); Korean falls back to a smaller built-in table.
* `--convert-webm` moves the original `.webm` to the Trash on macOS only; elsewhere it keeps it.
* Tab-completing a path in the menu needs Python's `readline`, so it works on macOS and Linux but not on Windows.
* `mt lyrics --transcribe` is experimental: Whisper mishears sung words, drops choruses and drifts in timing, more so without `--separate-vocals`.
* `mt chapters` only knows what YouTube knows: a mix without chapters or a timestamped tracklist in its description is reported as failed.
* Shazam can be wrong or have no match for rare tracks: that is what the preview, the two guards and `mt identify --undo` are for.
* The older command names (`all`, `art`, `tags`, `stats`, `duplicates`, `layout`) still work, and small slips are forgiven (`mt --clean`, `--dryrun`, `-n`).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

See `CHANGELOG.md` for a history of notable changes.

## Contributing

Issues and pull requests are welcome. For anything beyond a small fix, open an
issue first describing the change — these tools are built around real music
libraries, so behavior changes that affect file safety need a clear
before/after. Please add or update a test under `tests/` for any behavior
change.

## License

MIT — see [`LICENSE`](LICENSE).

<!-- datasheet:footer -->
---

<p align="center">
  <a href="https://github.com/S-k404/notion-better-export">&larr; U2 notion-better-export</a> &middot;
  <a href="https://github.com/S-k404/S-k404">SK-404 index</a> &middot;
  <a href="https://github.com/S-k404/better-vert">U4 better-vert &rarr;</a>
</p>
<!-- /datasheet:footer -->
