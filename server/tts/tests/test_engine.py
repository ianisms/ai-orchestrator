from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest
import scipy.signal  # pre-import before torch is mocked to avoid array_api_compat conflict


# ---------------------------------------------------------------------------
# Fixture: stub out heavy deps (torch, nemo) so engine.py can be imported
# without a GPU or NeMo installation.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _mock_heavy_deps():
    """Insert mock modules for torch / nemo before any test imports engine."""
    stubs = {}
    for mod_name in (
        "torch",
        "nemo",
        "nemo.collections",
        "nemo.collections.tts",
        "nemo.collections.tts.models",
    ):
        if mod_name not in sys.modules:
            stubs[mod_name] = MagicMock()
            sys.modules[mod_name] = stubs[mod_name]

    yield

    # Teardown: remove only the stubs *we* inserted
    for mod_name, mock_obj in stubs.items():
        if sys.modules.get(mod_name) is mock_obj:
            del sys.modules[mod_name]

    # Also remove cached server.engine so next test gets a fresh import
    sys.modules.pop("server.engine", None)


# ---------------------------------------------------------------------------
# TestSemitonesToPitchOffset
# ---------------------------------------------------------------------------

class TestSemitonesToPitchOffset:
    """Unit tests for the _semitones_to_pitch_offset helper."""

    def test_zero_semitones(self):
        from server.engine import _semitones_to_pitch_offset
        assert _semitones_to_pitch_offset(0.0) == 0.0

    def test_positive_semitones(self):
        from server.engine import _semitones_to_pitch_offset
        result = _semitones_to_pitch_offset(1.0)
        assert result > 0.0

    def test_negative_semitones(self):
        from server.engine import _semitones_to_pitch_offset
        result = _semitones_to_pitch_offset(-1.0)
        assert result < 0.0

    def test_default_scale(self):
        from server.engine import _semitones_to_pitch_offset
        result = _semitones_to_pitch_offset(2.0)
        assert result == 120.0  # 2.0 * 60.0 default scale

    def test_custom_scale(self, monkeypatch):
        monkeypatch.setenv("TTS_PITCH_SCALE", "80.0")
        from server.engine import _semitones_to_pitch_offset
        result = _semitones_to_pitch_offset(1.0)
        assert result == 80.0

    def test_near_zero_treated_as_zero(self):
        from server.engine import _semitones_to_pitch_offset
        assert _semitones_to_pitch_offset(0.0005) == 0.0
        assert _semitones_to_pitch_offset(-0.0001) == 0.0

    def test_large_value(self):
        from server.engine import _semitones_to_pitch_offset
        result = _semitones_to_pitch_offset(6.0)
        assert result == 360.0  # 6.0 * 60.0


# ---------------------------------------------------------------------------
# TestPitchShift
# ---------------------------------------------------------------------------

class TestPitchShift:
    SR = 22050

    def _tone(self, hz=200.0, seconds=1.5):
        t = np.arange(int(self.SR * seconds)) / self.SR
        return (0.5 * np.sin(2 * np.pi * hz * t)).astype(np.float32)

    def _peak_hz(self, audio):
        spectrum = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
        return float(np.fft.rfftfreq(len(audio), 1 / self.SR)[int(np.argmax(spectrum))])

    @pytest.mark.parametrize("semitones", [4.0, 1.5, -1.0, -1.8])
    def test_fundamental_moves_by_the_requested_interval(self, semitones):
        pytest.importorskip("librosa")
        from server.engine import NemoTTSEngine
        out = NemoTTSEngine._pitch_shift(self._tone(), self.SR, semitones)
        expected = 200.0 * 2.0 ** (semitones / 12.0)
        assert abs(self._peak_hz(out) - expected) < 2.0
        assert abs(self._peak_hz(out) - 200.0) > 2.0

    def test_duration_and_dtype_are_kept(self):
        pytest.importorskip("librosa")
        from server.engine import NemoTTSEngine
        tone = self._tone()
        out = NemoTTSEngine._pitch_shift(tone, self.SR, 2.0)
        assert len(out) == len(tone)
        assert out.dtype == np.float32

    def test_very_short_audio_is_returned_unchanged(self):
        from server.engine import NemoTTSEngine
        short = self._tone(seconds=0.02)
        assert NemoTTSEngine._pitch_shift(short, self.SR, 3.0) is short


# ---------------------------------------------------------------------------
# TestHighpass
# ---------------------------------------------------------------------------

class TestHighpass:
    def test_zero_cutoff_passthrough(self):
        from server.engine import NemoTTSEngine
        audio = np.random.randn(22050).astype(np.float32)
        result = NemoTTSEngine._highpass_1pole(audio, 22050, 0.0)
        np.testing.assert_array_equal(result, audio)

    def test_nonzero_cutoff_attenuates_dc(self):
        from server.engine import NemoTTSEngine
        audio = np.ones(22050, dtype=np.float32)
        result = NemoTTSEngine._highpass_1pole(audio, 22050, 100.0)
        assert abs(float(np.mean(result[-1000:]))) < 0.1


# ---------------------------------------------------------------------------
# TestExpander
# ---------------------------------------------------------------------------

class TestExpander:
    def test_silence_attenuated(self):
        from server.engine import NemoTTSEngine
        audio = np.full(22050, 1e-4, dtype=np.float32)
        result = NemoTTSEngine._expander_smoothed_gain(
            audio, sr=22050, threshold_db=-40, ratio=2.0,
            attack_ms=8, release_ms=120,
        )
        assert float(np.max(np.abs(result))) < float(np.max(np.abs(audio)))

    def test_loud_signal_unchanged(self):
        from server.engine import NemoTTSEngine
        audio = np.full(22050, 0.5, dtype=np.float32)
        result = NemoTTSEngine._expander_smoothed_gain(
            audio, sr=22050, threshold_db=-40, ratio=2.0,
            attack_ms=8, release_ms=120,
        )
        np.testing.assert_allclose(result, audio, atol=0.01)
