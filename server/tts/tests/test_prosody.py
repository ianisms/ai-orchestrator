from __future__ import annotations

import pytest

from server.prosody import ProsodySegment, parse_prosody, resolve_prosody


# ---------------------------------------------------------------------------
# TestParseProsodyBasic
# ---------------------------------------------------------------------------

class TestParseProsodyBasic:
    """Plain text, single mood, two moods, default marker."""

    def test_plain_text_no_markers(self):
        segments = parse_prosody("Hello world")
        assert len(segments) == 1
        assert segments[0].text == "Hello world"
        assert segments[0].mood is None
        assert segments[0].overrides == {}
        assert segments[0].pause_before_ms == 0

    def test_single_mood(self):
        segments = parse_prosody("[happy]This is great")
        assert len(segments) == 1
        assert segments[0].text == "This is great"
        assert segments[0].mood == "happy"

    def test_two_moods(self):
        segments = parse_prosody("[happy]Good morning. [sad]Goodbye.")
        assert len(segments) == 2
        assert segments[0].text == "Good morning. "
        assert segments[0].mood == "happy"
        assert segments[1].text == "Goodbye."
        assert segments[1].mood == "sad"

    def test_default_marker(self):
        segments = parse_prosody("[happy]Hello [default]World")
        assert len(segments) == 2
        assert segments[0].mood == "happy"
        assert segments[1].mood == "default"


# ---------------------------------------------------------------------------
# TestParseProsodyNumeric
# ---------------------------------------------------------------------------

class TestParseProsodyNumeric:
    """Numeric overrides: pitch, rate, multi-key, negative pitch."""

    def test_single_pitch_override(self):
        segments = parse_prosody("[pitch:2.0]High voice")
        assert len(segments) == 1
        assert segments[0].overrides == {"pitch_semitones": 2.0}
        assert segments[0].mood is None

    def test_single_rate_override(self):
        segments = parse_prosody("[rate:1.2]Fast speech")
        assert len(segments) == 1
        assert segments[0].overrides == {"speaking_rate": 1.2}

    def test_multi_key(self):
        segments = parse_prosody("[pitch:1.0 rate:0.8]Combo")
        assert len(segments) == 1
        assert segments[0].overrides == {"pitch_semitones": 1.0, "speaking_rate": 0.8}

    def test_negative_pitch(self):
        segments = parse_prosody("[pitch:-3.0]Deep voice")
        assert len(segments) == 1
        assert segments[0].overrides == {"pitch_semitones": -3.0}


# ---------------------------------------------------------------------------
# TestParseProsodyPause
# ---------------------------------------------------------------------------

class TestParseProsodyPause:
    """Pause markers: normal, clamped, zero."""

    def test_pause_marker(self):
        segments = parse_prosody("[pause:500]After the pause")
        assert len(segments) == 1
        assert segments[0].pause_before_ms == 500
        assert segments[0].text == "After the pause"

    def test_pause_clamped_max(self):
        segments = parse_prosody("[pause:5000]Too long")
        assert len(segments) == 1
        assert segments[0].pause_before_ms == 2000

    def test_pause_zero(self):
        segments = parse_prosody("[pause:0]No pause")
        assert len(segments) == 1
        assert segments[0].pause_before_ms == 0


# ---------------------------------------------------------------------------
# TestParseProsodyConsecutive
# ---------------------------------------------------------------------------

class TestParseProsodyConsecutive:
    """Consecutive markers merge onto next text segment."""

    def test_mood_then_pitch_merged(self):
        segments = parse_prosody("[happy][pitch:2.0]Excited voice")
        assert len(segments) == 1
        assert segments[0].mood == "happy"
        assert segments[0].overrides == {"pitch_semitones": 2.0}
        assert segments[0].text == "Excited voice"

    def test_pause_then_mood(self):
        segments = parse_prosody("[pause:300][sad]Sorrowful")
        assert len(segments) == 1
        assert segments[0].pause_before_ms == 300
        assert segments[0].mood == "sad"
        assert segments[0].text == "Sorrowful"


# ---------------------------------------------------------------------------
# TestParseProsodyEdgeCases
# ---------------------------------------------------------------------------

class TestParseProsodyEdgeCases:
    """Edge cases: empty, marker only, escaped bracket, invalid values, cap."""

    def test_empty_string(self):
        segments = parse_prosody("")
        assert segments == []

    def test_marker_only_no_text(self):
        segments = parse_prosody("[happy]")
        assert segments == []

    def test_escaped_bracket(self):
        segments = parse_prosody(r"This is \[not a marker\] okay")
        assert len(segments) == 1
        assert segments[0].text == "This is [not a marker] okay"
        assert segments[0].mood is None

    def test_uppercase_mood_lowered(self):
        # Uppercase mood names are normalised to lowercase
        segments = parse_prosody("[HAPPY]Loud")
        assert len(segments) == 1
        assert segments[0].mood == "happy"
        assert segments[0].text == "Loud"

    def test_invalid_numeric_value_as_plain_text(self):
        # [pitch:banana] — regex matches but parser rejects → plain text
        segments = parse_prosody("[pitch:banana]Hello")
        assert len(segments) == 1
        assert "[pitch:banana]" in segments[0].text

    def test_pause_float_rejected(self):
        # [pause:1.5] — non-integer pause → plain text
        segments = parse_prosody("[pause:1.5]Hello")
        assert len(segments) == 1
        assert "[pause:1.5]" in segments[0].text

    def test_segment_cap_at_20(self):
        text = "".join(f"[happy]Seg{i} " for i in range(30))
        segments = parse_prosody(text)
        assert len(segments) <= 20


# ---------------------------------------------------------------------------
# TestResolveProsody
# ---------------------------------------------------------------------------

class TestResolveProsody:
    """resolve_prosody: layered state resolution with clamping."""

    BASELINE = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
    PRESETS = {
        "happy": {"pitch_semitones": 2.0, "speaking_rate": 1.1, "target_peak": 0.6},
        "sad": {"pitch_semitones": -1.0, "speaking_rate": 0.9, "target_peak": 0.65},
    }

    def test_no_mood_no_overrides(self):
        seg = ProsodySegment(text="Hello", mood=None, overrides={}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result == {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}

    def test_mood_replaces_state(self):
        seg = ProsodySegment(text="Hi", mood="happy", overrides={}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result["pitch_semitones"] == 2.0
        assert result["speaking_rate"] == 1.1
        assert result["target_peak"] == 0.6

    def test_override_layers_on_current(self):
        seg = ProsodySegment(text="Hi", mood=None, overrides={"pitch_semitones": 3.0}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result["pitch_semitones"] == 3.0
        assert result["speaking_rate"] == 1.0  # unchanged

    def test_default_resets(self):
        seg = ProsodySegment(text="Hi", mood="default", overrides={}, pause_before_ms=0)
        state = {"pitch_semitones": 3.0, "speaking_rate": 1.3, "target_peak": 0.9}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result == {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}

    def test_mood_override_combo(self):
        seg = ProsodySegment(text="Hi", mood="happy", overrides={"speaking_rate": 0.7}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result["pitch_semitones"] == 2.0  # from happy preset
        assert result["speaking_rate"] == 0.7    # override wins

    def test_clamp_high_pitch(self):
        seg = ProsodySegment(text="Hi", mood=None, overrides={"pitch_semitones": 99.0}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result["pitch_semitones"] == 6.0

    def test_clamp_low_pitch(self):
        seg = ProsodySegment(text="Hi", mood=None, overrides={"pitch_semitones": -99.0}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result["pitch_semitones"] == -6.0

    def test_clamp_rate(self):
        seg = ProsodySegment(text="Hi", mood=None, overrides={"speaking_rate": 5.0}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        assert result["speaking_rate"] == 1.5

    def test_none_baseline_values_no_crash(self):
        baseline = {"pitch_semitones": None, "speaking_rate": None}
        seg = ProsodySegment(text="Hi", mood=None, overrides={}, pause_before_ms=0)
        state = {"pitch_semitones": None, "speaking_rate": None}
        # Should not crash — None values should be left as-is
        result = resolve_prosody(baseline, self.PRESETS, seg, state)
        assert result["pitch_semitones"] is None
        assert result["speaking_rate"] is None

    def test_unknown_mood_no_change(self):
        seg = ProsodySegment(text="Hi", mood="angry", overrides={}, pause_before_ms=0)
        state = {"pitch_semitones": 1.0, "speaking_rate": 1.0, "target_peak": 0.55}
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg, state)
        # Unknown mood not in presets → state unchanged
        assert result["pitch_semitones"] == 1.0
        assert result["speaking_rate"] == 1.0

    def test_state_carries_forward(self):
        seg1 = ProsodySegment(text="Hi", mood="happy", overrides={}, pause_before_ms=0)
        state = {"pitch_semitones": 0.0, "speaking_rate": 1.0, "target_peak": 0.55}
        state = resolve_prosody(self.BASELINE, self.PRESETS, seg1, state)

        seg2 = ProsodySegment(text="There", mood=None, overrides={}, pause_before_ms=0)
        result = resolve_prosody(self.BASELINE, self.PRESETS, seg2, state)
        # State should carry forward from previous resolve
        assert result["pitch_semitones"] == 2.0
        assert result["speaking_rate"] == 1.1

    def test_mood_resets_non_preset_keys(self):
        """Switching mood resets to baseline first, so non-overlapping keys
        from a previous mood don't leak through."""
        # Presets that only touch a subset of keys
        limited_presets = {
            "warm": {"pitch_semitones": 1.0, "speaking_rate": 1.05, "target_peak": 0.6},
            "excited": {"pitch_semitones": 3.0, "speaking_rate": 1.2},
        }
        baseline = dict(self.BASELINE)  # pitch=0.0, rate=1.0, target_peak=0.55

        # Start with warm mood → sets target_peak to 0.6
        seg1 = ProsodySegment(text="Hi", mood="warm", overrides={}, pause_before_ms=0)
        state = resolve_prosody(baseline, limited_presets, seg1, dict(baseline))
        assert state["target_peak"] == 0.6

        # Now switch to excited → does NOT define target_peak, so it should
        # fall back to baseline (0.55), NOT carry warm's 0.6
        seg2 = ProsodySegment(text="Wow", mood="excited", overrides={}, pause_before_ms=0)
        result = resolve_prosody(baseline, limited_presets, seg2, state)
        assert result["target_peak"] == 0.55  # baseline, not 0.6
        assert result["pitch_semitones"] == 3.0
        assert result["speaking_rate"] == 1.2


class TestParseProsodyUnclosedBrackets:
    """Many unclosed brackets must not make parsing slow (was quadratic: CodeQL py/polynomial-redos)."""

    def test_many_unclosed_brackets_parse_fast(self):
        import time

        text = "[" * 40000 + " hello"
        start = time.perf_counter()
        segments = parse_prosody(text)
        elapsed = time.perf_counter() - start
        assert elapsed < 1.0, f"parse took {elapsed:.2f}s"
        assert "".join(s.text for s in segments).endswith("hello")

    def test_marker_after_stray_bracket_still_parses(self):
        segments = parse_prosody("a [ b [calm] c")
        assert any(s.mood == "calm" for s in segments)


# ---------------------------------------------------------------------------
# Markers separated by a space, and [default] after a mood
# ---------------------------------------------------------------------------

class TestMarkersSeparatedBySpace:
    def test_pause_survives_a_following_marker(self):
        segments = parse_prosody("Done. [pause:800] [calm] Good night.")
        assert [s.text.strip() for s in segments] == ["Done.", "Good night."]
        assert segments[1].pause_before_ms == 800
        assert segments[1].mood == "calm"

    def test_no_whitespace_only_segments(self):
        segments = parse_prosody("[happy] [pause:300] \n [rate:1.1] Hi. [calm]   ")
        assert len(segments) == 1
        assert segments[0].text.strip() == "Hi."
        assert segments[0].mood == "happy"
        assert segments[0].pause_before_ms == 300
        assert segments[0].overrides == {"speaking_rate": 1.1}


class TestDefaultResetsMood:
    def test_default_drops_keys_only_the_mood_set(self):
        baseline = {"speaking_rate": 1.0}
        presets = {"calm": {"speaking_rate": 0.9, "sentence_pause_ms": 350, "target_peak": 0.5}}
        state = resolve_prosody(baseline, presets, ProsodySegment(text="a", mood="calm"), dict(baseline))
        assert state["sentence_pause_ms"] == 350
        state = resolve_prosody(baseline, presets, ProsodySegment(text="b", mood="default"), state)
        assert state == {"speaking_rate": 1.0}

    def test_default_keeps_overrides_of_its_own_segment(self):
        baseline = {"speaking_rate": 1.0}
        seg = ProsodySegment(text="b", mood="default", overrides={"pitch_semitones": 1.0})
        state = resolve_prosody(baseline, {}, seg, {"speaking_rate": 0.8, "sentence_pause_ms": 350})
        assert state == {"speaking_rate": 1.0, "pitch_semitones": 1.0}
