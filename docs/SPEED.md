# Speed

The slow parts (waiting on the network or the drive) run on several threads at
once, so a big library isn't handled one song at a time. `workers` is how many
(default 8, 1–64): change it for one run with `--workers N`, or for good with
`mt set workers 16`.

| Command | What runs in parallel |
| --- | --- |
| `mt covers` | checking songs for art, YouTube searches and thumbnail downloads (`workers`); writing covers into files and converting `.webm` (up to 4) |
| `mt artists` | reading artists from tags (`workers`); then two pools working at the same time, one searching Deezer / YouTube and one downloading pictures (`workers` each), so a slow download never holds up the next search; the parts of an `A & B` name are looked up side by side (up to 4); saving pictures (up to 4) |
| `mt lyrics` | looking up and translating songs (`workers`); writing the lyrics files (up to 4) |
| `mt fix` | reading and checking files (`workers`) |

Writes are capped at 4 at a time so a slow drive isn't thrashed. Ctrl-C stops
cleanly: work in progress finishes, nothing new starts.

## Measured: `mt artists`

58 artists (all on Deezer), real network, whole run from reading the songs to
saving the pictures, in seconds (two runs each; lower is better). "Before" is
the first version, where each worker searched *and* downloaded for one artist
before starting the next; "after" is the current two-pool version.

| `workers` | Before | After |
| --- | --- | --- |
| 2 | 71.6 · 71.8 | 29.6 · 31.9 |
| 4 | 22.8 · 28.0 | 13.8 · 23.5 |
| 8 (default) | 13.3 · 12.2 | 11.7 · 8.5 |

- The gain is biggest with few workers (about 2.3× at 2), because a worker that
  is busy downloading no longer stops searches. Timings vary from run to run
  (the 4-worker "after" runs are 13.8 and 23.5), so read them as rough.
- All six "after" runs found all 58 artists; one "before" run at 2 workers
  missed one and reported it as not found.
- Deezer answers about 8 searches a second (the tool keeps under Deezer's limit
  of 50 per 5 seconds), so around 8 workers is where more threads stop helping:
  in an earlier test of the "before" version, 16 workers took 8.3 s and 8 took 9.1 s,
  and 1 worker took 52 s. 58 searches at 8 a second is a floor of about 7 s.
- Artists Deezer doesn't have fall back to YouTube, which is throttled harder
  (about 3 searches a second), so runs with many of those take longer.
