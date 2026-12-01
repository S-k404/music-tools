"""Songs with no artist tag: working out who they are by, leaving them alone when nobody can, and the stand-ins
for artists with no photo and the lrclib back-off that go with it."""
import io
import json
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mutagen
from PIL import Image

import artist_guess as guess
import find_artist_art as artists
import find_lyrics
import identify_music
import lyrics_fetch
import organize_music as org
import recover_artists
from lyrics_translate import NetError

NEON = ["morgue - prod.neonstorm", "morgue slowed - prod.neonstorm", "canela2 - prod.neonstorm"]


class GuessTests(unittest.TestCase):
    def test_title_dash_artist_downloads_are_read_the_right_way_round(self):
        backwards = guess.reversed_artists((stem, "") for stem in NEON)
        self.assertEqual(backwards, {"prodneonstorm": "prod.neonstorm"})
        self.assertEqual(guess.from_filename(NEON[0], backwards=backwards), ("prod.neonstorm", "morgue"))

    def test_the_usual_way_round_is_not_flipped_by_a_repeated_title(self):
        # tagged songs by other people that happen to end alike say nothing about the order
        self.assertEqual(guess.reversed_artists([("A - Home", "A"), ("B - Home", "B"), ("C - Home", "C")]), {})
        self.assertEqual(guess.reversed_artists([("A - Remix", ""), ("B - Remix", ""), ("C - Remix", "")]), {})
        self.assertEqual(guess.from_filename("Muse - Uprising"), ("Muse", "Uprising"))

    def test_song_names_are_not_taken_for_artists(self):
        for stem in ("do you fear being alone？ (breakcore mix)", "morgue slowed (prod)", "House Rally Playlist",
                     "'In Death We've Just Begun' ft. Poppy and Son Lux ｜ Marathon OST", "Some Song ｜ Marathon OST"):
            self.assertEqual(guess.from_filename(stem), ("", ""), stem)

    def test_a_bracketed_or_live_set_artist_counts_only_when_the_library_knows_them(self):
        self.assertEqual(guess.from_filename("who is lucy? [prod.neonstorm]", known={"prodneonstorm"}),
                         ("prod.neonstorm", "who is lucy?"))
        self.assertEqual(guess.from_filename("who is lucy? [prod.neonstorm]"), ("", ""))
        self.assertEqual(guess.from_filename("Fred again.. (USB002, London)", known={"fredagain"})[0], "Fred again..")

    def test_names_run_together_with_their_folder(self):
        songs = ["prod.neostormKNIFE", "prod.neostormrio", "prod.neostormdeath"]
        self.assertEqual(guess.from_folder(songs[0], "prod.neostorm", songs), ("prod.neostorm", "KNIFE"))
        self.assertEqual(guess.from_folder(songs[0], "prod.neostorm", songs[:2]), ("", ""))   # twice proves nothing
        self.assertEqual(guess.from_folder("Singles1", "Singles", ["Singles1", "Singles2", "Singles3"]), ("", ""))

    def test_one_typo_in_a_long_name_takes_the_librarys_spelling(self):
        self.assertEqual(guess.usual_spelling("prod.neostorm", {"prodneonstorm": "prod.neonstorm"}), "prod.neonstorm")
        self.assertEqual(guess.usual_spelling("Muse", {"mute": "Mute"}), "Muse")


def match(artist="Panchiko", title="Laputa", gap=1.0, status="IDENTIFIED", confidence=1.0):
    return types.SimpleNamespace(proposed_artist=artist, proposed_title=title, duration_diff=gap, status=status,
                                 confidence=confidence)


class SureEnoughTests(unittest.TestCase):
    def sure(self, m, stem):
        return recover_artists.sure_enough(m, stem, 6.0, 0.8)

    def test_the_fingerprint_length_and_name_must_agree(self):
        self.assertTrue(self.sure(match(), "Laputa"))
        self.assertTrue(self.sure(match(), "Laputa (Demo)"))
        self.assertFalse(self.sure(match(), "14c4"))                       # nothing in the name backs it up
        self.assertTrue(self.sure(match(), "track 07"))                    # a numbered name has nothing to say
        self.assertFalse(self.sure(match(gap=20.0), "Laputa"))
        self.assertFalse(self.sure(match(gap=None), "Laputa"))
        self.assertFalse(self.sure(match(status="REJECT_SKEW"), "Laputa"))
        self.assertFalse(self.sure(match(), "Laputa (DEATHMETAL Remix)"))  # the remixer isn't the original artist


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.lib = self.dir / "Music"
        self.logs = self.dir / "logs"
        self.lib.mkdir()
        self.logs.mkdir()
        self.config = self.dir / "c.toml"
        self.config.write_text(f'music_dir = {json.dumps(str(self.lib))}\nsave_logs = false\n', encoding="utf-8")
        for target, name, value in ((recover_artists, "LOG_DIR", self.logs), (identify_music, "LOG_DIR", self.logs),
                                    (find_lyrics, "CHECKED_FILE", self.dir / "checked.json")):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def song(self, rel, **tags):
        path = self.lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        extra = [x for k, v in tags.items() for x in ("-metadata", f"{k}={v}")]
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "1",
                        *extra, str(path)], check=True)
        return path

    def organize(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            org.main(["--config", str(self.config), "--no-auto-album", "--no-artist-art", "--no-progress", *argv])
        return out.getvalue()

    def artist_of(self, rel):
        return (mutagen.File(self.lib / rel, easy=True).tags or {}).get("artist", [""])[0]

    def test_a_song_nobody_can_name_stays_where_it_is(self):
        song = self.song("YouTube/Mystery.flac")
        out = self.organize()
        self.assertTrue(song.is_file())
        self.assertFalse((self.lib / "Unknown Artist").exists())
        self.assertIn("No known artist", out)

    def test_move_unknown_files_it_under_the_fallback_artist(self):
        self.song("Mystery.flac")
        self.organize("--move-unknown")
        self.assertTrue((self.lib / "Unknown Artist" / "Singles" / "Mystery.flac").is_file())

    def test_a_song_filed_as_unknown_goes_back_where_it_came_from(self):
        self.song("Unknown Artist/Singles/Mystery.flac")
        (self.lib / "Unknown Artist/Singles/Mystery.lrc").write_text("[00:01.00]x", encoding="utf-8")
        (self.logs / "2026-01-01_00-00-00_organize.log").write_text(
            "  ✓ Mixes/Mystery.flac → Unknown Artist/Singles/Mystery.flac\n", encoding="utf-8")
        self.organize()
        self.assertTrue((self.lib / "Mixes" / "Mystery.flac").is_file())
        self.assertTrue((self.lib / "Mixes" / "Mystery.lrc").is_file())
        self.assertFalse((self.lib / "Unknown Artist").exists())

    def test_backwards_names_are_filed_under_the_artist_and_tagged(self):
        for stem in NEON:
            self.song(f"{stem}.flac")
        self.organize()
        rel = "prod.neonstorm/Singles/morgue - prod.neonstorm.flac"
        self.assertEqual(self.artist_of(rel), "prod.neonstorm")
        self.assertFalse((self.lib / "morgue").exists())
        # and the undo takes the added tags out again
        with redirect_stdout(io.StringIO()):
            identify_music.undo_last_identify_run()
        self.assertEqual(self.artist_of(rel), "")

    def test_a_dry_run_changes_nothing(self):
        for stem in NEON:
            self.song(f"{stem}.flac")
        before = sorted(p.name for p in self.lib.rglob("*"))
        out = self.organize("--dry-run")
        self.assertEqual(sorted(p.name for p in self.lib.rglob("*")), before)
        self.assertEqual(self.artist_of(f"{NEON[0]}.flac"), "")
        self.assertIn("prod.neonstorm", out)

    def test_a_certain_shazam_match_files_and_tags_an_unknown_song(self):
        self.song("Unknown Artist/Singles/Laputa.flac", artist="Unknown Artist")
        path = self.lib / "Unknown Artist/Singles/Laputa.flac"
        with mock.patch.object(recover_artists, "MIN_SECONDS", 0), \
                mock.patch.object(recover_artists, "shazam", return_value={path: match()}) as asked:
            self.organize()
        asked.assert_called_once()
        self.assertEqual(self.artist_of("Panchiko/Singles/Laputa.flac"), "Panchiko")

    def test_no_identify_never_asks_shazam(self):
        self.song("Laputa.flac")
        with mock.patch.object(recover_artists, "MIN_SECONDS", 0), \
                mock.patch.object(recover_artists, "shazam", return_value={}) as asked:
            self.organize("--no-identify")
        self.assertEqual(asked.call_args.args[0], [])

    def test_an_artist_with_no_photo_gets_their_songs_cover(self):
        self.song("Knixit/Singles/Knixit - Run.flac", artist="Knixit")
        Image.new("RGB", (640, 360), "red").save(self.lib / "Knixit/Singles/Knixit - Run.jpg")
        knows = {"data": [{"id": 1, "name": "Knixit", "nb_fan": 1, "picture_xl": ""}]}
        with mock.patch.object(artists, "deezer_get", return_value=knows), \
                mock.patch.object(artists, "youtube_channels", return_value=[]), \
                mock.patch.object(artists, "popular_video_channels", return_value=[]), \
                mock.patch.object(sys, "argv", ["x", "--config", str(self.config), "--no-progress"]), \
                redirect_stdout(io.StringIO()) as out:
            artists.main()
        with Image.open(self.lib / "Artist Art" / "Knixit.jpg") as saved:
            self.assertEqual(saved.size, (360, 360))
        self.assertIn("a song's cover", out.getvalue())

    def test_covers_come_from_an_artists_own_songs_before_ones_they_feature_on(self):
        feature = self.song("a.flac", artist="Lead; Guest")
        own = self.song("b.flac", artist="Guest")
        jobs = {j.name: j for j in artists.collect([feature, own], 1, True)}
        self.assertEqual(jobs["Guest"].paths, [own, feature])
        self.assertEqual(jobs["Lead"].paths, [feature])


class MatchingTests(unittest.TestCase):
    def found(self, name):
        return {"id": 1, "name": name, "nb_fan": 3, "picture_xl": "https://x/real.jpg"}

    def test_official_channels_and_spacing_still_count(self):
        for theirs in ("momosu momosu official YouTube channel", "Momosumomosu", "MomosuMomosuVEVO"):
            self.assertIsNotNone(artists.exact_match([self.found(theirs)], "Momosu Momosu")[0], theirs)
        self.assertIsNone(artists.exact_match([self.found("momusu subs")], "Momosu Momosu")[0])

    def test_unknown_artist_in_a_tag_is_nobody(self):
        with mock.patch.object(artists, "tag_artists", return_value=["Unknown Artist"]):
            self.assertEqual(artists.artists_of(Path("do you fear being alone？ (breakcore mix).flac")), [])


class LrclibBusyTests(unittest.TestCase):
    def setUp(self):
        lyrics_fetch._cache.clear()
        self.addCleanup(lyrics_fetch._cache.clear)
        patcher = mock.patch.multiple(lyrics_fetch, LRCLIB_MIN_INTERVAL=0, _last_request_time=0.0,
                                      _cooldown_until=0.0, _extra_gap=0.0, _gave_up_in_a_row=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = 1000.0
        for name, fake in (("monotonic", lambda: self.now), ("sleep", self.sleep)):
            p = mock.patch.object(lyrics_fetch.time, name, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)
        self.slept = 0.0

    def sleep(self, seconds):
        self.slept += seconds
        self.now += seconds

    def test_a_429_is_waited_out(self):
        busy = NetError("lrclib.net is busy (HTTP 429)", busy=True, retry_after=3)
        with mock.patch.object(lyrics_fetch, "request_json", side_effect=[busy, busy, [{"id": 1}]]) as asked:
            self.assertEqual(lyrics_fetch.api_get("search", track_name="x"), [{"id": 1}])
        self.assertEqual(asked.call_count, 3)
        self.assertGreaterEqual(self.slept, 6)

    def test_a_service_that_stays_busy_is_given_up_on(self):
        busy = NetError("lrclib.net is busy (HTTP 429)", busy=True)
        with mock.patch.object(lyrics_fetch, "request_json", side_effect=busy) as asked:
            for i in range(lyrics_fetch.GIVE_UP_AFTER):
                with self.assertRaises(lyrics_fetch.LyricsError):
                    lyrics_fetch.api_get("search", track_name=f"x{i}")
            asked.reset_mock()
            with self.assertRaises(lyrics_fetch.LyricsError):
                lyrics_fetch.api_get("search", track_name="after")
        self.assertEqual(asked.call_count, 2)   # one try and one retry, not seven


class PlaceholderLyricsTests(unittest.TestCase):
    def test_unknown_artist_is_never_searched_for(self):
        job = find_lyrics.Job(Path("Unknown Artist/Singles/Heera.flac"))
        tags = {"artist": "Unknown Artist", "title": "Heera", "duration": 379.0, "file": None}
        with mock.patch.object(find_lyrics, "read_tags", return_value=tags):
            find_lyrics.load_song_info(job)
        self.assertEqual((job.artist, job.title), ("", "Heera"))



class ShazamRefusingTests(unittest.TestCase):
    def test_a_service_that_keeps_failing_is_given_up_on_and_not_reported_as_no_match(self):
        import asyncio
        asked = []

        class Refusing:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def recognize(self, path):
                asked.append(path)
                raise RuntimeError("rate limited")

        paths = [Path(f"{i}.flac") for i in range(10)]
        info = lambda p: identify_music.LocalTrackInfo(path=p, duration=100.0, stem=p.stem)
        with mock.patch.object(identify_music, "read_local_info", side_effect=info), \
                mock.patch.dict(sys.modules, {"shazamio": types.SimpleNamespace(Shazam=Refusing)}), \
                mock.patch.object(identify_music, "BACKOFF", (0,)), mock.patch.object(identify_music, "SHAZAM_GAP", 0):
            found = asyncio.run(identify_music.scan_and_identify(paths, workers=1, use_cache=False, hide_progress=True))
        self.assertEqual(len(asked), identify_music.GIVE_UP_AFTER)
        self.assertEqual({m.status for m in found}, {"ERROR"})


if __name__ == "__main__":
    unittest.main()
