"""Shazam pacing, and `mt` behaving itself when something is missing: a drive, a keyboard, an undo folder."""
import asyncio
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import common
import fix_misidentified_tags as tags
import identify_music as ident
import interactive
import run_all
import shazam_pace
from common import STOP


def load_launcher():
    loader = importlib.machinery.SourceFileLoader("mt_launcher", str(ROOT / "music-tools"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("mt_launcher", loader))
    with mock.patch.dict(os.environ, {"MUSIC_TOOLS_NO_VENV": "1"}):
        loader.exec_module(module)
    return module


class RateLimited(Exception):
    pass


class SignatureError(Exception):
    pass


class Script:
    """A stand-in Shazam that gives (or raises) the next scripted reply, and notes when it was asked."""

    def __init__(self, clock, *replies):
        self.clock, self.replies, self.asked = clock, list(replies), []

    async def recognize(self, path):
        self.asked.append((self.clock.now, path))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, type):
            raise reply()
        return reply


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


NOTHING = {"matches": []}


class PacerTests(unittest.TestCase):
    def pacer(self, *replies):
        self.clock, self.said = Clock(), []
        self.shazam = Script(self.clock, *replies)
        return shazam_pace.Pacer(self.shazam, clock=self.clock, sleep=self.clock.sleep, say=self.said.append)

    def ask(self, pacer, name="a.flac"):
        return asyncio.run(pacer.recognize(name))

    def times(self):
        return [t - 1000.0 for t, _ in self.shazam.asked]

    def test_requests_are_spaced_out(self):
        pacer = self.pacer(NOTHING)
        for i in range(4):
            self.ask(pacer, f"{i}.flac")
        gaps = [b - a for a, b in zip(self.times(), self.times()[1:])]
        self.assertTrue(all(g >= shazam_pace.MIN_GAP - 1e-6 for g in gaps), gaps)

    def test_a_refusal_is_waited_out_and_the_same_song_asked_again(self):
        pacer = self.pacer(RateLimited, RateLimited, NOTHING)
        self.assertEqual(self.ask(pacer), NOTHING)
        self.assertEqual([p for _, p in self.shazam.asked], ["a.flac"] * 3)
        first, second, third = self.times()
        self.assertGreaterEqual(second - first, shazam_pace.FIRST_PAUSE)
        self.assertGreaterEqual(third - second, 2 * shazam_pace.FIRST_PAUSE)   # longer each time
        self.assertGreater(pacer.gap, shazam_pace.MIN_GAP)                     # and slower afterwards
        self.assertEqual(len(self.said), 2)                                    # you're told why it's quiet

    def test_endless_refusals_end_the_run_instead_of_hanging(self):
        pacer = self.pacer(RateLimited)
        with self.assertRaisesRegex(shazam_pace.Unavailable, "rate limit"):
            self.ask(pacer)
        self.assertLess(self.times()[-1], shazam_pace.PATIENCE + shazam_pace.MAX_PAUSE)
        asked = len(self.shazam.asked)
        with self.assertRaises(shazam_pace.Unavailable):
            self.ask(pacer, "next.flac")
        self.assertEqual(len(self.shazam.asked), asked)   # not asked again in this run

    def test_damaged_files_dont_count_against_shazam(self):
        pacer = self.pacer(SignatureError)
        for i in range(shazam_pace.GIVE_UP_AFTER + 2):
            with self.assertRaises(shazam_pace.Unreadable):
                self.ask(pacer, f"{i}.flac")
        self.assertEqual(pacer.stopped, "")

    def test_no_network_is_given_up_on(self):
        pacer = self.pacer(ConnectionError)
        for i in range(8):
            with self.assertRaises(shazam_pace.Unavailable):
                self.ask(pacer, f"{i}.flac")
        self.assertEqual(len(self.shazam.asked), shazam_pace.GIVE_UP_AFTER)
        self.assertIn("offline", pacer.stopped)

    def test_ctrl_c_ends_a_wait(self):
        pacer = self.pacer(RateLimited, NOTHING)

        async def press(seconds):
            STOP.set()

        pacer.sleep = press
        self.addCleanup(STOP.clear)
        with self.assertRaises(shazam_pace.Unavailable):
            self.ask(pacer)
        self.assertEqual(len(self.shazam.asked), 1)

    @unittest.skipUnless(importlib.util.find_spec("shazamio"), "shazamio needed")
    def test_the_library_doesnt_retry_a_refusal_behind_our_back(self):
        async def attempts():
            async with shazam_pace.open_shazam() as shazam:
                return shazam.http_client.retry_options.attempts

        self.assertEqual(asyncio.run(attempts()), 1)


def fake_shazamio(recognize):
    class Shazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def recognize(self, path):
            return await recognize(path)

    return mock.patch.dict(sys.modules, {"shazamio": types.SimpleNamespace(Shazam=Shazam)})


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.paths = [self.dir / f"{i}.flac" for i in range(3)]
        for p in self.paths:
            p.write_bytes(b"x")
        info = lambda p: ident.LocalTrackInfo(path=p, duration=100.0, stem=p.stem)
        for patch in (mock.patch.object(ident, "read_local_info", side_effect=info),
                      mock.patch.object(ident, "IDENTIFY_CACHE_FILE", self.dir / "cache.json"),
                      mock.patch.object(shazam_pace, "MIN_GAP", 0.0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.asked = []

    def scan(self, answer=NOTHING, **options):
        async def recognize(path):
            self.asked.append(Path(path).name)
            if isinstance(answer, dict):
                return answer
            return answer(Path(path).name)

        with fake_shazamio(recognize):
            return asyncio.run(ident.scan_and_identify(self.paths, hide_progress=True, **options))

    def saved(self):
        return len(ident.load_identify_cache()["tracks"])

    def test_answers_are_kept_and_not_asked_for_again(self):
        self.scan()
        self.scan()
        self.assertEqual(len(self.asked), 3)

    def test_refresh_asks_again_and_saves_what_it_hears(self):
        self.scan()
        found = {"matches": [{}], "track": {"title": "Song", "subtitle": "Artist"}}
        with mock.patch.object(ident, "async_fetch_catalog_info", new=mock.AsyncMock(return_value=None)):
            self.scan(found, refresh=True)
        self.assertEqual(len(self.asked), 6)
        titles = {v["shazam"]["track"].get("title") for v in ident.load_identify_cache()["tracks"].values()}
        self.assertEqual(titles, {"Song"})

    def test_refresh_keeps_what_was_saved_about_other_songs(self):
        ident.save_identify_cache({"tracks": {}, "itunes": {"id:999": {"title": "Other"}}})
        self.scan(refresh=True)
        self.assertIn("id:999", ident.load_identify_cache()["itunes"])

    def test_a_run_that_dies_keeps_what_it_had(self):
        class Died(BaseException):   # not an Exception: nothing along the way may swallow it
            pass

        def answer(name):
            if name == "2.flac":
                raise Died
            return NOTHING

        with self.assertRaises(Died):
            self.scan(answer)
        self.assertEqual(self.saved(), 2)

    def test_a_file_whose_tags_cant_be_read_is_listed_not_dropped(self):
        broken = lambda p: None if p.name == "0.flac" else ident.LocalTrackInfo(path=p, duration=100.0, stem=p.stem)
        with mock.patch.object(ident, "read_local_info", side_effect=broken):
            found = self.scan(use_cache=False)
        self.assertEqual({m.local.path.name: m.status for m in found},
                         {"0.flac": "UNREADABLE", "1.flac": "NO_MATCH", "2.flac": "NO_MATCH"})
        self.assertEqual(self.asked, ["1.flac", "2.flac"])

    def test_a_damaged_file_is_said_to_be_damaged_and_the_rest_still_run(self):
        def answer(name):
            if name == "0.flac":
                raise SignatureError()
            return NOTHING

        found = self.scan(answer, use_cache=False)
        self.assertEqual([m.status for m in found], ["UNREADABLE", "NO_MATCH", "NO_MATCH"])


class CatalogueTests(unittest.TestCase):
    def lookup(self, status, body):
        class Reply:
            async def __aenter__(self):
                self.status = status
                return self

            async def __aexit__(self, *a):
                return False

            async def json(self, content_type=None):
                return body

        session = types.SimpleNamespace(get=lambda *a, **k: Reply())
        cache = {}
        with mock.patch.dict(ident._ITUNES_CACHE, {}, clear=True), \
                mock.patch.dict(sys.modules, {"unittest.mock": sys.modules["unittest.mock"]}):
            found = asyncio.run(ident.async_fetch_catalog_info(session, "123", "A", "B", cache=cache))
            remembered = "id:123" in ident._ITUNES_CACHE
        return found, remembered, cache.get("itunes", {})

    def test_a_busy_catalogue_is_not_remembered_as_having_nothing(self):
        found, remembered, saved = self.lookup(429, {})
        self.assertEqual((found, remembered, saved), (None, False, {}))

    def test_a_real_answer_is_remembered(self):
        found, _, saved = self.lookup(200, {"results": [{"trackName": "B", "artistName": "A"}]})
        self.assertEqual(found.title, "B")
        self.assertIn("id:123", saved)

    def test_an_id_missing_from_this_store_is_searched_for_by_name(self):
        asked = []

        def get(url, **kw):
            asked.append(url)
            results = [{"trackName": "B", "artistName": "A", "trackTimeMillis": 100000}] if "search" in url else []

            class Reply:
                status = 200

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def json(self, content_type=None):
                    return {"results": results}

            return Reply()

        with mock.patch.dict(ident._ITUNES_CACHE, {}, clear=True):
            found = asyncio.run(ident.async_fetch_catalog_info(types.SimpleNamespace(get=get), "123", "A", "B",
                                                               cache={}))
        self.assertEqual((found.duration, ["lookup" in u for u in asked]), (100.0, [True, False]))


class FilenameNumberTests(unittest.TestCase):
    def read(self, stem):
        parsed = tags.parse_filename(stem)
        return parsed["track"], parsed["artist"]

    def test_a_number_that_belongs_to_the_name_is_not_a_track_number(self):
        self.assertEqual(self.read("8 Graves - RIP"), (None, "8 Graves"))
        self.assertEqual(self.read("100 gecs - money machine"), (None, "100 gecs"))

    def test_track_numbers_are_still_read(self):
        for stem, track in (("01 Band - Song", "01"), ("10 Band - Song", "10"), ("1 - Band - Song", "1"),
                            ("3. Band - Song", "3")):
            self.assertEqual(self.read(stem), (track, "Band"), stem)
        self.assertEqual(self.read("3 Song"), ("3", None))


class NoIdentifyTests(unittest.TestCase):
    def test_auto_passes_it_on_to_the_steps_that_ask_shazam(self):
        calls = []
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(run_all, "run_tool", side_effect=lambda t, a: calls.append((t, a)) or 0), \
                contextlib.redirect_stdout(io.StringIO()):
            run_all.main(["--tags", "--organize", "--no-identify", "--no-art", "--no-artists", "--no-lyrics",
                          "--dry-run", folder])
        self.assertEqual([(t, "--no-identify" in a) for t, a in calls], [("tags", True), ("organize", True)])


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.song = self.dir / "track01.flac"
        self.song.write_bytes(b"x")

    def apply(self, logs: Path, outcome):
        local = ident.LocalTrackInfo(path=self.song, duration=100.0, stem="track01")
        match = ident.MatchEvaluation(local=local, catalog=ident.CatalogTrackInfo(title="B", artist="A"),
                                      status="IDENTIFIED", confidence=1.0, duration_diff=0.0, detail="",
                                      proposed_title="B", proposed_artist="A", proposed_filename="A - B.flac")

        async def scan(*a, **k):
            return [match]

        changed = []

        def change(item, **k):
            changed.append((logs / "").exists() and bool(list(logs.glob("identify_undo_*.json"))))
            return outcome

        config = self.dir / "config.toml"
        config.write_text(f"music_dir = {json.dumps(str(self.dir))}\nsave_logs = false\n", encoding="utf-8")
        with mock.patch.object(ident, "LOG_DIR", logs), mock.patch.object(ident, "scan_and_identify", scan), \
                mock.patch.object(ident, "apply_tags_and_rename", change), \
                mock.patch.object(ident, "install_stop_handler"), \
                mock.patch.object(sys, "argv", ["identify", "--config", str(config), "--apply", "--yes"]), \
                contextlib.redirect_stdout(io.StringIO()):
            return ident.main(), changed

    def undo_actions(self, logs):
        return [a for f in logs.glob("identify_undo_*.json") for a in json.loads(f.read_text())["actions"]]

    def test_the_undo_file_is_there_before_anything_changes_even_without_a_logs_folder(self):
        logs = self.dir / "logs"
        record = {"original_path": "a", "new_path": "a", "tags_written": True}
        code, existed = self.apply(logs, (True, record, ["Updated tags"]))
        self.assertEqual((code, existed), (0, [True]))
        self.assertEqual(self.undo_actions(logs), [record])

    def test_tags_written_before_a_failed_rename_can_still_be_undone(self):
        logs = self.dir / "logs"
        record = {"original_path": "a", "new_path": "a", "tags_written": True}
        code, _ = self.apply(logs, (False, record, ["Failed to rename file"]))
        self.assertEqual(code, 1)
        self.assertEqual(self.undo_actions(logs), [record])

    def test_nothing_changes_when_the_undo_file_cant_be_written(self):
        blocked = self.dir / "not-a-folder"
        blocked.write_text("x")
        code, changed = self.apply(blocked, (True, {}, []))
        self.assertEqual((code, changed), (1, []))


class FlagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mt = load_launcher()

    def fix(self, script, flag):
        with contextlib.redirect_stderr(io.StringIO()):
            return self.mt.fix_flags(script, [flag])

    def test_a_no_flag_is_never_corrected_into_doing_the_thing(self):
        for script, flag in (("find_duplicates.py", "--no-apply"), ("find_duplicates.py", "--no-delete"),
                             ("identify_music.py", "--no-apply"), ("library_layout.py", "--no-clean"),
                             ("organize_music.py", "--no-move-unknown")):
            self.assertEqual(self.fix(script, flag), [flag], (script, flag))

    def test_the_off_switches_are_known_and_left_alone(self):
        for script, flag in (("fix_album_art.py", "--no-force"), ("fix_album_art.py", "--no-convert-webm"),
                             ("fix_album_art.py", "--no-crop"), ("find_artist_art.py", "--no-force"),
                             ("find_lyrics.py", "--no-force"), ("find_lyrics.py", "--no-romanized"),
                             ("organize_music.py", "--no-auto-album"), ("organize_music.py", "--no-identify")):
            self.assertIn(flag, self.mt.known_options(script), (script, flag))
            self.assertEqual(self.fix(script, flag), [flag])

    def test_slips_are_still_forgiven(self):
        self.assertEqual(self.fix("identify_music.py", "--aply"), ["--apply"])
        self.assertEqual(self.fix("organize_music.py", "--no-identfy"), ["--no-identify"])


class MissingFolderTests(unittest.TestCase):
    """With the music drive unplugged every command has to say so and fail, not report an empty library as done."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.config = self.dir / "config.toml"
        gone = json.dumps(str(self.dir / "gone"))
        self.config.write_text(f"music_dir = {gone}\nsave_logs = false\n", encoding="utf-8")

    def mt(self, *args):
        env = {**os.environ, "MUSIC_TOOLS_CONFIG": str(self.config), "MUSIC_TOOLS_NO_VENV": "1", "NO_COLOR": "1",
               "PYTHONIOENCODING": "utf-8"}
        return subprocess.run([sys.executable, str(ROOT / "music-tools"), *args], capture_output=True, env=env,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=120)

    def test_commands_fail_and_say_why(self):
        for args in (["art"], ["missing"], ["artists", "--list-missing"], ["tags"], ["tags", "--apply"],
                     ["identify"], ["fix-names"], ["lyrics", "--list-missing"], ["dupes"], ["organize", "--dry-run"],
                     ["check"], ["layout"], ["all", "--yes", "--dry-run"]):
            with self.subTest(args=args):
                run = self.mt(*args)
                said = run.stdout + run.stderr
                self.assertNotEqual(run.returncode, 0, said)
                self.assertIn("gone", said)
                self.assertNotIn("Traceback", said)
                self.assertNotIn("Every artist has a picture", said)

    def test_one_good_path_among_bad_ones_is_enough(self):
        common.require_places([self.dir / "gone", self.dir])
        with self.assertRaises(SystemExit):
            common.require_places([self.dir / "gone"])


class NoKeyboardTests(unittest.TestCase):
    def test_a_question_with_nothing_to_read_means_no(self):
        for error in (EOFError, KeyboardInterrupt):
            with mock.patch("builtins.input", side_effect=error), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(common.ask_line("? "), "")

    def test_applying_tags_to_the_whole_library_without_a_keyboard_just_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.toml"
            config.write_text(f"music_dir = {json.dumps(folder)}\nsave_logs = false\n", encoding="utf-8")
            run = subprocess.run([sys.executable, str(ROOT / "fix_misidentified_tags.py"), "--config", str(config),
                                  "--apply"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        self.assertNotIn("Traceback", run.stdout + run.stderr)
        self.assertIn("Aborted", run.stdout)


@unittest.skipIf(common.IS_WINDOWS, "sends itself a Ctrl-C signal")
class StopTests(unittest.TestCase):
    def test_a_tool_stopped_with_ctrl_c_says_so_even_if_it_finished_tidily(self):
        with tempfile.TemporaryDirectory() as folder:
            tool = Path(folder) / "tool.py"
            tool.write_text("import os, signal, time\nos.kill(os.getppid(), signal.SIGINT)\ntime.sleep(0.3)\n")
            with mock.patch.dict(interactive.SCRIPTS, {"fake": str(tool)}), \
                    mock.patch.object(interactive, "show_cursor"):
                self.assertEqual(interactive.run_tool("fake", []), 130)

    def test_the_pipeline_runs_nothing_after_a_stopped_step(self):
        calls = []
        with mock.patch.object(run_all, "load_config", return_value={"music_dir": "/m", "workers": 1}), \
                mock.patch.object(run_all, "require_places"), \
                mock.patch.object(run_all, "run_tool", side_effect=lambda t, a: calls.append(t) or 130), \
                contextlib.redirect_stdout(io.StringIO()):
            code = run_all.main(["--yes", "--no-layout", "--organize"])
        self.assertEqual((code, calls), (130, ["art"]))


class LongNameTests(unittest.TestCase):
    @unittest.skipIf(common.IS_WINDOWS, "Windows limits the whole path, so such a name can't be made in a temp folder")
    def test_a_name_at_the_length_limit_can_still_be_written_beside(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / ("x" * 251 + ".lrc")
            common.atomic_write(target, "hi")
            self.assertEqual(target.read_text(), "hi")
            self.assertEqual(list(Path(folder).iterdir()), [target])

    def test_temp_names_stay_short(self):
        self.assertEqual(common.temp_path(Path("a/Song.lrc")).name, ".Song.lrc.tmp")
        self.assertLess(len(common.temp_path(Path("a/" + "あ" * 200 + ".lrc")).name), 40)


if __name__ == "__main__":
    unittest.main()
