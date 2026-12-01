"""What a Shazam match is allowed to write into a song, and how it is taken back."""
import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mutagen

import identify_music as ident


def judge(stem, found_artist, found_title, length=200.0, **tags):
    local = ident.LocalTrackInfo(path=Path(stem + ".flac"), duration=200.0, stem=stem, **tags)
    answer = {"matches": [{}], "track": {"title": found_title, "subtitle": found_artist}}
    found = ident.CatalogTrackInfo(title=found_title, artist=found_artist, duration=length)
    return ident.evaluate_shazam_result(local, answer, catalog=found)


class JudgementTests(unittest.TestCase):
    def assert_held(self, result, status):
        self.assertEqual(result.status, status)
        self.assertLess(result.confidence, 0.8)

    def test_an_untagged_remix_is_not_tagged_as_the_original(self):
        self.assert_held(judge("Headlock (Club Remix)", "Imogen Heap", "Headlock"), "POTENTIAL_REMIX")

    def test_a_word_inside_another_word_is_not_a_remix_marker(self):
        result = judge("Artist - Credits", "Artist", "Credits", artist="Artist", title="Credits")
        self.assertEqual(result.status, "CONFIRMED")

    def test_an_untagged_file_with_its_own_name_needs_the_match_to_agree(self):
        self.assert_held(judge("Kicking Cars", "Somebody", "Another Song"), "REVIEW")
        self.assertEqual(judge("Kicking Cars", "Panchiko", "Kicking Cars").status, "IDENTIFIED")
        self.assertEqual(judge("track01", "Somebody", "Another Song").confidence, 1.0)   # nothing to disagree with

    def test_other_scripts_are_compared_not_ignored(self):
        self.assert_held(judge("米津玄師 - 檸檬", "Someone", "Unrelated", artist="米津玄師", title="檸檬"), "REVIEW")
        result = judge("米津玄師 - 檸檬", "米津玄師", "檸檬", artist="米津玄師", title="檸檬")
        self.assertEqual(result.status, "CONFIRMED")
        self.assert_held(judge("青い、濃い、橙色の日", "Someone", "Blue Day"), "REVIEW")

    def test_without_a_length_to_check_an_unnamed_file_is_only_suggested(self):
        self.assertLess(judge("track01", "A", "B", length=None).confidence, 0.8)

    def test_a_long_name_keeps_its_extension(self):
        name = judge("track01", "A" * 150, "B" * 150).proposed_filename
        self.assertTrue(name.endswith(".flac"))
        self.assertLessEqual(len(name.encode()), 255)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
class WritingTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)

    def song(self, name, **tags):
        path = self.dir / name
        extra = [x for k, v in tags.items() for x in ("-metadata", f"{k}={v}")]
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "1",
                        *extra, str(path)], check=True)
        return path

    def apply(self, path, status="CONFIRMED", rename=False):
        local = ident.read_local_info(path)
        cat = ident.CatalogTrackInfo(title="Song", artist="Real Artist", album="Hits 2025", year="2025", genre="Pop",
                                     track_number="7")
        item = ident.MatchEvaluation(local=local, catalog=cat, status=status, confidence=1.0, duration_diff=0.0,
                                     detail="", proposed_title="Song", proposed_artist="Real Artist",
                                     proposed_album=cat.album, proposed_filename="Real Artist - Song" + path.suffix)
        ok, record, _ = ident.apply_tags_and_rename(item, rename_file=rename)
        self.assertTrue(ok)
        return record

    def tags(self, path):
        return {k: v[0] for k, v in (mutagen.File(path, easy=True).tags or {}).items()}

    def test_the_album_you_have_stays_and_the_album_artist_follows(self):
        for ext in ("flac", "mp3", "m4a"):
            with self.subTest(ext=ext):
                path = self.song(f"a.{ext}", artist="Channel", album_artist="Channel", album="My Album")
                self.apply(path)
                tags = self.tags(path)
                self.assertEqual((tags["artist"], tags["albumartist"], tags["album"]),
                                 ("Real Artist", "Real Artist", "My Album"))
                self.assertNotIn("tracknumber", tags)   # a track number from another album would be wrong

    def test_various_artists_stays_and_a_mislabeled_song_gets_the_new_album(self):
        path = self.song("a.flac", artist="X", album_artist="Various Artists", album="Wrong")
        self.apply(path, status="MISLABELED")
        tags = self.tags(path)
        self.assertEqual((tags["albumartist"], tags["album"]), ("Various Artists", "Hits 2025"))

    def test_undo_takes_back_everything_once(self):
        path = self.song("a.flac", artist="Channel")
        before = self.tags(path)
        record = self.apply(path)
        self.assertEqual(self.tags(path)["album"], "Hits 2025")
        (self.dir / "identify_undo_1.json").write_text(ident.json.dumps({"actions": [record]}), encoding="utf-8")
        with mock.patch.object(ident, "LOG_DIR", self.dir), contextlib.redirect_stdout(io.StringIO()) as out:
            ident.undo_last_identify_run()
            ident.undo_last_identify_run()
        after = self.tags(path)
        for name in ("artist", "album", "date", "genre", "tracknumber", "title"):
            self.assertEqual(after.get(name), before.get(name), name)
        self.assertIn("No identify undo file", out.getvalue())

    def test_lyrics_with_brackets_in_the_name_move_with_the_song(self):
        path = self.song("Song [x].flac")
        for suffix in (".lrc", ".lrc.bak", ".html"):
            (self.dir / f"Song [x]{suffix}").write_text("x", encoding="utf-8")
        self.apply(path, rename=True)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         [f"Real Artist - Song{s}" for s in (".flac", ".html", ".lrc", ".lrc.bak")])


if __name__ == "__main__":
    unittest.main()
