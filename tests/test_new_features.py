"""Unit tests for new features: mix chapters, per-track normalization, SoundCloud/producer parsing,
improved lyric title variants, and Shazam MV duration matching."""

import unittest
from pathlib import Path

import artist_guess
import identify_music
import lyrics_fetch
import mix_chapters
import normalize_audio


class TestLyricsImprovements(unittest.TestCase):
    def test_title_variants_bilingual_parenthetical(self):
        variants = lyrics_fetch.title_variants("체포하겠어 (You’re Under Arrest)")
        self.assertIn("체포하겠어", variants)
        self.assertIn("You’re Under Arrest", variants)

    def test_title_variants_skips_decoration_brackets(self):
        variants = lyrics_fetch.title_variants("My Song (Official MV) [4K]")
        self.assertEqual(variants, ["My Song"])

    def test_best_hit_matches_parenthetical_english_title(self):
        hits = [{
            "trackName": "You're Under Arrest",
            "artistName": "ILLIT",
            "duration": 185,
            "syncedLyrics": "[00:05.00] Line one\n[00:10.00] Line two",
        }]
        hit = lyrics_fetch.best_hit(hits, "ILLIT", "체포하겠어 (You're Under Arrest)", duration=186.0)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["trackName"], "You're Under Arrest")


class TestShazamAndRenaming(unittest.TestCase):
    def test_mv_duration_tolerance_when_names_agree(self):
        local = identify_music.LocalTrackInfo(
            path=Path("/music/ILLIT (아일릿) '체포하겠어 (You’re Under Arrest)’ Official MV.flac"),
            duration=189.0,
            stem="ILLIT (아일릿) '체포하겠어 (You’re Under Arrest)’ Official MV",
            artist=None,
            title=None,
        )
        cat = identify_music.CatalogTrackInfo(
            title="You're Under Arrest",
            artist="ILLIT",
            album="BREAK EVEN",
            duration=165.0,  # 24s shorter than MV with intro/outro
        )
        shazam_data = {
            "matches": [{"timeskew": 0.0, "frequencyskew": 0.0}],
            "track": {"title": "You're Under Arrest", "subtitle": "ILLIT"},
        }
        ev = identify_music.evaluate_shazam_result(local, shazam_data, catalog=cat, look_up=False)
        self.assertGreaterEqual(ev.confidence, 0.85)
        self.assertEqual(ev.proposed_filename, "ILLIT - You're Under Arrest.flac")

    def test_no_duplicate_artist_prefix_in_rename(self):
        local = identify_music.LocalTrackInfo(
            path=Path("/music/track01.flac"),
            duration=180.0,
            stem="track01",
        )
        cat = identify_music.CatalogTrackInfo(
            title="Daft Punk - Harder Better Faster Stronger",
            artist="Daft Punk",
            duration=180.0,
        )
        shazam_data = {
            "matches": [{"timeskew": 0.0, "frequencyskew": 0.0}],
            "track": {"title": cat.title, "subtitle": cat.artist},
        }
        ev = identify_music.evaluate_shazam_result(local, shazam_data, catalog=cat, look_up=False)
        self.assertEqual(ev.proposed_filename, "Daft Punk - Harder Better Faster Stronger.flac")

    def test_producer_reversed_artist_guess(self):
        artist, title = artist_guess.from_filename("morgue - prod.neonstorm")
        self.assertEqual(artist, "prod.neonstorm")
        self.assertEqual(title, "morgue")


class TestMixChapters(unittest.TestCase):
    def test_parse_description_timestamps(self):
        desc = """Tracklist:
0:00 Intro Track
03:45 - Second Song (Remix)
1:02:10 Final Transition
"""
        chapters = mix_chapters.parse_description_chapters(desc)
        self.assertEqual(len(chapters), 3)
        self.assertEqual(chapters[0].start, 0.0)
        self.assertEqual(chapters[0].title, "Intro Track")
        self.assertEqual(chapters[1].start, 225.0)
        self.assertEqual(chapters[1].title, "Second Song (Remix)")
        self.assertEqual(chapters[2].start, 3730.0)
        self.assertEqual(chapters[2].title, "Final Transition")

    def test_render_chapters_lrc_and_html(self):
        chapters = [
            mix_chapters.Chapter(0.0, "Track A"),
            mix_chapters.Chapter(3730.0, "Track B"),
        ]
        lrc = mix_chapters.render_chapters_lrc(chapters, title="Test Mix", artist="DJ", video_id="abc12345678")
        self.assertIn("[by:music-tools-chapters]", lrc)
        self.assertIn("[00:00.00] Track A", lrc)
        self.assertIn("[62:10.00] Track B", lrc)

        page = mix_chapters.render_chapters_html(chapters, title="Test Mix", artist="DJ", video_id="abc12345678")
        self.assertIn("https://youtu.be/abc12345678?t=3730", page)
        self.assertIn("Track B", page)


class TestNormalizeAudio(unittest.TestCase):
    def test_rsgain_command_is_track_only_no_album_flag(self):
        cmd = normalize_audio.rsgain_command(
            [Path("/music/a.flac"), Path("/music/b.flac")],
            target_lufs=-18.0,
            dry_run=False,
            remove=False,
            force=False,
        )
        self.assertIn("rsgain", cmd[0])
        self.assertNotIn("-a", cmd)
        self.assertNotIn("--album", cmd)
        self.assertIn("-t", cmd)
        self.assertIn("-18.0", cmd)
        self.assertIn("-S", cmd)


if __name__ == "__main__":
    unittest.main()
