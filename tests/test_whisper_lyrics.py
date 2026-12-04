"""Tests for the experimental local Whisper lyrics transcription feature."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import find_lyrics
import lyrics_local
import lyrics_render
import whisper_lyrics


class WhisperLyricsTests(unittest.TestCase):
    def test_is_hallucination_filters_boilerplate(self):
        self.assertTrue(whisper_lyrics.is_hallucination(""))
        self.assertTrue(whisper_lyrics.is_hallucination("Thank you for watching!"))
        self.assertTrue(whisper_lyrics.is_hallucination("Please like and subscribe"))
        self.assertTrue(whisper_lyrics.is_hallucination("[Music]"))
        self.assertTrue(whisper_lyrics.is_hallucination("♪♪♪"))
        self.assertTrue(whisper_lyrics.is_hallucination("ご視聴ありがとうございました。"))
        self.assertFalse(whisper_lyrics.is_hallucination("I'm running through the neon rain"))
        self.assertFalse(whisper_lyrics.is_hallucination("夜空に消えていく"))

    def test_clean_segments_filters_silence_low_conf_and_loops(self):
        raw = [
            {"start": 0.0, "text": "Thank you for watching!", "no_speech_prob": 0.1},
            {"start": 5.0, "text": "Silent hall", "no_speech_prob": 0.9},
            {"start": 8.0, "text": "Low conf", "avg_logprob": -2.0},
            {"start": 10.0, "text": "Looping garble", "compression_ratio": 3.5},
            {"start": 12.5, "text": "Real verse line", "no_speech_prob": 0.1, "avg_logprob": -0.3},
            {"start": 15.0, "text": "yeah"},
            {"start": 16.0, "text": "yeah"},
            {"start": 17.0, "text": "yeah"},
            {"start": 18.0, "text": "yeah"},
            {"start": 19.0, "text": "yeah"},  # 5th identical repeat -> dropped
            {"start": 20.0, "text": "yeah"},  # 6th identical repeat -> dropped
            {"start": 25.0, "text": "Final chorus"},
        ]
        lines = whisper_lyrics.clean_segments(raw)
        self.assertEqual([l.text for l in lines], ["Real verse line", "yeah", "yeah", "yeah", "yeah", "Final chorus"])
        self.assertEqual(lines[0].time, 12.5)
        self.assertEqual(lines[-1].time, 25.0)

    def test_detect_backend_order_and_unavailable(self):
        with mock.patch.object(whisper_lyrics, "backend_available", side_effect=lambda b: b == "faster"):
            self.assertEqual(whisper_lyrics.detect_backend("auto"), "faster")
            self.assertEqual(whisper_lyrics.detect_backend("faster"), "faster")
            self.assertIsNone(whisper_lyrics.detect_backend("mlx"))
        with self.assertRaises(whisper_lyrics.WhisperError):
            whisper_lyrics.detect_backend("nonexistent")

    def test_transcribe_audio_raises_when_unavailable(self):
        with mock.patch.object(whisper_lyrics, "detect_backend", return_value=None):
            with self.assertRaises(whisper_lyrics.WhisperUnavailable):
                whisper_lyrics.transcribe_audio(Path("/tmp/fake.flac"))

    def test_transcribe_audio_returns_experimental_source_label(self):
        fake_segments = [
            {"start": 1.2, "text": "Hello from the other side"},
            {"start": 4.8, "text": "Lights go down"},
        ]
        with mock.patch.object(whisper_lyrics, "detect_backend", return_value="mlx"), \
             mock.patch.object(whisper_lyrics, "_run_mlx", return_value=(fake_segments, "en")):
            lines, lang, source = whisper_lyrics.transcribe_audio(Path("/tmp/fake.flac"))
        self.assertEqual(len(lines), 2)
        self.assertEqual(lang, "en")
        self.assertIn("experimental", source.lower())
        self.assertIn("mlx", source.lower())

    def test_render_lrc_and_html_mark_experimental(self):
        lines = [lyrics_render.Line(1.0, "Hello world", "", "")]
        source = "local whisper [experimental: mlx/whisper-large-v3-turbo]"
        lrc = lyrics_render.render_lrc(lines, title="Song", artist="Artist", source=source)
        self.assertIn("[by:music-tools (experimental whisper /", lrc)
        # Ensure made_by_us still recognizes experimental LRC files
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "song.lrc"
            p.write_text(lrc, encoding="utf-8")
            self.assertTrue(lyrics_local.made_by_us(p))

        page = lyrics_render.render_html(lines, "Artist - Song", artist="Artist", lang="en", source=source)
        self.assertIn("Experimental AI transcription", page)
        self.assertIn("local whisper [experimental:", page)

    def test_find_original_falls_back_to_whisper_when_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            song = Path(td) / "demo.flac"
            song.write_bytes(b"")
            job = find_lyrics.Job(song, artist="Artist", title="Unknown Track", duration=180.0)
            opts = find_lyrics.Options(transcribe=True, offline=True)
            fake_lines = [lyrics_render.Line(2.0, "Transcribed line")]
            with mock.patch.object(find_lyrics, "local_lyrics", return_value=None), \
                 mock.patch.object(
                     find_lyrics,
                     "transcribe_audio",
                     return_value=(fake_lines, "en", "local whisper [experimental: mlx/whisper-large-v3-turbo]"),
                 ) as m_transcribe:
                lyr = find_lyrics.find_original(job, opts)
            m_transcribe.assert_called_once()
            self.assertTrue(lyr.synced)
            self.assertEqual(lyr.lines[0].text, "Transcribed line")
            self.assertIn("experimental", lyr.source.lower())

    def test_find_original_transcribe_only_skips_lrclib(self):
        with tempfile.TemporaryDirectory() as td:
            song = Path(td) / "demo.flac"
            song.write_bytes(b"")
            job = find_lyrics.Job(song, artist="Artist", title="Track", duration=180.0)
            opts = find_lyrics.Options(transcribe_only=True)
            fake_lines = [lyrics_render.Line(0.5, "Direct line")]
            with mock.patch.object(find_lyrics, "fetch") as m_fetch, \
                 mock.patch.object(
                     find_lyrics,
                     "transcribe_audio",
                     return_value=(fake_lines, "ja", "local whisper [experimental: faster/large-v3-turbo]"),
                 ):
                lyr = find_lyrics.find_original(job, opts)
            m_fetch.assert_not_called()
            self.assertEqual(lyr.lines[0].text, "Direct line")
            self.assertEqual(job.lang, "ja")


if __name__ == "__main__":
    unittest.main()
