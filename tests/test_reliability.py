"""The `mt` command has to say when it couldn't do the job, keep what it found, and wait out a busy Shazam."""

import asyncio
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

if importlib.util.find_spec("mutagen") is None or importlib.util.find_spec("shazamio") is None:
    raise unittest.SkipTest("mutagen and shazamio are needed to run these tests (./setup.sh)")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import fix_misidentified_tags as tags  # noqa: E402
import identify_music  # noqa: E402

ANSWER = {"matches": [{"timeskew": 0.0, "frequencyskew": 0.0}], "track": {"title": "Song", "subtitle": "Band"}}


class MissingFolderTests(unittest.TestCase):
    def test_a_drive_that_is_not_there_stops_with_the_reason(self):
        with self.assertRaises(SystemExit) as stop:
            common.require_some_folder(["/Volumes/NoSuchDrive/Music"])
        self.assertIn("NoSuchDrive", str(stop.exception))

    def test_one_usable_folder_is_enough(self):
        common.require_some_folder(["/no/such/folder", str(ROOT)])
        common.require_some_folder([__file__])


class FilenameNumberTests(unittest.TestCase):
    def test_a_number_that_belongs_to_the_name_is_not_a_track_number(self):
        for stem, artist in (("8 Graves - RIP", "8 Graves"), ("100 gecs - money machine", "100 gecs")):
            parsed = tags.parse_filename(stem)
            self.assertEqual((parsed["track"], parsed["artist"]), (None, artist), stem)

    def test_track_numbers_are_still_read(self):
        for stem in ("01 Band - Song", "01 - Band - Song", "3. Band - Song"):
            parsed = tags.parse_filename(stem)
            self.assertIsNotNone(parsed["track"], stem)
            self.assertEqual(parsed["artist"], "Band", stem)


def scripted(answers):
    """A stand-in for shazamio.Shazam that gives (or raises) the next of `answers` at each lookup."""
    asked = []

    class Fake:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def recognize(self, path):
            asked.append(path)
            answer = answers[min(len(asked), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

    return Fake, asked


class ShazamTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.cache = self.dir / "identify_cache.json"
        self.catalog = identify_music.CatalogTrackInfo(title="Song", artist="Band", duration=100.0)
        info = lambda p: identify_music.LocalTrackInfo(path=p, duration=100.0, stem=p.stem)

        async def lookup(*a, **kw):
            return self.catalog

        for patch in (mock.patch.object(identify_music, "read_local_info", side_effect=info),
                      mock.patch.object(identify_music, "async_fetch_catalog_info", side_effect=lookup),
                      mock.patch.object(identify_music, "IDENTIFY_CACHE_FILE", self.cache),
                      mock.patch.object(identify_music, "BACKOFF", (0,)),
                      mock.patch.object(identify_music, "SHAZAM_GAP", 0),
                      mock.patch.object(identify_music, "_shazam_client", lambda factory: (factory(), None))):
            patch.start()
            self.addCleanup(patch.stop)

    def scan(self, answers, files=1, **kw):
        fake, asked = scripted(answers)
        paths = [self.dir / f"{i}.flac" for i in range(files)]
        for p in paths:
            p.write_bytes(b"x")
        with mock.patch.dict(sys.modules, {"shazamio": types.SimpleNamespace(Shazam=fake)}), \
                contextlib.redirect_stdout(io.StringIO()):
            found = asyncio.run(identify_music.scan_and_identify(paths, workers=1, hide_progress=True, **kw))
        return found, asked

    def test_a_refusal_is_waited_out_and_the_song_asked_again(self):
        found, asked = self.scan([RuntimeError("429"), RuntimeError("429"), ANSWER])
        self.assertEqual(len(asked), 3)
        self.assertEqual(found[0].proposed_artist, "Band")

    def test_a_rate_limit_gets_more_patience_than_no_network(self):
        RateLimited = type("RateLimited", (Exception,), {})
        for error, tries in ((RateLimited(), identify_music.GIVE_UP_RATE_LIMITED), (OSError(), identify_music.GIVE_UP_AFTER)):
            found, asked = self.scan([error], files=3)
            self.assertEqual((len(asked), {m.status for m in found}), (tries, {"ERROR"}), type(error).__name__)

    def test_a_damaged_file_is_not_retried_and_does_not_stop_the_others(self):
        SignatureError = type("SignatureError", (Exception,), {})
        found, asked = self.scan([SignatureError("bad")] * 12, files=12)
        self.assertEqual(len(asked), 12)
        self.assertEqual({m.status for m in found}, {"UNREADABLE"})

    def test_a_file_whose_tags_cannot_be_read_is_reported_not_dropped(self):
        with mock.patch.object(identify_music, "read_local_info", return_value=None):
            found, asked = self.scan([ANSWER])
        self.assertEqual(([m.status for m in found], asked), (["UNREADABLE"], []))

    def test_refresh_cache_keeps_the_new_answer_for_the_next_run(self):
        self.scan([ANSWER], refresh=True)
        self.assertEqual(len(json.loads(self.cache.read_text())["tracks"]), 1)
        found, asked = self.scan([RuntimeError("429")])
        self.assertEqual(asked, [])
        self.assertEqual(found[0].proposed_artist, "Band")

    def test_a_missing_length_is_looked_up_again_for_a_remembered_match(self):
        self.catalog = None
        with mock.patch.object(identify_music, "fetch_catalog_info", return_value=None):
            self.scan([ANSWER])
        self.catalog = identify_music.CatalogTrackInfo(title="Song", artist="Band", duration=100.0)
        found, asked = self.scan([RuntimeError("429")])
        self.assertEqual(asked, [])
        self.assertEqual(found[0].duration_diff, 0.0)


class FailedLookupTests(unittest.TestCase):
    def test_a_failed_itunes_lookup_is_not_remembered(self):
        class Busy:
            status = 429

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        session, cache = types.SimpleNamespace(get=lambda *a, **kw: Busy()), {"itunes": {}}
        with mock.patch.dict(identify_music._ITUNES_CACHE, clear=True), \
                mock.patch.object(identify_music, "fetch_catalog_info", identify_music.fetch_catalog_info):
            found = asyncio.run(identify_music.async_fetch_catalog_info(session, "1", "Band", "Song", cache=cache))
            self.assertIsNone(found)
            self.assertEqual((cache["itunes"], identify_music._ITUNES_CACHE), ({}, {}))


if __name__ == "__main__":
    unittest.main()
