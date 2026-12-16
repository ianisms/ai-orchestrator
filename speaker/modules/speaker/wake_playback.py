"""Helpers for wake-word detection during playback (config: wake_during_playback).

Pure Python on purpose: no asyncio, numpy or audio imports, so the logic can be
unit-tested off-device. Times are time.monotonic() seconds.
"""
from __future__ import annotations


def wake_threshold(base: float, playback_threshold: float, playing: bool) -> float:
    """Detector threshold to apply to the current chunk.

    While the loudspeaker is active the microphones also hear the device's own
    output, so a stricter threshold applies. It never goes below the base one.
    """
    if playing and playback_threshold > 0:
        return max(float(base), float(playback_threshold))
    return float(base)


class PlaybackActivity:
    """Best estimate of whether the loudspeaker is still sounding.

    playing_evt is cleared once the last chunk has been handed to the audio
    device (after at most a 1 s wait), which can be seconds before the audio has
    finished because replies arrive faster than they play. This tracks the
    duration of what was queued instead.
    """

    def __init__(self, tail_ms: int = 300) -> None:
        self._tail_s = max(0.0, float(tail_ms) / 1000.0)
        self._until = 0.0

    def chunk_queued(self, now: float, n_bytes: int, sample_rate_hz: int, channels: int = 1) -> None:
        if n_bytes <= 0 or sample_rate_hz <= 0:
            return
        duration_s = n_bytes / float(2 * max(1, int(channels)) * int(sample_rate_hz))
        self._until = max(self._until, now) + duration_s

    def stopped(self, now: float) -> None:
        """Playback was cut: nothing queued is audible any more."""
        self._until = now - self._tail_s

    def remaining_s(self, now: float) -> float:
        return max(0.0, self._until - now)

    def active(self, now: float) -> bool:
        return now < self._until + self._tail_s
