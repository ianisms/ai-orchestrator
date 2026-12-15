from __future__ import annotations

import asyncio

import pytest

from server.chunking import smart_chunks, ProsodyChunk

def _run(coro):
    return asyncio.run(coro)

_BASELINE = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
_MOODS = {
    "warm": {"pitch_semitones": 0.4, "speaking_rate": 1.04},
    "excited": {"pitch_semitones": 1.0, "speaking_rate": 1.1},
}


# ---------------------------------------------------------------------------
# TestSmartChunksPlain
# ---------------------------------------------------------------------------

class TestSmartChunksPlain:
    """Plain text (no prosody markers) returns ProsodyChunk objects."""

    def test_plain_text_returns_prosody_chunks(self):
        chunks = _run(smart_chunks("Hello world.", baseline=_BASELINE, mood_presets=_MOODS))
        assert len(chunks) >= 1
        assert all(isinstance(c, ProsodyChunk) for c in chunks)
        # Plain text should have baseline opts
        assert chunks[0].text.strip() != ""
        assert chunks[0].pause_before_ms == 0

    def test_empty_text_returns_empty_list(self):
        chunks = _run(smart_chunks("", baseline=_BASELINE, mood_presets=_MOODS))
        assert chunks == []

    def test_plain_text_opts_are_baseline(self):
        chunks = _run(smart_chunks("Hello world.", baseline=_BASELINE, mood_presets=_MOODS))
        assert len(chunks) >= 1
        # The opts should reflect the baseline
        for c in chunks:
            assert c.opts.get("pitch_semitones") == 0.0
            assert c.opts.get("speaking_rate") == 1.0


# ---------------------------------------------------------------------------
# TestSmartChunksProsody
# ---------------------------------------------------------------------------

class TestSmartChunksProsody:
    """Prosody markers affect opts and pause on returned chunks."""

    def test_single_mood_opts_correct(self):
        text = "[warm]This is a warm greeting to you all."
        chunks = _run(smart_chunks(text, baseline=_BASELINE, mood_presets=_MOODS))
        assert len(chunks) >= 1
        # Warm mood should apply warm preset on top of baseline
        assert chunks[0].opts["pitch_semitones"] == pytest.approx(0.4)
        assert chunks[0].opts["speaking_rate"] == pytest.approx(1.04)

    def test_two_moods_different_opts(self):
        text = "[warm]Hello there friend. [excited]This is amazing news!"
        chunks = _run(smart_chunks(text, baseline=_BASELINE, mood_presets=_MOODS))
        assert len(chunks) >= 2
        # First chunk(s) should have warm opts
        warm_chunk = chunks[0]
        assert warm_chunk.opts["pitch_semitones"] == pytest.approx(0.4)
        assert warm_chunk.opts["speaking_rate"] == pytest.approx(1.04)
        # Last chunk(s) should have excited opts
        excited_chunk = chunks[-1]
        assert excited_chunk.opts["pitch_semitones"] == pytest.approx(1.0)
        assert excited_chunk.opts["speaking_rate"] == pytest.approx(1.1)

    def test_pause_inserted(self):
        text = "[pause:500]After a pause we speak."
        chunks = _run(smart_chunks(text, baseline=_BASELINE, mood_presets=_MOODS))
        assert len(chunks) >= 1
        assert chunks[0].pause_before_ms == 500

    def test_default_resets_to_baseline(self):
        text = "[warm]Warm words. [default]Normal words."
        chunks = _run(smart_chunks(text, baseline=_BASELINE, mood_presets=_MOODS))
        assert len(chunks) >= 2
        # First chunk should be warm
        assert chunks[0].opts["pitch_semitones"] == pytest.approx(0.4)
        # Last chunk should be back to baseline
        last_chunk = chunks[-1]
        assert last_chunk.opts["pitch_semitones"] == pytest.approx(0.0)
        assert last_chunk.opts["speaking_rate"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# TestSmartChunksChunkSize
# ---------------------------------------------------------------------------

class TestSmartChunksChunkSize:
    """Chunk size parameters are respected."""

    def test_min_chunk_chars_respected(self):
        # Short sentences that would be merged due to min_chunk_chars
        text = "Hi. Ok. Sure. Yes. Fine. Right. Good."
        chunks = _run(smart_chunks(
            text,
            baseline=_BASELINE,
            mood_presets=_MOODS,
            min_chunk_chars=30,
        ))
        # All chunks should be at least 30 chars (except possibly the last)
        for c in chunks[:-1]:
            assert len(c.text) >= 30, f"Chunk too short: {c.text!r} ({len(c.text)} chars)"

    def test_max_chars_respected(self):
        # A long sentence should be split; use low min thresholds so
        # the small sentences don't all get merged back together.
        text = "This is a word. " * 100
        chunks = _run(smart_chunks(
            text,
            max_chars=200,
            min_chunk_chars=1,
            min_chunk_words=1,
            baseline=_BASELINE,
            mood_presets=_MOODS,
        ))
        for c in chunks:
            assert len(c.text) <= 200 + 50, f"Chunk too long: {len(c.text)} chars"

    def test_none_baseline_uses_empty(self):
        """When baseline is None, opts should still be a dict."""
        chunks = _run(smart_chunks("Hello world."))
        assert len(chunks) >= 1
        assert isinstance(chunks[0].opts, dict)
