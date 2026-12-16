"""Pre-roll ring and chime gate for the fast wake start (config: wake_fast_start).

Pure Python on purpose: no asyncio, numpy or audio imports, so the logic can be
unit-tested off-device. All times are time.monotonic() seconds taken when a
microphone frame passes through tee_mic.

Why this exists: the legacy path waits for the chime, sleeps
capture_skip_playback_ms, then replays whatever is still queued. The fast path
streams from the moment the wake detector fired, so it needs (1) recent
microphone frames with timestamps and (2) a way to keep the wake chime, which
the loudspeaker plays into the microphones, out of the audio sent upstream.
"""
from __future__ import annotations

from collections import deque
from typing import Deque, List, Tuple

CHIME_DROP = "drop"  # leave frames recorded while the chime is audible out of the utterance
CHIME_KEEP = "keep"  # send them (only sensible once echo cancellation is confirmed)


class WakePreroll:
    def __init__(
        self,
        *,
        frame_ms: int = 20,
        ring_ms: int = 2000,
        chime_policy: str = CHIME_DROP,
        chime_guard_ms: int = 250,
        chime_max_ms: int = 2000,
    ) -> None:
        self.frame_ms = max(1, int(frame_ms))
        self._ring: Deque[Tuple[float, bytes]] = deque(maxlen=max(1, int(ring_ms) // self.frame_ms))
        policy = str(chime_policy or CHIME_DROP).strip().lower()
        self.chime_policy = policy if policy in (CHIME_DROP, CHIME_KEEP) else CHIME_DROP
        self._guard_s = max(0.0, float(chime_guard_ms) / 1000.0)
        self._max_s = max(0.0, float(chime_max_ms) / 1000.0)
        self._chime_until = 0.0       # frames arriving before this are treated as chime
        self._chime_hard_until = 0.0  # the chime window never extends past this
        self.chime_frames_dropped = 0

    @property
    def capacity_frames(self) -> int:
        return int(self._ring.maxlen or 0)

    # -- called by WakeListener when it queues the chime ------------------
    def chime_started(self, now: float, chime_ms: int) -> None:
        self._chime_hard_until = now + max(self._max_s, float(chime_ms) / 1000.0)
        self._chime_until = min(now + float(chime_ms) / 1000.0 + self._guard_s, self._chime_hard_until)

    def in_chime(self, now: float) -> bool:
        return now < self._chime_until

    # -- called by tee_mic for every microphone frame ---------------------
    def drop_frame(self, now: float, playing: bool) -> bool:
        """True if this frame must stay out of the utterance path.

        Outside a chime window this is exactly the legacy rule (drop while
        anything is playing). Inside one, the window stretches while playback is
        still active (slow device open) and the configured policy decides.
        """
        if now < self._chime_until:
            if playing:
                self._chime_until = max(self._chime_until, min(now + self._guard_s, self._chime_hard_until))
            if self.chime_policy == CHIME_KEEP:
                return False
            self.chime_frames_dropped += 1
            return True
        return bool(playing)

    def push(self, now: float, frame: bytes) -> None:
        self._ring.append((now, frame))

    # -- called by CaptureStreamer at the start of a wake turn ------------
    def frames_since(self, ts: float) -> List[bytes]:
        """Frames that reached tee_mic strictly after ts, oldest first."""
        return [frame for (t, frame) in self._ring if t > ts]
