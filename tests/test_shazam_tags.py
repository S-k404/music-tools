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
from mutagen.id3 import TPE1, TSOP, TXXX, UFID
from mutagen.mp4 import AtomDataType, MP4FreeForm

import fix_misidentified_tags as tags_tool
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

    def every_tag(self, path):
        tags = mutagen.File(path).tags
        return {k: repr(tags[k]) for k in tags.keys()} if tags is not None else {}

    def add_picard_tags(self, path):
        """What Picard writes, plus values the old undo lost: a second artist and the number of tracks."""
        audio = mutagen.File(path)
        if audio.tags is None:
            audio.add_tags()
        tags, kind = audio.tags, ident.tag_kind(audio)
        if kind == "vorbis":
            tags["artist"] = ["First", "Second"]
            tags["MUSICBRAINZ_TRACKID"] = ["abc"]
            tags["musicbrainz_artistid"] = ["one", "two"]
            tags["acoustid_id"] = ["ac"]
        elif kind == "id3":
            tags.setall("TPE1", [TPE1(encoding=3, text=["First", "Second"])])
            tags.add(TXXX(encoding=1, desc="MusicBrainz Album Id", text=["one", "two"]))
            tags.add(TXXX(encoding=3, desc="Acoustid Id", text=["ac"]))
            tags.add(UFID(owner="http://musicbrainz.org", data=b"\x00track"))
            tags.add(TSOP(encoding=3, text=["Sort, Name"]))
        else:
            tags["\xa9ART"] = ["First", "Second"]
            tags["trkn"] = [(3, 12)]
            tags["----:com.apple.iTunes:MusicBrainz Track Id"] = [MP4FreeForm(b"abc")]
            tags["----:com.apple.iTunes:Acoustid Id"] = [MP4FreeForm(b"a", dataformat=AtomDataType.IMPLICIT),
                                                        MP4FreeForm(b"b")]
        audio.save()

    def undo(self, record):
        (self.dir / "identify_undo_1.json").write_text(ident.json.dumps({"actions": [record]}), encoding="utf-8")
        with mock.patch.object(ident, "LOG_DIR", self.dir), contextlib.redirect_stdout(io.StringIO()) as out:
            code = ident.undo_last_identify_run()
        return code, out.getvalue()

    def test_undo_brings_back_removed_picard_tags_and_every_value(self):
        for ext in ("flac", "mp3", "m4a", "wav", "aiff"):
            with self.subTest(ext=ext):
                path = self.song(f"p.{ext}")
                self.add_picard_tags(path)
                before = self.every_tag(path)
                record = self.apply(path, status="MISLABELED")
                self.assertFalse([k for k in self.every_tag(path) if "musicbrainz" in k.lower()])
                code, out = self.undo(record)
                self.assertEqual(code, 0, out)
                self.assertEqual(self.every_tag(path), before)

    def rebuild_tags(self, dry_run=False):
        """`mt fix --apply` on the test folder, with its logs kept in the folder too."""
        opts = {"dry_run": dry_run, "title_mode": "auto", "album_mode": "folder", "update_artist": True,
                "set_artist": "", "clear_picard": True, "clear_tracks": True, "filter": None,
                "only_mismatched": False, "only_severe": False, "workers": 4, "no_progress": True}
        with mock.patch.object(tags_tool, "LOG_DIR", self.dir / "logs"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            tags_tool.scan([self.dir], opts)
        return out.getvalue()

    def test_a_tag_rebuild_can_be_taken_back(self):
        paths = [self.song(f"01 Band - Song.{ext}") for ext in ("flac", "mp3", "m4a", "wav", "aiff")]
        for path in paths:
            self.add_picard_tags(path)
        before = [self.every_tag(p) for p in paths]
        self.assertIn("Undo file saved to", self.rebuild_tags())
        self.assertEqual(mutagen.File(paths[0])["artist"], ["Band"])
        with mock.patch.object(ident, "LOG_DIR", self.dir / "logs"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ident.undo_last_identify_run(), 0, out.getvalue())
            ident.undo_last_identify_run()
        self.assertEqual([self.every_tag(p) for p in paths], before)
        self.assertIn("No identify undo file", out.getvalue())

    def test_a_tag_preview_leaves_no_undo_file(self):
        self.song("01 Band - Song.flac")
        self.rebuild_tags(dry_run=True)
        self.assertFalse((self.dir / "logs").exists())

    def test_tags_are_not_rewritten_when_their_old_values_cant_be_recorded(self):
        path = self.song("01 Band - Song.flac", artist="Mine")
        with mock.patch.object(tags_tool.UndoJournal, "add", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.rebuild_tags())
        self.assertEqual(mutagen.File(path)["artist"], ["Mine"])

    def test_a_line_cut_short_by_a_crash_does_not_block_the_undo(self):
        path = self.song("01 Band - Song.flac", artist="Mine")
        self.rebuild_tags()
        journal = next((self.dir / "logs").glob("identify_undo_*.jsonl"))
        with journal.open("a", encoding="utf-8") as f:
            f.write('{"original_path": "/half')
        with mock.patch.object(ident, "LOG_DIR", self.dir / "logs"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ident.undo_last_identify_run(), 0)
        self.assertEqual(mutagen.File(path)["artist"], ["Mine"])

    def test_undoing_a_rename_leaves_the_tags_alone(self):
        path = self.song("a.flac")
        self.add_picard_tags(path)
        local = ident.read_local_info(path)
        item = ident.MatchEvaluation(local=local, catalog=ident.CatalogTrackInfo(title="Song", artist="A"),
                                     status="CONFIRMED", confidence=1.0, duration_diff=0.0, detail="",
                                     proposed_title="Song", proposed_artist="A", proposed_filename="b.flac")
        ok, record, _ = ident.apply_tags_and_rename(item, update_tags=False)
        self.assertTrue(ok)
        audio = mutagen.File(self.dir / "b.flac")
        audio["artist"] = ["Typed in since"]
        audio.save()
        self.assertEqual(self.undo(record)[0], 0)
        self.assertEqual(mutagen.File(path)["artist"], ["Typed in since"])

    def test_tags_that_cannot_be_restored_are_reported_and_the_undo_file_is_kept(self):
        path = self.song("a.flac", artist="Channel")
        record = self.apply(path)
        path.write_bytes(b"not audio any more")
        code, out = self.undo(record)
        self.assertEqual(code, 1)
        self.assertIn("Failed to restore the tags of a.flac", out)
        self.assertTrue((self.dir / "identify_undo_1.json").exists())

    def test_lyrics_with_brackets_in_the_name_move_with_the_song(self):
        path = self.song("Song [x].flac")
        for suffix in (".lrc", ".lrc.bak", ".html"):
            (self.dir / f"Song [x]{suffix}").write_text("x", encoding="utf-8")
        self.apply(path, rename=True)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         [f"Real Artist - Song{s}" for s in (".flac", ".html", ".lrc", ".lrc.bak")])


if __name__ == "__main__":
    unittest.main()
